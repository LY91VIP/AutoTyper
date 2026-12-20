# -*- coding: utf-8 -*-
"""HTML 界面版主程序：pywebview 原生窗口内嵌 Edge WebView2 渲染 HTML。

不是浏览器窗口（无地址栏/标签页），HTML 就是设置界面本身：
  * JS → Python：window.pywebview.api.xxx()（本类的公开方法）；
  * Python → JS：不做 evaluate_js 推送！全部由 JS 每 300ms 轮询 get_status 拉取
    （hint/引擎事件/锁键状态都走事件流）。pywebview 的 evaluate_js 在 UI 线程上
    阻塞等 WebView2 跨进程结果，WebView2 一变慢就死锁 UI（AppHangXProcB1），必须绕开。
逻辑层（config/engine/hotkeys/tray/win32_input/habits）与 Tk 版完全共用，零改动。
托盘、全局热键、单实例、开机自启、演示模式、打字习惯校准全部保留。
"""

from __future__ import annotations

import copy
import ctypes
import json
import logging
import os
import queue
import shutil
import sys
import threading
import time
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import habits as habits_mod
from . import paths
from .config import DEFAULTS, Config, load as load_config
from .engine import TypingEngine
from .gui import pretty_key
from .hotkeys import GlobalHotkeys
from .tray import MenuItem, TrayIcon, WM_SHOW_SETTINGS
from .version import APP_NAME, __version__
from .win32_input import (SendInputSink, enable_dpi_awareness, foreground_info,
                          hide_from_taskbar, integrity_level, is_valid_binding_name,
                          show_in_taskbar, try_take_foreground, user32)

MUTEX_NAME = os.environ.get("AUTOTYPER_MUTEX") or r"Local\AutoTyperStandalone_v1_1_0"
ERROR_ALREADY_EXISTS = 183
HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webui", "index.html")

WALLPAPER_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
WALLPAPER_VIDEO_EXTS = {".mp4", ".webm", ".m4v", ".ogv"}
WALLPAPER_CONTENT_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".bmp": "image/bmp", ".gif": "image/gif",
    ".mp4": "video/mp4", ".webm": "video/webm", ".m4v": "video/mp4", ".ogv": "video/ogg",
}

ACTION_NAMES = {"start": "开始 / 继续", "stop": "停止", "panic": "紧急停止", "reset": "重置进度"}
STATE_LABELS = {"idle": "待命", "typing": "正在打字", "done": "已打完", "stopped": "已停止"}
DEFAULT_BINDINGS = {"start": "down", "stop": "up", "panic": "f12", "reset": ""}
HABIT_PARAM_LABELS = (
    ("timing.char_delay_ms", "每字间隔", "ms"),
    ("timing.char_delay_jitter_pct", "间隔抖动", "%"),
    ("timing.burst_mode", "快慢交替", ""),
    ("timing.burst_fast_ms", "快时每字", "ms"),
    ("timing.burst_slow_ms", "慢时每字", "ms"),
    ("timing.space_pause_ms", "空格后停顿", "ms"),
    ("timing.punctuation_pause_ms", "标点后停顿", "ms"),
    ("timing.newline_pause_ms", "换行后停顿", "ms"),
    ("human.typo_rate", "打错字频率", "%"),
    ("human.fix_delay_min_ms", "改错前最短停顿", "ms"),
    ("human.fix_delay_max_ms", "改错前最长停顿", "ms"),
)


def _devnull_guard() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _setup_logging() -> None:
    try:
        os.makedirs(paths.LOG_DIR, exist_ok=True)
        from logging.handlers import RotatingFileHandler
        root = logging.getLogger()
        if not root.handlers:
            handler = RotatingFileHandler(paths.LOG_PATH, maxBytes=512 * 1024,
                                          backupCount=3, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            root.addHandler(handler)
            root.setLevel(logging.INFO)
    except Exception:
        pass


def _default_log(message: str, level: str = "info") -> None:
    try:
        getattr(logging.getLogger(), level if level in ("info", "warning", "error") else "info")(message)
    except Exception:
        pass


def habit_value_text(dotted: str, value) -> str:
    """把参数值按类型/单位格式化成人能看的样子（校准确认表用）。"""
    try:
        if dotted == "human.typo_rate":
            return "%.2f%%" % (float(value) * 100.0)
        if isinstance(value, bool):
            return "开" if value else "关"
        unit = ""
        for key, _label, item_unit in HABIT_PARAM_LABELS:
            if key == dotted:
                unit = item_unit
                break
        if isinstance(value, float):
            return ("%g" % value) + unit
        return ("%d" % int(round(float(value)))) + unit
    except Exception:
        return str(value)


class _WallpaperHandler(BaseHTTPRequestHandler):
    """仅服务当前壁纸文件的本机微缩服务（支持视频所需的 Range 请求）。"""

    def do_GET(self):  # noqa: N802
        backend = getattr(self.server, "backend", None)
        if backend is None:
            self.send_error(404)
            return
        path = self.path.split("?")[0]
        fp, ctype = None, "application/octet-stream"
        if path == "/wallpaper":
            fp, ctype = backend._wallpaper_file, backend._wallpaper_ctype
        elif path == "/preview":
            fp, ctype = backend._preview_file, backend._preview_ctype
        if not fp or not os.path.exists(fp):
            self.send_error(404)
            return
        try:
            size = os.path.getsize(fp)
            start, length = 0, size
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                start = int((rng[6:].split("-")[0] or "0"))
                length = size - start
                self.send_response(206)
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, size - 1, size))
            else:
                self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with open(fp, "rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(65536, remaining))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except Exception:
                        return
                    remaining -= len(chunk)
        except Exception:
            try:
                self.send_error(500)
            except Exception:
                pass

    def log_message(self, *args):  # 静默访问日志
        pass


class _WallpaperHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, backend):
        self.backend = backend
        super().__init__(("127.0.0.1", 0), _WallpaperHandler)


class WebUIBackend:
    """HTML 界面后端：app.py 的等价替代（无 Tk），同时充当 js_api。"""

    def __init__(self, config_path: str = "", smoke: bool = False, logger=None):
        self.smoke = smoke
        self.smoke_ok = False
        self._window = None
        self._closed = False
        self._mutex = None
        self.log = logger or _default_log
        self.ui_queue: "queue.Queue[tuple]" = queue.Queue()
        self.cfg: Config = load_config(config_path or paths.CONFIG_PATH)
        _setup_logging()
        self.log("打字助手 v%s 已启动（HTML 界面；配置文件：%s，完整性级别：%s，托盘：%s）"
                 % (__version__, paths.display_path(self.cfg.path), integrity_level(),
                    "正常" if integrity_level() != "Low" else "受限"))
        # 安全起见：每次启动都从“未锁定”开始，绝不自动锁字母键（和旧 Tk 版一致）。
        # 若不归零，上次锁着退出后 cfg 仍是 True，之后点“保存并应用”会突然把键锁上。
        if bool(self.cfg.get("lock_keys.enabled", False)):
            self.cfg.set("lock_keys.enabled", False)
            try:
                self.cfg.save()
            except Exception:
                pass
        self.input_mode = str(self.cfg.get("behavior.input_mode", "auto") or "auto")
        self.sink = SendInputSink(input_mode=self.input_mode)
        self.engine = TypingEngine(self.cfg, sink=self.sink, on_event=self._on_engine_event,
                                   logger=self.log)
        self.hotkeys: GlobalHotkeys | None = None
        self.tray = TrayIcon(tooltip=APP_NAME, menu_provider=self._tray_menu,
                             on_command=lambda ident: self.ui_queue.put(("command", ident)),
                             on_show=lambda: self.ui_queue.put(("command", "show")),
                             on_quit=lambda: self.ui_queue.put(("command", "quit")))
        self._hint_text = "改动会自动保存并生效"
        self._hint_seq = 0
        self._events_lock = threading.Lock()
        self._event_seq = 0
        self._ui_events: list = []
        self._theme_lock = threading.Lock()
        self._last_theme_write = ""
        self._last_theme_time = 0.0
        self._wallpaper_server = None
        self._wallpaper_port = 0
        self._wallpaper_file = None
        self._wallpaper_ctype = "application/octet-stream"
        self._preview_file = None
        self._preview_ctype = "application/octet-stream"
        self._hide_hint_shown = False
        self._last_tooltip = ""
        if not smoke:
            self.hotkeys = GlobalHotkeys(
                self._binding_map(),
                require_modifier=str(self.cfg.get("hotkeys.require_modifier", "none")),
                swallow=bool(self.cfg.get("hotkeys.swallow_keys", True)),
                gate=self._hotkey_gate, swallow_gate=self._swallow_gate,
                on_action=lambda action: self.ui_queue.put(("hotkey", action)),
                on_unlock=lambda reason: self.ui_queue.put(("key_unlock", reason)),
                lock_hold_key=str(self.cfg.get("lock_keys.hold_unlock_key", "esc")),
                lock_hold_seconds=float(self.cfg.get("lock_keys.hold_unlock_seconds", 2.0)),
                logger=self.log)
            self._start_hotkeys()
            self.tray.start(timeout=5.0)
        threading.Thread(target=self._drain_loop, name="autotyper-ui", daemon=True).start()

    def attach(self, window) -> None:
        self._window = window

    def start_tray(self) -> None:
        if self.smoke:
            return
        started = self.tray.start(timeout=5.0)
        if not started:
            self.log("托盘图标创建失败：%s（不影响打字，但请用窗口按钮退出）" % self.tray.error, "warning")

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.log("已退出")
        try:
            self.engine.stop()
        except Exception:
            pass
        if self.hotkeys is not None:
            try:
                self.hotkeys.set_key_lock(False)
                self.hotkeys.stop()
            except Exception:
                pass
        try:
            self.cfg.save()
        except Exception:
            pass
        try:
            self.tray.stop()
        except Exception:
            pass
        if self._wallpaper_server is not None:
            try:
                self._wallpaper_server.shutdown()
            except Exception:
                pass

    # ------------------------------------------------------------ 提示/事件（全部走 JS 轮询拉取，不用 evaluate_js 推送。
    # pywebview 的 evaluate_js 在 UI 线程上用 task.Result 阻塞等 WebView2 跨进程结果，
    # 一旦 WebView2 变慢（如杀软扫描）就死锁整个 UI 线程（AppHangXProcB1）——必须绕开。）
    def _emit(self, event_type: str, data=None) -> None:
        with self._events_lock:
            self._event_seq += 1
            self._ui_events.append({"seq": self._event_seq, "type": event_type, "data": data})
            if len(self._ui_events) > 50:
                self._ui_events = self._ui_events[-50:]

    def take_events(self, last_seq: int) -> list:
        with self._events_lock:
            fresh = [item for item in self._ui_events if item.get("seq", 0) > (last_seq or 0)]
            return fresh

    def hint(self, message: str) -> None:
        self._hint_text = str(message)
        self._hint_seq += 1
        self._emit("hint", self._hint_text)

    def _on_engine_event(self, action: str, payload=None) -> None:
        if action == "segment_done":
            data = payload or {}
            if data.get("finished"):
                self.log("全部打完了（共 %d 层）" % (data.get("total") or 0))
                self._segment_done_sound("全部打完了")
            else:
                self.log("第 %d/%d 层打完了：%s" % (data.get("index") or 0, data.get("total") or 0,
                                                 data.get("name") or ""))
                self._segment_done_sound("第 %d/%d 层打完了" % (data.get("index") or 0,
                                                              data.get("total") or 0))
        self._emit("engine", {"action": action, "payload": payload})

    def _segment_done_sound(self, message: str) -> None:
        if bool(self.cfg.get("behavior.sound_on_done", True)):
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass
        if bool(self.cfg.get("behavior.balloon_on_done", False)):
            try:
                self.tray.notify(APP_NAME, message)
            except Exception:
                pass

    # ------------------------------------------------------------ 热键（与 app.py 同一套规则）
    def _binding_map(self) -> dict:
        raw = {"start": str(self.cfg.get("hotkeys.start_key", "down") or ""),
               "stop": str(self.cfg.get("hotkeys.stop_key", "up") or ""),
               "panic": str(self.cfg.get("hotkeys.panic_key", "f12") or ""),
               "reset": str(self.cfg.get("hotkeys.reset_key", "") or "")}
        return {action: (key if is_valid_binding_name(key) else "")
                for action, key in raw.items()}

    def _hotkey_gate(self, action: str = "") -> bool:
        if not bool(self.cfg.get("hotkeys.enabled", True)):
            return False
        if action in ("reset", "panic"):
            return True
        try:
            info = foreground_info()
        except Exception:
            info = {}
        if int(info.get("pid") or 0) == os.getpid():
            return False
        if not bool(self.cfg.get("hotkeys.only_when_target", False)):
            return True
        target = str(self.cfg.get("hotkeys.target_process", "") or "").strip().lower()
        title = str(self.cfg.get("hotkeys.target_title_contains", "") or "").strip().lower()
        process = str(info.get("process") or "").lower()
        window_title = str(info.get("title") or "").lower()
        return bool(target and target in process) or bool(title and title in window_title)

    def _swallow_gate(self) -> bool:
        if not bool(self.cfg.get("hotkeys.swallow_keys", True)):
            return False
        mode = str(self.cfg.get("hotkeys.swallow_mode", "target") or "target").lower()
        if mode == "off":
            return False
        if mode == "always":
            return True
        target = str(self.cfg.get("hotkeys.target_process", "") or "").strip().lower()
        title = str(self.cfg.get("hotkeys.target_title_contains", "") or "").strip().lower()
        if not target and not title:
            return False
        try:
            info = foreground_info()
        except Exception:
            return False
        process = str(info.get("process") or "").lower()
        window_title = str(info.get("title") or "").lower()
        return bool(target and target in process) or bool(title and title in window_title)

    def _start_hotkeys(self) -> None:
        if self.hotkeys is None:
            return
        self.hotkeys.set_bindings(self._binding_map())
        self.hotkeys.set_lock_hold(str(self.cfg.get("lock_keys.hold_unlock_key", "esc")),
                                   float(self.cfg.get("lock_keys.hold_unlock_seconds", 2.0)))
        ok, message = self.hotkeys.start()
        self.log(message, "info" if ok else "warning")

    def _restart_hotkeys(self) -> None:
        if self.hotkeys is None:
            return
        try:
            self.hotkeys.stop()
        except Exception:
            pass
        self._start_hotkeys()

    # ------------------------------------------------------------ 消息泵（托盘/热键线程 → 这里统一分发）
    def _drain_loop(self) -> None:
        next_tooltip_check = 0.0
        while not self._closed:
            try:
                kind, payload = self.ui_queue.get(timeout=0.05)
            except queue.Empty:
                now = time.time()
                if now >= next_tooltip_check:
                    next_tooltip_check = now + 0.6
                    self._update_tooltip()
                continue
            except Exception:
                continue
            try:
                if kind == "hotkey" or kind == "command":
                    self._handle_action(str(payload))
                elif kind == "key_unlock":
                    self._apply_key_lock(False, reason=str(payload or ""))
                else:
                    self.log("未知消息：%s/%s" % (kind, payload), "warning")
            except Exception as exc:
                self.log("处理消息出错（%s/%s）：%s" % (kind, payload, exc), "warning")

    def _update_tooltip(self) -> None:
        if not self.tray.running:
            return
        payload = self.status_payload()
        tooltip = "%s · %s" % (APP_NAME, payload.get("state_label") or "待命")
        if tooltip != self._last_tooltip:
            self._last_tooltip = tooltip
            try:
                self.tray.update_tooltip(tooltip)
            except Exception:
                pass

    def _handle_action(self, ident: str) -> None:
        if ident == "start":
            ok, message = self.engine.trigger()
            self.hint(message)
            self.log(message, "info" if ok else "warning")
        elif ident == "stop":
            self.engine.stop()
            self.hint("已停止")
            self.log("已停止")
        elif ident == "panic":
            self.engine.stop()
            if self.hotkeys is not None and self.hotkeys.key_locked:
                self._apply_key_lock(False, reason="紧急停止")
            self.hint("紧急停止")
            self.log("紧急停止（F12 或设置的紧急键）")
        elif ident == "show":
            self.show_window()
        elif ident == "hide":
            self.hide_window()
        elif ident == "reset":
            self.reset_progress()
        elif ident == "reload":
            self.reload_script()
        elif ident == "toggle_hotkeys":
            self.set_hotkeys_enabled(not bool(self.cfg.get("hotkeys.enabled", True)))
        elif ident == "toggle_lock":
            self.toggle_key_lock()
        elif ident == "quit":
            self.quit_app()

    # ------------------------------------------------------------ 托盘菜单
    def _tray_menu(self):
        items = [MenuItem("show", "打开设置界面")]
        items.append(MenuItem("-", "-", separator=True))
        items.append(MenuItem("start", "开始 / 继续（按一下）"))
        items.append(MenuItem("stop", "停止"))
        items.append(MenuItem("panic", "紧急停止"))
        items.append(MenuItem("-", "-", separator=True))
        items.append(MenuItem("reset", "重置进度（从头开始）"))
        items.append(MenuItem("reload", "重新载入内容"))
        items.append(MenuItem("toggle_hotkeys", "暂停全局热键",
                              checked=not bool(self.cfg.get("hotkeys.enabled", True))))
        locked = bool(self.hotkeys.key_locked) if self.hotkeys is not None else False
        items.append(MenuItem("toggle_lock", "锁定字母键（演示模式）", checked=locked))
        items.append(MenuItem("-", "-", separator=True))
        items.append(MenuItem("quit", "退出程序"))
        return items

    # ------------------------------------------------------------ 演示模式（锁字母键）
    def toggle_key_lock(self, enabled=None) -> None:
        if enabled is None:
            enabled = not (self.hotkeys.key_locked if self.hotkeys is not None else False)
        self._apply_key_lock(bool(enabled))

    def _apply_key_lock(self, enabled: bool, reason: str = "") -> None:
        enabled = bool(enabled)
        if self.hotkeys is not None:
            try:
                self.hotkeys.set_key_lock(enabled)
            except Exception:
                pass
        self.cfg.set("lock_keys.enabled", enabled)
        try:
            self.cfg.save()
        except Exception:
            pass
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONHAND if enabled else winsound.MB_ICONASTERISK)
        except Exception:
            pass
        if enabled:
            self.log("演示模式已开启：字母键已锁住（按住 Esc 2 秒 / 托盘菜单 / 退出程序 都能解锁）", "warning")
            try:
                self.tray.notify(APP_NAME, "字母键已锁住：按住 Esc 2 秒即可解锁")
            except Exception:
                pass
            self.hint("演示模式已开启：26 个字母键已锁住，按住 Esc 2 秒解锁")
        else:
            message = "演示模式已关闭：字母键恢复正常" + (("（%s）" % reason) if reason else "")
            self.log(message)
            try:
                self.tray.notify(APP_NAME, "字母键已恢复")
            except Exception:
                pass
            self.hint(message)
        self._emit("lock", enabled)

    # ------------------------------------------------------------ 窗口
    def _form_hwnd(self) -> int:
        native = getattr(self._window, "native", None)
        if native is None:
            return 0
        try:
            return int(native.Handle.ToInt64())
        except Exception:
            try:
                return int(native.Handle)
            except Exception:
                return 0

    def _apply_window_style(self) -> None:
        hwnd = self._form_hwnd()
        if not hwnd:
            return
        try:
            if bool(self.cfg.get("behavior.show_in_taskbar", True)):
                show_in_taskbar(hwnd)
            else:
                hide_from_taskbar(hwnd)
        except Exception:
            pass

    def show_window(self) -> None:
        try:
            self._window.show()
        except Exception:
            pass
        self._set_topmost(True)
        threading.Timer(0.3, lambda: self._set_topmost(False)).start()
        hwnd = self._form_hwnd()
        if hwnd:
            try_take_foreground(hwnd)
        self._apply_window_style()

    def _set_topmost(self, value: bool) -> None:
        """置顶用纯 win32 API（线程安全）；不要跨线程设 WinForms 控件属性。"""
        hwnd = self._form_hwnd()
        if not hwnd:
            return
        try:
            user32.SetWindowPos(hwnd, -1 if value else -2, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        except Exception:
            pass

    def hide_window(self) -> None:
        try:
            self._window.hide()
        except Exception:
            pass
        if not self._hide_hint_shown:
            self._hide_hint_shown = True
            self.log("窗口已收进托盘，程序仍在后台待命")
            try:
                self.tray.notify(APP_NAME, "已收进托盘，程序仍在后台待命：按热键就能打字；"
                                           "要退出请右键托盘图标 → 退出程序。")
            except Exception:
                pass

    def _on_closing(self):
        """窗口 × 按钮：close_to_tray 时只收进托盘（返回 False 取消关闭）。"""
        if bool(self.cfg.get("behavior.close_to_tray", False)):
            self.hide_window()
            return False
        return None

    def quit_app(self) -> None:
        try:
            self.engine.stop()
        except Exception:
            pass
        try:
            self.cfg.save()
        except Exception:
            pass
        try:
            self.tray.stop()
        except Exception:
            pass
        try:
            if self._window is not None:
                self._window.destroy()
        except Exception:
            pass

    # ------------------------------------------------------------ 状态
    def status_payload(self) -> dict:
        try:
            status = self.engine.status()
        except Exception:
            return {"state": "idle", "state_label": "待命"}
        return {"state": status.get("state"),
                "state_label": STATE_LABELS.get(status.get("state"), "待命"),
                "segment": status.get("segment"),
                "segments": status.get("total_segments"),
                "step_name": status.get("step_name"),
                "percent": status.get("percent"),
                "position": status.get("position"),
                "total": status.get("total")}

    def _watch_and_show(self) -> None:
        try:
            while str(self.engine.status().get("state")) == "typing":
                time.sleep(0.3)
        except Exception:
            pass
        try:
            if self._window is not None:
                self._window.show()
        except Exception:
            pass

    # ============================================================ JS API
    def bootstrap(self) -> dict:
        bindings = self._binding_map()
        locked = bool(self.hotkeys.key_locked) if self.hotkeys is not None else False
        return {
            "app": APP_NAME, "version": __version__,
            "config_path": paths.display_path(self.cfg.path),
            "state_path": paths.display_path(paths.STATE_PATH),
            "steps": self.cfg.steps(),
            "source": self.cfg.section("source"),
            "timing": self.cfg.section("timing"),
            "human": self.cfg.section("human"),
            "hotkeys_cfg": self.cfg.section("hotkeys"),
            "behavior": self.cfg.section("behavior"),
            "safety": self.cfg.section("safety"),
            "lock": self.cfg.section("lock_keys"),
            "habits": self.cfg.section("habits"),
            "ui": self.cfg.section("ui"),
            "wallpaper": self.wallpaper_info(),
            "hotkeys": {key: bindings.get(key, "") for key in DEFAULT_BINDINGS},
            "hotkeys_pretty": {key: pretty_key(bindings.get(key, "")) for key in DEFAULT_BINDINGS},
            "hotkeys_enabled": bool(self.cfg.get("hotkeys.enabled", True)),
            "key_locked": locked,
            "habits_sample_text": habits_mod.SAMPLE_TEXT,
            "hint": self._hint_text, "hint_seq": self._hint_seq,
        }

    def get_status(self, last_event_seq=None) -> dict:
        try:
            last_seq = int(last_event_seq or 0)
        except (TypeError, ValueError):
            last_seq = 0
        locked = bool(self.hotkeys.key_locked) if self.hotkeys is not None else False
        return {"status": self.status_payload(), "hint": self._hint_text,
                "hint_seq": self._hint_seq, "events": self.take_events(last_seq),
                "key_locked": locked}

    def save_steps(self, steps) -> dict:
        try:
            self.cfg.set_steps(steps or [])
            self.cfg.save()
            self.engine.reload_text(keep_position=True)
            count = len(self.cfg.steps())
            self.log("楼层已保存（共 %d 层）" % count)
            return {"ok": True, "count": count, "hint": "楼层已保存（共 %d 层）" % count}
        except Exception as exc:
            self.log("保存楼层出错：%s" % exc, "warning")
            return {"ok": False, "hint": "保存失败：%s" % exc}

    def set_field(self, dotted: str, value) -> dict:
        """通用设置项写入：保存后按字段类型做对应生效动作。"""
        dotted = str(dotted)
        if dotted == "ui.theme":
            # 主题写入加幂等保护：相同值不落盘 + 1 秒防抖 + 值白名单，
            # 防止任何重复/幽灵触发把主题翻来翻去（曾出现主题选择被覆盖的偶发问题）。
            norm = "dark" if str(value).lower() == "dark" else "light"
            with self._theme_lock:
                if norm == str(self.cfg.get("ui.theme", "light") or "light"):
                    return {"ok": True, "hint": self._hint_text}
                if dotted == self._last_theme_write and time.time() - self._last_theme_time < 1.0:
                    return {"ok": True, "hint": self._hint_text}
                value = norm
                self._last_theme_write = dotted
                self._last_theme_time = time.time()
        try:
            dotted = str(dotted)
            self.cfg.set(dotted, value)
            self.cfg.save()
            if dotted == "behavior.input_mode":
                self.input_mode = str(value)
                try:
                    self.sink.input_mode = self.input_mode
                except Exception:
                    pass
            elif dotted == "behavior.autostart":
                self.apply_autostart()
            elif dotted == "behavior.show_in_taskbar":
                self._apply_window_style()
            elif dotted.startswith("source."):
                self.engine.reload_text(keep_position=True)
            self.log("已保存：%s" % dotted)
            return {"ok": True, "hint": "已自动保存 %s" % time.strftime("%H:%M:%S")}
        except Exception as exc:
            self.log("保存 %s 失败：%s" % (dotted, exc), "warning")
            return {"ok": False, "hint": "保存 %s 失败：%s" % (dotted, exc)}

    def save_all(self, fields) -> dict:
        try:
            for dotted, value in (fields or {}).items():
                self.cfg.set(str(dotted), value)
            self.cfg.save()
            mode = str(self.cfg.get("behavior.input_mode", "auto") or "auto")
            self.input_mode = mode
            try:
                self.sink.input_mode = mode
            except Exception:
                pass
            self.engine.reload_text(keep_position=True)
            self._restart_hotkeys()
            self.apply_autostart()
            self._apply_window_style()
            want_lock = bool(self.cfg.get("lock_keys.enabled", False))
            if self.hotkeys is not None and want_lock != self.hotkeys.key_locked:
                self._apply_key_lock(want_lock)
            self.log("设置已保存并应用")
            return {"ok": True, "hint": "设置已保存并应用"}
        except Exception as exc:
            return {"ok": False, "hint": "保存失败：%s" % exc}

    # ---- 改键 ----
    def set_hotkey(self, action: str, key_name: str) -> dict:
        action = str(action)
        if action not in DEFAULT_BINDINGS:
            return {"ok": False, "hint": "未知动作：%s" % action}
        key = str(key_name or "").strip().lower()
        if key and not is_valid_binding_name(key):
            return {"ok": False, "hint": "这个键名不能用：%s（请点「按下新键」重新捕获）" % key}
        cleared = []
        for other in DEFAULT_BINDINGS:
            if other == action:
                continue
            if key and str(self.cfg.get("hotkeys.%s_key" % other, "") or "").lower() == key:
                self.cfg.set("hotkeys.%s_key" % other, "")
                cleared.append(ACTION_NAMES[other])
        self.cfg.set("hotkeys.%s_key" % action, key)
        self.cfg.save()
        self._restart_hotkeys()
        if cleared:
            self.hint("已把「%s」改成 %s；同一个键不能绑两个动作，已自动清掉：%s"
                      % (ACTION_NAMES[action], pretty_key(key), "、".join(cleared)))
        else:
            self.hint("已把「%s」改成 %s（立刻生效，旧按键已解绑）"
                      % (ACTION_NAMES[action], pretty_key(key)))
        return {"ok": True, "key": key, "pretty": pretty_key(key),
                "cleared": cleared, "hint": self._hint_text}

    def clear_hotkey(self, action: str) -> dict:
        action = str(action)
        if action not in DEFAULT_BINDINGS:
            return {"ok": False, "hint": "未知动作：%s" % action}
        self.cfg.set("hotkeys.%s_key" % action, "")
        self.cfg.save()
        self._restart_hotkeys()
        self.hint("已清除「%s」的按键（不再绑定）" % ACTION_NAMES[action])
        return {"ok": True, "key": "", "pretty": pretty_key(""), "hint": self._hint_text}

    def reset_hotkeys(self) -> dict:
        for action, key in DEFAULT_BINDINGS.items():
            self.cfg.set("hotkeys.%s_key" % action, key)
        self.cfg.save()
        self._restart_hotkeys()
        self.hint("已恢复默认按键（立刻生效）")
        return {"ok": True, "hint": self._hint_text}

    def set_hotkeys_enabled(self, enabled) -> dict:
        enabled = bool(enabled)
        self.cfg.set("hotkeys.enabled", enabled)
        self.cfg.save()
        if enabled:
            self._restart_hotkeys()
        elif self.hotkeys is not None:
            try:
                self.hotkeys.stop()
            except Exception:
                pass
        self.log("全局热键已%s" % ("开启" if enabled else "暂停"))
        return {"ok": True, "enabled": enabled,
                "hint": "全局热键已%s" % ("开启" if enabled else "暂停")}

    def grab_foreground_process(self) -> dict:
        try:
            info = foreground_info()
            name = str(info.get("process") or "")
            if not name:
                return {"ok": False, "hint": "没有读到前台程序"}
            self.cfg.set("hotkeys.target_process", name)
            self.cfg.save()
            self.hint("已填上当前前台程序：%s" % name)
            return {"ok": True, "process": name, "hint": self._hint_text}
        except Exception as exc:
            return {"ok": False, "hint": "读取失败：%s" % exc}

    # ---- 动作按钮 ----
    def start_typing(self) -> dict:
        try:
            if self._window is not None:
                self._window.hide()
        except Exception:
            pass
        self.log("开始打字（请先点到要打字的程序）")
        threading.Timer(2.2, self._delayed_trigger).start()
        return {"ok": True, "hint": "请点一下要打字的程序（如 PyCharm），2 秒后自动开始"}

    def _delayed_trigger(self) -> None:
        try:
            ok, message = self.engine.trigger()
            self.hint(message)
            self.log(message, "info" if ok else "warning")
        finally:
            threading.Thread(target=self._watch_and_show, daemon=True).start()

    def stop_typing(self) -> dict:
        self.engine.stop()
        self.hint("已停止")
        return {"ok": True, "hint": self._hint_text}

    def hide_window_cmd(self) -> dict:
        self.hide_window()
        return {"ok": True, "hint": "已收进托盘，程序仍在后台待命"}

    def panic_stop(self) -> dict:
        self.engine.stop()
        self.hint("紧急停止")
        return {"ok": True, "hint": self._hint_text}

    def reset_progress(self) -> None:
        self.engine.stop()
        self.engine.reset()
        self.log("进度已重置，从第一段重新开始")
        self.hint("进度已重置，从第一段重新开始")

    def reset_progress_cmd(self) -> dict:
        self.reset_progress()
        return {"ok": True, "hint": self._hint_text}

    # ---- 楼层文件 ----
    def save_demo(self) -> dict:
        try:
            import webview
            result = self._window.create_file_dialog(
                _dialog_kind(webview, "SAVE"),
                save_filename="演示_%s.demo.json" % time.strftime("%Y-%m-%d_%H%M"))
            path = result[0] if isinstance(result, (list, tuple)) else result
            if not path:
                return {"ok": False, "hint": "已取消保存"}
            if not str(path).lower().endswith(".json"):
                path += ".demo.json"
            steps = [{"name": str(s.get("name") or ""), "text": str(s.get("text") or "")}
                     for s in self.cfg.steps()]
            payload = {"app": APP_NAME, "kind": "autotyper-demo", "version": 1,
                       "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"), "steps": steps}
            tmp = str(path) + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            os.replace(tmp, str(path))
            self.hint("演示已保存到 %s" % os.path.basename(str(path)))
            return {"ok": True, "count": len(steps), "hint": self._hint_text}
        except Exception as exc:
            return {"ok": False, "hint": "保存演示失败：%s" % exc}

    def load_demo(self) -> dict:
        try:
            import webview
            result = self._window.create_file_dialog(
                _dialog_kind(webview, "OPEN"), allow_multiple=False,
                file_types=("演示文件 (*.demo.json;*.json)", "所有文件 (*.*)"))
            path = result[0] if isinstance(result, (list, tuple)) and result else None
            if not path:
                return {"ok": False, "hint": "已取消载入"}
            steps = self._read_demo_file(str(path))
            self.cfg.set_steps(steps)
            self.cfg.save()
            self.engine.reload_text(keep_position=True)
            self.hint("已载入 %d 个楼层：%s" % (len(steps), os.path.basename(str(path))))
            return {"ok": True, "steps": steps, "hint": self._hint_text}
        except Exception as exc:
            return {"ok": False, "hint": "载入演示失败：%s" % exc}

    def import_steps_file(self) -> dict:
        """从文本文件导入楼层（一行一层），与 Tk 版行为一致。"""
        try:
            import webview
            result = self._window.create_file_dialog(
                _dialog_kind(webview, "OPEN"), allow_multiple=False,
                file_types=("文本文件 (*.txt;*.py)", "所有文件 (*.*)"))
            path = result[0] if isinstance(result, (list, tuple)) and result else None
            if not path:
                return {"ok": False, "hint": "已取消导入"}
            with open(str(path), "r", encoding="utf-8-sig") as handle:
                lines = handle.read().split("\n")
        except Exception as exc:
            return {"ok": False, "hint": "读不了这个文件：%s" % exc}
        steps = self.cfg.steps()
        added = 0
        for line in lines:
            if not line.strip():
                continue
            steps.append({"name": os.path.basename(str(path)), "text": line})
            added += 1
            if added >= 200:
                break
        self.cfg.set_steps(steps)
        self.cfg.save()
        self.engine.reload_text(keep_position=True)
        self.hint("已从文件导入 %d 层" % added)
        return {"ok": True, "steps": steps, "added": added, "hint": self._hint_text}

    def _read_demo_file(self, path: str) -> list:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
        steps = data.get("steps") if isinstance(data, dict) else data
        if not isinstance(steps, list) or not steps:
            raise ValueError("文件里没有找到楼层")
        result = []
        for index, item in enumerate(steps):
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip() or ("第 %d 层" % (index + 1))
                text = str(item.get("text") or "")
            elif isinstance(item, str):
                name, text = "第 %d 层" % (index + 1), item
            else:
                continue
            result.append({"name": name, "text": text})
        if not result:
            raise ValueError("文件里没有可用的楼层")
        return result[:500]

    # ---- 预览 ----
    def dry_run_preview(self) -> dict:
        try:
            lines = self.engine.preview(1)
            return {"ok": True, "lines": lines}
        except Exception as exc:
            return {"ok": False, "lines": ["预览失败：%s" % exc]}

    def next_segment_preview(self) -> dict:
        try:
            info = self.engine.next_segment_text()
        except Exception:
            info = None
        if not info:
            return {"ok": False, "hint": "已经全部打完了，想重来请点「重置进度」。"}
        return {"ok": True, "name": str(info.get("name") or ""), "text": str(info.get("text") or "")}

    # ---- 界面背景（图片 / GIF / 视频 + 毛玻璃）----
    def _wallpaper_dir(self) -> str:
        return os.path.join(paths.DATA_DIR, "assets", "wallpaper")

    def _start_wallpaper_server(self) -> None:
        if self._wallpaper_server is not None:
            return
        try:
            self._wallpaper_server = _WallpaperHTTPServer(self)
            self._wallpaper_port = self._wallpaper_server.server_address[1]
            threading.Thread(target=self._wallpaper_server.serve_forever,
                             daemon=True, name="wallpaper-http").start()
        except Exception as exc:
            self._wallpaper_server = None
            self.log("背景素材服务启动失败：%s" % exc, "warning")

    def _apply_wallpaper_file(self, name: str):
        if not name:
            self._wallpaper_file = None
            return None
        fp = os.path.join(self._wallpaper_dir(), name)
        if not os.path.exists(fp):
            self._wallpaper_file = None
            return None
        ext = os.path.splitext(name)[1].lower()
        self._wallpaper_file = fp
        self._wallpaper_ctype = WALLPAPER_CONTENT_TYPES.get(ext, "application/octet-stream")
        wtype = "gif" if ext == ".gif" else ("video" if ext in WALLPAPER_VIDEO_EXTS else "image")
        return {"type": wtype, "url": "http://127.0.0.1:%d/wallpaper" % self._wallpaper_port}

    def wallpaper_info(self):
        name = str(self.cfg.get("ui.wallpaper", "") or "")
        if not name:
            return None
        self._start_wallpaper_server()
        return self._apply_wallpaper_file(name)

    def prepare_wallpaper(self) -> dict:
        """两阶段第一步：选文件并复制为预览文件（不写配置、不切换界面）。"""
        try:
            import webview
            exts = "*.png;*.jpg;*.jpeg;*.webp;*.bmp;*.gif;*.mp4;*.webm;*.m4v;*.ogv"
            result = self._window.create_file_dialog(
                _dialog_kind(webview, "OPEN"), allow_multiple=False,
                file_types=("图片GIF视频 (%s)" % exts, "所有文件 (*.*)"))
            path = result[0] if isinstance(result, (list, tuple)) and result else None
            if not path:
                return {"ok": False, "hint": "已取消设置"}
            path = str(path)
            ext = os.path.splitext(path)[1].lower()
            if ext not in WALLPAPER_IMAGE_EXTS and ext not in WALLPAPER_VIDEO_EXTS:
                return {"ok": False, "hint": "不支持的格式 %s：图片支持 png/jpg/webp/bmp/gif，视频支持 mp4/webm" % ext}
            wdir = self._wallpaper_dir()
            os.makedirs(wdir, exist_ok=True)
            for old in os.listdir(wdir):
                if old.startswith("preview."):
                    try:
                        os.remove(os.path.join(wdir, old))
                    except OSError:
                        pass
            name = "preview" + ext
            shutil.copyfile(path, os.path.join(wdir, name))
            self._start_wallpaper_server()
            fp = os.path.join(wdir, name)
            self._preview_file = fp
            self._preview_ctype = WALLPAPER_CONTENT_TYPES.get(ext, "application/octet-stream")
            wtype = "gif" if ext == ".gif" else ("video" if ext in WALLPAPER_VIDEO_EXTS else "image")
            size_mb = round(os.path.getsize(fp) / 1048576.0, 1)
            self.log("已选择背景预览：%s（%.1f MB）" % (name, size_mb))
            return {"ok": True,
                    "preview": {"type": wtype,
                                "url": "http://127.0.0.1:%d/preview" % self._wallpaper_port,
                                "ext": ext, "size_mb": size_mb}}
        except Exception as exc:
            return {"ok": False, "hint": "选择背景失败：%s" % exc}

    def commit_wallpaper(self) -> dict:
        """两阶段第二步：把预览文件转正为当前背景并写配置。"""
        try:
            fp = self._preview_file
            if not fp or not os.path.exists(fp):
                return {"ok": False, "hint": "没有待应用的背景预览"}
            ext = os.path.splitext(fp)[1].lower()
            name = "wallpaper" + ext
            target = os.path.join(self._wallpaper_dir(), name)
            for old in os.listdir(self._wallpaper_dir()):
                if old.startswith("wallpaper."):
                    try:
                        os.remove(os.path.join(self._wallpaper_dir(), old))
                    except OSError:
                        pass
            os.replace(fp, target)
            self._preview_file = None
            self._start_wallpaper_server()
            info = self._apply_wallpaper_file(name)
            self.cfg.set("ui.wallpaper", name)
            self.cfg.save()
            self.log("已设置界面背景：%s" % name)
            self.hint("背景已应用：界面已切换为毛玻璃材质（可继续在下方调整模糊度与遮暗）")
            return {"ok": True, "wallpaper": info, "hint": self._hint_text}
        except Exception as exc:
            return {"ok": False, "hint": "应用背景失败：%s" % exc}

    def discard_preview(self) -> dict:
        try:
            wdir = self._wallpaper_dir()
            if os.path.isdir(wdir):
                for old in os.listdir(wdir):
                    if old.startswith("preview."):
                        try:
                            os.remove(os.path.join(wdir, old))
                        except OSError:
                            pass
            self._preview_file = None
            return {"ok": True}
        except Exception:
            return {"ok": True}

    def clear_wallpaper(self) -> dict:
        try:
            wdir = self._wallpaper_dir()
            if os.path.isdir(wdir):
                for old in os.listdir(wdir):
                    if old.startswith("wallpaper."):
                        try:
                            os.remove(os.path.join(wdir, old))
                        except OSError:
                            pass
            self._wallpaper_file = None
            self.cfg.set("ui.wallpaper", "")
            self.cfg.save()
            self.hint("已清除界面背景，界面恢复实体材质")
            return {"ok": True, "hint": self._hint_text}
        except Exception as exc:
            return {"ok": False, "hint": "清除背景失败：%s" % exc}

    # ---- 打字习惯校准 ----
    def habits_analyze(self, events) -> dict:
        try:
            profile = habits_mod.analyze_events(events or [])
        except habits_mod.HabitError as exc:
            return {"ok": False, "hint": str(exc)}
        except Exception as exc:
            return {"ok": False, "hint": "采集数据时出了点问题：%s" % exc}
        try:
            suggestions = habits_mod.suggest(profile, self.cfg.section("timing"),
                                             self.cfg.section("human"))
        except Exception:
            suggestions = {}
        if not suggestions:
            return {"ok": False, "hint": "还没采集到足够的按键间隔，再正常打一段试试。"}
        compare = []
        for dotted, label, _unit in HABIT_PARAM_LABELS:
            if dotted not in suggestions:
                continue
            compare.append({"dotted": dotted, "label": label,
                            "current": habit_value_text(dotted, self.cfg.get(dotted)),
                            "suggested": habit_value_text(dotted, suggestions[dotted])})
        return {"ok": True, "profile": profile, "summary": habits_mod.summarize(profile),
                "compare": compare, "suggestions": suggestions}

    def habits_apply(self, profile) -> dict:
        try:
            suggestions = habits_mod.suggest(profile or {}, self.cfg.section("timing"),
                                             self.cfg.section("human"))
        except Exception:
            suggestions = {}
        for dotted, value in suggestions.items():
            try:
                self.cfg.set(dotted, value)
            except Exception:
                continue

        def number(key: str) -> float:
            try:
                return float((profile or {}).get(key, 0) or 0)
            except (TypeError, ValueError):
                return 0.0

        applied_jitter = suggestions.get("timing.char_delay_jitter_pct")
        if applied_jitter is None:
            applied_jitter = number("jitter_pct")
        self.cfg.set("habits.calibrated_at", time.strftime("%Y-%m-%d %H:%M"))
        self.cfg.set("habits.sample_chars", int(round(number("sample_chars"))))
        self.cfg.set("habits.median_interval_ms", int(round(number("median_interval_ms"))))
        self.cfg.set("habits.jitter_pct", int(round(float(applied_jitter))))
        self.cfg.set("habits.chars_per_minute", int(round(number("chars_per_minute"))))
        self.cfg.set("habits.typo_rate", round(number("typo_rate"), 4))
        self.cfg.set("habits.applied", dict(suggestions))
        try:
            self.cfg.save()
        except Exception:
            pass
        self.engine.reload_text(keep_position=True)
        delay = suggestions.get("timing.char_delay_ms")
        jitter = suggestions.get("timing.char_delay_jitter_pct")
        parts = []
        try:
            if delay is not None:
                parts.append("每字 %d ms" % int(round(float(delay))))
            if jitter is not None:
                parts.append("抖动 %d%%" % int(round(float(jitter))))
        except (TypeError, ValueError):
            parts = []
        message = ("已按你的打字习惯自动套用：" + "、".join(parts) + "（可在 ② ③ 页手动微调）"
                   if parts else "已按你的打字习惯自动套用")
        self.hint(message)
        self.log("打字习惯校准已套用")
        return {"ok": True, "suggestions": suggestions, "hint": message}

    def habits_clear(self) -> dict:
        try:
            defaults = dict(DEFAULTS.get("habits") or {})
            for key, value in defaults.items():
                self.cfg.set("habits." + str(key),
                             dict(value) if isinstance(value, dict) else value)
            self.cfg.save()
        except Exception:
            pass
        self.hint("已清除校准记录（已套用的速度参数保持不变）")
        return {"ok": True, "hint": self._hint_text}

    # ---- 工具 ----
    def reload_script(self) -> dict:
        self.engine.reload_text(keep_position=False)
        self.log("已重新载入内容")
        self.hint("已重新载入内容")
        return {"ok": True, "hint": self._hint_text}

    def restore_defaults(self) -> dict:
        self.cfg.data = copy.deepcopy(DEFAULTS)
        self.cfg.save()
        self.engine.reload_text(keep_position=True)
        self._restart_hotkeys()
        mode = str(self.cfg.get("behavior.input_mode", "auto") or "auto")
        try:
            self.sink.input_mode = mode
        except Exception:
            pass
        self.apply_autostart()
        self.log("已恢复默认设置")
        self.hint("已恢复默认设置")
        return {"ok": True, "hint": self._hint_text}

    def apply_autostart(self) -> None:
        try:
            wanted = bool(self.cfg.get("behavior.autostart", False))
            if wanted and not autostart_present():
                set_autostart(True)
            elif not wanted and autostart_present():
                set_autostart(False)
        except Exception:
            pass

    def open_config_dir(self) -> dict:
        try:
            os.startfile(os.path.dirname(os.path.abspath(self.cfg.path)))  # noqa: S606
            return {"ok": True, "hint": "已打开配置目录"}
        except Exception as exc:
            return {"ok": False, "hint": "打开失败：%s" % exc}

    def quit_app_cmd(self) -> dict:
        self.quit_app()
        return {"ok": True}

    # ---- 自检 ----
    def report_error(self, message: str) -> None:
        print("[WEBUI-JS-ERROR]", message, flush=True)
        self.log(str(message), "warning")

    def smoke_ping(self) -> str:
        self.smoke_ok = True
        print("[SMOKE] WEBUI_SMOKE_OK —— HTML 已渲染、JS 已执行、桥接往返成功", flush=True)
        if self.smoke:
            threading.Timer(1.0, self._smoke_close).start()
        return "OK"

    def _smoke_close(self) -> None:
        try:
            if self._window is not None:
                self._window.destroy()
        except Exception:
            pass


# ------------------------------------------------------------------ 自启注册表
def _autostart_target() -> str:
    if getattr(sys, "frozen", False):
        return '"%s"' % os.path.abspath(sys.executable)
    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    launcher = pythonw if os.path.exists(pythonw) else sys.executable
    return '"%s" "%s"' % (launcher, os.path.join(paths.PROGRAM_DIR, "AutoTyper.pyw"))


def autostart_present() -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
            value, _ = winreg.QueryValueEx(key, "AutoTyperStandalone")
            return bool(value)
    except Exception:
        return False


def set_autostart(enabled: bool) -> bool:
    try:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                              r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
            if enabled:
                winreg.SetValueEx(key, "AutoTyperStandalone", 0, winreg.REG_SZ, _autostart_target())
            else:
                try:
                    winreg.DeleteValue(key, "AutoTyperStandalone")
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False


def _signal_existing() -> None:
    try:
        hwnd = int(user32.FindWindowW(TrayIcon.CLASS_NAME, None) or 0)
        if hwnd:
            user32.PostMessageW(hwnd, WM_SHOW_SETTINGS, 0, 0)
    except Exception:
        pass


def _acquire_mutex():
    """抢单实例互斥体；拿到返回句柄，已有实例返回 None（不创建任何钩子/托盘）。"""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        handle = kernel32.CreateMutexW(None, True, MUTEX_NAME)
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            return None
        return handle
    except Exception as exc:
        _default_log("互斥体创建失败（忽略）：%s" % exc, "warning")
        return 0  # 失败时按"没有别的实例"处理


def load_html() -> str:
    with open(HTML_PATH, "r", encoding="utf-8") as handle:
        return handle.read()


def _dialog_kind(webview, name: str):
    """pywebview 6.x 的 FileDialog.OPEN/SAVE 枚举；旧版回退到 *_DIALOG 常量。"""
    fd = getattr(webview, "FileDialog", None)
    if fd is not None and hasattr(fd, name):
        return getattr(fd, name)
    return getattr(webview, name + "_DIALOG")


def _start_webview(backend: WebUIBackend, start_hidden: bool, smoke: bool) -> int:
    import webview
    window = webview.create_window(
        title="%s · 设置" % APP_NAME,
        html=load_html(), js_api=backend,
        width=960, height=760, min_size=(820, 620),
        hidden=start_hidden,
        background_color="#f4f6fa")
    backend.attach(window)
    window.events.closing += backend._on_closing
    window.events.shown += backend._apply_window_style

    def _ensure_shown():
        # 隐藏启动时 WinForms 的 Form.Shown 永不触发，pywebview 的 events.shown 一直不 set，
        # 之后 window.hide() 内部 shown.wait(20) 会卡 20 秒（表现为点"开始打字"没反应）。
        # 窗口首次显示时由 Form.Shown 正常触发；这里 2 秒后兜底 set，重复 set 无副作用。
        time.sleep(2.0)
        try:
            window.events.shown.set()
        except Exception:
            pass

    hard_timeout = threading.Timer(15.0, backend._smoke_close)
    if smoke:
        hard_timeout.daemon = True
        hard_timeout.start()
    try:
        webview.start(func=_ensure_shown)
    finally:
        hard_timeout.cancel()
        backend.shutdown()
    if smoke:
        ok = bool(backend.smoke_ok)
        print("[SMOKE] 结果：%s" % ("通过" if ok else "未通过（页面没有回调 smoke_ping）"), flush=True)
        return 0 if ok else 2
    return 0


def run_webui(smoke: bool = False) -> int:
    """开发运行入口；smoke=True 时自动验证后关闭并返回 0/2。"""
    try:
        import webview  # noqa: F401
    except ImportError:
        print("缺少依赖：请先运行  pip install pywebview pythonnet")
        return 3
    enable_dpi_awareness()
    backend = WebUIBackend(smoke=smoke)
    return _start_webview(backend, start_hidden=False, smoke=smoke)


def main(argv=None) -> int:
    """生产入口：单实例、托盘、隐藏启动、--settings/--hidden/--config。"""
    _devnull_guard()
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--version" in argv or "-v" in argv:
        print("%s %s" % (APP_NAME, __version__))
        return 0
    if "--selftest" in argv:
        sys.dont_write_bytecode = True
        paths.seed_bundled_files()
        from .app import run_selftest
        return run_selftest("--with-windows" in argv)
    if "--dry-run" in argv:
        cfg = load_config()
        engine = TypingEngine(cfg, sink=SendInputSink())
        for line in engine.preview(1):
            print(line)
        return 0
    config_path = ""
    for index, item in enumerate(argv):
        if item == "--config" and index + 1 < len(argv):
            config_path = os.path.abspath(argv[index + 1])
    paths.seed_bundled_files()
    try:
        import tempfile
        os.chdir(tempfile.gettempdir())
    except Exception:
        pass
    enable_dpi_awareness()
    try:
        import webview  # noqa: F401
    except ImportError:
        print("缺少依赖：请先运行  pip install pywebview pythonnet")
        return 3
    # 单实例互斥必须在创建托盘/热钩子之前抢：否则第二个实例会先注册同名托盘窗口类，
    # 之后 FindWindowW 唤出设置窗口时可能把消息发给已退出实例的窗口，表现为"点了没反应"。
    mutex = _acquire_mutex()
    if mutex is None:
        _signal_existing()
        return 0
    backend = WebUIBackend(config_path=config_path)
    backend._mutex = mutex
    start_hidden = bool(backend.cfg.get("behavior.start_hidden", True))
    if "--settings" in argv:
        start_hidden = False
    if "--hidden" in argv:
        start_hidden = True
    return _start_webview(backend, start_hidden=start_hidden, smoke=False)
