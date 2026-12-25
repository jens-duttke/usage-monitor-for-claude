"""
Windows Popup Host
===================

Owns everything about the popup window that is specific to Windows: extended
window styles, the layered-window transparency used while the content is
measured, tray-anchored positioning, the dismiss watch built from low-level
hooks, and the pinned-popup drag.

The popup's data flow and orchestration live in
:mod:`usage_monitor_for_claude.popup`; this module never touches usage data.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import logging
import threading
from pathlib import Path
from time import monotonic_ns
from typing import Any, Callable

__all__ = ['FRESH_HOST_ON_OPEN', 'OPEN_TIMEOUT', 'PREWARM_WINDOW', 'REUSE_WINDOW', 'WINDOW_KWARGS', 'PopupHost', 'popup_url', 'reload_popup']

log = logging.getLogger(__name__)

# Extra ``webview.create_window`` options for this platform.  A non-resizable
# window is what keeps the frameless popup from being dragged by its edges.
WINDOW_KWARGS = {'resizable': False, 'shadow': False}

# Keep a controller alive from startup. Creating new ones can fail with
# RPC_E_DISCONNECTED after a WebView2 runtime update.
REUSE_WINDOW = True
PREWARM_WINDOW = True
# Each opening owns its dismiss hooks and their message pump.
FRESH_HOST_ON_OPEN = True
# Seconds an opening may take to become visible before its window is discarded.
OPEN_TIMEOUT = 15.0

_BASELINE_DPI = 96
# A measured text scaling factor within this distance of 1.0 counts as none.
# It only absorbs floating-point noise: the Text size slider moves in 1% steps
# and WebView2 applies every one of them, so a wider tolerance cuts off content.
_TEXT_SCALE_THRESHOLD = 0.005
_GWL_EXSTYLE = -20
_WS_EX_APPWINDOW = 0x00040000
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_LAYERED = 0x00080000
_LWA_ALPHA = 0x00000002
_SWP_NOSIZE = 0x0001
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_WM_QUIT = 0x0012
_MARGIN = 12

# Seconds to wait before acting on a foreground change, to ride out the focus
# bounce WebView2 causes between its host and renderer process on every click
# inside the content area.
_FOREGROUND_SETTLE = 0.2

# LRESULT is LONG_PTR: 64-bit on Win64.  A narrower return type leaves the
# upper half of RAX undefined, and Windows reads any nonzero value from a
# low-level hook as "consume this input".
_LRESULT = ctypes.wintypes.LPARAM
_HOOKPROC = ctypes.WINFUNCTYPE(_LRESULT, ctypes.c_int, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM)

# Hook handles are pointer-sized; the default c_int return would truncate them on 64-bit.
ctypes.windll.user32.SetWindowsHookExW.argtypes = [ctypes.c_int, _HOOKPROC, ctypes.wintypes.HINSTANCE, ctypes.wintypes.DWORD]
ctypes.windll.user32.SetWindowsHookExW.restype = ctypes.wintypes.HHOOK
ctypes.windll.user32.UnhookWindowsHookEx.argtypes = [ctypes.wintypes.HHOOK]
ctypes.windll.user32.UnhookWindowsHookEx.restype = ctypes.wintypes.BOOL
ctypes.windll.user32.CallNextHookEx.argtypes = [ctypes.wintypes.HHOOK, ctypes.c_int, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM]
ctypes.windll.user32.CallNextHookEx.restype = _LRESULT
ctypes.windll.user32.SetWinEventHook.restype = ctypes.wintypes.HANDLE
ctypes.windll.user32.UnhookWinEvent.argtypes = [ctypes.wintypes.HANDLE]
ctypes.windll.user32.UnhookWinEvent.restype = ctypes.wintypes.BOOL


def popup_url(path: Path) -> str:
    """Return the bundled popup path for pywebview's local server."""
    return str(path)


def reload_popup(window: Any, path: Path) -> None:
    """Navigate the existing controller to a new copy of the bundled document."""
    # Reassigning the same URL through pywebview 6.2.1 can skip its loaded event.
    window.load_url(f'{popup_url(path)}?open={monotonic_ns()}')


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ('cbSize', ctypes.wintypes.DWORD),
        ('rcMonitor', ctypes.wintypes.RECT),
        ('rcWork', ctypes.wintypes.RECT),
        ('dwFlags', ctypes.wintypes.DWORD),
    ]


class PopupHost:
    """Window mechanics for the popup on Windows."""

    def __init__(self, window: Any, width: int) -> None:
        self._window = window
        self._width = width
        self._text_scale = 1.0
        self._hwnd = 0
        self._pump_tid = 0
        self._drag_offset = (0, 0)
        self._drag_start_dpi = 0
        self._dragging = False

    def prepare(self) -> None:
        """Put the window on screen but fully transparent.

        The content must be laid out before its height is known, and the
        window must be shown for that.  Hiding it behind zero alpha keeps the
        resize and move that follow invisible.
        """
        self._hwnd = self._window.native.Handle.ToInt32()

        self._make_transparent()
        self._set_content_visible(True)
        self._window.show()
        self._text_scale = self._measure_text_scale()

    def reveal(self) -> None:
        """Make the prepared window visible by dropping the layered style."""
        ex_style = ctypes.windll.user32.GetWindowLongW(self._hwnd, _GWL_EXSTYLE)
        ctypes.windll.user32.SetWindowLongW(self._hwnd, _GWL_EXSTYLE, ex_style & ~_WS_EX_LAYERED)

    def hide(self) -> None:
        """Hide the popup and stop its page from rendering, keeping the WebView2 controller alive.

        The content must go first: inside a window that is already hidden,
        WinForms does not pass the change on to WebView2.  Zero alpha keeps
        the user from seeing the emptied window.  A failure to hide the
        content must not keep the popup from closing.
        """
        if self._hwnd:
            self._make_transparent()
        try:
            self._set_content_visible(False)
        except Exception as exc:
            log.warning('Usage popup content could not be hidden (%s). It may keep rendering until the next opening.', type(exc).__name__)
        self._window.hide()

    def apply_geometry(self, height: int, *, keep_position: bool) -> None:
        """Resize to *height* and, unless *keep_position*, move to the tray anchor.

        pywebview 6.x ``resize()`` applies DPI scaling internally (consistent
        with ``move()``), so both expect logical pixels.  Physical dimensions
        are still computed for the anchor, which needs them to calculate the
        correct logical position against the physical work-area coordinates
        returned by Win32.

        *height* is in CSS pixels.  The window is sized to the content times
        the text scaling factor (see :meth:`_measure_text_scale`), so scaled
        content is not cut off.
        """
        scale = self._scale()
        logical_width, logical_height = self._logical_size(height)
        physical_width = int(logical_width * scale)
        physical_height = int(logical_height * scale)

        self._window.resize(logical_width, logical_height)
        if keep_position:
            return

        x, y = self._anchor(physical_width, physical_height, scale)
        self._window.move(x, y)

    def watch_dismiss(self, should_dismiss: Callable[[], bool], is_running: Callable[[], bool]) -> None:
        """Block until the popup should close or :meth:`stop_watch` is called.

        Combines three Win32 mechanisms in a single message pump:

        * ``WH_MOUSE_LL`` - catches clicks outside the popup bounds
        * ``WH_KEYBOARD_LL`` - catches Escape even without focus
        * ``EVENT_SYSTEM_FOREGROUND`` - catches Alt-Tab, browser open, etc.
        """
        this_thread = ctypes.windll.kernel32.GetCurrentThreadId()

        # Force creation of this thread's message queue before publishing the
        # thread id, so a WM_QUIT posted by stop_watch() from another thread
        # cannot be lost in the queue-creation window.
        msg = ctypes.wintypes.MSG()
        ctypes.windll.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # PM_NOREMOVE
        self._pump_tid = this_thread

        def _post_quit() -> None:
            if should_dismiss():
                ctypes.windll.user32.PostThreadMessageW(this_thread, _WM_QUIT, 0, 0)

        call_next = ctypes.windll.user32.CallNextHookEx

        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [('pt', ctypes.wintypes.POINT), ('mouseData', ctypes.wintypes.DWORD),
                        ('flags', ctypes.wintypes.DWORD), ('time', ctypes.wintypes.DWORD),
                        ('dwExtraInfo', ctypes.POINTER(ctypes.c_ulong))]

        @_HOOKPROC
        def mouse_proc(code, wparam, lparam):
            if code >= 0 and wparam == 0x0201 and self._hwnd:  # WM_LBUTTONDOWN
                rect = ctypes.wintypes.RECT()
                ctypes.windll.user32.GetWindowRect(self._hwnd, ctypes.byref(rect))
                info = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                if not (rect.left <= info.pt.x <= rect.right and rect.top <= info.pt.y <= rect.bottom):
                    _post_quit()
            return call_next(None, code, wparam, lparam)

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [('vkCode', ctypes.wintypes.DWORD), ('scanCode', ctypes.wintypes.DWORD),
                        ('flags', ctypes.wintypes.DWORD), ('time', ctypes.wintypes.DWORD),
                        ('dwExtraInfo', ctypes.POINTER(ctypes.c_ulong))]

        @_HOOKPROC
        def kb_proc(code, wparam, lparam):
            if code >= 0 and wparam == 0x0100:  # WM_KEYDOWN
                info = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if info.vkCode == 0x1B:  # VK_ESCAPE
                    _post_quit()
            return call_next(None, code, wparam, lparam)

        winevent_callback = ctypes.WINFUNCTYPE(
            None, ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD, ctypes.wintypes.HWND,
            ctypes.wintypes.LONG, ctypes.wintypes.LONG, ctypes.wintypes.DWORD, ctypes.wintypes.DWORD,
        )

        settle_timer: threading.Timer | None = None

        def _delayed_foreground_check() -> None:
            """Dismiss only if focus is still outside the popup after the delay."""
            if not self._hwnd or not should_dismiss():
                return
            foreground = ctypes.windll.user32.GetForegroundWindow()
            if self._owns_window(foreground):
                return
            _post_quit()

        @winevent_callback
        def fg_proc(_hook, _event, hwnd, _id_obj, _id_child, _thread, _time):
            nonlocal settle_timer
            if not self._hwnd or self._owns_window(hwnd):
                return
            if settle_timer is not None:
                settle_timer.cancel()
            settle_timer = threading.Timer(_FOREGROUND_SETTLE, _delayed_foreground_check)
            settle_timer.daemon = True
            settle_timer.start()

        mouse_hook = ctypes.windll.user32.SetWindowsHookExW(14, mouse_proc, None, 0)  # WH_MOUSE_LL
        kb_hook = ctypes.windll.user32.SetWindowsHookExW(13, kb_proc, None, 0)  # WH_KEYBOARD_LL
        # EVENT_SYSTEM_FOREGROUND with WINEVENT_SKIPOWNPROCESS
        fg_hook = ctypes.windll.user32.SetWinEventHook(0x0003, 0x0003, None, fg_proc, 0, 0, 0x0002)

        try:
            while is_running() and ctypes.windll.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                pass
        finally:
            if settle_timer is not None:
                settle_timer.cancel()
            ctypes.windll.user32.UnhookWindowsHookEx(mouse_hook)
            ctypes.windll.user32.UnhookWindowsHookEx(kb_hook)
            ctypes.windll.user32.UnhookWinEvent(fg_hook)
            self._pump_tid = 0

    def stop_watch(self) -> None:
        """Wake the dismiss-watch pump so it can remove its hooks and exit.

        The pump blocks inside ``GetMessageW`` and re-checks its running flag
        only after a message arrives, so clearing the flag alone is not enough
        - especially while pinned, where the user-dismissal path never posts.
        """
        if self._pump_tid:
            ctypes.windll.user32.PostThreadMessageW(self._pump_tid, _WM_QUIT, 0, 0)

    def begin_drag(self) -> bool:
        """Anchor the cursor to the window for a pinned-popup drag.

        Records the physical offset between the cursor and the window's
        top-left corner.  Dragging is then done entirely in physical screen
        coordinates, which keeps the cursor anchored even across monitors with
        different DPI scaling, where logical-pixel deltas would jump at the
        boundary.
        """
        if not self._hwnd:
            return False

        cursor = ctypes.wintypes.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(cursor))
        rect = ctypes.wintypes.RECT()
        ctypes.windll.user32.GetWindowRect(self._hwnd, ctypes.byref(rect))
        self._drag_offset = (cursor.x - rect.left, cursor.y - rect.top)
        self._drag_start_dpi = self._dpi()
        self._dragging = True

        return True

    def drag(self) -> bool:
        """Reposition the popup so the cursor keeps its initial grab offset.

        Each step computes the absolute window position from the current
        physical cursor position, so out-of-order calls converge on the right
        spot instead of accumulating drift.
        """
        if not self._dragging or not self._hwnd:
            return False

        cursor = ctypes.wintypes.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(cursor))
        x = cursor.x - self._drag_offset[0]
        y = cursor.y - self._drag_offset[1]
        ctypes.windll.user32.SetWindowPos(self._hwnd, 0, x, y, 0, 0, _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE)

        return True

    def end_drag(self, height: int) -> None:
        """Finish a drag and correct the size after a cross-monitor DPI change.

        Crossing a monitor boundary triggers Windows' Per-Monitor-V2 rescale,
        which can race with pywebview's size handling and leave the popup
        mis-sized.  Re-asserting the size once, against the destination
        monitor's DPI, makes the final dimensions deterministic.  Position is
        preserved by ``resize``'s default top-left fix point.
        """
        self._dragging = False
        if not self._hwnd:
            return

        if self._dpi() != self._drag_start_dpi:
            self._window.resize(*self._logical_size(height))

    def _make_transparent(self) -> None:
        """Give the window zero alpha and keep it off the taskbar.

        WinForms sets ``WS_EX_APPWINDOW`` by default, which forces a taskbar
        button even when ``WS_EX_TOOLWINDOW`` is present - both must be fixed.
        ``WS_EX_LAYERED`` is what makes the alpha trick possible.
        """
        ex_style = ctypes.windll.user32.GetWindowLongW(self._hwnd, _GWL_EXSTYLE)
        ctypes.windll.user32.SetWindowLongW(
            self._hwnd, _GWL_EXSTYLE,
            (ex_style | _WS_EX_TOOLWINDOW | _WS_EX_LAYERED) & ~_WS_EX_APPWINDOW,
        )
        ctypes.windll.user32.SetLayeredWindowAttributes(self._hwnd, 0, 0, _LWA_ALPHA)

    def _set_content_visible(self, visible: bool) -> None:
        """Show or hide the WebView2 control inside the window.

        Hiding only the window leaves the page's ``visibilityState`` at
        ``visible``: Chromium then keeps rendering every running animation
        into a window nobody sees.
        """
        from System import Action  # type: ignore[import-untyped]  # .NET import via pythonnet

        form = self._window.native

        def _apply() -> None:
            form.browser.webview.Visible = visible

        form.Invoke(Action(_apply))

    def _logical_size(self, height: int) -> tuple[int, int]:
        """Return the window size in logical pixels for a content *height* in CSS pixels."""
        return round(self._width * self._text_scale), round(height * self._text_scale)

    def _measure_text_scale(self) -> float:
        """Measure the scale WebView2 applies to the page on top of the DPI scale.

        WebView2 renders at its rasterization scale, the monitor's DPI scale
        combined with the Windows text scaling factor (Settings >
        Accessibility > Text size), and ``window.devicePixelRatio`` reports
        it.  pywebview's ``resize()`` and ``move()`` apply only the DPI scale,
        so the window needs the text scaling times the CSS size.  Dividing by
        the window's own DPI scale isolates that factor and stays correct on
        any monitor.  Returns 1.0 when the ratio or the DPI cannot be read, or
        when the factor lies within ``_TEXT_SCALE_THRESHOLD`` of 1.0.
        """
        try:
            device_ratio = self._window.evaluate_js('window.devicePixelRatio')
        except Exception:
            return 1.0

        if isinstance(device_ratio, bool) or not isinstance(device_ratio, (int, float)) or device_ratio <= 0:
            return 1.0

        dpi_scale = self._scale()
        if dpi_scale <= 0:
            return 1.0

        text_scale = device_ratio / dpi_scale
        if abs(text_scale - 1) <= _TEXT_SCALE_THRESHOLD:
            return 1.0

        return text_scale

    def _owns_window(self, hwnd: int) -> bool:
        """Return True if *hwnd* is the popup itself or one of its children."""
        if hwnd == self._hwnd:
            return True
        if ctypes.windll.user32.IsChild(self._hwnd, hwnd):
            return True

        return ctypes.windll.user32.GetAncestor(hwnd, 3) == self._hwnd  # GA_ROOTOWNER

    def _dpi(self) -> int:
        """Return the popup's DPI, falling back to the system DPI."""
        return ctypes.windll.user32.GetDpiForWindow(self._hwnd) or ctypes.windll.user32.GetDpiForSystem()

    def _scale(self) -> float:
        """Return the popup's DPI scale factor."""
        return self._dpi() / _BASELINE_DPI

    def _anchor(self, physical_width: int, physical_height: int, scale: float) -> tuple[int, int]:
        """Calculate the popup position near the system tray.

        Returns logical (x, y) coordinates; callers that need physical pixels
        must multiply by the DPI scale factor.
        """
        tray_hwnd = ctypes.windll.user32.FindWindowW('Shell_TrayWnd', None)
        hmon = ctypes.windll.user32.MonitorFromWindow(tray_hwnd, 2)  # MONITOR_DEFAULTTONEAREST

        mon_info = _MONITORINFO()
        mon_info.cbSize = ctypes.sizeof(_MONITORINFO)
        ctypes.windll.user32.GetMonitorInfoW(hmon, ctypes.byref(mon_info))
        mon = mon_info.rcMonitor
        work = mon_info.rcWork

        if work.left > mon.left:    # left-side taskbar
            x = work.left + _MARGIN
        else:
            x = work.right - physical_width - _MARGIN

        if work.top > mon.top:      # top taskbar
            y = work.top + _MARGIN
        else:
            y = work.bottom - physical_height - _MARGIN

        return int(x / scale), int(y / scale)
