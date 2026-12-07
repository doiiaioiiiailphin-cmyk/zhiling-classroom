import asyncio
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from backend.app.errors import AppError
from backend.app.providers.platform_hooks import (
    platform_arch_tag,
    resolve_opencode_platform_spec,
    resolve_opus_library_path,
)
from backend.app.services.attachments import capture_macos_desktop_png, encode_rgb_to_png
from backend.app.services.mac_audio import (
    MacAudioBackend,
    find_mac_audio_helper,
    parse_helper_devices_json,
)
from backend.app.services.win_desktop import (
    DesktopEventBus,
    MAC_CMD_KEY,
    MAC_CONTROL_KEY,
    MAC_OPTION_KEY,
    MAC_SHIFT_KEY,
    parse_macos_hotkey_combo,
)


class MacOSPortTests(unittest.TestCase):
    def test_platform_hooks_resolution(self):
        self.assertEqual(platform_arch_tag(plat="win32", machine="AMD64"), "win-amd64")
        self.assertEqual(platform_arch_tag(plat="darwin", machine="arm64"), "macosx-arm64")
        self.assertEqual(platform_arch_tag(plat="darwin", machine="x86_64"), "macosx-x86_64")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dylib = root / "assets" / "opus" / "macosx-arm64" / "libopus.dylib"
            dylib.parent.mkdir(parents=True)
            dylib.write_bytes(b"fake-dylib")

            spec = resolve_opus_library_path(plat="darwin", machine="arm64", repo_root=root)
            self.assertEqual(spec.platform_tag, "macosx-arm64")
            self.assertEqual(spec.opus_library_name, "libopus.dylib")
            self.assertEqual(spec.resolved_opus_file, dylib)

            oc_arm = resolve_opencode_platform_spec(root / "oc", "2.3.2", plat="darwin", machine="arm64")
            self.assertEqual(oc_arm.npm_package_hint, "@opencode/cli-darwin-arm64")
            self.assertEqual(oc_arm.managed_binary_path, root / "oc" / "2.3.2-darwin-arm64" / "opencode")

            oc_x64 = resolve_opencode_platform_spec(root / "oc", "2.3.2", plat="darwin", machine="x86_64")
            self.assertEqual(oc_x64.npm_package_hint, "@opencode/cli-darwin-x64-baseline")
            self.assertEqual(oc_x64.managed_binary_path, root / "oc" / "2.3.2-darwin-x64" / "opencode")

    def test_macos_hotkey_combo_parser(self):
        self.assertEqual(
            parse_macos_hotkey_combo("Alt+Shift+R"),
            (MAC_OPTION_KEY | MAC_SHIFT_KEY, 0x0F),
        )
        self.assertEqual(
            parse_macos_hotkey_combo("Option+Shift+M"),
            (MAC_OPTION_KEY | MAC_SHIFT_KEY, 0x2E),
        )
        self.assertEqual(
            parse_macos_hotkey_combo("⌥⇧R"),
            (MAC_OPTION_KEY | MAC_SHIFT_KEY, 0x0F),
        )
        self.assertEqual(
            parse_macos_hotkey_combo("⌘⇧S"),
            (MAC_CMD_KEY | MAC_SHIFT_KEY, 0x01),
        )
        self.assertEqual(
            parse_macos_hotkey_combo("⌃⌥O"),
            (MAC_CONTROL_KEY | MAC_OPTION_KEY, 0x1F),
        )
        self.assertEqual(
            parse_macos_hotkey_combo("Cmd+Shift+S"),
            (MAC_CMD_KEY | MAC_SHIFT_KEY, 0x01),
        )
        self.assertIsNone(parse_macos_hotkey_combo("R"))
        self.assertIsNone(parse_macos_hotkey_combo(""))

    def test_mac_audio_backend_device_parsing_and_fallback(self):
        sample = json.dumps({
            "platform": "darwin",
            "wasapiSupported": True,
            "inputs": [{"id": "macos-in:BuiltInMic", "rawId": "BuiltInMic", "name": "MacBook Pro 麦克风", "isDefault": True, "isCommunicationsDefault": True}],
            "loopbacks": [{"id": "macos-loop:BuiltInSpk", "rawId": "BuiltInSpk", "name": "MacBook Pro 扬声器", "isDefault": True, "isCommunicationsDefault": True}],
        }).encode("utf-8")
        parsed = parse_helper_devices_json(sample)
        self.assertEqual(parsed.platform, "darwin")
        self.assertTrue(parsed.wasapi_supported)
        self.assertEqual(parsed.inputs[0].id, "macos-in:BuiltInMic")
        self.assertEqual(parsed.inputs[0].name, "MacBook Pro 麦克风")
        self.assertEqual(parsed.loopbacks[0].id, "macos-loop:BuiltInSpk")
        self.assertEqual(parsed.loopbacks[0].name, "MacBook Pro 扬声器")

        # Missing helper gracefully falls back to wasapi_supported=False
        backend_missing = MacAudioBackend(helper_path=None)
        with patch("backend.app.services.mac_audio.find_mac_audio_helper", return_value=None):
            res = asyncio.run(backend_missing.list_devices())
            self.assertFalse(res.wasapi_supported)
            self.assertEqual(res.platform, "darwin")

    def test_macos_app_bundle_resource_lookup(self):
        import sys
        import backend.desktop_shell as desktop_shell

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / "ZhilingClassroom.app" / "Contents" / "MacOS" / "ZhilingClassroom"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"bin")
            helper = root / "ZhilingClassroom.app" / "Contents" / "Resources" / "bin" / "ZhilingAudioCapture"
            helper.parent.mkdir(parents=True)
            helper.write_bytes(b"helper")
            dist_index = root / "ZhilingClassroom.app" / "Contents" / "Resources" / "dist" / "index.html"
            dist_index.parent.mkdir(parents=True)
            dist_index.write_text("<html></html>", encoding="utf-8")
            stale_dist = root / "stale-old-dist"
            stale_dist.mkdir(parents=True)
            (stale_dist / "index.html").write_text("<html>stale</html>", encoding="utf-8")

            from backend.app.main import _resolve_default_dist_dir

            with (
                patch.dict("os.environ", {"ZHILING_DIST_DIR": str(stale_dist)}),
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "executable", str(exe)),
                patch.object(sys, "_MEIPASS", str(root / "ZhilingClassroom.app" / "Contents" / "Frameworks"), create=True),
            ):
                self.assertEqual(find_mac_audio_helper(repo_root=root), helper.resolve())
                dist_dir, _, _ = desktop_shell._resolve_runtime_paths(root / "home")
                self.assertEqual(dist_dir, dist_index.parent.resolve())
                self.assertEqual(_resolve_default_dist_dir(), dist_index.parent.resolve())

    def test_wss_ssl_context_loads_ca_bundle(self):
        from backend.app.providers.asr.base import _wss_ssl_context

        ctx = _wss_ssl_context()
        stats = ctx.cert_store_stats()
        self.assertGreater(stats.get("x509_ca", 0), 0)

    def test_capture_macos_desktop_png_success_and_permission_error(self):
        sample_png = encode_rgb_to_png(b"\x10\x20\x30" * (4 * 3), 4, 3)

        class FakeCompleted:
            def __init__(self, rc: int, stderr: bytes = b""):
                self.returncode = rc
                self.stderr = stderr

        def fake_run_ok(cmd, **_kwargs):
            Path(cmd[-1]).write_bytes(sample_png)
            return FakeCompleted(0)

        with patch("backend.app.services.attachments.subprocess.run", side_effect=fake_run_ok):
            data, w, h = capture_macos_desktop_png()
            self.assertEqual((w, h), (4, 3))
            self.assertEqual(data, sample_png)

        with patch(
            "backend.app.services.attachments.subprocess.run",
            return_value=FakeCompleted(1, b"could not create image from display"),
        ):
            with self.assertRaises(AppError) as ctx:
                capture_macos_desktop_png()
            self.assertEqual(ctx.exception.code, "MACOS_SCREEN_PERMISSION_REQUIRED")

    def test_icns_icon_generator_produces_valid_apple_container(self):
        import importlib.util

        script = Path(__file__).resolve().parents[2] / "scripts" / "generate_icon.py"
        spec = importlib.util.spec_from_file_location("generate_icon", script)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # Verify container header & PNG chunk structure using small synthetic render
        with patch.object(mod, "render_icon_rgba", side_effect=lambda s: b"\x14\x56\xf0\xff" * (s * s)):
            icns = mod.build_icns()
        self.assertEqual(icns[:4], b"icns")
        total_len = struct.unpack(">I", icns[4:8])[0]
        self.assertEqual(total_len, len(icns))
        self.assertIn(b"ic07", icns)
        self.assertIn(b"ic10", icns)

    def test_desktop_event_bus_overlay_relay(self):
        from fastapi import WebSocketDisconnect

        class FakeWebSocket:
            def __init__(self, incoming: list[str]):
                self._incoming = list(incoming)
                self.sent: list[dict] = []
                self.accepted = False
                self._done = asyncio.Event()

            async def accept(self):
                self.accepted = True

            async def send_json(self, payload: dict):
                self.sent.append(payload)

            async def receive(self) -> dict:
                if self._incoming:
                    return {"type": "websocket.receive", "text": self._incoming.pop(0)}
                await self._done.wait()
                return {"type": "websocket.disconnect"}

            def close_rx(self):
                self._done.set()

        async def scenario():
            bus = DesktopEventBus()
            ws_main = FakeWebSocket([
                json.dumps({"type": "overlay.snapshot", "payload": {"sessionTitle": "高等数学", "isRecording": True}}),
            ])
            ws_mini = FakeWebSocket([])

            t_mini = asyncio.create_task(bus.serve(ws_mini))
            await asyncio.sleep(0.01)
            t_main = asyncio.create_task(bus.serve(ws_main))
            await asyncio.sleep(0.05)

            # Mini should receive main's snapshot
            self.assertTrue(any(m.get("type") == "overlay.snapshot" and m["payload"]["sessionTitle"] == "高等数学" for m in ws_mini.sent))
            # Main should NOT receive echo of its own snapshot
            self.assertFalse(any(m.get("type") == "overlay.snapshot" for m in ws_main.sent))

            # Newly connected client receives cached latest snapshot immediately
            ws_late = FakeWebSocket([
                json.dumps({"type": "overlay.command", "payload": {"type": "toggle-recording", "cmdId": "c1"}}),
            ])
            t_late = asyncio.create_task(bus.serve(ws_late))
            await asyncio.sleep(0.05)

            self.assertTrue(any(m.get("type") == "overlay.snapshot" and m["payload"]["sessionTitle"] == "高等数学" for m in ws_late.sent))
            self.assertTrue(any(m.get("type") == "overlay.command" and m["payload"]["cmdId"] == "c1" for m in ws_main.sent))
            self.assertFalse(any(m.get("type") == "overlay.command" for m in ws_late.sent))

            ws_main.close_rx()
            ws_mini.close_rx()
            ws_late.close_rx()
            await asyncio.gather(t_main, t_mini, t_late)

        asyncio.run(scenario())

    def test_local_sensevoice_adapter_non_blocking_under_slow_cpu(self):
        import time
        from backend.app.providers.asr.base import Recognition
        from backend.app.providers.asr.builtin_shell import BuiltinFreeAsrAdapter

        class SlowFakeRuntime:
            def require(self):
                pass

            def get_recognizer(self, language: str):
                return object()

            def decode_pcm(self, pcm: bytes, language: str) -> str:
                time.sleep(0.18)
                return f"decoded-{len(pcm)}"

        async def scenario():
            adapter = BuiltinFreeAsrAdapter(
                Recognition(language="zh", diarization=False, speaker_mode="auto", vad=True),
                runtime=SlowFakeRuntime(),
            )
            await adapter.start()
            voiced_chunk = struct.pack("<h", 4500) * 320  # 20ms @ 16kHz loud tone
            silent_chunk = b"\x00\x00" * 320

            t0 = time.monotonic()
            for _ in range(45):  # 900ms speech
                await adapter.send_audio(voiced_chunk)
            for _ in range(40):  # 800ms silence -> triggers endpoint final enqueue
                await adapter.send_audio(silent_chunk)
            send_elapsed = time.monotonic() - t0
            # send_audio must NEVER block on the 180ms decode_pcm call
            self.assertLess(send_elapsed, 0.12)

            await adapter.finish()
            items = [item async for item in adapter.results()]
            self.assertTrue(any(item.final and item.text.startswith("decoded-") for item in items))
            self.assertEqual(adapter._final_jobs.maxlen, 24)
            await adapter.close()

        asyncio.run(scenario())

    def test_pcm16le_to_floats_precision_and_zero_list_bloat(self):
        from backend.app.services.builtin_asr import pcm16le_to_floats

        raw = struct.pack("<4h", -32768, -16384, 0, 32767)
        samples = pcm16le_to_floats(raw)
        self.assertEqual(len(samples), 4)
        self.assertAlmostEqual(float(samples[0]), -1.0, places=4)
        self.assertAlmostEqual(float(samples[1]), -0.5, places=4)
        self.assertAlmostEqual(float(samples[2]), 0.0, places=5)
        self.assertAlmostEqual(float(samples[3]), 32767 / 32768.0, places=4)

    def test_mac_audio_stderr_drain_prevents_pipe_deadlock(self):
        import sys

        script = (
            "import sys\n"
            "sys.stderr.buffer.write(b'WARN_LINE\\n' * 12000)\n"
            "sys.stderr.buffer.flush()\n"
            "sys.stdout.buffer.write(b'\\x01\\x00' * 1600)\n"
            "sys.stdout.buffer.flush()\n"
        )

        class FakeLoopbackWS:
            def __init__(self):
                self.frames: list[bytes] = []
                self.json_msgs: list[dict] = []
                self.closed = False
                self._done = asyncio.Event()

            async def accept(self):
                pass

            async def send_bytes(self, data: bytes):
                self.frames.append(data)

            async def send_json(self, payload: dict):
                self.json_msgs.append(payload)

            async def receive(self) -> dict:
                await self._done.wait()
                return {"type": "websocket.disconnect"}

            async def close(self, code: int = 1000):
                self.closed = True
                self._done.set()

        with tempfile.TemporaryDirectory() as tmp:
            fake_helper = Path(tmp) / "fake_helper.py"
            fake_helper.write_text(script, encoding="utf-8")

            async def scenario():
                backend = MacAudioBackend(helper_path=fake_helper)
                orig_exec = asyncio.create_subprocess_exec

                async def _wrapped_exec(exe, *args, **kwargs):
                    return await orig_exec(sys.executable, str(fake_helper), **kwargs)

                ws = FakeLoopbackWS()
                with patch("backend.app.services.mac_audio.asyncio.create_subprocess_exec", side_effect=_wrapped_exec):
                    await backend.serve_loopback(ws, "default")
                self.assertEqual(sum(len(f) for f in ws.frames), 3200)
                self.assertEqual(ws.json_msgs, [])
                self.assertTrue(ws.closed)

            asyncio.run(asyncio.wait_for(scenario(), timeout=8.0))

    def test_single_instance_guard_and_activate_endpoint_and_atomic_bind(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        import uvicorn
        from fastapi.testclient import TestClient
        import backend.desktop_shell as desktop_shell
        from backend.app.main import create_app

        port_a, sock_a = desktop_shell.bind_free_port(0)
        port_b = 0
        sock_b = None
        try:
            port_b, sock_b = desktop_shell.bind_free_port(port_a)
            self.assertNotEqual(port_b, port_a)
        finally:
            sock_a.close()
            if sock_b is not None:
                sock_b.close()

        with tempfile.TemporaryDirectory() as uv_tmp:
            uv_port, uv_sock = desktop_shell.bind_free_port(0)
            uv_app = create_app(data_dir=Path(uv_tmp), enable_os_hotkeys=False, serve_dist=False)
            uv_server = uvicorn.Server(uvicorn.Config(uv_app, host="127.0.0.1", port=uv_port, log_config=None))
            uv_thread = threading.Thread(target=lambda: uv_server.run(sockets=[uv_sock]), daemon=True)
            uv_thread.start()
            try:
                self.assertTrue(desktop_shell.wait_server_ready(uv_port, server_thread=uv_thread, server=uv_server))
            finally:
                uv_server.should_exit = True
                uv_thread.join(timeout=5.0)
                try:
                    uv_sock.close()
                except Exception:
                    pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            dist_dir = root / "dist"
            dist_dir.mkdir(parents=True)
            (dist_dir / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")

            guard1 = desktop_shell.SingleInstanceGuard(data_dir, enabled=True)
            guard2 = desktop_shell.SingleInstanceGuard(data_dir, enabled=True)
            try:
                self.assertTrue(guard1.try_acquire())
                self.assertFalse(guard2.try_acquire())

                received_tokens: list[str] = []

                class _ActivateHandler(BaseHTTPRequestHandler):
                    def do_POST(self):
                        if self.path == "/api/v1/desktop/activate":
                            received_tokens.append(self.headers.get("X-Zhiling-Instance-Token", ""))
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.end_headers()
                            self.wfile.write(b'{"data":{"activated":true}}')
                            return
                        self.send_response(404)
                        self.end_headers()

                    def log_message(self, format, *args):
                        return

                httpd = HTTPServer(("127.0.0.1", 0), _ActivateHandler)
                srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
                srv_thread.start()
                try:
                    guard1.write_runtime_info(httpd.server_address[1])
                    res = guard2.acquire_or_activate(wait_timeout_s=2.0)
                    self.assertEqual(res, "activated")
                    self.assertEqual(received_tokens, [guard1.token])
                finally:
                    httpd.shutdown()
                    httpd.server_close()
                    srv_thread.join(timeout=2.0)

                activated_calls = 0

                def _activate_cb():
                    nonlocal activated_calls
                    activated_calls += 1

                app = create_app(
                    data_dir=data_dir,
                    dist_dir=dist_dir,
                    enable_os_hotkeys=False,
                    serve_dist=True,
                )
                app.state.instance_token = guard1.token
                app.state.shutting_down = False
                app.state.activate_window = _activate_cb

                with TestClient(app, base_url="http://localhost") as client:
                    root_resp = client.get("/")
                    self.assertEqual(root_resp.status_code, 200)
                    self.assertIn("no-store", root_resp.headers.get("cache-control", "").lower())

                    bad_resp = client.post("/api/v1/desktop/activate", headers={"X-Zhiling-Instance-Token": "wrong"})
                    self.assertEqual(bad_resp.status_code, 403)
                    self.assertEqual(activated_calls, 0)

                    ok_resp = client.post(
                        "/api/v1/desktop/activate",
                        headers={"X-Zhiling-Instance-Token": guard1.token},
                    )
                    self.assertEqual(ok_resp.status_code, 200)
                    self.assertEqual(ok_resp.json()["data"]["activated"], True)
                    self.assertEqual(activated_calls, 1)

                    app.state.shutting_down = True
                    shutting_resp = client.post(
                        "/api/v1/desktop/activate",
                        headers={"X-Zhiling-Instance-Token": guard1.token},
                    )
                    self.assertEqual(shutting_resp.status_code, 409)
            finally:
                guard2.release()
                guard1.release()

            guard3 = desktop_shell.SingleInstanceGuard(data_dir, enabled=True)
            try:
                self.assertTrue(guard3.try_acquire())
            finally:
                guard3.release()

    def test_corrupted_legacy_archive_workspace_loads_gracefully(self):
        from fastapi.testclient import TestClient
        from backend.app.db import ClassSession, Message, Segment, SessionAttachment
        from backend.app.main import create_app

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(
                data_dir=Path(tmp),
                enable_os_hotkeys=False,
                serve_dist=False,
            )
            with TestClient(app, base_url="http://localhost") as client:
                created = client.post("/api/v1/sessions", json={})
                self.assertEqual(created.status_code, 201)
                session_id = created.json()["data"]["session"]["id"]

                async def _seed_legacy_corrupt_rows():
                    async with app.state.repo.db.write() as db:
                        sess = await db.get(ClassSession, session_id)
                        assert sess is not None
                        sess.status = "ended"
                        sess.audio_file_path = str(Path(tmp) / "missing_legacy.wav")
                        sess.study_note_json = "{truncated-study-note"
                        sess.flashcards_json = json.dumps(
                            [
                                {"id": "fc1", "front": "Valid Q", "back": "Valid A", "tag": "legacy"},
                                {"broken": True},
                            ]
                        )
                        db.add(
                            Segment(
                                id="seg_corrupt_1",
                                session_id=session_id,
                                order_index=0,
                                topic_title="Legacy Topic",
                                detailed_explanation="{not-valid-explanation-json",
                            )
                        )
                        db.add(
                            SessionAttachment(
                                id="att_legacy_1",
                                session_id=session_id,
                                kind="file",
                                file_name="legacy.pdf",
                                mime_type="application/pdf",
                                file_path="legacy.pdf",
                                size_bytes=123,
                            )
                        )
                        db.add(
                            Message(
                                id="msg_corrupt_1",
                                session_id=session_id,
                                role="system",
                                content="Legacy reply",
                                attachment_ids_json="{bad-json-ids",
                            )
                        )

                asyncio.run(_seed_legacy_corrupt_rows())

                self.assertEqual(app.state.audio.existing_duration_ms("../invalid-id"), 0)

                ws_resp = client.get(f"/api/v1/sessions/{session_id}/workspace")
                self.assertEqual(ws_resp.status_code, 200)
                ws = ws_resp.json()["data"]
                self.assertEqual(ws["session"]["status"], "idle")
                self.assertEqual(len(ws["segments"]), 1)
                self.assertIsNone(ws["segments"][0].get("detailedExplanation"))
                self.assertIsNone(ws.get("studyNote"))
                self.assertEqual(len(ws["flashcards"]), 1)
                self.assertEqual(ws["flashcards"][0]["id"], "fc1")
                self.assertEqual(len(ws["attachments"]), 1)
                self.assertEqual(ws["attachments"][0]["kind"], "material")
                self.assertEqual(len(ws["messages"]), 1)
                self.assertEqual(ws["messages"][0]["role"], "assistant")
                self.assertEqual(ws["messages"][0]["content"], "Legacy reply")
                self.assertFalse(ws.get("hasAudio", False))

    def test_macos_native_zoom_and_fullscreen_without_custom_animation(self):
        import sys
        import types
        import backend.desktop_macos as desktop_macos

        class FakeNsWindow:
            def __init__(self, mask: int = 0):
                self._mask = mask
                self.calls: list[tuple[str, object]] = []

            def styleMask(self):
                return self._mask

            def zoom_(self, sender):
                self.calls.append(("zoom_", sender))

            def toggleFullScreen_(self, sender):
                self.calls.append(("toggleFullScreen_", sender))
                self._mask ^= 1 << 14

        fake_appkit = types.SimpleNamespace(NSWindowStyleMaskFullScreen=(1 << 14))
        win = FakeNsWindow(mask=0)
        state: dict[str, object] = {"maximized": False}

        with (
            patch.dict(sys.modules, {"AppKit": fake_appkit}),
            patch.object(desktop_macos, "_get_ns_window", return_value=win),
            patch.object(desktop_macos, "_run_on_main_thread", side_effect=lambda fn, wait=True: fn()),
        ):
            # Normal window double-click zoom uses native ns_win.zoom_(None) directly
            zoomed_fs = desktop_macos.toggle_macos_zoom(object(), state)
            self.assertFalse(zoomed_fs)
            self.assertEqual(state["maximized"], False)
            self.assertEqual(win.calls[-1], ("zoom_", None))

            # Green button toggles native macOS Space fullscreen
            entered = desktop_macos.toggle_macos_fullscreen(object(), state)
            self.assertTrue(entered)
            self.assertEqual(state["maximized"], True)
            self.assertEqual(win.calls[-1], ("toggleFullScreen_", None))

            # Double-click while in native fullscreen exits fullscreen via toggleFullScreen_(None)
            exited = desktop_macos.toggle_macos_zoom(object(), state)
            self.assertFalse(exited)
            self.assertEqual(state["maximized"], False)
            self.assertEqual(win.calls[-1], ("toggleFullScreen_", None))

        macos_src = (Path(__file__).resolve().parents[1] / "desktop_macos.py").read_text(encoding="utf-8")
        self.assertNotIn("NSAnimationContext", macos_src)

    def test_windows_and_frontend_use_native_window_transitions_without_flip(self):
        repo_root = Path(__file__).resolve().parents[2]
        shell_src = (repo_root / "backend" / "desktop_shell.py").read_text(encoding="utf-8")
        for required in (
            "0x0083",  # WM_NCCALCSIZE
            "0x0024",  # WM_GETMINMAXINFO
            "(3, 0)",  # DWMWA_TRANSITIONS_FORCEDISABLED = 0
            "0x0112, 0xF030",  # SC_MAXIMIZE
            "0x0112, 0xF120",  # SC_RESTORE
            "0x0112, 0xF020",  # SC_MINIMIZE
            "0x0112, 0xF060",  # SC_CLOSE
            'transparent=(sys.platform == "darwin")',
            "_MARGINS(0, 0, 0, 1)",
            "(33, 2)",  # DWMWCP_ROUND -> native Win11 hardware rounded corners
            "(34, 0x00DCD4CF)",  # DWMWA_BORDER_COLOR -> subtle #CFD4DC native border
        ):
            self.assertIn(required, shell_src)
        main_frameless_section = shell_src.split("def _apply_win32_main_native_frameless", 1)[1].split(
            "def _get_monitor_work_area", 1
        )[0]
        self.assertNotIn("DwmEnableBlurBehindWindow", main_frameless_section)
        for forbidden in (
            "_animate_window_rect",
            "commit_maximize_rect",
            "commit_restore_rect",
            "dxPct",
            "dyPct",
            "scaleX",
            "scaleY",
        ):
            self.assertNotIn(forbidden, shell_src)

        frontend_checks = {
            repo_root / "src" / "App.tsx": (
                "isFlipping",
                "runSmoothMaximizeOrZoom",
                "zhiling:trigger-maximize",
                "windowMotion",
            ),
            repo_root / "src" / "components" / "ui" / "WindowControls.tsx": (
                "zhiling:trigger-maximize",
                "windowMotion",
                "setWindowMotion",
            ),
            repo_root / "src" / "components" / "home" / "HomeWorkspace.tsx": (
                "handleHeaderDoubleClick",
            ),
            repo_root / "src" / "components" / "classroom" / "ClassroomView.tsx": (
                "handleHeaderDoubleClick",
            ),
        }
        for path, forbidden_tokens in frontend_checks.items():
            text = path.read_text(encoding="utf-8")
            for token in forbidden_tokens:
                self.assertNotIn(token, text, f"Unexpected {token!r} in {path}")

    def test_macos_wkwebview_discovery_disk_cache_purge_and_nocache_patch(self):
        import sys
        import types
        import backend.desktop_macos as desktop_macos

        class FakeView:
            def __init__(self, children=None):
                self._children = list(children or [])

            def subviews(self):
                return self._children

        class WebKitHost(FakeView):
            pass

        class FakeWindow:
            def __init__(self, root):
                self._root = root

            def contentView(self):
                return self._root

        host_view = WebKitHost()
        fake_win = FakeWindow(FakeView([FakeView([host_view])]))
        found = desktop_macos._find_wkwebviews(fake_win)
        self.assertEqual(found, [host_view])

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bid = "com.zhiling.classroom.desktop"
            caches = home / "Library" / "Caches" / bid
            http_store = home / "Library" / "HTTPStorages" / bid
            net_legacy = home / "Library" / "WebKit" / bid / "WebsiteData" / "NetworkCache"
            net_default = home / "Library" / "WebKit" / bid / "WebsiteData" / "Default" / "abc123" / "NetworkCache"
            local_storage = home / "Library" / "WebKit" / bid / "WebsiteData" / "Default" / "abc123" / "LocalStorage"
            cookies = home / "Library" / "WebKit" / bid / "WebsiteData" / "Cookies"

            for d in (caches, http_store, net_legacy, net_default, local_storage, cookies):
                d.mkdir(parents=True)
                (d / "sample.bin").write_bytes(b"data")

            removed = desktop_macos.purge_macos_disk_caches(bid, home_dir=home)
            self.assertEqual(len(removed), 4)
            self.assertFalse(caches.exists())
            self.assertFalse(http_store.exists())
            self.assertFalse(net_legacy.exists())
            self.assertFalse(net_default.exists())
            self.assertTrue((local_storage / "sample.bin").is_file())
            self.assertTrue((cookies / "sample.bin").is_file())

        class FakeCache:
            def __init__(self):
                self.mem_cap = None
                self.disk_cap = None
                self.cleared = False

            def setMemoryCapacity_(self, cap):
                self.mem_cap = cap

            def setDiskCapacity_(self, cap):
                self.disk_cap = cap

            def removeAllCachedResponses(self):
                self.cleared = True

        shared_cache = FakeCache()
        req_calls = []

        class FakeNSURL:
            @staticmethod
            def URLWithString_(s):
                return s

        class FakeNSURLCache:
            @staticmethod
            def sharedURLCache():
                return shared_cache

        class FakeNSURLRequest:
            @staticmethod
            def requestWithURL_cachePolicy_timeoutInterval_(url, policy, timeout):
                req_calls.append((url, policy, timeout))
                return ("REQ", url, policy, timeout)

        fake_foundation = types.SimpleNamespace(
            NSURL=FakeNSURL,
            NSURLCache=FakeNSURLCache,
            NSURLRequest=FakeNSURLRequest,
            NSURLRequestReloadIgnoringLocalCacheData=1,
        )
        fake_app_helper = types.SimpleNamespace(callAfter=lambda fn, *a: fn(*a))
        fake_pyobjc = types.SimpleNamespace(AppHelper=fake_app_helper)

        loaded_external = []
        loaded_requests = []

        class FakeBrowserView:
            _zhiling_nocache_patched = False

            def __init__(self):
                self.url = None
                self.webview = types.SimpleNamespace(
                    loadRequest_=lambda req: loaded_requests.append(req)
                )

            @staticmethod
            def quote(url):
                return url

            def load_url(self, url):
                loaded_external.append(url)

        fake_cocoa = types.SimpleNamespace(BrowserView=FakeBrowserView)
        fake_webview_platforms = types.SimpleNamespace(cocoa=fake_cocoa)
        fake_webview_pkg = types.SimpleNamespace(platforms=fake_webview_platforms)

        with patch.dict(
            sys.modules,
            {
                "Foundation": fake_foundation,
                "PyObjCTools": fake_pyobjc,
                "PyObjCTools.AppHelper": fake_app_helper,
                "webview": fake_webview_pkg,
                "webview.platforms": fake_webview_platforms,
                "webview.platforms.cocoa": fake_cocoa,
            },
        ):
            ok = desktop_macos.patch_macos_pywebview_no_cache()
            self.assertTrue(ok)
            self.assertEqual(shared_cache.mem_cap, 0)
            self.assertEqual(shared_cache.disk_cap, 0)
            self.assertTrue(shared_cache.cleared)
            self.assertTrue(FakeBrowserView._zhiling_nocache_patched)

            bv = FakeBrowserView()
            bv.load_url("http://127.0.0.1:8000/?shell=desktop")
            self.assertEqual(len(loaded_requests), 1)
            self.assertEqual(loaded_requests[0][2], 1)
            self.assertEqual(loaded_external, [])

            bv.load_url("https://example.com/docs")
            self.assertEqual(loaded_external, ["https://example.com/docs"])

    def test_single_instance_guard_replaces_stale_version_holder(self):
        import os
        import backend.desktop_shell as desktop_shell

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            guard_old = desktop_shell.SingleInstanceGuard(
                data_dir, enabled=True, app_version="0.1.14", dist_fingerprint="oldfp"
            )
            try:
                self.assertTrue(guard_old.try_acquire())
                guard_old.write_runtime_info(18999)

                # Same version + same fingerprint keeps normal single-instance behavior
                guard_same = desktop_shell.SingleInstanceGuard(
                    data_dir, enabled=True, app_version="0.1.14", dist_fingerprint="oldfp"
                )
                self.assertFalse(guard_same._is_stale_instance(guard_same._read_runtime_info() or {}))

                # Legacy .desktop-instance.json without version/dist_fingerprint is treated as stale
                info_no_ver = {"pid": 999999, "port": 18999, "token": "legacy"}
                guard_new = desktop_shell.SingleInstanceGuard(
                    data_dir, enabled=True, app_version="0.1.19", dist_fingerprint="newfp"
                )
                self.assertTrue(guard_new._is_stale_instance(info_no_ver))
                self.assertTrue(guard_new._is_stale_instance(guard_new._read_runtime_info() or {}))

                killed_pids = []

                def fake_terminate(pid):
                    killed_pids.append(pid)
                    guard_old.release()
                    return guard_new.try_acquire()

                try:
                    with patch.object(guard_new, "_terminate_stale_holder", side_effect=fake_terminate):
                        res = guard_new.acquire_or_activate(wait_timeout_s=2.0)
                    self.assertEqual(res, "acquired")
                    self.assertEqual(killed_pids, [os.getpid()])
                finally:
                    guard_new.release()
            finally:
                guard_old.release()

    def test_desktop_runtime_endpoint_returns_no_store_and_version(self):
        import sys
        from fastapi.testclient import TestClient
        from backend.app.main import create_app
        from backend.app.version import APP_VERSION

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist = root / "dist"
            dist.mkdir(parents=True)
            (dist / "index.html").write_text("<html><body>runtime-test</body></html>", encoding="utf-8")
            app = create_app(data_dir=root / "data", dist_dir=dist, enable_os_hotkeys=False, serve_dist=True)
            with TestClient(app, base_url="http://localhost") as client:
                resp = client.get("/api/v1/desktop/runtime")
                self.assertEqual(resp.status_code, 200)
                self.assertIn("no-store", resp.headers.get("cache-control", ""))
                self.assertEqual(resp.headers.get("pragma"), "no-cache")
                self.assertEqual(resp.headers.get("expires"), "0")
                data = resp.json()["data"]
                self.assertEqual(data["appVersion"], APP_VERSION)
                self.assertEqual(len(data["distFingerprint"]), 10)
                self.assertEqual(data["platform"], sys.platform)

    def test_builtin_asr_runtime_single_slot_and_idle_unload(self):
        import sys
        import time
        import types
        from backend.app.services.builtin_asr import BuiltinAsrRuntime

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = BuiltinAsrRuntime(root, verify_sha256=False, idle_unload_seconds=0.08)
            runtime.model_dir.mkdir(parents=True)
            runtime.model_path.write_bytes(b"onnx")
            runtime.tokens_path.write_text("a 1\n", encoding="utf-8")
            runtime.ready_marker.write_text("ok", encoding="utf-8")

            created = []

            def fake_from_sense_voice(**kwargs):
                obj = {"lang": kwargs.get("language"), "seq": len(created) + 1}
                created.append(obj)
                return obj

            fake_sherpa = types.SimpleNamespace(
                OfflineRecognizer=types.SimpleNamespace(from_sense_voice=fake_from_sense_voice)
            )
            with (
                patch.dict(sys.modules, {"sherpa_onnx": fake_sherpa}),
                patch("backend.app.services.builtin_asr._sherpa_available", return_value=True),
            ):
                rec_zh = runtime.get_recognizer("zh")
                self.assertEqual(rec_zh["lang"], "zh")
                self.assertEqual(list(runtime._recognizers.keys()), ["zh"])

                # Switching language evicts previous recognizer instead of stacking two 500MB models
                rec_en = runtime.get_recognizer("en")
                self.assertEqual(rec_en["lang"], "en")
                self.assertEqual(list(runtime._recognizers.keys()), ["en"])
                self.assertEqual(len(created), 2)

                # Wait past idle_unload_seconds -> recognizer automatically unloaded
                deadline = time.monotonic() + 1.5
                while runtime._recognizers and time.monotonic() < deadline:
                    time.sleep(0.03)
                self.assertEqual(runtime._recognizers, {})
                self.assertEqual(runtime.unload(), 0)

    def test_windows_maximize_state_sync_and_morph_button(self):
        repo_root = Path(__file__).resolve().parents[2]
        shell_src = (repo_root / "backend" / "desktop_shell.py").read_text(encoding="utf-8")
        app_src = (repo_root / "src" / "App.tsx").read_text(encoding="utf-8")
        controls_src = (
            repo_root / "src" / "components" / "ui" / "WindowControls.tsx"
        ).read_text(encoding="utf-8")
        css_src = (repo_root / "src" / "styles" / "index.css").read_text(encoding="utf-8")

        for token in (
            "0x0005",
            "_MAIN_MAXIMIZED_CALLBACKS",
            "notify_main_maximized",
            "sync_main_maximized_from_native",
            "live = bool(_u32.IsZoomed(h_wnd))",
        ):
            self.assertIn(token, shell_src)

        self.assertIn("window.addEventListener('resize', onResize)", app_src)
        self.assertIn("bridge?.is_window_maximized", app_src)

        for token in ("data-maximized=", "win-max-icon-back", "win-max-icon-front"):
            self.assertIn(token, controls_src)
        self.assertIn(".win-max-icon-front", css_src)
        self.assertIn(".win-max-icon-back", css_src)


if __name__ == "__main__":
    unittest.main()
