import asyncio
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

import httpx
from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.app.providers.llm import ToolSpec, Turn, llm_adapter
from backend.app.schemas import LLMModelsRequest
from backend.app.services.attachments import extract_material_text
from backend.app.services.classroom_ai import ClassroomAI
from backend.app.services.qa_agent import GENERATIVE_UI_PROMPT_GUIDE, QaAgentOrchestrator, rewrite_markdown_artifact_urls
from backend.app.services.sandbox import SandboxManager, SandboxWorkspace


def _sse_bytes(frames: list[dict | str]) -> bytes:
    out = []
    for f in frames:
        payload = f if isinstance(f, str) else json.dumps(f, ensure_ascii=False)
        out.append(f"data: {payload}\n\n".encode("utf-8"))
    return b"".join(out)


class QaSandboxUnitAndSecurityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "fake_host_data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.app_data_dir = self.root / "app_data"
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        # Create dummy sensitive host files outside sandbox to prove isolation
        (self.data_dir / "classroom.sqlite3").write_text("SECRET_DB", encoding="utf-8")
        (self.data_dir / "settings.key").write_bytes(b"SECRET_KEY_32_BYTES_000000000000")
        self.outside_file = self.root / "host_secret.txt"
        self.outside_file.write_text("TOP_SECRET_HOST", encoding="utf-8")

    async def test_workspace_path_jail_and_symlink_escape(self):
        mgr = SandboxManager(self.data_dir / "sandboxes", self.data_dir / "addons" / "qa-sandbox", data_root=self.data_dir)
        ws = mgr.workspace("session_sec_1")

        # Valid paths (including virtual /workspace prefix)
        self.assertEqual(ws.resolve_path("work/a.py", write=True), (ws.work_dir / "a.py").resolve())
        self.assertEqual(ws.resolve_path("/workspace/outputs/b.pptx", write=True), (ws.outputs_dir / "b.pptx").resolve())

        # Path traversal & host escape attempts
        for bad in ("../outside", "../../data/classroom.sqlite3", "C:/Windows/win.ini", "/etc/passwd", "a\x00b"):
            with self.assertRaises(Exception):
                ws.resolve_path(bad, write=False)

        # Read-only dirs must block writes
        for ro_target in ("inputs/transcript.json", "inputs/attachments/a.txt", "artifacts/x.png", ".tmp/run.py"):
            with self.assertRaises(Exception):
                ws.resolve_path(ro_target, write=True)

        # Symlink escape check (skip cleanly if OS blocks symlink creation without admin)
        evil_link = ws.work_dir / "escape_link"
        try:
            evil_link.symlink_to(self.outside_file)
        except (OSError, NotImplementedError):
            evil_link = None
        if evil_link is not None:
            with self.assertRaises(Exception):
                ws.resolve_path("work/escape_link", write=False)

    async def test_local_sandbox_blocks_network_subprocess_host_secrets_and_timeouts(self):
        os.environ["ZHILING_TEST_HOST_SECRET"] = "must_not_leak"
        self.addCleanup(lambda: os.environ.pop("ZHILING_TEST_HOST_SECRET", None))

        mgr = SandboxManager(self.data_dir / "sandboxes", self.data_dir / "addons" / "qa-sandbox", data_root=self.data_dir)
        ws = mgr.workspace("session_sec_2")

        # 1. Scrubbed env check + network block + host secret read block + subprocess block
        code = f"""
import os, socket, subprocess, json
results = {{
    "has_secret_env": "ZHILING_TEST_HOST_SECRET" in os.environ,
    "net_blocked": False,
    "subproc_blocked": False,
    "host_read_blocked": False,
    "host_write_blocked": False,
}}
try:
    s = socket.socket()
    s.settimeout(1)
    s.connect(("127.0.0.1", 80))
except PermissionError:
    results["net_blocked"] = True
except Exception as e:
    results["net_err"] = type(e).__name__

try:
    subprocess.Popen(["echo", "hi"])
except PermissionError:
    results["subproc_blocked"] = True

try:
    open({str(self.outside_file)!r}, "r").read()
except PermissionError:
    results["host_read_blocked"] = True

try:
    open({str((self.root / "evil_out.txt"))!r}, "w").write("pwn")
except PermissionError:
    results["host_write_blocked"] = True

print(json.dumps(results))
"""
        res = await mgr.local.run_python(ws, code, timeout_sec=15, allow_network=False)
        self.assertEqual(res.exit_code, 0, res.stderr)
        parsed = json.loads(res.stdout)
        self.assertFalse(parsed["has_secret_env"])
        self.assertTrue(parsed["net_blocked"])
        self.assertTrue(parsed["subproc_blocked"])
        self.assertTrue(parsed["host_read_blocked"])
        self.assertTrue(parsed["host_write_blocked"])
        self.assertFalse((self.root / "evil_out.txt").exists())

        # 2. Infinite loop timeout termination
        res_timeout = await mgr.local.run_python(ws, "while True:\n    pass\n", timeout_sec=2)
        self.assertTrue(res_timeout.timed_out)
        self.assertNotEqual(res_timeout.exit_code, 0)

        # 3. Safe command allowlist blocks host shells & pipes
        bad_shell = await mgr.local.run_command(ws, "powershell -Command whoami")
        self.assertEqual(bad_shell.exit_code, 126)
        bad_pipe = await mgr.local.run_command(ws, "ls && pwd")
        self.assertEqual(bad_pipe.exit_code, 126)
        good_ls = await mgr.local.run_command(ws, "ls")
        self.assertEqual(good_ls.exit_code, 0)

    async def test_office_pptx_docx_matplotlib_and_html_artifact_creation(self):
        with TestClient(create_app(self.app_data_dir), base_url="http://localhost") as client:
            sid = client.post("/api/v1/sessions", json={"folderId": None}).json()["data"]["session"]["id"]

        app = create_app(self.app_data_dir)
        async with app.router.lifespan_context(app):
            repo = app.state.repo
            sandbox: SandboxManager = app.state.sandbox
            ws = sandbox.workspace(sid)
            from backend.app.schemas import QaSandboxSettings
            cfg = QaSandboxSettings()
            registered: set[str] = set()

            script = """
import struct, zipfile, zlib

try:
    import pptx
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[0])
    slide.shapes.title.text = "知聆课堂 AI 助教演示文稿"
    slide.placeholders[1].text = "沙盒生成测试 · 自动验证"
    prs.save("outputs/demo_slides.pptx")
except ImportError:
    slide_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        '<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>知聆课堂 AI 助教演示文稿</a:t></a:r></a:p>'
        '<a:p><a:r><a:t>沙盒生成测试 · 自动验证</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>'
    )
    with zipfile.ZipFile("outputs/demo_slides.pptx", "w") as zf:
        zf.writestr("ppt/slides/slide1.xml", slide_xml)

try:
    import docx
    doc = docx.Document()
    doc.add_heading("课堂重点整理", level=1)
    doc.add_paragraph("由沙盒工作流自动编辑并输出 Word 文档。")
    doc.save("outputs/demo_doc.docx")
except ImportError:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body><w:p><w:r><w:t>课堂重点整理</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>由沙盒工作流自动编辑并输出 Word 文档。</w:t></w:r></w:p></w:body></w:document>'
    )
    with zipfile.ZipFile("outputs/demo_doc.docx", "w") as zf:
        zf.writestr("word/document.xml", doc_xml)

try:
    import matplotlib.pyplot as plt
    plt.figure(figsize=(4, 3), dpi=120)
    plt.plot([1, 2, 3, 4], [1, 4, 9, 16], marker="o")
    plt.title("课堂二次函数示意图")
    plt.tight_layout()
    plt.savefig("outputs/chart.png")
except ImportError:
    w, h = 480, 360
    raw = b"".join(b"\\x00" + b"\\x3b\\x82\\xf6" * w for _ in range(h))
    def _chk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = b"\\x89PNG\\r\\n\\x1a\\n" + _chk(b"IHDR", ihdr) + _chk(b"IDAT", zlib.compress(raw)) + _chk(b"IEND", b"")
    with open("outputs/chart.png", "wb") as fh:
        fh.write(png)

with open("outputs/viz.html", "w", encoding="utf-8") as fh:
    fh.write("<!doctype html><html><body><h1 id='t'>HTML Widget</h1></body></html>")

print("ARTIFACTS_READY")
"""
            res = await sandbox.execute_python(
                ws, repo, script, settings=cfg, already_registered=registered,
            )
            self.assertTrue(res.ok, res.stderr)
            self.assertIn("ARTIFACTS_READY", res.stdout)
            by_name = {a.file_name: a for a in res.new_artifacts}
            self.assertEqual(set(by_name), {"demo_slides.pptx", "demo_doc.docx", "chart.png", "viz.html"})
            self.assertEqual(by_name["demo_slides.pptx"].kind, "file")
            self.assertEqual(by_name["demo_doc.docx"].kind, "file")
            self.assertEqual(by_name["chart.png"].kind, "image")
            self.assertEqual(by_name["chart.png"].width, 480)
            self.assertEqual(by_name["viz.html"].kind, "html")
            self.assertIn("HTML Widget", by_name["viz.html"].html_content or "")

            # Also verify kind_override="widget" persists widget artifact + html_content
            (ws.outputs_dir / "widget_probe.html").write_text("<div class='ui-card'>Widget</div>", encoding="utf-8")
            widget_art = await ws.register_output_artifact(repo, "outputs/widget_probe.html", title="交互卡片", kind_override="widget")
            self.assertEqual(widget_art.kind, "widget")
            self.assertIn("Widget", widget_art.html_content or "")
            loaded_row, _ = await repo.get_qa_artifact_row(sid, widget_art.id)
            self.assertEqual(loaded_row.kind, "widget")

            # Verify GENERATIVE_UI_PROMPT_GUIDE is fed to both sandbox agent prompt and direct chat prompt
            live_settings = await app.state.settings.get()
            orch = QaAgentOrchestrator(repo, sandbox)
            agent_sys = orch.build_agent_system_prompt("BASE", live_settings, {"attachments": []})
            self.assertIn("```genui", agent_sys)
            self.assertIn("```genui-html", agent_sys)
            self.assertIn("Lucide", agent_sys)
            direct_sys, _, _ = ClassroomAI._build_chat_prompt([], [], "你好")
            self.assertIn("```genui", direct_sys)
            self.assertEqual("```genui" in GENERATIVE_UI_PROMPT_GUIDE, True)

            # Also verify stdlib extract_material_text parses the generated PPTX & DOCX!
            pptx_text = extract_material_text("demo_slides.pptx", "", (ws.outputs_dir / "demo_slides.pptx").read_bytes())
            self.assertIn("知聆课堂 AI 助教演示文稿", pptx_text)
            docx_text = extract_material_text("demo_doc.docx", "", (ws.outputs_dir / "demo_doc.docx").read_bytes())
            self.assertIn("课堂重点整理", docx_text)

    def test_artifact_and_raw_attachment_download_security_headers(self):
        with TestClient(create_app(self.app_data_dir), base_url="http://localhost") as client:
            sid = client.post("/api/v1/sessions", json={"folderId": None}).json()["data"]["session"]["id"]

            # Upload an untrusted HTML file: raw endpoint MUST force attachment + nosniff + CSP sandbox
            up = client.post(
                f"/api/v1/sessions/{sid}/attachments?fileName=evil.html&mimeType=text/html",
                content=b"<script>alert(document.cookie)</script>",
            )
            self.assertEqual(up.status_code, 201, up.text)
            att_id = up.json()["data"]["id"]
            raw_res = client.get(f"/api/v1/sessions/{sid}/attachments/{att_id}/raw")
            self.assertEqual(raw_res.status_code, 200)
            self.assertEqual(raw_res.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertIn("attachment", raw_res.headers.get("Content-Disposition", ""))
            self.assertEqual(raw_res.headers.get("Content-Security-Policy"), "sandbox")

            # Upload SVG: also NOT a safe raster inline MIME, must force attachment + sandbox
            svg_up = client.post(
                f"/api/v1/sessions/{sid}/attachments?fileName=xss.svg&mimeType=image/svg%2Bxml",
                content=b'<svg onload="alert(1)"></svg>',
            )
            self.assertEqual(svg_up.status_code, 201, svg_up.text)
            svg_res = client.get(f"/api/v1/sessions/{sid}/attachments/{svg_up.json()['data']['id']}/raw")
            self.assertEqual(svg_res.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertIn("attachment", svg_res.headers.get("Content-Disposition", ""))
            self.assertEqual(svg_res.headers.get("Content-Security-Policy"), "sandbox")

    async def test_prompt_deduplication_schema_guards_and_dynamic_manifest(self):
        with TestClient(create_app(self.app_data_dir), base_url="http://localhost") as client:
            _ = client.post("/api/v1/sessions", json={"folderId": None}).json()["data"]["session"]["id"]

        app = create_app(self.app_data_dir)
        async with app.router.lifespan_context(app):
            live_settings = await app.state.settings.get()
            orch = QaAgentOrchestrator(app.state.repo, app.state.sandbox)
            direct_sys, _, _ = ClassroomAI._build_chat_prompt([], [], "你好")
            manifest = {
                "files": {
                    "transcriptJson": "inputs/transcript.json",
                    "transcriptMarkdown": "inputs/transcript.md",
                    "highlightsJson": "inputs/highlights.json",
                    "stickyNotes": "inputs/sticky_notes.json",
                },
                "attachments": [],
            }
            agent_sys = orch.build_agent_system_prompt(direct_sys, live_settings, manifest)
            self.assertEqual(agent_sys.count("【Generative UI"), 1)
            self.assertIn("主动配图与图例原则", agent_sys)
            self.assertIn("无需等用户", agent_sys)
            self.assertIn("切勿使用 `/workspace/...`", agent_sys)
            self.assertIn("fixed(", agent_sys)
            self.assertIn("options", agent_sys)
            self.assertIn("custom-svg", agent_sys)
            self.assertIn("```mermaid", agent_sys)
            self.assertIn('"type":"diagram"', agent_sys)
            self.assertIn("严禁用 `custom-svg` 手绘流程图", agent_sys)
            self.assertIn("label", agent_sys)
            self.assertIn("inputs/sticky_notes.json", agent_sys)
            self.assertNotIn("inputs/study_note.md", agent_sys)

            # Verify AI advanced features toggle controls Generative UI prompt injection
            self.assertTrue(live_settings.qa_sandbox.enabled)
            enabled_sys, _, _ = ClassroomAI._build_chat_prompt([], [], "你好", enable_generative_ui=True)
            self.assertIn("【Generative UI", enabled_sys)
            self.assertIn("```genui", enabled_sys)
            self.assertIn("```mermaid", enabled_sys)
            disabled_sys, _, _ = ClassroomAI._build_chat_prompt([], [], "你好", enable_generative_ui=False)
            self.assertNotIn("【Generative UI", disabled_sys)
            self.assertNotIn("```genui", disabled_sys)
            self.assertNotIn("```mermaid", disabled_sys)

            # Verify SettingsStore.decode cleanly drops deprecated legacy flashcardStyle keys
            raw_legacy = live_settings.model_dump(mode="json", by_alias=True)
            raw_legacy["flashcardStyle"] = "balatro"
            decoded = app.state.settings.decode(json.dumps(raw_legacy, ensure_ascii=False))
            self.assertTrue(decoded.qa_sandbox.enabled)
            self.assertFalse(hasattr(decoded, "flashcard_style"))

    async def test_artifact_overwrite_and_republish_deduplication(self):
        with TestClient(create_app(self.app_data_dir), base_url="http://localhost") as client:
            sid = client.post("/api/v1/sessions", json={"folderId": None}).json()["data"]["session"]["id"]

        app = create_app(self.app_data_dir)
        async with app.router.lifespan_context(app):
            repo = app.state.repo
            sandbox: SandboxManager = app.state.sandbox
            ws = sandbox.workspace(sid)
            live_settings = await app.state.settings.get()
            orch = QaAgentOrchestrator(repo, sandbox)

            published_artifacts = {}
            name_to_artifact_id = {}
            registered_rels = set()
            cancel_event = asyncio.Event()

            # 1. Create PPTX via run_python -> auto-registered once
            ok, _, _, _, _, arts1 = await orch._execute_tool(
                ws,
                "run_python",
                json.dumps({
                    "code": (
                        "import zipfile\n"
                        "try:\n"
                        "    import pptx\n"
                        "    prs = pptx.Presentation()\n"
                        "    prs.slides.add_slide(prs.slide_layouts[0])\n"
                        "    prs.save('outputs/demo.pptx')\n"
                        "except ImportError:\n"
                        "    with zipfile.ZipFile('outputs/demo.pptx', 'w') as zf:\n"
                        "        zf.writestr('ppt/slides/slide1.xml', '<p:sld xmlns:a=\"http://schemas.openxmlformats.org/drawingml/2006/main\" xmlns:p=\"http://schemas.openxmlformats.org/presentationml/2006/main\"><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>v1</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')\n"
                    )
                }),
                settings=live_settings,
                cancel_event=cancel_event,
                published_artifacts=published_artifacts,
                registered_rels=registered_rels,
                name_to_artifact_id=name_to_artifact_id,
            )
            self.assertTrue(ok)
            self.assertEqual(len(arts1), 1)
            self.assertEqual(len(published_artifacts), 1)
            first_id = arts1[0].id

            # 2. Overwrite outputs/demo.pptx via run_python -> replaced in-place, still 1 artifact
            ok2, _, _, _, _, arts2 = await orch._execute_tool(
                ws,
                "run_python",
                json.dumps({
                    "code": (
                        "import zipfile\n"
                        "try:\n"
                        "    import pptx\n"
                        "    prs = pptx.Presentation()\n"
                        "    s = prs.slides.add_slide(prs.slide_layouts[0])\n"
                        "    s.shapes.title.text = '更新版课件'\n"
                        "    prs.slides.add_slide(prs.slide_layouts[0])\n"
                        "    prs.save('outputs/demo.pptx')\n"
                        "except ImportError:\n"
                        "    with zipfile.ZipFile('outputs/demo.pptx', 'w') as zf:\n"
                        "        zf.writestr('ppt/slides/slide1.xml', '<p:sld xmlns:a=\"http://schemas.openxmlformats.org/drawingml/2006/main\" xmlns:p=\"http://schemas.openxmlformats.org/presentationml/2006/main\"><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>更新版课件</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')\n"
                    )
                }),
                settings=live_settings,
                cancel_event=cancel_event,
                published_artifacts=published_artifacts,
                registered_rels=registered_rels,
                name_to_artifact_id=name_to_artifact_id,
            )
            self.assertTrue(ok2)
            self.assertEqual(len(arts2), 1)
            self.assertEqual(len(published_artifacts), 1)
            self.assertNotEqual(arts2[0].id, first_id)

            # 3. Call publish_artifact with custom title -> replaces previous demo.pptx entry, still 1 artifact
            ok3, _, _, _, _, arts3 = await orch._execute_tool(
                ws,
                "publish_artifact",
                json.dumps({"path": "outputs/demo.pptx", "title": "定制标题"}),
                settings=live_settings,
                cancel_event=cancel_event,
                published_artifacts=published_artifacts,
                registered_rels=registered_rels,
                name_to_artifact_id=name_to_artifact_id,
            )
            self.assertTrue(ok3)
            self.assertEqual(len(arts3), 1)
            self.assertEqual(len(published_artifacts), 1)
            only_art = next(iter(published_artifacts.values()))
            self.assertEqual(only_art.file_name, "demo.pptx")
            self.assertEqual(only_art.title, "定制标题")


class MultiProtocolToolCallingTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_anthropic_gemini_streaming_tool_calls(self):
        spec = [ToolSpec(name="run_python", description="run python", parameters={"type": "object", "properties": {"code": {"type": "string"}}})]

        # 1. OpenAI chunked tool_calls + follow-up tool turn
        openai_requests = []

        def openai_handler(request: httpx.Request):
            body = json.loads(request.content)
            openai_requests.append(body)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse_bytes([
                    {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "run_py", "arguments": '{"co'}}]}}]},
                    {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "thon", "arguments": 'de":"print(1)"}'}}]}}]},
                    {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
                    "[DONE]",
                ]),
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(openai_handler)) as http:
            oai = llm_adapter(http, LLMModelsRequest(provider_id="oai", protocol="openai", base_url="https://oai.test/v1", api_key="k"))
            deltas = [d async for d in oai.stream_with_tools("gpt-4.1", "sys", [Turn("user", "hi")], spec)]
            tcs = [d.tool_call for d in deltas if d.kind == "tool_call" and d.tool_call]
            self.assertEqual(len(tcs), 1)
            self.assertEqual(tcs[0].id, "call_1")
            self.assertEqual(tcs[0].name, "run_python")
            self.assertEqual(json.loads(tcs[0].arguments_json), {"code": "print(1)"})
            self.assertEqual(openai_requests[0]["tools"][0]["function"]["name"], "run_python")

            # Verify assistant tool_call + tool turn serialization
            turns_round2 = [
                Turn("user", "hi"),
                Turn("assistant", "", tool_calls=(tcs[0],)),
                Turn("tool", "1", tool_call_id="call_1", tool_name="run_python"),
            ]
            _ = [d async for d in oai.stream_with_tools("gpt-4.1", "sys", turns_round2, spec)]
            self.assertEqual(openai_requests[1]["messages"][-1]["role"], "tool")
            self.assertEqual(openai_requests[1]["messages"][-1]["tool_call_id"], "call_1")

        # 2. Anthropic thinking + signature_delta + tool_use + combined tool_result
        ant_requests = []

        def ant_handler(request: httpx.Request):
            ant_requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse_bytes([
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "思考"}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig_xyz"}},
                    {"type": "content_block_stop", "index": 0},
                    {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "run_python"}},
                    {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"code": "x=2"}'}},
                    {"type": "content_block_stop", "index": 1},
                ]),
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(ant_handler)) as http:
            ant = llm_adapter(http, LLMModelsRequest(provider_id="ant", protocol="anthropic", base_url="https://ant.test", api_key="k"))
            deltas = [d async for d in ant.stream_with_tools("claude-3-7-sonnet", "sys", [Turn("user", "hi")], spec, thinking="low")]
            sigs = [d.text for d in deltas if d.kind == "thinking_signature"]
            tcs = [d.tool_call for d in deltas if d.kind == "tool_call" and d.tool_call]
            self.assertEqual(sigs, ["sig_xyz"])
            self.assertEqual(tcs[0].id, "toolu_1")

            turns_round2 = [
                Turn("user", "hi"),
                Turn("assistant", "", tool_calls=(tcs[0],), thinking="思考", thinking_signature="sig_xyz"),
                Turn("tool", "ok", tool_call_id="toolu_1", tool_name="run_python"),
            ]
            _ = [d async for d in ant.stream_with_tools("claude-3-7-sonnet", "sys", turns_round2, spec, thinking="low")]
            sent_assistant = ant_requests[1]["messages"][1]
            self.assertEqual(sent_assistant["content"][0]["signature"], "sig_xyz")
            sent_tool_user = ant_requests[1]["messages"][2]
            self.assertEqual(sent_tool_user["role"], "user")
            self.assertEqual(sent_tool_user["content"][0]["type"], "tool_result")

        # 3. Gemini functionCall + thoughtSignature preservation
        gem_requests = []

        def gem_handler(request: httpx.Request):
            gem_requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse_bytes([
                    {
                        "candidates": [{
                            "content": {
                                "parts": [
                                    {"functionCall": {"name": "run_python", "args": {"code": "print(9)"}}, "thoughtSignature": "gem_sig_1"}
                                ]
                            }
                        }]
                    }
                ]),
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(gem_handler)) as http:
            gem = llm_adapter(http, LLMModelsRequest(provider_id="gem", protocol="gemini", base_url="https://gem.test", api_key="k"))
            deltas = [d async for d in gem.stream_with_tools("gemini-2.5-pro", "sys", [Turn("user", "hi")], spec, thinking="low")]
            tcs = [d.tool_call for d in deltas if d.kind == "tool_call" and d.tool_call]
            self.assertEqual(tcs[0].thought_signature, "gem_sig_1")

            turns_round2 = [
                Turn("user", "hi"),
                Turn("assistant", "", tool_calls=(tcs[0],)),
                Turn("tool", "9", tool_call_id=tcs[0].id, tool_name="run_python"),
            ]
            _ = [d async for d in gem.stream_with_tools("gemini-2.5-pro", "sys", turns_round2, spec, thinking="low")]
            self.assertEqual(gem_requests[1]["contents"][1]["parts"][0]["thoughtSignature"], "gem_sig_1")
            self.assertEqual(gem_requests[1]["contents"][2]["parts"][0]["functionResponse"]["name"], "run_python")


class QaAgentEndToEndWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_multi_step_self_repair_workflow_rewrites_urls_and_persists(self):
        call_no = 0

        def llm_handler(request: httpx.Request):
            nonlocal call_no
            call_no += 1
            if call_no == 1:
                # Step 1: intentionally buggy python to verify error recovery
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=_sse_bytes([
                        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "run_python", "arguments": json.dumps({"code": "1 / 0"})}}]}}]},
                        "[DONE]",
                    ]),
                )
            if call_no == 2:
                # Step 2: self-repair after seeing ZeroDivisionError, produce PPTX + PNG
                repair_code = (
                    "import struct, zipfile, zlib\n"
                    "try:\n"
                    "    import pptx\n"
                    "    prs = pptx.Presentation()\n"
                    "    s = prs.slides.add_slide(prs.slide_layouts[0])\n"
                    "    s.shapes.title.text = '自动修复后生成'\n"
                    "    prs.save('outputs/fixed.pptx')\n"
                    "except ImportError:\n"
                    "    with zipfile.ZipFile('outputs/fixed.pptx', 'w', compression=zipfile.ZIP_STORED) as zf:\n"
                    "        zf.writestr('[Content_Types].xml', '<?xml version=\"1.0\" encoding=\"UTF-8\"?><Types xmlns=\"http://schemas.openxmlformats.org/package/2006/content-types\"><Default Extension=\"xml\" ContentType=\"application/xml\"/><Override PartName=\"/ppt/slides/slide1.xml\" ContentType=\"application/vnd.openxmlformats-officedocument.presentationml.slide+xml\"/></Types>')\n"
                    "        zf.writestr('ppt/presentation.xml', '<?xml version=\"1.0\" encoding=\"UTF-8\"?><p:presentation xmlns:p=\"http://schemas.openxmlformats.org/presentationml/2006/main\"><p:sldSz cx=\"9144000\" cy=\"6858000\"/></p:presentation>')\n"
                    "        zf.writestr('ppt/slides/slide1.xml', '<?xml version=\"1.0\" encoding=\"UTF-8\"?><p:sld xmlns:a=\"http://schemas.openxmlformats.org/drawingml/2006/main\" xmlns:p=\"http://schemas.openxmlformats.org/presentationml/2006/main\"><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>自动修复后生成</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')\n"
                    "try:\n"
                    "    import matplotlib.pyplot as plt\n"
                    "    plt.figure(figsize=(3,2))\n"
                    "    plt.plot([1,2],[2,4])\n"
                    "    plt.savefig('outputs/chart.png')\n"
                    "except ImportError:\n"
                    "    w, h = 120, 80\n"
                    "    raw = b''.join(b'\\x00' + b'\\x3b\\x82\\xf6' * w for _ in range(h))\n"
                    "    def _c(t, d):\n"
                    "        return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xFFFFFFFF)\n"
                    "    png = b'\\x89PNG\\r\\n\\x1a\\n' + _c(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)) + _c(b'IDAT', zlib.compress(raw)) + _c(b'IEND', b'')\n"
                    "    with open('outputs/chart.png', 'wb') as fh:\n"
                    "        fh.write(png)\n"
                    "print('REPAIRED_OK')\n"
                )
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=_sse_bytes([
                        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c2", "function": {"name": "run_python", "arguments": json.dumps({"code": repair_code})}}]}}]},
                        "[DONE]",
                    ]),
                )
            # Step 3: final answer referencing sandbox relative outputs paths
            final_md = "已完成修复并生成结果：\n\n![图表](outputs/chart.png)\n\n[下载课件 PPT](outputs/fixed.pptx)"
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse_bytes([
                    {"choices": [{"delta": {"reasoning_content": "先检查错误，再修复产出。"}}]},
                    {"choices": [{"delta": {"content": final_md}}]},
                    "[DONE]",
                ]),
            )

        transport = httpx.MockTransport(llm_handler)
        with TestClient(create_app(self.root, http_transport=transport), base_url="http://localhost") as client:
            settings = client.get("/api/v1/settings").json()["data"]
            settings["llmProviders"]["deepseek"]["apiKey"] = "sk-test"
            settings["featureRouting"]["chat"] = {"enabled": True, "providerId": "deepseek", "modelId": "deepseek-chat"}
            client.put("/api/v1/settings", json=settings)

            sid = client.post("/api/v1/sessions", json={"folderId": None}).json()["data"]["session"]["id"]

            frames: list[dict] = []
            with client.stream("POST", f"/api/v1/sessions/{sid}/chat/stream", json={"content": "帮我生成课堂图表与PPT"}) as resp:
                self.assertEqual(resp.status_code, 200)
                for line in resp.iter_lines():
                    if line.startswith("data:"):
                        frames.append(json.loads(line[5:].strip()))

            types = [f["type"] for f in frames]
            self.assertIn("workflow_step", types)
            self.assertIn("tool_start", types)
            self.assertIn("artifact", types)
            self.assertIn("tool_output", types)
            self.assertIn("done", types)

            done_msg = next(f["data"] for f in frames if f["type"] == "done")
            self.assertEqual(len(done_msg["workflowSteps"]), 2)
            self.assertEqual(done_msg["workflowSteps"][0]["status"], "error")
            self.assertEqual(done_msg["workflowSteps"][1]["status"], "done")

            arts = {a["fileName"]: a for a in done_msg["artifacts"]}
            self.assertIn("chart.png", arts)
            self.assertIn("fixed.pptx", arts)
            self.assertIn(arts["chart.png"]["url"], done_msg["content"])
            self.assertIn(arts["fixed.pptx"]["downloadUrl"], done_msg["content"])

            # Verify persisted across reload via workspace endpoint
            ws = client.get(f"/api/v1/sessions/{sid}/workspace").json()["data"]
            saved_reply = ws["messages"][-1]
            self.assertEqual(len(saved_reply["workflowSteps"]), 2)
            self.assertEqual(len(saved_reply["artifacts"]), 2)

            # Verify artifact download endpoint headers & bytes
            dl_res = client.get(arts["fixed.pptx"]["downloadUrl"])
            self.assertEqual(dl_res.status_code, 200)
            self.assertEqual(dl_res.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertIn("attachment", dl_res.headers.get("Content-Disposition", ""))
            self.assertTrue(len(dl_res.content) > 500)

            # Verify rewrite helper skips fenced code blocks cleanly
            sample = "```\n![x](outputs/chart.png)\n```\n\n![real](outputs/chart.png)"
            from backend.app.schemas import ChatArtifactItem
            chart_obj = ChatArtifactItem.model_validate(arts["chart.png"])
            rewritten = rewrite_markdown_artifact_urls(sample, [chart_obj])
            self.assertIn("```\n![x](outputs/chart.png)\n```", rewritten)
            self.assertIn(f"![real]({chart_obj.url})", rewritten)

            # Verify deleting session cleans up its sandbox directory
            self.assertTrue((self.root / "sandboxes" / sid).is_dir())
            del_res = client.delete(f"/api/v1/sessions/{sid}")
            self.assertEqual(del_res.status_code, 204)
            self.assertFalse((self.root / "sandboxes" / sid).exists())

    def test_chat_cancel_aborts_long_running_python_step_quickly(self):
        import threading
        import time

        def slow_llm_handler(request: httpx.Request):
            body = json.loads(request.content)
            # First round runs time.sleep(30); should be interrupted immediately by /chat/cancel
            if not any(m.get("role") == "tool" for m in body.get("messages", [])):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=_sse_bytes([
                        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c_slow", "function": {"name": "run_python", "arguments": json.dumps({"code": "import time; time.sleep(30); print('SHOULD_NOT_FINISH')"})}}]}}]},
                        "[DONE]",
                    ]),
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse_bytes([{"choices": [{"delta": {"content": "unexpected"}}]}, "[DONE]"]),
            )

        with TestClient(create_app(self.root, http_transport=httpx.MockTransport(slow_llm_handler)), base_url="http://localhost") as client:
            settings = client.get("/api/v1/settings").json()["data"]
            settings["llmProviders"]["deepseek"]["apiKey"] = "sk-test"
            settings["featureRouting"]["chat"] = {"enabled": True, "providerId": "deepseek", "modelId": "deepseek-chat"}
            client.put("/api/v1/settings", json=settings)
            sid = client.post("/api/v1/sessions", json={"folderId": None}).json()["data"]["session"]["id"]

            frames: list[dict] = []
            started = time.perf_counter()

            def _trigger_cancel():
                time.sleep(0.55)
                c_res = client.post(f"/api/v1/sessions/{sid}/chat/cancel")
                assert c_res.status_code == 204

            t = threading.Thread(target=_trigger_cancel, daemon=True)
            t.start()
            with client.stream("POST", f"/api/v1/sessions/{sid}/chat/stream", json={"content": "运行一个耗时任务并中途停止"}) as resp:
                self.assertEqual(resp.status_code, 200)
                for line in resp.iter_lines():
                    if line.startswith("data:"):
                        frames.append(json.loads(line[5:].strip()))
            t.join(timeout=2.0)
            elapsed = time.perf_counter() - started
            self.assertLess(elapsed, 6.0)
            self.assertTrue(any(f.get("type") == "done" for f in frames))

    def test_guard_allows_managed_venv_inside_data_dir_while_blocking_db(self):
        from backend.app.services.sandbox.guard import build_runner_bootstrap_source, build_scrubbed_env

        fake_data_root = (self.root / "app_data").resolve()
        fake_venv = fake_data_root / "addons" / "qa-sandbox" / "venv"
        fake_site = fake_venv / "Lib" / "site-packages"
        fake_site.mkdir(parents=True, exist_ok=True)
        (fake_site / "pkg_marker.txt").write_text("venv-ok", encoding="utf-8")
        (fake_data_root / "classroom.sqlite3").write_text("secret-db", encoding="utf-8")
        (fake_data_root / "other_host.txt").write_text("secret-host", encoding="utf-8")

        ws_root = (self.root / "ws_venv_test").resolve()
        ws = SandboxWorkspace(ws_root, "sess-venv")
        bootstrap = build_runner_bootstrap_source(
            sandbox_root=ws.root,
            allow_network=False,
            blocked_data_roots=(fake_data_root,),
        )
        runner_path = ws.tmp_dir / "runner.py"
        script_path = ws.work_dir / "check.py"
        runner_path.write_text(bootstrap, encoding="utf-8")
        script_path.write_text(
            f"""import pathlib
p_site = pathlib.Path({str(fake_site / 'pkg_marker.txt')!r})
assert p_site.read_text(encoding='utf-8') == 'venv-ok'
for forbidden in ({str(fake_data_root / 'classroom.sqlite3')!r}, {str(fake_data_root / 'other_host.txt')!r}):
    try:
        pathlib.Path(forbidden).read_text(encoding='utf-8')
        raise AssertionError(f'should have blocked {{forbidden}}')
    except PermissionError:
        pass
print('GUARD_VENUE_CHECK_PASSED')
""",
            encoding="utf-8",
        )
        launcher = (
            "import sys, runpy; "
            f"sys.prefix = {str(fake_venv)!r}; "
            f"sys.path.append({str(fake_site)!r}); "
            f"sys.argv = [{str(runner_path)!r}, {str(script_path)!r}]; "
            f"runpy.run_path({str(runner_path)!r}, run_name='__main__')"
        )
        res = asyncio.run(
            __import__("backend.app.services.sandbox.guard", fromlist=["run_guarded_subprocess"]).run_guarded_subprocess(
                [sys.executable, "-c", launcher],
                cwd=ws.root,
                env=build_scrubbed_env(ws.root, Path(sys.executable)),
                timeout_sec=15,
            )
        )
        self.assertEqual(res.exit_code, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("GUARD_VENUE_CHECK_PASSED", res.stdout)
