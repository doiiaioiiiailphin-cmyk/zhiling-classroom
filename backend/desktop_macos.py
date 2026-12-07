"""macOS 原生桌面宿主适配层（Cocoa / AppKit / WKWebView）。

仅在 `sys.platform == "darwin"` 时被 `desktop_shell.py` 调用，实现：
1. 无边框真透明四角与 16px 抗锯齿圆角（`NSWindow.setOpaque_(False)` + `clearColor` + `WKWebView drawsBackground=False`）；
2. `WKUIDelegate` 转发代理：自动放行本地 `127.0.0.1` / `localhost` 麦克风采集权限，彻底消除每次录音重复弹窗；
3. 原生 Cocoa 菜单栏（`知聆课堂`、`编辑`、`窗口`），让 `⌘C / ⌘V / ⌘X / ⌘A / ⌘Z / ⇧⌘Z / ⌘M / ⌘W / ⌘Q` 在 `WKWebView` 中全量生效；
4. `NSWindowDidDeminiaturizeNotification` 监听：从 Dock 还原窗口时自动通知前端解除最小化隐藏态；
5. 置顶透明字幕小窗的全空间与全屏悬浮覆盖（`NSFloatingWindowLevel` + `CanJoinAllSpaces | FullScreenAuxiliary`）；
6. 120Hz 原生丝滑拖拽（`performWindowDragWithEvent_` + 鼠标追踪兜底）与 8 方向边缘缩放；
7. 屏幕顶部中央原生不抢焦点置顶警示浮窗（`NSPanel` at `NSScreenSaverWindowLevel`），外力导致录音中断时在全屏网课之上清晰提醒；
8. 标准 macOS 数据目录 `~/Library/Application Support/ZhilingClassroom`。
"""
from __future__ import annotations

import logging
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Callable

logger = logging.getLogger(__name__)

# 强引用池：防止 Objective-C weak delegate / notification observer / active panel / App Nap activity 被 Python GC 提前回收
_RETAINED_OBJECTS: list[object] = []
_ACTIVE_ALERT_PANEL: dict[str, object] = {}
_ACTIVITY_TOKEN: object | None = None
_MENU_INSTALLED = False


def prevent_macos_app_nap() -> bool:
    """禁用 macOS App Nap、自动终止与空闲系统休眠，防止后台持续录音 30-60 分钟时被系统冻结或静默关闭。"""
    global _ACTIVITY_TOKEN
    if _ACTIVITY_TOKEN is not None:
        return True
    try:
        import Foundation  # type: ignore

        proc_info = Foundation.NSProcessInfo.processInfo()
        try:
            proc_info.disableAutomaticTermination_("ZhilingClassroom active audio capture")
        except Exception:
            pass
        try:
            proc_info.disableSuddenTermination()
        except Exception:
            pass

        # NSActivityIdleSystemSleepDisabled (1 << 20)
        # | NSActivitySuddenTerminationDisabled (1 << 14)
        # | NSActivityAutomaticTerminationDisabled (1 << 15)
        # | NSActivityUserInitiated (0x00FFFFFF | 1 << 20)
        options = (
            getattr(Foundation, "NSActivityUserInitiated", 0x00FFFFFF)
            | getattr(Foundation, "NSActivityIdleSystemSleepDisabled", 1 << 20)
            | getattr(Foundation, "NSActivitySuddenTerminationDisabled", 1 << 14)
            | getattr(Foundation, "NSActivityAutomaticTerminationDisabled", 1 << 15)
        )
        token = proc_info.beginActivityWithOptions_reason_(
            options, "ZhilingClassroom live classroom recording and transcription"
        )
        _ACTIVITY_TOKEN = token
        if token is not None:
            _RETAINED_OBJECTS.append(token)
        return True
    except Exception as exc:
        logger.warning("Failed to acquire macOS App Nap prevention activity: %s", exc)
        return False


def resolve_macos_app_home() -> Path:
    home = Path.home() / "Library" / "Application Support" / "ZhilingClassroom"
    home.mkdir(parents=True, exist_ok=True)
    return home


def show_macos_error_dialog(message: str) -> None:
    safe_msg = message.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    try:
        subprocess.run(
            [
                "osascript",
                "-e",
                f'display dialog "{safe_msg}" with title "知聆课堂启动异常" buttons {{"好"}} default button "好" with icon stop',
            ],
            check=False,
            timeout=10,
        )
    except Exception:
        pass


def _run_on_main_thread(fn: Callable[[], object], *, wait: bool = True) -> object:
    try:
        from PyObjCTools import AppHelper  # type: ignore
    except ImportError:
        return fn()

    if threading.current_thread() is threading.main_thread():
        return fn()

    if not wait:
        AppHelper.callAfter(fn)
        return None

    done = threading.Event()
    result: dict[str, object] = {"value": None, "error": None}

    def _wrapped() -> None:
        try:
            result["value"] = fn()
        except Exception as exc:
            result["error"] = exc
        finally:
            done.set()

    AppHelper.callAfter(_wrapped)
    done.wait(timeout=3.0)
    if result["error"] is not None:
        raise result["error"]  # type: ignore[misc]
    return result["value"]


def _get_ns_window(win_obj):
    if win_obj is None:
        return None
    return getattr(win_obj, "native", None)


def _is_wkwebview(view) -> bool:
    """Detect WKWebView instances including pywebview Cocoa's WebKitHost subclass."""
    if view is None:
        return False
    cls_name = type(view).__name__
    if "WKWebView" in cls_name or "WebKitHost" in cls_name:
        return True
    try:
        import WebKit  # type: ignore

        wk_cls = getattr(WebKit, "WKWebView", None)
        if wk_cls is not None:
            if isinstance(view, wk_cls):
                return True
            if hasattr(view, "isKindOfClass_") and bool(view.isKindOfClass_(wk_cls)):
                return True
    except Exception:
        pass
    return False


def _find_wkwebviews(ns_window) -> list[object]:
    found: list[object] = []
    try:
        content_view = ns_window.contentView()
        if content_view is None:
            return found
        queue = [content_view]
        while queue:
            view = queue.pop(0)
            if _is_wkwebview(view):
                found.append(view)
            try:
                for sub in list(view.subviews() or []):
                    queue.append(sub)
            except Exception:
                pass
    except Exception:
        pass
    return found


def purge_macos_disk_caches(
    bundle_id: str = "com.zhiling.classroom.desktop",
    *,
    home_dir: Path | None = None,
) -> list[str]:
    """清理 macOS Caches / HTTPStorages 及所有 WKWebView NetworkCache 目录，保留 LocalStorage / IndexedDB / Cookies。"""
    base = Path(home_dir) if home_dir is not None else Path.home()
    targets: list[Path] = [
        base / "Library" / "Caches" / bundle_id,
        base / "Library" / "HTTPStorages" / bundle_id,
    ]
    website_data = base / "Library" / "WebKit" / bundle_id / "WebsiteData"
    if website_data.is_dir():
        try:
            for item in website_data.rglob("NetworkCache"):
                if item.is_dir():
                    targets.append(item)
        except OSError:
            pass

    removed: list[str] = []
    seen: set[Path] = set()
    for target in targets:
        resolved = target.resolve() if target.exists() else target
        if resolved in seen or not target.exists():
            continue
        seen.add(resolved)
        shutil.rmtree(target, ignore_errors=True)
        removed.append(str(target))
    return removed


def patch_macos_pywebview_no_cache() -> bool:
    """禁用 NSURLCache 持久化缓存，并为本地 127.0.0.1/localhost 加载强制忽略本地 HTTP 缓存。"""
    try:
        import Foundation  # type: ignore

        try:
            cache = Foundation.NSURLCache.sharedURLCache()
            if cache is not None:
                cache.setMemoryCapacity_(0)
                cache.setDiskCapacity_(0)
                cache.removeAllCachedResponses()
        except Exception:
            pass

        from PyObjCTools import AppHelper  # type: ignore
        import webview.platforms.cocoa as _cocoa  # type: ignore

        browser_view_cls = getattr(_cocoa, "BrowserView", None)
        if browser_view_cls is None:
            return False
        if getattr(browser_view_cls, "_zhiling_nocache_patched", False):
            return True

        orig_load_url = browser_view_cls.load_url
        reload_policy = int(getattr(Foundation, "NSURLRequestReloadIgnoringLocalCacheData", 1))

        def _zhiling_load_url(self, url):
            url_str = str(url or "")
            if url_str.startswith(("http://127.0.0.1", "http://localhost")):
                def _load(target_url):
                    page_url = Foundation.NSURL.URLWithString_(browser_view_cls.quote(target_url))
                    req = Foundation.NSURLRequest.requestWithURL_cachePolicy_timeoutInterval_(
                        page_url,
                        reload_policy,
                        60.0,
                    )
                    self.webview.loadRequest_(req)

                self.url = url
                AppHelper.callAfter(_load, url)
                return None
            return orig_load_url(self, url)

        browser_view_cls.load_url = _zhiling_load_url
        browser_view_cls._zhiling_nocache_patched = True
        return True
    except Exception as exc:
        logger.warning("Failed to patch macOS pywebview no-cache loader: %s", exc)
        return False


def ensure_macos_main_menu() -> bool:
    """安装完整原生 Cocoa 菜单栏，使 ⌘C/⌘V/⌘X/⌘A/⌘Z/⇧⌘Z/⌘M/⌘W/⌘Q 在 WKWebView 中原生可用。"""
    global _MENU_INSTALLED
    if _MENU_INSTALLED:
        return True
    try:
        import AppKit  # type: ignore

        app = AppKit.NSApp
        if app is None:
            return False

        main_menu = app.mainMenu()
        if main_menu is None:
            main_menu = AppKit.NSMenu.alloc().initWithTitle_("MainMenu")
            app.setMainMenu_(main_menu)

        existing_titles = {
            str(main_menu.itemAtIndex_(i).title() or "")
            for i in range(main_menu.numberOfItems())
        }

        # 1. 应用菜单（⌘H / ⌘Q）
        if main_menu.numberOfItems() == 0:
            app_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("知聆课堂", None, "")
            app_submenu = AppKit.NSMenu.alloc().initWithTitle_("知聆课堂")
            app_submenu.addItemWithTitle_action_keyEquivalent_("隐藏知聆课堂", "hide:", "h")
            hide_others = app_submenu.addItemWithTitle_action_keyEquivalent_(
                "隐藏其他", "hideOtherApplications:", "h"
            )
            hide_others.setKeyEquivalentModifierMask_(
                AppKit.NSEventModifierFlagCommand | AppKit.NSEventModifierFlagOption
            )
            app_submenu.addItemWithTitle_action_keyEquivalent_("全部显示", "unhideAllApplications:", "")
            app_submenu.addItem_(AppKit.NSMenuItem.separatorItem())
            app_submenu.addItemWithTitle_action_keyEquivalent_("退出知聆课堂", "terminate:", "q")
            app_item.setSubmenu_(app_submenu)
            main_menu.addItem_(app_item)

        # 2. 编辑菜单（⌘Z / ⇧⌘Z / ⌘X / ⌘C / ⌘V / ⌘A）
        if "Edit" not in existing_titles and "编辑" not in existing_titles:
            edit_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("编辑", None, "")
            edit_menu = AppKit.NSMenu.alloc().initWithTitle_("编辑")
            edit_menu.addItemWithTitle_action_keyEquivalent_("撤销", "undo:", "z")
            redo = edit_menu.addItemWithTitle_action_keyEquivalent_("重做", "redo:", "Z")
            redo.setKeyEquivalentModifierMask_(
                AppKit.NSEventModifierFlagCommand | AppKit.NSEventModifierFlagShift
            )
            edit_menu.addItem_(AppKit.NSMenuItem.separatorItem())
            edit_menu.addItemWithTitle_action_keyEquivalent_("剪切", "cut:", "x")
            edit_menu.addItemWithTitle_action_keyEquivalent_("拷贝", "copy:", "c")
            edit_menu.addItemWithTitle_action_keyEquivalent_("粘贴", "paste:", "v")
            edit_menu.addItemWithTitle_action_keyEquivalent_("全选", "selectAll:", "a")
            edit_item.setSubmenu_(edit_menu)
            main_menu.addItem_(edit_item)

        # 3. 窗口菜单（⌘M / ⌘W）
        if "Window" not in existing_titles and "窗口" not in existing_titles:
            win_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("窗口", None, "")
            win_menu = AppKit.NSMenu.alloc().initWithTitle_("窗口")
            win_menu.addItemWithTitle_action_keyEquivalent_("最小化", "performMiniaturize:", "m")
            win_menu.addItemWithTitle_action_keyEquivalent_("关闭窗口", "performClose:", "w")
            win_item.setSubmenu_(win_menu)
            main_menu.addItem_(win_item)

        _MENU_INSTALLED = True
        return True
    except Exception as exc:
        logger.warning("Failed to install macOS main menu: %s", exc)
        return False


_UI_DELEGATE_PROXY_CLS = None


def _get_ui_delegate_proxy_class():
    global _UI_DELEGATE_PROXY_CLS
    if _UI_DELEGATE_PROXY_CLS is not None:
        return _UI_DELEGATE_PROXY_CLS
    import Foundation  # type: ignore
    import WebKit  # noqa: F401  # 确保 WebKit 协议元数据加载进 PyObjC
    import objc  # type: ignore

    try:
        protocols = [objc.protocolNamed("WKUIDelegate")]
    except Exception:
        protocols = []

    class _ZhilingWKUIDelegateProxy(Foundation.NSObject, protocols=protocols):  # type: ignore[misc]
        def initWithTarget_(self, target):
            self = objc.super(_ZhilingWKUIDelegateProxy, self).init()
            if self is None:
                return None
            self._target = target
            return self

        def webView_requestMediaCapturePermissionForOrigin_initiatedByFrame_type_decisionHandler_(
            self, webView, origin, frame, mediaType, decisionHandler
        ):
            # WKPermissionDecisionPrompt = 0, WKPermissionDecisionGrant = 1, WKPermissionDecisionDeny = 2
            host = ""
            try:
                host = str(origin.host() or "").lower()
            except Exception:
                host = ""
            if host in ("127.0.0.1", "localhost", "::1"):
                decisionHandler(1)
            else:
                decisionHandler(0)

        def respondsToSelector_(self, sel):
            if sel in (
                b"webView:requestMediaCapturePermissionForOrigin:initiatedByFrame:type:decisionHandler:",
                "webView:requestMediaCapturePermissionForOrigin:initiatedByFrame:type:decisionHandler:",
            ):
                return True
            if objc.super(_ZhilingWKUIDelegateProxy, self).respondsToSelector_(sel):
                return True
            target = getattr(self, "_target", None)
            if target is not None and target.respondsToSelector_(sel):
                return True
            return False

        def forwardingTargetForSelector_(self, sel):
            target = getattr(self, "_target", None)
            if target is not None and target.respondsToSelector_(sel):
                return target
            return None

    _UI_DELEGATE_PROXY_CLS = _ZhilingWKUIDelegateProxy
    return _UI_DELEGATE_PROXY_CLS


def _install_wkwebview_permission_grant(wk_view) -> bool:
    """为 WKWebView 挂载媒体权限自动放行代理，避免每次 getUserMedia 重复弹 WebKit 权限确认框。"""
    try:
        current = wk_view.UIDelegate()
        if current is not None and type(current).__name__ == "_ZhilingWKUIDelegateProxy":
            return True
        proxy_cls = _get_ui_delegate_proxy_class()
        proxy = proxy_cls.alloc().initWithTarget_(current)
        if proxy is None:
            return False
        wk_view.setUIDelegate_(proxy)
        _RETAINED_OBJECTS.append(proxy)
        if current is not None:
            _RETAINED_OBJECTS.append(current)
        return True
    except Exception as exc:
        logger.warning("Failed to install WKUIDelegate media permission proxy: %s", exc)
        return False


_NAV_DELEGATE_PROXY_CLS = None


def _install_wkwebview_crash_recovery(wk_view) -> bool:
    """挂载 WKNavigationDelegate 转发代理：当 macOS 内存压力回收 WebContent 渲染进程时自动重载页面而非白屏或退出。"""
    global _NAV_DELEGATE_PROXY_CLS
    try:
        import Foundation  # type: ignore
        import WebKit  # noqa: F401
        import objc  # type: ignore

        current = wk_view.navigationDelegate()
        if current is not None and type(current).__name__ == "_ZhilingWKNavigationDelegateProxy":
            return True

        if _NAV_DELEGATE_PROXY_CLS is None:
            try:
                protocols = [objc.protocolNamed("WKNavigationDelegate")]
            except Exception:
                protocols = []

            class _ZhilingWKNavigationDelegateProxy(Foundation.NSObject, protocols=protocols):  # type: ignore[misc]
                def initWithTarget_(self, target):
                    self = objc.super(_ZhilingWKNavigationDelegateProxy, self).init()
                    if self is None:
                        return None
                    self._target = target
                    return self

                def webViewWebContentProcessDidTerminate_(self, webView):
                    logger.warning("macOS WKWebView WebContent process terminated under memory pressure; reloading")
                    try:
                        webView.reload()
                    except Exception as exc:
                        logger.warning("WKWebView reload after termination failed: %s", exc)

                def respondsToSelector_(self, sel):
                    if sel in (
                        b"webViewWebContentProcessDidTerminate:",
                        "webViewWebContentProcessDidTerminate:",
                    ):
                        return True
                    if objc.super(_ZhilingWKNavigationDelegateProxy, self).respondsToSelector_(sel):
                        return True
                    target = getattr(self, "_target", None)
                    if target is not None and target.respondsToSelector_(sel):
                        return True
                    return False

                def forwardingTargetForSelector_(self, sel):
                    target = getattr(self, "_target", None)
                    if target is not None and target.respondsToSelector_(sel):
                        return target
                    return None

            _NAV_DELEGATE_PROXY_CLS = _ZhilingWKNavigationDelegateProxy

        proxy = _NAV_DELEGATE_PROXY_CLS.alloc().initWithTarget_(current)
        if proxy is None:
            return False
        wk_view.setNavigationDelegate_(proxy)
        _RETAINED_OBJECTS.append(proxy)
        if current is not None:
            _RETAINED_OBJECTS.append(current)
        return True
    except Exception as exc:
        logger.warning("Failed to install WKNavigationDelegate crash recovery proxy: %s", exc)
        return False


def _hide_standard_window_buttons(ns_win) -> None:
    """隐藏 AppKit 原生红黄绿三点（退出原生全屏时系统会自动恢复显示，需同步再次隐藏）。"""
    try:
        import AppKit  # type: ignore

        for btn_id in (
            AppKit.NSWindowCloseButton,
            AppKit.NSWindowMiniaturizeButton,
            AppKit.NSWindowZoomButton,
        ):
            btn = ns_win.standardWindowButton_(btn_id)
            if btn is not None:
                btn.setHidden_(True)
    except Exception:
        pass


def _purge_macos_http_caches(wk_views: list[object]) -> bool:
    """清理 NSURLCache 与 WKWebView HTTP 磁盘/内存缓存，保留 LocalStorage / IndexedDB / Cookie。"""
    purged = False
    try:
        import Foundation  # type: ignore

        cache = Foundation.NSURLCache.sharedURLCache()
        if cache is not None:
            try:
                cache.setMemoryCapacity_(0)
                cache.setDiskCapacity_(0)
            except Exception:
                pass
            cache.removeAllCachedResponses()
            purged = True
    except Exception:
        pass
    try:
        import Foundation  # type: ignore
        import WebKit  # type: ignore

        cache_types = set()
        for attr in (
            "WKWebsiteDataTypeDiskCache",
            "WKWebsiteDataTypeMemoryCache",
            "WKWebsiteDataTypeFetchCache",
            "WKWebsiteDataTypeOfflineWebApplicationCache",
        ):
            val = getattr(WebKit, attr, None)
            if val is not None:
                cache_types.add(val)
        if not cache_types:
            return purged
        ns_types = Foundation.NSSet.setWithArray_(list(cache_types))
        epoch = Foundation.NSDate.dateWithTimeIntervalSince1970_(0)
        stores = []
        default_store = WebKit.WKWebsiteDataStore.defaultDataStore()
        if default_store is not None:
            stores.append(default_store)
        for wv in wk_views:
            try:
                cfg = wv.configuration()
                ds = cfg.websiteDataStore() if cfg is not None else None
                if ds is not None and ds not in stores:
                    stores.append(ds)
            except Exception:
                pass
        for store in stores:
            try:
                store.removeDataOfTypes_modifiedSince_completionHandler_(
                    ns_types, epoch, lambda: None
                )
                purged = True
            except Exception:
                pass
    except Exception:
        pass
    return purged


_RESTORE_OBSERVER_CLS = None


def _install_window_lifecycle_observer(
    ns_win,
    *,
    is_main: bool = True,
    on_restored: Callable[[], None] | None = None,
    on_fullscreen_change: Callable[[bool], None] | None = None,
) -> bool:
    """监听 Dock 还原与原生全屏切换事件，保证原生 macOS 动效与前端状态完全同步。"""
    global _RESTORE_OBSERVER_CLS
    try:
        import AppKit  # type: ignore
        import Foundation  # type: ignore
        import objc  # type: ignore

        if _RESTORE_OBSERVER_CLS is None:
            class _ZhilingWindowObserver(Foundation.NSObject):
                def initWithCallbacks_(self, callbacks):
                    self = objc.super(_ZhilingWindowObserver, self).init()
                    if self is None:
                        return None
                    self._callbacks = callbacks
                    return self

                def handleRestored_(self, notif):
                    if self._callbacks.get("hide_std_buttons"):
                        try:
                            _hide_standard_window_buttons(notif.object())
                        except Exception:
                            pass
                    cb = self._callbacks.get("restored")
                    if cb is not None:
                        threading.Thread(target=cb, daemon=True).start()

                def handleEnterFullScreen_(self, notif):
                    if self._callbacks.get("hide_std_buttons"):
                        try:
                            _hide_standard_window_buttons(notif.object())
                        except Exception:
                            pass
                    cb = self._callbacks.get("fullscreen")
                    if cb is not None:
                        threading.Thread(target=cb, args=(True,), daemon=True).start()

                def handleExitFullScreen_(self, notif):
                    if self._callbacks.get("hide_std_buttons"):
                        try:
                            _hide_standard_window_buttons(notif.object())
                        except Exception:
                            pass
                    cb = self._callbacks.get("fullscreen")
                    if cb is not None:
                        threading.Thread(target=cb, args=(False,), daemon=True).start()

            _RESTORE_OBSERVER_CLS = _ZhilingWindowObserver

        observer = _RESTORE_OBSERVER_CLS.alloc().initWithCallbacks_(
            {
                "restored": on_restored,
                "fullscreen": on_fullscreen_change,
                "hide_std_buttons": is_main,
            }
        )
        center = Foundation.NSNotificationCenter.defaultCenter()
        if on_restored is not None:
            center.addObserver_selector_name_object_(
                observer, "handleRestored:", AppKit.NSWindowDidDeminiaturizeNotification, ns_win
            )
            center.addObserver_selector_name_object_(
                observer, "handleRestored:", AppKit.NSWindowDidBecomeKeyNotification, ns_win
            )
        if on_fullscreen_change is not None:
            center.addObserver_selector_name_object_(
                observer, "handleEnterFullScreen:", AppKit.NSWindowWillEnterFullScreenNotification, ns_win
            )
            center.addObserver_selector_name_object_(
                observer, "handleExitFullScreen:", AppKit.NSWindowDidExitFullScreenNotification, ns_win
            )
        _RETAINED_OBJECTS.append(observer)
        return True
    except Exception as exc:
        logger.warning("Failed to install macOS window lifecycle observer: %s", exc)
        return False


def configure_macos_window(
    win_obj,
    *,
    is_main: bool,
    is_self_test: bool = False,
    on_restored: Callable[[], None] | None = None,
    on_fullscreen_change: Callable[[bool], None] | None = None,
) -> dict[str, object]:
    """在 Cocoa 主线程配置原生透明圆角全内容窗口、原生 Dock/全屏/关闭动效、防 App Nap 与媒体权限免重复弹窗。"""
    diag: dict[str, object] = {"configured": False, "alphaComposited": False}
    ns_win = _get_ns_window(win_obj)
    if ns_win is None:
        return diag

    def _apply() -> None:
        import AppKit  # type: ignore

        if is_main:
            diag["menuInstalled"] = ensure_macos_main_menu()
            diag["appNapDisabled"] = prevent_macos_app_nap()

            # 采用标准无边框全内容窗口样式掩码（与 VS Code / Electron / 飞书 macOS 一致），
            # 使原生 Dock 神奇/缩放最小化、原生全屏 Space 过渡、以及原生窗口关闭动效全部 100% 生效
            style = (
                AppKit.NSWindowStyleMaskTitled
                | AppKit.NSWindowStyleMaskClosable
                | AppKit.NSWindowStyleMaskMiniaturizable
                | AppKit.NSWindowStyleMaskResizable
                | AppKit.NSWindowStyleMaskFullSizeContentView
            )
            ns_win.setStyleMask_(style)
            ns_win.setTitlebarAppearsTransparent_(True)
            ns_win.setTitleVisibility_(AppKit.NSWindowTitleHidden)
            if hasattr(ns_win, "setTitlebarSeparatorStyle_"):
                try:
                    ns_win.setTitlebarSeparatorStyle_(0)  # NSTitlebarSeparatorStyleNone
                except Exception:
                    pass
            _hide_standard_window_buttons(ns_win)
            ns_win.setAnimationBehavior_(AppKit.NSWindowAnimationBehaviorDocumentWindow)
            ns_win.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorFullScreenPrimary)
        else:
            # 悬浮字幕小窗同样支持原生最小化与渐隐关闭动画
            mini_style = (
                AppKit.NSWindowStyleMaskBorderless
                | AppKit.NSWindowStyleMaskMiniaturizable
                | AppKit.NSWindowStyleMaskResizable
            )
            try:
                ns_win.setStyleMask_(mini_style)
            except Exception:
                pass
            ns_win.setAnimationBehavior_(AppKit.NSWindowAnimationBehaviorUtilityWindow)
            ns_win.setLevel_(AppKit.NSFloatingWindowLevel)
            behavior = (
                AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
            )
            ns_win.setCollectionBehavior_(behavior)

        ns_win.setOpaque_(False)
        ns_win.setBackgroundColor_(AppKit.NSColor.clearColor())
        ns_win.setHasShadow_(is_main)
        ns_win.setMovableByWindowBackground_(False)

        wk_views = _find_wkwebviews(ns_win)
        wk_transparent = False
        wk_perm_ok = False
        wk_recovery_ok = False
        for wv in wk_views:
            try:
                wv.setValue_forKey_(False, "drawsBackground")
                wk_transparent = True
            except Exception:
                pass
            if _install_wkwebview_permission_grant(wv):
                wk_perm_ok = True
            if _install_wkwebview_crash_recovery(wv):
                wk_recovery_ok = True

        if is_main:
            diag["httpCachePurged"] = _purge_macos_http_caches(wk_views)

        if on_restored is not None or on_fullscreen_change is not None:
            diag["restoreObserver"] = _install_window_lifecycle_observer(
                ns_win,
                is_main=is_main,
                on_restored=on_restored,
                on_fullscreen_change=on_fullscreen_change,
            )

        diag["alphaComposited"] = True
        diag["wkTransparent"] = wk_transparent
        diag["wkMediaPermissionGranted"] = wk_perm_ok
        diag["wkCrashRecoveryInstalled"] = wk_recovery_ok
        diag["configured"] = True

        if not is_self_test:
            _activate_macos_app_and_window(AppKit, ns_win)

    try:
        _run_on_main_thread(_apply, wait=True)
    except Exception as exc:
        diag["error"] = str(exc)
    return diag


def _activate_macos_app_and_window(AppKit, ns_win) -> None:
    """Bring the desktop app and window forward on modern and older macOS."""
    try:
        policy = getattr(AppKit, "NSApplicationActivationPolicyRegular", 0)
        if AppKit.NSApp is not None and hasattr(AppKit.NSApp, "setActivationPolicy_"):
            AppKit.NSApp.setActivationPolicy_(policy)
    except Exception:
        pass
    try:
        if ns_win is not None:
            if ns_win.isMiniaturized():
                ns_win.deminiaturize_(None)
            ns_win.makeKeyAndOrderFront_(None)
            if hasattr(ns_win, "orderFrontRegardless"):
                ns_win.orderFrontRegardless()
    except Exception:
        pass
    if AppKit.NSApp is None:
        return
    try:
        if hasattr(AppKit.NSApp, "activate"):
            AppKit.NSApp.activate()
    except Exception:
        pass
    try:
        running_app = AppKit.NSRunningApplication.currentApplication()
        all_windows = getattr(AppKit, "NSApplicationActivateAllWindows", 1 << 0)
        ignoring_others = getattr(AppKit, "NSApplicationActivateIgnoringOtherApps", 1 << 1)
        if running_app is not None and hasattr(running_app, "activateWithOptions_"):
            running_app.activateWithOptions_(all_windows | ignoring_others)
    except Exception:
        pass
    try:
        AppKit.NSApp.activateIgnoringOtherApps_(True)
    except Exception:
        pass


def focus_macos_window(win_obj) -> None:
    ns_win = _get_ns_window(win_obj)
    if ns_win is None:
        return

    def _focus() -> None:
        import AppKit  # type: ignore

        _activate_macos_app_and_window(AppKit, ns_win)

    try:
        _run_on_main_thread(_focus, wait=False)
    except Exception:
        pass


def hide_macos_window_immediate(win_obj) -> None:
    """Immediately order-out a macOS NSWindow without waiting for teardown."""
    ns_win = _get_ns_window(win_obj)
    if ns_win is None:
        return

    def _hide() -> None:
        try:
            ns_win.orderOut_(None)
        except Exception:
            pass

    try:
        _run_on_main_thread(_hide, wait=False)
    except Exception:
        pass


def terminate_macos_app() -> None:
    """Ask AppKit to terminate cleanly on the Cocoa main thread."""
    def _terminate() -> None:
        import AppKit  # type: ignore

        try:
            if AppKit.NSApp is not None:
                AppKit.NSApp.terminate_(None)
        except Exception:
            pass

    try:
        _run_on_main_thread(_terminate, wait=False)
    except Exception:
        pass


def minimize_macos_window(win_obj) -> bool:
    """触发 macOS 原生 Dock 神奇效果 / 缩放最小化动画。"""
    ns_win = _get_ns_window(win_obj)
    if ns_win is None:
        return False

    def _minimize() -> bool:
        import AppKit  # type: ignore

        # 若当前处于全屏 Space，先退出全屏再最小化，避免 AppKit 忽略 miniaturize_
        if bool(ns_win.styleMask() & AppKit.NSWindowStyleMaskFullScreen):
            ns_win.toggleFullScreen_(None)
            return True
        ns_win.miniaturize_(None)
        return True

    try:
        return bool(_run_on_main_thread(_minimize, wait=False) or True)
    except Exception:
        return False


def close_macos_window(
    win_obj,
    *,
    destroy_after: Callable[[], None] | None = None,
    use_order_out: bool = False,
) -> bool:
    """使用 macOS 原生 WindowServer 关闭动画平滑收起窗口，再安全释放底层对象。"""
    ns_win = _get_ns_window(win_obj)
    if ns_win is None:
        if destroy_after is not None:
            destroy_after()
        return False

    def _close() -> None:
        try:
            if use_order_out:
                ns_win.orderOut_(None)
            else:
                ns_win.close()
        except Exception:
            try:
                ns_win.orderOut_(None)
            except Exception:
                pass

    try:
        _run_on_main_thread(_close, wait=False)
    except Exception:
        pass

    if destroy_after is not None:
        def _delayed() -> None:
            time.sleep(0.24)
            destroy_after()

        threading.Thread(target=_delayed, name="zhiling-macos-close", daemon=True).start()
    return True


def toggle_macos_fullscreen(win_obj, windows_state: dict[str, object]) -> bool:
    """触发 macOS 原生全屏 Space 丝滑切换动画（点击绿色交通灯）。"""
    ns_win = _get_ns_window(win_obj)
    if ns_win is None:
        return False

    def _toggle() -> bool:
        import AppKit  # type: ignore

        is_fs = bool(ns_win.styleMask() & AppKit.NSWindowStyleMaskFullScreen)
        ns_win.toggleFullScreen_(None)
        next_state = not is_fs
        windows_state["maximized"] = next_state
        return next_state

    try:
        return bool(_run_on_main_thread(_toggle, wait=True))
    except Exception:
        return bool(windows_state.get("maximized"))


def toggle_macos_zoom(win_obj, windows_state: dict[str, object]) -> bool:
    """双击顶栏 / Option+绿点时直接调用 macOS 原生 ns_win.zoom_(None) 缩放动画。"""
    ns_win = _get_ns_window(win_obj)
    if ns_win is None:
        return False

    def _toggle() -> bool:
        import AppKit  # type: ignore

        if bool(ns_win.styleMask() & AppKit.NSWindowStyleMaskFullScreen):
            ns_win.toggleFullScreen_(None)
            windows_state["maximized"] = False
            return False

        ns_win.zoom_(None)
        windows_state["maximized"] = False
        return False

    try:
        return bool(_run_on_main_thread(_toggle, wait=True))
    except Exception:
        return False


def start_macos_drag(win_obj, windows_state: dict[str, object], *, is_main: bool) -> bool:
    """优先调用 AppKit 原生 performWindowDragWithEvent_，若跨线程事件已过期则自动无缝回落 120Hz 坐标追踪。"""
    ns_win = _get_ns_window(win_obj)
    if ns_win is None:
        return False

    token = int(windows_state.get("drag_token", 0)) + 1  # type: ignore[arg-type]
    windows_state["drag_token"] = token

    def _try_native_or_snapshot():
        import AppKit  # type: ignore

        if is_main and bool(ns_win.styleMask() & AppKit.NSWindowStyleMaskFullScreen):
            return ("native", 0.0, 0.0, 0.0, 0.0)

        event = AppKit.NSApp.currentEvent()
        if event is not None and event.type() in (
            AppKit.NSEventTypeLeftMouseDown,
            AppKit.NSEventTypeLeftMouseDragged,
        ):
            ns_win.performWindowDragWithEvent_(event)
            return ("native", 0.0, 0.0, 0.0, 0.0)

        loc = AppKit.NSEvent.mouseLocation()
        fr = ns_win.frame()
        return ("fallback", float(loc.x), float(loc.y), float(fr.origin.x), float(fr.origin.y))

    try:
        outcome = _run_on_main_thread(_try_native_or_snapshot, wait=True)
    except Exception:
        return False

    if not isinstance(outcome, tuple) or outcome[0] == "native":
        return True

    _, start_x, start_y, origin_x, origin_y = outcome

    def _drag_loop() -> None:
        import AppKit  # type: ignore

        last_x, last_y = start_x, start_y
        while windows_state.get("drag_token") == token:
            buttons = int(AppKit.NSEvent.pressedMouseButtons())
            if (buttons & 1) == 0:
                break
            loc = AppKit.NSEvent.mouseLocation()
            cx, cy = float(loc.x), float(loc.y)
            if cx != last_x or cy != last_y:
                nx = origin_x + (cx - start_x)
                ny = origin_y + (cy - start_y)

                def _move(x=nx, y=ny):
                    ns_win.setFrameOrigin_(AppKit.NSMakePoint(x, y))

                _run_on_main_thread(_move, wait=False)
                last_x, last_y = cx, cy
            time.sleep(0.008)

    threading.Thread(target=_drag_loop, name="zhiling-macos-drag", daemon=True).start()
    return True


def start_macos_resize(
    win_obj,
    mode: str,
    windows_state: dict[str, object],
    *,
    min_w: int,
    min_h: int,
) -> bool:
    """使用 Cocoa 坐标系统（原点在左下角）实现八向边缘平滑缩放。"""
    ns_win = _get_ns_window(win_obj)
    if ns_win is None:
        return False

    token = int(windows_state.get("drag_token", 0)) + 1  # type: ignore[arg-type]
    windows_state["drag_token"] = token

    def _capture_start():
        import AppKit  # type: ignore

        loc = AppKit.NSEvent.mouseLocation()
        fr = ns_win.frame()
        return (
            float(loc.x),
            float(loc.y),
            float(fr.origin.x),
            float(fr.origin.y),
            float(fr.size.width),
            float(fr.size.height),
        )

    try:
        start_state = _run_on_main_thread(_capture_start, wait=True)
    except Exception:
        return False
    if not isinstance(start_state, tuple):
        return False
    start_x, start_y, rx, ry, rw, rh = start_state

    def _loop() -> None:
        import AppKit  # type: ignore

        last_x, last_y = start_x, start_y
        while windows_state.get("drag_token") == token:
            buttons = int(AppKit.NSEvent.pressedMouseButtons())
            if (buttons & 1) == 0:
                break
            loc = AppKit.NSEvent.mouseLocation()
            cx, cy = float(loc.x), float(loc.y)
            if cx != last_x or cy != last_y:
                dx = cx - start_x
                dy = cy - start_y  # macOS Y 轴向上为正
                nx, ny, nw, nh = rx, ry, rw, rh
                if "e" in mode:
                    nw = max(float(min_w), rw + dx)
                if "w" in mode:
                    nw = max(float(min_w), rw - dx)
                    nx = rx + (rw - nw)
                if "n" in mode:
                    nh = max(float(min_h), rh + dy)
                if "s" in mode:
                    nh = max(float(min_h), rh - dy)
                    ny = ry + (rh - nh)

                def _apply_frame(x=nx, y=ny, w=nw, h=nh):
                    ns_win.setFrame_display_(AppKit.NSMakeRect(x, y, w, h), True)

                _run_on_main_thread(_apply_frame, wait=False)
                last_x, last_y = cx, cy
            time.sleep(0.008)

    threading.Thread(target=_loop, name="zhiling-macos-resize", daemon=True).start()
    return True


_ALERT_TARGET_CLS = None


def show_macos_topmost_alert(
    title: str,
    message: str,
    *,
    can_resume: bool = True,
    on_resume: Callable[[], None] | None = None,
    on_focus_main: Callable[[], None] | None = None,
) -> bool:
    """在屏幕顶部中央弹出不抢占焦点的原生置顶警示浮窗（可悬浮于全屏网课/PPT 之上）。"""
    global _ALERT_TARGET_CLS

    def _show() -> bool:
        global _ALERT_TARGET_CLS
        import AppKit  # type: ignore
        import Foundation  # type: ignore
        import objc  # type: ignore

        # 若已有旧警示窗，先平稳关闭避免重叠
        old_panel = _ACTIVE_ALERT_PANEL.pop("panel", None)
        if old_panel is not None:
            try:
                old_panel.orderOut_(None)
            except Exception:
                pass

        if _ALERT_TARGET_CLS is None:
            class _ZhilingAlertActionTarget(Foundation.NSObject):
                def initWithCallbacks_(self, callbacks):
                    self = objc.super(_ZhilingAlertActionTarget, self).init()
                    if self is None:
                        return None
                    self._callbacks = callbacks
                    return self

                def onResume_(self, _sender):
                    cb = self._callbacks.get("resume")
                    panel = self._callbacks.get("panel")
                    if panel is not None:
                        panel.orderOut_(None)
                    if cb is not None:
                        threading.Thread(target=cb, daemon=True).start()

                def onOpenMain_(self, _sender):
                    cb = self._callbacks.get("focus")
                    panel = self._callbacks.get("panel")
                    if panel is not None:
                        panel.orderOut_(None)
                    if cb is not None:
                        threading.Thread(target=cb, daemon=True).start()

                def onDismiss_(self, _sender):
                    panel = self._callbacks.get("panel")
                    if panel is not None:
                        panel.orderOut_(None)

            _ALERT_TARGET_CLS = _ZhilingAlertActionTarget

        width, height = 468.0, 142.0
        screen = AppKit.NSScreen.mainScreen()
        if screen is not None:
            vis = screen.visibleFrame()
            x = float(vis.origin.x) + (float(vis.size.width) - width) * 0.5
            y = float(vis.origin.y) + float(vis.size.height) - height - 18.0
        else:
            x, y = 420.0, 720.0

        style = AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel
        panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            AppKit.NSMakeRect(x, y, width, height),
            style,
            AppKit.NSBackingStoreBuffered,
            False,
        )
        panel.setFloatingPanel_(True)
        panel.setBecomesKeyOnlyIfNeeded_(True)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(AppKit.NSColor.clearColor())
        panel.setHasShadow_(True)
        panel.setLevel_(AppKit.NSScreenSaverWindowLevel)
        panel.setCollectionBehavior_(
            AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
            | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
            | AppKit.NSWindowCollectionBehaviorStationary
        )

        card = AppKit.NSView.alloc().initWithFrame_(AppKit.NSMakeRect(0, 0, width, height))
        card.setWantsLayer_(True)
        layer = card.layer()
        if layer is not None:
            layer.setBackgroundColor_(AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.98).CGColor())
            layer.setCornerRadius_(14.0)
            layer.setBorderWidth_(1.5)
            layer.setBorderColor_(
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.96, 0.29, 0.27, 0.55).CGColor()
            )
            layer.setMasksToBounds_(True)

        # 左侧红色警示色带
        strip = AppKit.NSView.alloc().initWithFrame_(AppKit.NSMakeRect(0, 0, 5.0, height))
        strip.setWantsLayer_(True)
        if strip.layer() is not None:
            strip.layer().setBackgroundColor_(
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.85, 0.22, 0.19, 1.0).CGColor()
            )
        card.addSubview_(strip)

        # 标题
        title_field = AppKit.NSTextField.labelWithString_(title or "知聆课堂 · 录音已意外暂停")
        title_field.setFrame_(AppKit.NSMakeRect(20.0, height - 36.0, width - 36.0, 24.0))
        title_field.setFont_(AppKit.NSFont.boldSystemFontOfSize_(15.0))
        title_field.setTextColor_(
            AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.85, 0.22, 0.19, 1.0)
        )
        card.addSubview_(title_field)

        # 原因正文
        msg_field = AppKit.NSTextField.wrappingLabelWithString_(
            message or "录音因外部异常中断，请检查麦克风或系统音频权限。"
        )
        msg_field.setFrame_(AppKit.NSMakeRect(20.0, 50.0, width - 36.0, 48.0))
        msg_field.setFont_(AppKit.NSFont.systemFontOfSize_(14.0))
        msg_field.setTextColor_(
            AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.12, 0.14, 0.16, 1.0)
        )
        card.addSubview_(msg_field)

        callbacks = {"panel": panel, "resume": on_resume, "focus": on_focus_main}
        target = _ALERT_TARGET_CLS.alloc().initWithCallbacks_(callbacks)

        btn_x = width - 16.0
        dismiss_btn = AppKit.NSButton.buttonWithTitle_target_action_("忽略", target, "onDismiss:")
        dismiss_btn.setBezelStyle_(AppKit.NSBezelStyleRounded)
        dismiss_btn.setFrame_(AppKit.NSMakeRect(btn_x - 74.0, 12.0, 74.0, 30.0))
        card.addSubview_(dismiss_btn)
        btn_x -= 82.0

        open_btn = AppKit.NSButton.buttonWithTitle_target_action_("打开主窗口", target, "onOpenMain:")
        open_btn.setBezelStyle_(AppKit.NSBezelStyleRounded)
        open_btn.setFrame_(AppKit.NSMakeRect(btn_x - 102.0, 12.0, 102.0, 30.0))
        card.addSubview_(open_btn)
        btn_x -= 110.0

        if can_resume:
            resume_btn = AppKit.NSButton.buttonWithTitle_target_action_("恢复录音", target, "onResume:")
            resume_btn.setBezelStyle_(AppKit.NSBezelStyleRounded)
            resume_btn.setKeyEquivalent_("\r")
            resume_btn.setFrame_(AppKit.NSMakeRect(btn_x - 94.0, 12.0, 94.0, 30.0))
            card.addSubview_(resume_btn)

        panel.setContentView_(card)
        panel.orderFrontRegardless()
        _ACTIVE_ALERT_PANEL["panel"] = panel
        _ACTIVE_ALERT_PANEL["target"] = target
        return True

    try:
        return bool(_run_on_main_thread(_show, wait=True))
    except Exception as exc:
        logger.warning("Failed to show macOS topmost alert panel: %s", exc)
        return False


def pick_macos_media_file(win_obj) -> dict[str, object] | None:
    """打开 macOS 原生文件选择器并返回本地音视频路径。"""
    if win_obj is None:
        return None
    try:
        import webview  # type: ignore

        open_dialog = getattr(webview, "FileDialog", None)
        dialog_type = open_dialog.OPEN if open_dialog is not None else getattr(webview, "OPEN_DIALOG", 10)
        file_types = (
            "音视频文件 (*.wav;*.mp3;*.m4a;*.aac;*.ogg;*.opus;*.flac;*.webm;*.mp4;*.mkv;*.mov;*.avi;*.wma)",
            "所有文件 (*.*)",
        )
        selected = win_obj.create_file_dialog(  # type: ignore[attr-defined]
            dialog_type,
            allow_multiple=False,
            file_types=file_types,
        )
        target: str | None = None
        if isinstance(selected, str) and selected.strip():
            target = selected
        elif isinstance(selected, (list, tuple)) and selected:
            target = str(selected[0])
        if not target:
            return {"cancelled": True}
        p = Path(target)
        if p.is_file():
            return {
                "path": str(p),
                "name": p.name,
                "size": int(p.stat().st_size),
            }
        return {"cancelled": True}
    except Exception as exc:
        logger.warning("Failed to open macOS media picker: %s", exc)
        return None
