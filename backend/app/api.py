from collections.abc import AsyncIterator
import asyncio
import json
import logging
from pathlib import Path
import re
import sys
import tempfile
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, Query, Request, Response, WebSocket
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import StrictBool
from starlette.requests import ClientDisconnect

from .errors import AppError
from .providers.asr import list_asr_models
from .providers.llm import llm_adapter
from .repository import Repository
from .services.audio import ALLOWED_IMPORT_MEDIA_EXTENSIONS, MAX_IMPORT_MEDIA_BYTES
from .services.builtin_asr import DEFAULT_MODEL_ID, resolve_local_model_id
from .schemas import (
    ASRModelsRequest, Aec3AddonStatus, AppSettings, AudioExportRequest, BookmarkNowRequest, CaptureScreenRequest, ChatMessage, ChatRequest,
    Data, FlashcardItem, FolderCreate, FolderItem, FolderRename, ImportAudioPathRequest, LLMModelsRequest,
    LocalAsrCatalogStatus, LocalAsrDownloadRequest, LocalAsrDriveInfo, MediaExportUploadInit,
    NativeAudioDevices, QaSandboxRuntimeStatus, SearchHitItem, SegmentExplanation, SessionAttachmentItem,
    SessionCard, SessionCreate, SessionExportRequest, SessionPatch, SpeakerRename, StickyNoteBatchOpenPatch,
    StickyNoteCreate, StickyNoteItem, StickyNotePatch, UpdateApplyResult, UpdateCheckResult,
    UtteranceBatchDeleteRequest, UtteranceDeleteResult, UtteranceItem, UtterancePatch, VideoMuxRequest, Workspace,
)
from .services.exporter import export_session_document
from .services.sandbox import SAFE_INLINE_IMAGE_MIMES
from .settings import same_asr_connection

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1")
ws_router = APIRouter(prefix="/ws/v1")

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def repository(request: Request) -> Repository:
    return request.app.state.repo


Repo = Annotated[Repository, Depends(repository)]


async def sse_encode(events: AsyncIterator[dict]) -> AsyncIterator[bytes]:
    try:
        async for item in events:
            payload = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
            yield f"data: {payload}\n\n".encode("utf-8")
    except AppError as error:
        payload = json.dumps({"type": "error", "error": error.payload()}, ensure_ascii=False, separators=(",", ":"))
        yield f"data: {payload}\n\n".encode("utf-8")
    except Exception as error:
        logger.error("Unexpected SSE failure (%s)", type(error).__name__)
        fallback = {"type": "error", "error": {"code": "INTERNAL_ERROR", "message": "流式生成处理失败"}}
        yield f"data: {json.dumps(fallback, ensure_ascii=False, separators=(',', ':'))}\n\n".encode("utf-8")


@router.get("/folders", response_model_exclude_unset=True)
async def folders(repo: Repo) -> Data[list[FolderItem]]:
    return Data(data=await repo.list_folders())


@router.post("/folders", status_code=201, response_model_exclude_unset=True)
async def create_folder(body: FolderCreate, repo: Repo) -> Data[FolderItem]:
    return Data(data=await repo.create_folder(body.name, body.parent_id, body.hotwords))


@router.patch("/folders/{id}", response_model_exclude_unset=True)
async def rename_folder(id: str, body: FolderRename, repo: Repo) -> Data[FolderItem]:
    return Data(data=await repo.rename_folder(id, body.name, hotwords=body.hotwords))


@router.delete("/folders/{id}", status_code=204)
async def delete_folder(id: str, repo: Repo) -> Response:
    await repo.delete_folder(id)
    return Response(status_code=204)


@router.get("/sessions")
async def sessions(repo: Repo) -> Data[list[SessionCard]]:
    return Data(data=await repo.list_sessions())


@router.post("/sessions", status_code=201, response_model_exclude_unset=True)
async def create_session(body: SessionCreate, repo: Repo) -> Data[Workspace]:
    return Data(data=await repo.create_session(body.folder_id))


@router.patch("/sessions/{id}")
async def patch_session(id: str, body: SessionPatch, repo: Repo) -> Data[SessionCard]:
    return Data(data=await repo.patch_session(id, body))


@router.delete("/sessions/{id}", status_code=204)
async def delete_session(id: str, request: Request) -> Response:
    await request.app.state.streams.delete_session(id)
    return Response(status_code=204)


@router.get("/sessions/{id}/workspace", response_model_exclude_unset=True)
async def workspace(id: str, request: Request, repo: Repo) -> Data[Workspace]:
    audio_ms = request.app.state.audio.existing_duration_ms(id)
    return Data(data=await repo.workspace(id, audio_duration_ms=audio_ms))


@router.patch("/sessions/{sessionId}/speakers/{speakerId}", status_code=204)
async def rename_speaker(sessionId: str, speakerId: str, body: SpeakerRename, repo: Repo) -> Response:
    await repo.rename_speaker(sessionId, speakerId, body.label)
    return Response(status_code=204)


@router.post("/sessions/{sessionId}/segments/{segmentId}/explain", response_model_exclude_unset=True)
async def explain(sessionId: str, segmentId: str, request: Request) -> Data[SegmentExplanation]:
    return Data(data=await request.app.state.ai.explain(sessionId, segmentId))


@router.post("/sessions/{sessionId}/segments/{segmentId}/explain/stream")
async def explain_stream(sessionId: str, segmentId: str, request: Request) -> StreamingResponse:
    events = await request.app.state.ai.explain_stream(sessionId, segmentId)
    return StreamingResponse(sse_encode(events), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/sessions/{sessionId}/chat", response_model_exclude_unset=True)
async def chat(sessionId: str, body: ChatRequest, request: Request) -> Data[ChatMessage]:
    return Data(data=await request.app.state.ai.chat(sessionId, body.content, body.attachment_ids))


@router.post("/sessions/{sessionId}/chat/stream")
async def chat_stream(sessionId: str, body: ChatRequest, request: Request) -> StreamingResponse:
    events = await request.app.state.ai.chat_stream(sessionId, body.content, body.attachment_ids)
    return StreamingResponse(sse_encode(events), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/sessions/{sessionId}/chat/cancel", status_code=204)
async def cancel_chat_stream(sessionId: str, request: Request) -> Response:
    request.app.state.ai.cancel_chat(sessionId)
    return Response(status_code=204)


@router.get("/sessions/{sessionId}/qa-artifacts/{artifactId}")
async def get_qa_artifact(
    sessionId: str, artifactId: str, request: Request, download: bool = False,
) -> Response:
    meta, data = await request.app.state.sandbox.read_artifact(sessionId, artifactId, request.app.state.repo)
    base_mime = (meta.mime_type or "application/octet-stream").split(";")[0].strip().lower()
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=3600",
    }
    if download or base_mime not in SAFE_INLINE_IMAGE_MIMES:
        ext = Path(meta.file_name).suffix.lower() or ".bin"
        encoded = quote(meta.file_name, safe="")
        headers["Content-Disposition"] = f"attachment; filename=\"artifact{ext}\"; filename*=UTF-8''{encoded}"
        headers["Content-Security-Policy"] = "sandbox"
    return Response(content=data, media_type=meta.mime_type, headers=headers)


@router.post("/sessions/{sessionId}/notes/stream")
async def notes_stream(sessionId: str, request: Request) -> StreamingResponse:
    events = await request.app.state.ai.notes_stream(sessionId)
    return StreamingResponse(sse_encode(events), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/sessions/{sessionId}/flashcards", response_model_exclude_unset=True)
async def session_flashcards(sessionId: str, request: Request) -> Data[list[FlashcardItem]]:
    return Data(data=await request.app.state.ai.generate_flashcards(sessionId))


@router.post("/sessions/{sessionId}/export")
async def export_session(sessionId: str, body: SessionExportRequest, request: Request, repo: Repo) -> Response:
    audio_ms = request.app.state.audio.existing_duration_ms(sessionId)
    ws = await repo.workspace(sessionId, audio_duration_ms=audio_ms)
    raw, mime, headers = export_session_document(ws, body)
    return Response(content=raw, media_type=mime, headers=headers)


@router.get("/sessions/{sessionId}/audio")
async def get_session_audio(sessionId: str, request: Request, repo: Repo) -> StreamingResponse:
    await repo.stream_state(sessionId)
    range_hdr = request.headers.get("range")
    chunks, status, headers = request.app.state.audio.stream_wav_slice(sessionId, range_hdr)
    return StreamingResponse(chunks, status_code=status, media_type="audio/wav", headers=headers)


@router.post("/sessions/{sessionId}/export-audio/stream")
async def export_session_audio_stream(
    sessionId: str, body: AudioExportRequest, request: Request, repo: Repo
) -> StreamingResponse:
    ws = await repo.workspace(sessionId)
    settings = await request.app.state.settings.get()
    events = request.app.state.media_export.prepare_audio_export_stream(
        sessionId,
        request.app.state.audio,
        denoise=bool(body.denoise),
        client=request.app.state.http,
        suggested_title=ws.session.title,
        output_format=body.format,
        prefer_gpu=bool(settings.enable_local_asr_gpu),
    )
    return StreamingResponse(sse_encode(events), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/media-exports/init")
async def init_media_export_upload(body: MediaExportUploadInit, request: Request) -> Data[dict]:
    return Data(
        data=request.app.state.media_export.init_upload_job(body.filename, body.mime_type)
    )


@router.post("/media-exports/{jobId}/chunk")
async def upload_media_export_chunk(
    jobId: str,
    request: Request,
    offset: Annotated[int | None, Query(ge=0)] = None,
) -> Data[dict]:
    chunk = await request.body()
    size = request.app.state.media_export.append_upload_chunk(jobId, chunk, offset=offset)
    return Data(data={"jobId": jobId, "sizeBytes": size})


@router.post("/media-exports/mux-video/stream")
async def mux_exported_video_stream(body: VideoMuxRequest, request: Request) -> StreamingResponse:
    events = request.app.state.media_export.mux_video_with_audio_stream(
        video_job_id=body.video_job_id,
        audio_job_id=body.audio_job_id,
        filename=body.filename,
        duration_ms=body.duration_ms,
    )
    return StreamingResponse(sse_encode(events), media_type="text/event-stream", headers=SSE_HEADERS)


@router.get("/media-exports/{jobId}/download")
async def download_media_export(jobId: str, request: Request) -> FileResponse:
    file_path, filename, mime_type = request.app.state.media_export.get_job_file(jobId)
    ext = file_path.suffix or ".bin"
    return FileResponse(
        path=file_path,
        media_type=mime_type,
        headers={
            "Content-Disposition": f"attachment; filename=\"export{ext}\"; filename*=UTF-8''{quote(filename)}",
            "Cache-Control": "no-store",
        },
    )


@router.delete("/media-exports/{jobId}", status_code=204)
async def delete_media_export(jobId: str, request: Request) -> Response:
    request.app.state.media_export.delete_job(jobId)
    return Response(status_code=204)


@router.post("/sessions/{sessionId}/retranscribe-gap")
async def retranscribe_gap(sessionId: str, request: Request) -> Data[dict]:
    return Data(data=await request.app.state.streams.retranscribe_gap(sessionId))


@router.post("/sessions/import-audio", response_model=None)
async def import_audio(
    request: Request,
    fileName: str = "recording.wav",
    title: str | None = None,
    folderId: str | None = None,
) -> Response:
    raw_ext = Path(fileName).suffix.lower() if fileName else ""
    safe_ext = raw_ext if re.fullmatch(r"\.[a-z0-9]{1,8}", raw_ext) else ".bin"
    tmp_path: Path | None = None
    fh = None
    total_bytes = 0
    handoff_done = False

    def _open_temp():
        f = tempfile.NamedTemporaryFile(delete=False, suffix=safe_ext)
        return f, Path(f.name)

    try:
        fh, tmp_path = await asyncio.to_thread(_open_temp)
        write_buf = bytearray()
        flush_threshold = 262_144

        try:
            async for chunk in request.stream():
                if not chunk:
                    continue
                total_bytes += len(chunk)
                if total_bytes > MAX_IMPORT_MEDIA_BYTES:
                    raise AppError(413, "AUDIO_FILE_TOO_LARGE", "单次导入音视频文件不能超过 4 GB")
                write_buf.extend(chunk)
                if len(write_buf) >= flush_threshold:
                    payload = bytes(write_buf)
                    write_buf.clear()
                    await asyncio.to_thread(fh.write, payload)
        except ClientDisconnect:
            logger.info("Audio import upload cancelled by client (%s, %d bytes received)", fileName, total_bytes)
            return Response(status_code=499)

        if write_buf:
            payload = bytes(write_buf)
            write_buf.clear()
            await asyncio.to_thread(fh.write, payload)
        await asyncio.to_thread(fh.close)
        fh = None

        if total_bytes <= 0:
            raise AppError(400, "INVALID_AUDIO_FILE", "导入的音频文件为空")

        events = await request.app.state.streams.import_audio_stream(
            folder_id=folderId or None,
            title=title or None,
            file_name=fileName,
            media_path=tmp_path,
            cleanup_media_path=True,
        )
        handoff_done = True
        return StreamingResponse(sse_encode(events), media_type="text/event-stream", headers=SSE_HEADERS)
    finally:
        if fh is not None:
            try:
                await asyncio.to_thread(fh.close)
            except Exception:
                pass
        if not handoff_done and tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


@router.post("/sessions/import-audio-path")
async def import_audio_path(body: ImportAudioPathRequest, request: Request) -> StreamingResponse:
    p = Path(body.file_path).expanduser()
    if not p.is_file():
        raise AppError(400, "INVALID_AUDIO_FILE", "所选本地音视频文件不存在或无法读取")
    ext = p.suffix.lower()
    if ext not in ALLOWED_IMPORT_MEDIA_EXTENSIONS:
        raise AppError(400, "UNSUPPORTED_AUDIO_FORMAT", "不支持的音视频文件格式，请选择常见音频或视频文件")
    file_size = p.stat().st_size
    if file_size <= 0:
        raise AppError(400, "INVALID_AUDIO_FILE", "导入的音频文件为空")
    if file_size > MAX_IMPORT_MEDIA_BYTES:
        raise AppError(413, "AUDIO_FILE_TOO_LARGE", "单次导入音视频文件不能超过 4 GB")
    events = await request.app.state.streams.import_audio_stream(
        folder_id=body.folder_id or None,
        title=body.title or None,
        file_name=p.name,
        media_path=p,
        cleanup_media_path=False,
    )
    return StreamingResponse(sse_encode(events), media_type="text/event-stream", headers=SSE_HEADERS)


@router.patch("/sessions/{sessionId}/utterances/{utteranceId}", response_model_exclude_unset=True)
async def patch_utterance(
    sessionId: str, utteranceId: str, body: UtterancePatch, request: Request, repo: Repo,
) -> Data[UtteranceItem]:
    seg_id, updated, pruned = await repo.patch_utterance(sessionId, utteranceId, body)
    await request.app.state.streams.publish(
        sessionId, "utterance.updated", {"segmentId": seg_id, "utterance": updated.wire()},
    )
    if pruned is not None:
        await request.app.state.streams.publish(
            sessionId, "highlights.updated", {"segmentId": seg_id, "highlights": [h.wire() for h in pruned]},
        )
    return Data(data=updated)


@router.delete("/sessions/{sessionId}/utterances/{utteranceId}", response_model_exclude_unset=True)
async def delete_utterance(
    sessionId: str, utteranceId: str, request: Request, repo: Repo,
) -> Data[UtteranceDeleteResult]:
    async with request.app.state.ai.locks.get("transcript:" + sessionId):
        deleted_ids, segments = await repo.delete_utterances(sessionId, [utteranceId], require_all=True)
        await request.app.state.streams.publish(
            sessionId, "segments.regrouped", {"segments": [s.wire() for s in segments]},
        )
    return Data(data=UtteranceDeleteResult(
        deleted_ids=deleted_ids,
        deleted_count=len(deleted_ids),
        segments=segments,
    ))


@router.post("/sessions/{sessionId}/utterances/batch-delete", response_model_exclude_unset=True)
async def batch_delete_utterances(
    sessionId: str, body: UtteranceBatchDeleteRequest, request: Request, repo: Repo,
) -> Data[UtteranceDeleteResult]:
    async with request.app.state.ai.locks.get("transcript:" + sessionId):
        deleted_ids, segments = await repo.delete_utterances(
            sessionId, body.utterance_ids, require_all=False,
        )
        if deleted_ids:
            await request.app.state.streams.publish(
                sessionId, "segments.regrouped", {"segments": [s.wire() for s in segments]},
            )
    return Data(data=UtteranceDeleteResult(
        deleted_ids=deleted_ids,
        deleted_count=len(deleted_ids),
        segments=segments,
    ))


@router.post("/sessions/{sessionId}/bookmarks/now")
async def bookmark_now(
    sessionId: str, body: BookmarkNowRequest, request: Request, repo: Repo,
) -> Data[dict]:
    seg_id, updated, created_seg = await repo.bookmark_now(sessionId, body)
    if created_seg is not None:
        segments = await repo.segments(sessionId)
        await request.app.state.streams.publish(
            sessionId, "segments.regrouped", {"segments": [s.wire() for s in segments]},
        )
        await request.app.state.streams.publish(
            sessionId, "utterance.final", {"segmentId": seg_id, "utterance": updated.wire()},
        )
    else:
        await request.app.state.streams.publish(
            sessionId, "utterance.updated", {"segmentId": seg_id, "utterance": updated.wire()},
        )
    return Data(data={"segmentId": seg_id, "utterance": updated.wire()})


@router.post("/sessions/{sessionId}/attachments", status_code=201, response_model_exclude_unset=True)
async def upload_attachment(
    sessionId: str,
    request: Request,
    fileName: str = "image.png",
    mimeType: str | None = None,
    kind: str | None = None,
    segmentId: str | None = None,
    timestampMs: int | None = None,
    caption: str | None = None,
) -> Data[SessionAttachmentItem]:
    raw = await request.body()
    resolved_mime = mimeType or request.headers.get("content-type") or "application/octet-stream"
    item = await request.app.state.attachments.save_uploaded(
        session_id=sessionId,
        file_name=fileName,
        mime_type=resolved_mime,
        data=raw,
        kind=kind,
        segment_id=segmentId or None,
        timestamp_ms=timestampMs,
        caption=caption,
    )
    await request.app.state.streams.publish(sessionId, "attachment.created", {"attachment": item.wire()})
    return Data(data=item)


@router.post("/sessions/{sessionId}/capture-screen", status_code=201, response_model_exclude_unset=True)
async def capture_screen(
    sessionId: str, body: CaptureScreenRequest, request: Request,
) -> Data[SessionAttachmentItem]:
    item = await request.app.state.attachments.capture_screen(sessionId, body)
    await request.app.state.streams.publish(sessionId, "attachment.created", {"attachment": item.wire()})
    return Data(data=item)


@router.get("/sessions/{sessionId}/attachments/{attachmentId}/raw")
async def get_attachment_raw(sessionId: str, attachmentId: str, request: Request) -> Response:
    data, mime_type, file_name = await request.app.state.attachments.read_raw(sessionId, attachmentId)
    base_mime = (mime_type or "application/octet-stream").split(";")[0].strip().lower()
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=86400",
    }
    if base_mime not in SAFE_INLINE_IMAGE_MIMES:
        ext = Path(file_name).suffix.lower() or ".bin"
        encoded = quote(file_name, safe="")
        headers["Content-Disposition"] = f"attachment; filename=\"attachment{ext}\"; filename*=UTF-8''{encoded}"
        headers["Content-Security-Policy"] = "sandbox"
    return Response(
        content=data,
        media_type=mime_type,
        headers=headers,
    )


@router.delete("/sessions/{sessionId}/attachments/{attachmentId}", status_code=204)
async def delete_attachment(sessionId: str, attachmentId: str, request: Request) -> Response:
    await request.app.state.attachments.remove(sessionId, attachmentId)
    await request.app.state.streams.publish(sessionId, "attachment.deleted", {"attachmentId": attachmentId})
    return Response(status_code=204)


@router.get("/sessions/{sessionId}/sticky-notes", response_model_exclude_unset=True)
async def list_sticky_notes(sessionId: str, repo: Repo) -> Data[list[StickyNoteItem]]:
    return Data(data=await repo.list_sticky_notes(sessionId))


@router.post("/sessions/{sessionId}/sticky-notes", status_code=201, response_model_exclude_unset=True)
async def create_sticky_note(
    sessionId: str, body: StickyNoteCreate, repo: Repo,
) -> Data[StickyNoteItem]:
    return Data(data=await repo.create_sticky_note(sessionId, body))


@router.patch("/sessions/{sessionId}/sticky-notes/{noteId}", response_model_exclude_unset=True)
async def update_sticky_note(
    sessionId: str, noteId: str, body: StickyNotePatch, repo: Repo,
) -> Data[StickyNoteItem]:
    return Data(data=await repo.update_sticky_note(sessionId, noteId, body))


@router.patch("/sessions/{sessionId}/sticky-notes", response_model_exclude_unset=True)
async def batch_toggle_sticky_notes(
    sessionId: str, body: StickyNoteBatchOpenPatch, repo: Repo,
) -> Data[list[StickyNoteItem]]:
    return Data(data=await repo.set_all_sticky_notes_open(sessionId, body.is_open))


@router.delete("/sessions/{sessionId}/sticky-notes/{noteId}", status_code=204)
async def delete_sticky_note(sessionId: str, noteId: str, repo: Repo) -> Response:
    await repo.delete_sticky_note(sessionId, noteId)
    return Response(status_code=204)


@router.get("/search", response_model_exclude_unset=True)
async def global_search(
    repo: Repo, q: str = "", folderId: str | None = None,
) -> Data[list[SearchHitItem]]:
    return Data(data=await repo.search_global(q, folder_id=folderId or None))


@router.get("/settings", response_model_exclude_unset=True)
async def get_settings(request: Request, response: Response) -> Data[AppSettings]:
    response.headers["Cache-Control"] = "no-store"
    return Data(data=await request.app.state.settings.get())


@router.put("/settings", response_model_exclude_unset=True)
async def put_settings(body: AppSettings, request: Request, response: Response) -> Data[AppSettings]:
    response.headers["Cache-Control"] = "no-store"
    saved = await request.app.state.settings.put(body)
    request.app.state.desktop.update_hotkeys(saved.desktop_hotkeys)
    if hasattr(request.app.state.builtin_asr, "set_prefer_gpu"):
        request.app.state.builtin_asr.set_prefer_gpu(saved.enable_local_asr_gpu)
    return Data(data=saved)


@router.post("/providers/models")
async def provider_models(body: LLMModelsRequest, request: Request) -> Data[list[str]]:
    state = request.app.state
    return Data(data=await llm_adapter(state.http, body, opencode=state.opencode).list_models())


@router.post("/asr-providers/models")
async def asr_models(body: ASRModelsRequest, request: Request) -> Data[list[str]]:
    store = request.app.state.settings
    settings = await store.get()
    provider = settings.asr_providers.get(body.provider_id)
    selected_model = provider.selected_model_id.strip() if provider and same_asr_connection(provider, body) else ""
    models = await list_asr_models(request.app.state.http, body, selected_model=selected_model)
    await store.save_asr_catalog(body, models)
    return Data(data=models)


@router.get("/addons/builtin-free-asr")
async def get_builtin_asr(
    request: Request,
    response: Response,
    model_id: Annotated[str | None, Query(alias="modelId")] = None,
) -> Data[bool]:
    response.headers["Cache-Control"] = "no-store"
    resolved = model_id
    if not resolved:
        settings = await request.app.state.settings.get()
        selected_cfg = settings.asr_providers.get(settings.selected_asr_provider_id)
        if selected_cfg is not None and selected_cfg.protocol == "builtin-free-asr":
            resolved = resolve_local_model_id(selected_cfg.provider_id, selected_cfg.selected_model_id)
        else:
            resolved = DEFAULT_MODEL_ID
    return Data(data=request.app.state.builtin_asr.is_model_ready(resolved))


@router.get("/addons/builtin-free-asr/catalog")
async def get_builtin_asr_catalog(request: Request, response: Response) -> Data[LocalAsrCatalogStatus]:
    response.headers["Cache-Control"] = "no-store"
    status = request.app.state.builtin_asr.catalog_status()
    return Data(data=LocalAsrCatalogStatus.model_validate(status))


@router.get("/addons/builtin-free-asr/storage-drives")
async def get_builtin_asr_drives(request: Request, response: Response) -> Data[list[LocalAsrDriveInfo]]:
    response.headers["Cache-Control"] = "no-store"
    drives = request.app.state.builtin_asr.list_storage_drives()
    return Data(data=[LocalAsrDriveInfo.model_validate(item) for item in drives])


@router.post("/addons/opencode/download", status_code=204)
async def download_opencode(request: Request, confirmed: Annotated[StrictBool, Body(embed=True)]) -> Response:
    await request.app.state.opencode.decide_download(confirmed)
    return Response(status_code=204)


@router.post("/addons/opencode/download/stream")
async def download_opencode_stream(
    request: Request, confirmed: Annotated[StrictBool, Body(embed=True)],
) -> StreamingResponse:
    if not confirmed:
        raise AppError(400, "OPENCODE_DOWNLOAD_NOT_CONFIRMED", "请先确认下载 OpenCode 组件")
    events = request.app.state.opencode.download_stream()
    return StreamingResponse(sse_encode(events), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/addons/builtin-free-asr/download", status_code=204)
async def download_builtin_asr(
    request: Request, body: LocalAsrDownloadRequest,
) -> Response:
    if not body.confirmed:
        raise AppError(400, "ASR_DOWNLOAD_NOT_CONFIRMED", "请先确认下载本地语音识别模型")
    model_id = body.model_id or DEFAULT_MODEL_ID
    await request.app.state.builtin_asr.install(
        request.app.state.http, model_id=model_id, target_base_dir=body.target_base_dir
    )
    return Response(status_code=204)


@router.post("/addons/builtin-free-asr/download/stream")
async def download_builtin_asr_stream(
    request: Request, body: LocalAsrDownloadRequest,
) -> StreamingResponse:
    if not body.confirmed:
        raise AppError(400, "ASR_DOWNLOAD_NOT_CONFIRMED", "请先确认下载本地语音识别模型")
    model_id = body.model_id
    if not model_id:
        settings = await request.app.state.settings.get()
        selected_cfg = settings.asr_providers.get(settings.selected_asr_provider_id)
        if selected_cfg is not None and selected_cfg.protocol == "builtin-free-asr":
            model_id = resolve_local_model_id(selected_cfg.provider_id, selected_cfg.selected_model_id)
        else:
            model_id = DEFAULT_MODEL_ID
    events = request.app.state.builtin_asr.download_model_stream(
        request.app.state.http, model_id=model_id, target_base_dir=body.target_base_dir
    )
    return StreamingResponse(sse_encode(events), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/addons/builtin-free-asr/models/{model_id}/download/stream")
async def download_local_asr_model_stream(
    model_id: str,
    request: Request,
    body: LocalAsrDownloadRequest,
) -> StreamingResponse:
    if not body.confirmed:
        raise AppError(400, "ASR_DOWNLOAD_NOT_CONFIRMED", "请先确认下载本地语音识别模型")
    events = request.app.state.builtin_asr.download_model_stream(
        request.app.state.http, model_id=model_id, target_base_dir=body.target_base_dir
    )
    return StreamingResponse(sse_encode(events), media_type="text/event-stream", headers=SSE_HEADERS)


@router.delete("/addons/builtin-free-asr/models/{model_id}")
async def delete_local_asr_model(model_id: str, request: Request) -> Data[LocalAsrCatalogStatus]:
    status = request.app.state.builtin_asr.delete_model(model_id)
    return Data(data=LocalAsrCatalogStatus.model_validate(status))


@router.post("/addons/builtin-free-asr/cuda/download/stream")
async def download_cuda_runtime_stream(
    request: Request, body: LocalAsrDownloadRequest,
) -> StreamingResponse:
    if not body.confirmed:
        raise AppError(400, "ASR_DOWNLOAD_NOT_CONFIRMED", "请先确认下载 CUDA 12 GPU 加速运行库")
    events = request.app.state.builtin_asr.download_cuda_runtime_stream(
        request.app.state.http, target_base_dir=body.target_base_dir
    )
    return StreamingResponse(sse_encode(events), media_type="text/event-stream", headers=SSE_HEADERS)


@router.get("/addons/webrtc-aec3")
async def get_aec3_addon(request: Request, response: Response) -> Data[Aec3AddonStatus]:
    response.headers["Cache-Control"] = "no-store"
    return Data(data=request.app.state.addons.status())


@router.post("/addons/webrtc-aec3/download")
async def download_aec3_addon(request: Request) -> StreamingResponse:
    events = request.app.state.addons.download_stream(request.app.state.http)
    return StreamingResponse(sse_encode(events), media_type="text/event-stream", headers=SSE_HEADERS)


@router.get("/addons/webrtc-aec3/worklet-lib.js")
async def get_aec3_worklet_js(request: Request) -> Response:
    content = request.app.state.addons.read_worklet_js()
    return Response(
        content=content,
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/addons/webrtc-aec3/module.wasm")
async def get_aec3_wasm(request: Request) -> Response:
    content = request.app.state.addons.read_wasm()
    return Response(
        content=content,
        media_type="application/wasm",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/addons/qa-sandbox")
async def get_qa_sandbox_addon(request: Request, response: Response) -> Data[QaSandboxRuntimeStatus]:
    response.headers["Cache-Control"] = "no-store"
    settings = await request.app.state.settings.get()
    return Data(data=request.app.state.sandbox.status(settings.qa_sandbox))


@router.post("/addons/qa-sandbox/download/stream")
async def download_qa_sandbox_addon(request: Request) -> StreamingResponse:
    events = request.app.state.sandbox.addon.download_stream()
    return StreamingResponse(sse_encode(events), media_type="text/event-stream", headers=SSE_HEADERS)


@router.get("/audio/devices")
async def get_audio_devices(request: Request, response: Response) -> Data[NativeAudioDevices]:
    response.headers["Cache-Control"] = "no-store"
    return Data(data=await request.app.state.win_audio.list_devices())


@router.get("/updates/check")
async def check_app_updates(
    request: Request,
    response: Response,
    force: bool = False,
) -> Data[UpdateCheckResult]:
    response.headers["Cache-Control"] = "no-store"
    return Data(data=await request.app.state.updater.check_update(force=force))


@router.post("/updates/download/stream")
async def download_app_update_stream(request: Request) -> StreamingResponse:
    events = request.app.state.updater.download_update_stream()
    return StreamingResponse(sse_encode(events), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/updates/apply")
async def apply_app_update(request: Request) -> Data[UpdateApplyResult]:
    return Data(data=await request.app.state.updater.apply_staged_update())


@router.get("/desktop/runtime")
async def desktop_runtime_info(request: Request):
    """Return authoritative running backend version and dist fingerprint with no-store headers."""
    from fastapi.responses import JSONResponse
    from .version import APP_VERSION

    return JSONResponse(
        {
            "data": {
                "appVersion": APP_VERSION,
                "distFingerprint": str(getattr(request.app.state, "dist_fingerprint", "") or ""),
                "platform": sys.platform,
            }
        },
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@router.post("/desktop/activate")
async def activate_desktop_window(request: Request):
    """Focus the running desktop instance after validating its per-launch token."""
    import hmac
    from fastapi.responses import JSONResponse

    if bool(getattr(request.app.state, "shutting_down", False)):
        return JSONResponse(status_code=409, content={"detail": "shutting_down"})
    expected_token = str(getattr(request.app.state, "instance_token", "") or "")
    provided_token = request.headers.get("X-Zhiling-Instance-Token", "")
    if not expected_token or not hmac.compare_digest(provided_token, expected_token):
        return JSONResponse(status_code=403, content={"detail": "forbidden"})
    activator = getattr(request.app.state, "activate_window", None)
    if callable(activator):
        activator()
    return {"data": {"activated": True}}


@ws_router.websocket("/audio/loopback")
async def audio_loopback_stream(websocket: WebSocket, deviceId: str = "default"):
    await websocket.app.state.win_audio.serve_loopback(websocket, deviceId)


@ws_router.websocket("/sessions/{sessionId}/stream")
async def classroom_stream(websocket: WebSocket, sessionId: str):
    await websocket.app.state.streams.serve(websocket, sessionId)


@ws_router.websocket("/desktop/events")
async def desktop_events_stream(websocket: WebSocket):
    await websocket.app.state.desktop.serve(websocket)
