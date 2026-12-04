from __future__ import annotations

import asyncio
from hashlib import sha256
import json
import mimetypes
import os
from pathlib import Path, PurePosixPath
import re
import shutil
from uuid import uuid4

from ...errors import AppError
from ...repository import Repository
from ...schemas import ChatArtifactItem, SessionAttachmentItem, Workspace
from ..attachments import SAFE_ID, parse_image_dimensions

MAX_SANDBOX_BYTES = 200 * 1024 * 1024
MAX_ARTIFACT_BYTES = 30 * 1024 * 1024
MAX_INLINE_HTML_BYTES = 512 * 1024

SAFE_INLINE_IMAGE_MIMES = frozenset({
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
})

EXT_MIME_OVERRIDES = {
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".tsv": "text/tab-separated-values; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".zip": "application/zip",
    ".py": "text/x-python; charset=utf-8",
}

IMAGE_MAGIC_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def sanitize_filename(name: str, fallback: str = "file") -> str:
    raw = Path(name or fallback).name
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", raw).strip(" .")
    return (cleaned or fallback)[:160]


def _within(root: Path, target: Path) -> bool:
    return target == root or root in target.parents


class SandboxWorkspace:
    """Isolated per-session filesystem workspace jailed under sandbox_root/<sessionId>/."""

    def __init__(self, sandbox_root: Path, session_id: str):
        if not SAFE_ID.fullmatch(session_id or ""):
            raise AppError(400, "INVALID_SESSION_ID", "课堂 ID 格式无效")
        self.base_root = sandbox_root.resolve()
        self.base_root.mkdir(parents=True, exist_ok=True)
        self.root = (self.base_root / session_id).resolve()
        if not _within(self.base_root, self.root) or self.root == self.base_root:
            raise AppError(400, "INVALID_SESSION_ID", "沙盒工作区路径越界")
        self.session_id = session_id
        self.inputs_dir = (self.root / "inputs").resolve()
        self.attachments_dir = (self.inputs_dir / "attachments").resolve()
        self.work_dir = (self.root / "work").resolve()
        self.outputs_dir = (self.root / "outputs").resolve()
        self.artifacts_dir = (self.root / "artifacts").resolve()
        self.tmp_dir = (self.root / ".tmp").resolve()
        for folder in (
            self.root,
            self.inputs_dir,
            self.attachments_dir,
            self.work_dir,
            self.outputs_dir,
            self.artifacts_dir,
            self.tmp_dir,
            self.tmp_dir / "mpl",
        ):
            folder.mkdir(parents=True, exist_ok=True)

    def resolve_path(self, rel_path: str, *, write: bool = False) -> Path:
        raw = (rel_path or ".").strip().replace("\\", "/")
        if not raw or "\x00" in raw:
            raise AppError(400, "SANDBOX_PATH_INVALID", "文件路径无效")
        # Map Docker virtual /workspace/... paths seamlessly to local sandbox root
        if raw == "/workspace":
            raw = "."
        elif raw.startswith("/workspace/"):
            raw = raw[len("/workspace/"):]
        if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
            raise AppError(403, "SANDBOX_PATH_FORBIDDEN", "禁止访问沙盒工作区以外的绝对路径")

        pure = PurePosixPath(raw)
        if any(part == ".." for part in pure.parts):
            raise AppError(403, "SANDBOX_PATH_FORBIDDEN", "禁止使用 .. 越界访问沙盒外路径")

        candidate = self.root.joinpath(*[p for p in pure.parts if p and p != "."])
        # Reject pre-existing symlinks along the un-resolved chain pointing outside root
        cur = self.root
        for part in pure.parts:
            if not part or part == ".":
                continue
            cur = cur / part
            if cur.is_symlink():
                resolved_link = cur.resolve()
                if not _within(self.root, resolved_link):
                    raise AppError(403, "SANDBOX_PATH_FORBIDDEN", "禁止跟随指向沙盒外部的符号链接")

        resolved = candidate.resolve()
        if not _within(self.root, resolved):
            raise AppError(403, "SANDBOX_PATH_FORBIDDEN", "目标路径超出沙盒工作区范围")
        if write:
            if resolved == self.root:
                raise AppError(403, "SANDBOX_WRITE_FORBIDDEN", "不允许直接覆盖沙盒根目录")
            if _within(self.inputs_dir, resolved) or _within(self.artifacts_dir, resolved) or _within(self.tmp_dir, resolved):
                raise AppError(403, "SANDBOX_READONLY_DIR", "inputs/ 与系统目录为只读区域，请写入 work/ 或 outputs/")
        return resolved

    def rel_posix(self, path: Path) -> str:
        resolved = path.resolve()
        if resolved == self.root:
            return "."
        return resolved.relative_to(self.root).as_posix()

    def total_bytes(self) -> int:
        total = 0
        for root_dir, _, files in os.walk(self.root, followlinks=False):
            for name in files:
                fp = Path(root_dir) / name
                try:
                    total += fp.stat().st_size
                except OSError:
                    continue
        return total

    def ensure_quota(self, incoming_bytes: int = 0):
        current = self.total_bytes()
        if current + incoming_bytes > MAX_SANDBOX_BYTES:
            raise AppError(
                400,
                "SANDBOX_QUOTA_EXCEEDED",
                f"当前课堂沙盒存储空间已达上限（{MAX_SANDBOX_BYTES // (1024 * 1024)} MB），请清理旧文件后再试",
            )

    def sync_session_inputs_sync(
        self,
        ws: Workspace,
        attachment_rows: list[tuple[SessionAttachmentItem, str]],
    ) -> dict:
        """Populate inputs/ with classroom transcript, study notes, highlights, and uploaded attachments."""
        transcript_segments = []
        md_lines = [f"# {ws.session.title}", ""]
        for seg in ws.segments:
            utts_data = []
            seg_lines = [f"## {seg.order_index}. {seg.topic_title}", ""]
            for u in seg.utterances:
                text = (u.refined_text or u.raw_text).strip()
                if not text:
                    continue
                utts_data.append({
                    "id": u.id,
                    "timestamp": u.timestamp_text,
                    "startTimeMs": u.start_time_ms,
                    "speaker": u.speaker_label,
                    "text": text,
                    "isBookmarked": u.is_bookmarked,
                    "bookmarkKind": u.bookmark_kind,
                    "userNote": u.user_note,
                })
                flag = " [待搞懂]" if u.is_bookmarked and u.bookmark_kind == "confused" else (" [重点]" if u.is_bookmarked else "")
                seg_lines.append(f"- **[{u.timestamp_text}] {u.speaker_label}**{flag}：{text}")
                if u.user_note:
                    seg_lines.append(f"  - 批注：{u.user_note}")
            transcript_segments.append({
                "orderIndex": seg.order_index,
                "topicTitle": seg.topic_title,
                "highlights": [{"term": h.term, "explanation": h.explanation} for h in seg.highlights],
                "utterances": utts_data,
            })
            if len(seg_lines) > 2:
                md_lines.extend(seg_lines)
                md_lines.append("")

        (self.inputs_dir / "transcript.json").write_text(
            json.dumps({
                "sessionId": ws.session.id,
                "title": ws.session.title,
                "durationSeconds": ws.session.duration_seconds,
                "segments": transcript_segments,
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (self.inputs_dir / "transcript.md").write_text("\n".join(md_lines), encoding="utf-8")

        if ws.study_note and ws.study_note.content_markdown.strip():
            (self.inputs_dir / "study_note.md").write_text(
                ws.study_note.content_markdown,
                encoding="utf-8",
            )
        highlights_data = [
            {"segment": s.topic_title, "term": h.term, "explanation": h.explanation}
            for s in ws.segments
            for h in s.highlights
        ]
        (self.inputs_dir / "highlights.json").write_text(
            json.dumps(highlights_data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if ws.sticky_notes:
            (self.inputs_dir / "sticky_notes.json").write_text(
                json.dumps([n.wire() for n in ws.sticky_notes], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        used_names: set[str] = set()
        copied_attachments = []
        for meta, raw_path in attachment_rows:
            src = Path(raw_path)
            if not src.is_file():
                continue
            try:
                if src.stat().st_size > 50 * 1024 * 1024:
                    continue
            except OSError:
                continue
            base_name = sanitize_filename(meta.file_name, f"attachment_{meta.id[:6]}")
            stem = Path(base_name).stem
            suffix = Path(base_name).suffix
            candidate_name = base_name
            counter = 2
            while candidate_name.lower() in used_names:
                candidate_name = f"{stem}_{counter}{suffix}"
                counter += 1
            used_names.add(candidate_name.lower())
            dst = self.attachments_dir / candidate_name
            if not dst.exists() or dst.stat().st_size != src.stat().st_size:
                shutil.copy2(src, dst)
            copied_attachments.append({
                "id": meta.id,
                "fileName": meta.file_name,
                "kind": meta.kind,
                "mimeType": meta.mime_type,
                "sandboxPath": f"inputs/attachments/{candidate_name}",
                "sizeBytes": meta.size_bytes,
            })

        manifest = {
            "workspaceLayout": {
                "inputs": "只读参考资料与用户上传原件目录",
                "work": "编写脚本与临时处理目录",
                "outputs": "最终交付产物目录（PPTX/DOCX/XLSX/PDF/图片/HTML 请保存到此处）",
            },
            "files": {
                "transcriptJson": "inputs/transcript.json",
                "transcriptMarkdown": "inputs/transcript.md",
                "highlightsJson": "inputs/highlights.json",
                **({"studyNote": "inputs/study_note.md"} if (self.inputs_dir / "study_note.md").is_file() else {}),
                **({"stickyNotes": "inputs/sticky_notes.json"} if (self.inputs_dir / "sticky_notes.json").is_file() else {}),
            },
            "attachments": copied_attachments,
        }
        (self.inputs_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return manifest

    async def sync_session_inputs(
        self,
        ws: Workspace,
        attachment_rows: list[tuple[SessionAttachmentItem, str]],
    ) -> dict:
        return await asyncio.to_thread(self.sync_session_inputs_sync, ws, attachment_rows)

    def snapshot_outputs(self) -> dict[str, tuple[int, int]]:
        snap: dict[str, tuple[int, int]] = {}
        if not self.outputs_dir.is_dir():
            return snap
        for root_dir, _, files in os.walk(self.outputs_dir, followlinks=False):
            for name in files:
                fp = (Path(root_dir) / name).resolve()
                if not _within(self.outputs_dir, fp):
                    continue
                try:
                    st = fp.stat()
                    snap[fp.relative_to(self.root).as_posix()] = (st.st_size, st.st_mtime_ns)
                except OSError:
                    continue
        return snap

    def diff_outputs(self, before: dict[str, tuple[int, int]]) -> list[str]:
        after = self.snapshot_outputs()
        changed = [
            rel for rel, sig in after.items()
            if before.get(rel) != sig and not Path(rel).name.startswith(".")
        ]
        changed.sort()
        return changed

    @staticmethod
    def _detect_artifact_meta(file_name: str, data: bytes, kind_override: str | None = None) -> tuple[str, str, int | None, int | None]:
        suffix = Path(file_name).suffix.lower()
        width: int | None = None
        height: int | None = None
        if suffix in IMAGE_MAGIC_MIMES and (kind_override in (None, "auto", "image")):
            mime = IMAGE_MAGIC_MIMES[suffix]
            width, height = parse_image_dimensions(data, mime)
            if width and height:
                return "image", mime, width, height
        if suffix in (".html", ".htm"):
            if kind_override == "widget":
                return "widget", "text/html; charset=utf-8", None, None
            if kind_override in (None, "auto", "html"):
                return "html", "text/html; charset=utf-8", None, None
        mime = EXT_MIME_OVERRIDES.get(suffix)
        if not mime:
            guessed, _ = mimetypes.guess_type(file_name)
            mime = guessed or "application/octet-stream"
        resolved_kind = "file"
        if kind_override == "widget":
            resolved_kind = "widget"
        elif kind_override == "html":
            resolved_kind = "html"
        elif kind_override == "image" and mime in SAFE_INLINE_IMAGE_MIMES:
            resolved_kind = "image"
            width, height = parse_image_dimensions(data, mime)
        return resolved_kind, mime, width, height

    async def register_output_artifact(
        self,
        repo: Repository,
        rel_path: str,
        *,
        title: str | None = None,
        kind_override: str | None = None,
    ) -> ChatArtifactItem:
        src = self.resolve_path(rel_path, write=False)
        if not (_within(self.outputs_dir, src) or _within(self.work_dir, src)):
            raise AppError(403, "SANDBOX_ARTIFACT_FORBIDDEN", "只能发布 outputs/ 或 work/ 目录中的生成文件")
        if not src.is_file():
            raise AppError(404, "SANDBOX_FILE_NOT_FOUND", f"未找到产物文件：{rel_path}")
        size = src.stat().st_size
        if size <= 0:
            raise AppError(400, "SANDBOX_EMPTY_ARTIFACT", f"产物文件为空：{src.name}")
        if size > MAX_ARTIFACT_BYTES:
            raise AppError(400, "SANDBOX_ARTIFACT_TOO_LARGE", f"单个产物文件不能超过 {MAX_ARTIFACT_BYTES // (1024 * 1024)} MB")

        data = await asyncio.to_thread(src.read_bytes)
        file_name = sanitize_filename(src.name, "output.bin")
        kind, mime_type, width, height = self._detect_artifact_meta(file_name, data, kind_override=kind_override)
        artifact_id = uuid4().hex
        ext = Path(file_name).suffix.lower()[:16] or ".bin"
        stored_name = f"{artifact_id}{ext}"
        stored_path = (self.artifacts_dir / stored_name).resolve()
        if not _within(self.artifacts_dir, stored_path):
            raise AppError(403, "SANDBOX_PATH_FORBIDDEN", "产物存储路径越界")
        await asyncio.to_thread(stored_path.write_bytes, data)

        html_content: str | None = None
        if kind in ("html", "widget") and len(data) <= MAX_INLINE_HTML_BYTES:
            html_content = data.decode("utf-8", errors="replace")

        sha_hex = sha256(data).hexdigest()
        return await repo.create_qa_artifact(
            artifact_id=artifact_id,
            session_id=self.session_id,
            kind=kind,
            file_name=file_name,
            title=title or file_name,
            mime_type=mime_type,
            size_bytes=len(data),
            width=width,
            height=height,
            sha256_hex=sha_hex,
            rel_path=f"artifacts/{stored_name}",
            html_content=html_content,
        )

    async def read_artifact_bytes(self, rel_path: str) -> bytes:
        target = self.resolve_path(rel_path, write=False)
        if not _within(self.artifacts_dir, target) or not target.is_file():
            raise AppError(404, "NOT_FOUND", "产物文件不存在或已被清理")
        return await asyncio.to_thread(target.read_bytes)

    @classmethod
    async def cleanup_session_root(cls, sandbox_root: Path, session_id: str):
        if not SAFE_ID.fullmatch(session_id or ""):
            return
        base = sandbox_root.resolve()
        folder = (base / session_id).resolve()
        if _within(base, folder) and folder != base and folder.is_dir():
            await asyncio.to_thread(shutil.rmtree, folder, True)
