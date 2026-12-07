import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Loader2 } from 'lucide-react';
import { Aec3DownloadModal } from './components/classroom/Aec3DownloadModal';
import { ClassroomView } from './components/classroom/ClassroomView';
import { SessionNotesExportModal } from './components/classroom/SessionNotesExportModal';
import { HomeWorkspace } from './components/home/HomeWorkspace';
import { ImportAudioModal } from './components/home/ImportAudioModal';
import {
  MiniOverlayView,
  OVERLAY_CHANNEL_NAME,
  type OverlayRemoteCommand,
  type OverlaySyncSnapshot,
} from './components/overlay/MiniOverlayView';
import { MobilePreviewFloatingOverlay } from './components/overlay/MobilePreviewFloatingOverlay';
import { SettingsModal } from './components/settings/SettingsModal';
import { AddonDownloadModal } from './components/ui/AddonDownloadModal';
import { BackgroundTaskDock } from './components/ui/BackgroundTaskDock';
import { NoticeToast } from './components/ui/NoticeToast';
import { UpdateCornerPopup } from './components/ui/UpdateCornerPopup';
import { WindowResizeHandles } from './components/ui/WindowResizeHandles';
import { API_BASE_URL, IS_MOCK_MODE } from './services/api';
import { classroomSocket } from './services/classroomSocket';
import { useAppStore } from './store/useAppStore';
import {
  getDesktopBridge,
  isAndroidPlatform,
  isDesktopShell,
  isInteractiveDragBlocker,
  isMacPlatform,
  useViewportLayout,
} from './utils/desktopBridge';

const IS_MINI_OVERLAY_MODE =
  typeof window !== 'undefined' &&
  new URLSearchParams(window.location.search).get('mode') === 'mini';

if (typeof document !== 'undefined' && isDesktopShell() && !IS_MINI_OVERLAY_MODE) {
  document.documentElement.classList.add('desktop-shell-mode');
  if (isMacPlatform()) {
    document.documentElement.classList.add('desktop-shell-macos');
  }
}

function buildOverlaySnapshot(): OverlaySyncSnapshot {
  const state = useAppStore.getState();
  const recentLines: OverlaySyncSnapshot['recentLines'] = [];
  for (const seg of state.segments) {
    for (const u of seg.utterances) {
      const txt = (u.refinedText || u.rawText).trim();
      if (txt) {
        recentLines.push({
          id: u.id,
          speaker: u.speakerLabel,
          text: txt,
          time: u.timestampText,
        });
      }
    }
  }

  return {
    sessionId: state.activeSession?.id ?? null,
    sessionTitle: state.activeSession?.title ?? '暂未打开课堂',
    isRecording: state.activeSession?.status === 'recording',
    durationSeconds: state.activeSession?.durationSeconds ?? 0,
    micEnabled: state.settings?.micEnabled ?? true,
    recentLines: recentLines.slice(-80),
    partialLine: state.livePartialUtterance
      ? {
          speaker: state.livePartialUtterance.speakerLabel,
          text: state.livePartialUtterance.text,
        }
      : null,
    recentMessages: state.messages.slice(-24).map((m) => ({
      id: m.id,
      role: m.role,
      content: m.content,
      thinking: m.thinking,
    })),
  };
}

export const App: React.FC = () => {
  const activeView = useAppStore((s) => s.activeView);
  const isLoadingHome = useAppStore((s) => s.isLoadingHome);
  const windowMaximized = useAppStore((s) => s.windowMaximized);
  const previewFloatingOverlayOpen = useAppStore((s) => s.previewFloatingOverlayOpen);
  const setPreviewFloatingOverlayOpen = useAppStore((s) => s.setPreviewFloatingOverlayOpen);
  const setWindowMaximized = useAppStore((s) => s.setWindowMaximized);
  const initialize = useAppStore((s) => s.initialize);
  const checkForAppUpdates = useAppStore((s) => s.checkForAppUpdates);

  const [inDesktopShell, setInDesktopShell] = useState<boolean>(() => isDesktopShell());
  const isMacDesktop = isMacPlatform();
  const [previewOverlaySnap, setPreviewOverlaySnap] = useState<OverlaySyncSnapshot>(() =>
    buildOverlaySnapshot()
  );

  useEffect(() => {
    if (IS_MINI_OVERLAY_MODE) return;
    void initialize();
    // 启动后延迟 2.5 秒后台静默检查 CNB 最新版本，发现新版本时自动在右下角弹出更新卡片
    const updateTimer = window.setTimeout(() => {
      void checkForAppUpdates({ silent: true });
    }, 2500);
    return () => window.clearTimeout(updateTimer);
  }, [initialize, checkForAppUpdates]);

  // 桌面端启动自检：若 WebView 因磁盘缓存意外加载了旧版前端资源，立即带破坏缓存参数强制刷新至当前后端版本
  useEffect(() => {
    if (IS_MINI_OVERLAY_MODE || IS_MOCK_MODE || !isDesktopShell()) return;
    let cancelled = false;
    const verifyRuntimeVersion = async () => {
      try {
        const resp = await fetch(`${API_BASE_URL}/desktop/runtime?_t=${Date.now()}`, {
          cache: 'no-store',
        });
        if (!resp.ok || cancelled) return;
        const json = (await resp.json()) as {
          data?: { appVersion?: string; distFingerprint?: string };
        };
        const serverVer = (json?.data?.appVersion || '').trim();
        const serverFp = (json?.data?.distFingerprint || '').trim();
        if (!serverVer || serverVer === __APP_VERSION__) return;
        const marker = `${serverVer}:${serverFp}`;
        const storageKey = 'zhiling:ui-reloaded-ver';
        if (window.sessionStorage.getItem(storageKey) === marker) return;
        window.sessionStorage.setItem(storageKey, marker);
        const nextUrl = new URL(window.location.href);
        nextUrl.searchParams.set('v', serverVer);
        if (serverFp) {
          nextUrl.searchParams.set('b', serverFp);
        }
        nextUrl.searchParams.set('_ts', String(Date.now()));
        window.location.replace(nextUrl.toString());
      } catch {
        // ignore startup network error
      }
    };
    void verifyRuntimeVersion();
    return () => {
      cancelled = true;
    };
  }, []);

  // 桌面端原生宿主就绪与系统最大化/全屏状态同步
  useEffect(() => {
    if (IS_MINI_OVERLAY_MODE) return;

    let resizeTimer: number | null = null;

    const syncMaximizedState = async () => {
      if (Boolean(document.fullscreenElement)) {
        setWindowMaximized(true);
        return;
      }
      const bridge = getDesktopBridge();
      if (bridge?.is_window_maximized) {
        try {
          const isMax = await bridge.is_window_maximized();
          setWindowMaximized(Boolean(isMax));
        } catch {
          // ignore
        }
      }
    };

    const syncFromBridge = async () => {
      if (isDesktopShell()) {
        document.documentElement.classList.add('desktop-shell-mode');
        if (isMacPlatform()) {
          document.documentElement.classList.add('desktop-shell-macos');
        }
        setInDesktopShell(true);
      }
      await syncMaximizedState();
    };

    const onMaximizedEvent = (evt: Event) => {
      const detail = (evt as CustomEvent<boolean>).detail;
      setWindowMaximized(Boolean(detail));
    };

    const onResize = () => {
      if (resizeTimer !== null) {
        window.clearTimeout(resizeTimer);
      }
      resizeTimer = window.setTimeout(() => {
        resizeTimer = null;
        void syncMaximizedState();
      }, 80);
    };

    const onFocusOrFullscreen = () => {
      void syncMaximizedState();
    };

    void syncFromBridge();
    window.addEventListener('pywebviewready', syncFromBridge);
    window.addEventListener('zhiling:window-maximized', onMaximizedEvent);
    window.addEventListener('resize', onResize);
    window.addEventListener('focus', onFocusOrFullscreen);
    document.addEventListener('fullscreenchange', onFocusOrFullscreen);
    return () => {
      if (resizeTimer !== null) {
        window.clearTimeout(resizeTimer);
        resizeTimer = null;
      }
      window.removeEventListener('pywebviewready', syncFromBridge);
      window.removeEventListener('zhiling:window-maximized', onMaximizedEvent);
      window.removeEventListener('resize', onResize);
      window.removeEventListener('focus', onFocusOrFullscreen);
      document.removeEventListener('fullscreenchange', onFocusOrFullscreen);
    };
  }, [setWindowMaximized]);

  // 主窗口与置顶迷你字幕窗实时状态同步总线 + 跨平台全局快捷键 & 外力暂停恢复指令响应
  useEffect(() => {
    if (IS_MINI_OVERLAY_MODE) return;

    const seenCmdIds = new Set<string>();
    const handleRemoteOverlayCommand = (cmd: OverlayRemoteCommand) => {
      if (!cmd?.type) return;
      if (cmd.cmdId) {
        if (seenCmdIds.has(cmd.cmdId)) return;
        seenCmdIds.add(cmd.cmdId);
        if (seenCmdIds.size > 120) {
          const oldest = seenCmdIds.values().next().value;
          if (oldest) seenCmdIds.delete(oldest);
        }
      }
      const st = useAppStore.getState();
      switch (cmd.type) {
        case 'request-snapshot':
          publishSnapshot();
          break;
        case 'toggle-recording':
          void st.toggleRecording();
          break;
        case 'toggle-mic':
          if (st.settings) {
            void st.setMicChannel({ enabled: !st.settings.micEnabled });
          }
          break;
        case 'capture-screen':
          void st.captureClassroomScreen();
          break;
        case 'bookmark-confused':
          void st.markConfusedNow();
          break;
        case 'chat-updated':
          if (cmd.sessionId) {
            void st.syncSessionMessagesFromRemote(cmd.sessionId);
          }
          break;
      }
    };

    const bc = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel(OVERLAY_CHANNEL_NAME) : null;
    let lastSnapSig = '';
    let lastSnapSentAt = 0;
    let snapTimer: number | null = null;

    const getSnapshotSig = () => {
      const s = useAppStore.getState();
      const segCount = s.segments.length;
      const lastSeg = segCount > 0 ? s.segments[segCount - 1] : null;
      const lastUtt = lastSeg && lastSeg.utterances.length > 0
        ? lastSeg.utterances[lastSeg.utterances.length - 1]
        : null;
      const lastMsg = s.messages.length > 0 ? s.messages[s.messages.length - 1] : null;
      return [
        s.activeSession?.id ?? '',
        s.activeSession?.status ?? '',
        s.activeSession?.durationSeconds ?? 0,
        s.settings?.micEnabled ?? true,
        segCount,
        lastUtt?.id ?? '',
        lastUtt?.refinedText?.length ?? 0,
        s.livePartialUtterance?.text ?? '',
        s.messages.length,
        lastMsg?.id ?? '',
        lastMsg?.content?.length ?? 0,
      ].join('|');
    };

    const publishSnapshot = (force = false) => {
      const sig = getSnapshotSig();
      if (!force && sig === lastSnapSig) return;
      const now = Date.now();
      const emit = () => {
        snapTimer = null;
        lastSnapSig = getSnapshotSig();
        lastSnapSentAt = Date.now();
        const snap = buildOverlaySnapshot();
        setPreviewOverlaySnap(snap);
        bc?.postMessage({ type: 'snapshot', snapshot: snap });
        classroomSocket.sendOverlaySnapshot(snap);
      };
      if (force || now - lastSnapSentAt >= 380) {
        if (snapTimer !== null) {
          window.clearTimeout(snapTimer);
          snapTimer = null;
        }
        emit();
      } else if (snapTimer === null) {
        snapTimer = window.setTimeout(emit, 380 - (now - lastSnapSentAt));
      }
    };

    if (bc) {
      bc.onmessage = (evt: MessageEvent<OverlayRemoteCommand>) => {
        if (evt.data?.type === 'request-snapshot') {
          publishSnapshot(true);
          return;
        }
        handleRemoteOverlayCommand(evt.data);
      };
    }

    const disconnectDesktop = classroomSocket.connectDesktopEvents(
      (action) => {
        const st = useAppStore.getState();
        switch (action) {
          case 'toggleRecording':
            void st.toggleRecording();
            break;
          case 'toggleMicMute':
            if (st.settings) {
              void st.setMicChannel({ enabled: !st.settings.micEnabled });
            }
            break;
          case 'captureScreenshot':
            void st.captureClassroomScreen();
            break;
          case 'bookmarkConfused':
            void st.markConfusedNow();
            break;
          case 'toggleMiniOverlay':
            void st.toggleMiniOverlayWindow();
            break;
        }
      },
      {
        onOverlayCommand: (rawCmd) => {
          const cmd = rawCmd as OverlayRemoteCommand;
          if (cmd?.type === 'request-snapshot') {
            publishSnapshot(true);
            return;
          }
          handleRemoteOverlayCommand(cmd);
        },
      }
    );

    const handleAlertResume = () => {
      const st = useAppStore.getState();
      if (st.activeSession && st.activeSession.status !== 'recording') {
        void st.toggleRecording();
      }
    };
    const handlePreviewOverlayCmd = (evt: Event) => {
      const detail = (evt as CustomEvent<OverlayRemoteCommand>).detail;
      if (detail) handleRemoteOverlayCommand(detail);
    };
    window.addEventListener('zhiling:alert-resume-recording', handleAlertResume);
    window.addEventListener('zhiling:preview-overlay-cmd', handlePreviewOverlayCmd);

    const unsubStore = useAppStore.subscribe(() => {
      publishSnapshot(false);
    });
    publishSnapshot(true);

    return () => {
      if (snapTimer !== null) {
        window.clearTimeout(snapTimer);
        snapTimer = null;
      }
      window.removeEventListener('zhiling:alert-resume-recording', handleAlertResume);
      window.removeEventListener('zhiling:preview-overlay-cmd', handlePreviewOverlayCmd);
      unsubStore();
      bc?.close();
      disconnectDesktop();
    };
  }, []);

  // 顶栏空白区（.pywebview-drag-region）原生 Win32 500Hz 拖拽移动 & 双击最大化/窗口化还原
  const handleShellMouseDown = useCallback((e: React.MouseEvent<HTMLDivElement>) => {
    if (e.button !== 0 || e.detail > 1) return;
    const target = e.target;
    if (!(target instanceof Element)) return;
    if (!target.closest('.pywebview-drag-region')) return;
    if (isInteractiveDragBlocker(target)) return;

    const bridge = getDesktopBridge();
    if (bridge?.start_native_drag) {
      e.preventDefault();
      void bridge.start_native_drag('main');
    }
  }, []);

  const handleShellDoubleClick = useCallback(
    (e: React.MouseEvent<HTMLDivElement>) => {
      const target = e.target;
      if (!(target instanceof Element)) return;
      if (!target.closest('.pywebview-drag-region')) return;
      if (isInteractiveDragBlocker(target)) return;

      const bridge = getDesktopBridge();
      if (bridge?.zoom_window) {
        e.preventDefault();
        void bridge.zoom_window().then((plan) => {
          if (plan) {
            setWindowMaximized(Boolean(plan.maximized));
          }
        });
        return;
      }
      if (bridge?.toggle_maximize_window) {
        e.preventDefault();
        void bridge.toggle_maximize_window().then((nextMax) => {
          setWindowMaximized(Boolean(nextMax));
        });
      }
    },
    [setWindowMaximized]
  );

  const isAndroid = isAndroidPlatform();
  const { isCompactPhoneLayout } = useViewportLayout();
  const prevActiveViewRef = useRef(activeView);
  const viewTransitionClass =
    !isCompactPhoneLayout || prevActiveViewRef.current === activeView
      ? ''
      : activeView === 'classroom'
        ? 'animate-mobile-classroom-enter'
        : 'animate-mobile-home-enter';
  useEffect(() => {
    prevActiveViewRef.current = activeView;
  }, [activeView]);

  // Android 物理/手势返回键智能分层接管：弹窗 -> 便签 -> 退出课堂 -> 退出文件夹 -> 后台最小化
  useEffect(() => {
    if (!isAndroid || IS_MINI_OVERLAY_MODE) return;
    const handler = (): boolean => {
      const s = useAppStore.getState();
      if (
        s.appUpdate.popupVisible &&
        s.appUpdate.status !== 'downloading' &&
        s.appUpdate.status !== 'verifying' &&
        s.appUpdate.status !== 'applying'
      ) {
        s.dismissUpdatePopup();
        return true;
      }
      if (s.settingsOpen) {
        const settingsBack = (
          window as unknown as { __zhilingHandleSettingsBack?: () => boolean }
        ).__zhilingHandleSettingsBack;
        if (settingsBack?.()) {
          return true;
        }
        s.setSettingsOpen(false);
        return true;
      }
      if (s.notesExportModal.open) {
        s.closeNotesExportModal();
        return true;
      }
      if (s.importAudioModalOpen) {
        s.setImportAudioModalOpen(false);
        return true;
      }
      if (s.activeView === 'classroom') {
        const win = window as unknown as {
          __zhilingHandleUtteranceSheetBack?: () => boolean;
          __zhilingHandleClassroomOverlayBack?: () => boolean;
          __zhilingHandleClassroomChatBack?: () => boolean;
        };
        if (win.__zhilingHandleUtteranceSheetBack?.()) {
          return true;
        }
        if (win.__zhilingHandleClassroomOverlayBack?.()) {
          return true;
        }
        if (s.stickyNotes.some((n) => n.isOpen)) {
          void s.setAllStickyNotesOpen(false);
          return true;
        }
        if (win.__zhilingHandleClassroomChatBack?.()) {
          return true;
        }
        void s.leaveClassroom();
        return true;
      }
      if (s.currentFolderId !== null) {
        const curFolder = s.folders.find((f) => f.id === s.currentFolderId);
        s.setCurrentFolderId(curFolder?.parentId ?? null);
        return true;
      }
      return false;
    };
    (window as unknown as { __zhilingHandleAndroidBack?: () => boolean }).__zhilingHandleAndroidBack = handler;
    return () => {
      delete (window as unknown as { __zhilingHandleAndroidBack?: () => boolean }).__zhilingHandleAndroidBack;
    };
  }, [isAndroid]);

  if (IS_MINI_OVERLAY_MODE) {
    return <MiniOverlayView />;
  }

  return (
    <div
      onMouseDown={handleShellMouseDown}
      onDoubleClick={handleShellDoubleClick}
      style={
        isAndroid
          ? {
              paddingTop: 'var(--android-safe-top, 0px)',
              paddingBottom: 'var(--android-safe-bottom, 0px)',
            }
          : undefined
      }
      className={`h-screen w-screen overflow-hidden ${
        isAndroid
          ? 'p-0 bg-white'
          : inDesktopShell && !isMacDesktop
            ? 'p-0 bg-[#F5F6F7]'
            : windowMaximized || inDesktopShell
              ? 'p-0 bg-transparent'
              : 'p-2 bg-[#E3E6EC]'
      }`}
    >
      {inDesktopShell && !isAndroid && (
        <WindowResizeHandles target="main" disabled={windowMaximized} />
      )}

      <div
        className={`h-full w-full overflow-hidden flex flex-col bg-[#F5F6F7] ${
          isAndroid || windowMaximized || (inDesktopShell && !isMacDesktop)
            ? 'rounded-none border-0'
            : inDesktopShell
              ? 'rounded-[16px] border border-[#CFD4DC]'
              : 'rounded-[16px] border border-[#CFD4DC] shadow-[0_12px_36px_rgba(31,35,41,0.12)]'
        }`}
      >
        {isLoadingHome ? (
          <div className="h-full w-full flex items-center justify-center bg-[#F5F6F7] text-[#4E5969] gap-2.5 text-[15px]">
            <Loader2 className="w-5 h-5 animate-spin text-[#1456F0]" />
            <span>正在载入课堂工作台...</span>
          </div>
        ) : activeView === 'classroom' ? (
          <div key="classroom-stage" className={`h-full w-full ${viewTransitionClass}`}>
            <ClassroomView />
          </div>
        ) : (
          <div key="home-stage" className={`h-full w-full ${viewTransitionClass}`}>
            <HomeWorkspace />
          </div>
        )}
      </div>

      <SettingsModal />
      <Aec3DownloadModal />
      <SessionNotesExportModal />
      <ImportAudioModal />
      <AddonDownloadModal />
      <MobilePreviewFloatingOverlay
        open={previewFloatingOverlayOpen}
        snapshot={previewOverlaySnap}
        onClose={() => setPreviewFloatingOverlayOpen(false)}
      />
      <UpdateCornerPopup />
      <BackgroundTaskDock />
      <NoticeToast />
    </div>
  );
};
