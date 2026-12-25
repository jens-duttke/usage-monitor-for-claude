"""
Windows Popup Host Tests
=========================

Unit tests for the Win32 popup host: tray anchoring, DPI-aware geometry, the
pinned-popup drag and the signatures of the dismiss-watch hooks.  The module
reaches into ``ctypes.windll`` at import time, so the whole file is skipped off
Windows.
"""
from __future__ import annotations

import ctypes
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

if sys.platform != 'win32':
    raise unittest.SkipTest('Win32 popup host is only usable on Windows')

import ctypes.wintypes  # noqa: E402

from usage_monitor_for_claude.platforms.popup_win32 import (  # noqa: E402
    _BASELINE_DPI, _GWL_EXSTYLE, _HOOKPROC, _LWA_ALPHA, _MONITORINFO, _SWP_NOACTIVATE, _SWP_NOSIZE, _SWP_NOZORDER, _TEXT_SCALE_THRESHOLD, _WS_EX_APPWINDOW,
    _WS_EX_LAYERED, _WS_EX_TOOLWINDOW, PopupHost, popup_url, reload_popup,
)

WIDTH = 340


def _host(window=None):
    """Build a host with a mocked pywebview window and a known handle."""
    host = PopupHost(window or MagicMock(), WIDTH)
    host._hwnd = 12345

    return host


def _monitor_filler(work_left, work_top, work_right, work_bottom, mon_left=0, mon_top=0):
    """Return a GetMonitorInfoW side effect that reports the given bounds."""
    def fill(_hmon, ptr):
        info = ctypes.cast(ptr, ctypes.POINTER(_MONITORINFO)).contents
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        info.rcMonitor.left = mon_left
        info.rcMonitor.top = mon_top
        info.rcMonitor.right = work_right
        info.rcMonitor.bottom = work_bottom
        info.rcWork.left = work_left
        info.rcWork.top = work_top
        info.rcWork.right = work_right
        info.rcWork.bottom = work_bottom

    return fill


class TestAnchor(unittest.TestCase):
    """Tests for popup placement near the tray.

    ``_anchor`` receives physical-pixel dimensions (the actual window size
    after DPI scaling) and work-area bounds in physical pixels.  It returns
    logical coordinates suitable for pywebview's ``move()``.
    """

    def _call(self, work_left, work_top, work_right, work_bottom, dpi, physical_width, physical_height,
              mon_left=0, mon_top=0):
        host = _host()
        with patch('ctypes.windll.user32.FindWindowW', return_value=99999), \
             patch('ctypes.windll.user32.MonitorFromWindow', return_value=11111), \
             patch('ctypes.windll.user32.GetMonitorInfoW',
                   side_effect=_monitor_filler(work_left, work_top, work_right, work_bottom, mon_left, mon_top)):
            return host._anchor(physical_width, physical_height, dpi / _BASELINE_DPI)

    def test_bottom_right_at_100_percent_scaling(self):
        """At 100% DPI, popup aligns to bottom-right of work area."""
        x, y = self._call(0, 0, 1920, 1040, _BASELINE_DPI, 340, 400)
        self.assertEqual(x, 1920 - 340 - 12)
        self.assertEqual(y, 1040 - 400 - 12)

    def test_bottom_right_at_125_percent_scaling(self):
        """At 125% DPI, logical coordinates place the popup within the work area."""
        scale = 120 / _BASELINE_DPI
        pw, ph = int(340 * scale), int(400 * scale)
        x, y = self._call(0, 0, 2400, 1300, 120, pw, ph)
        self.assertEqual(x, int((2400 - pw - 12) / scale))
        self.assertEqual(y, int((1300 - ph - 12) / scale))

    def test_bottom_right_at_150_percent_scaling(self):
        """At 150% DPI, logical coordinates place the popup within the work area."""
        scale = 144 / _BASELINE_DPI
        pw, ph = int(340 * scale), int(400 * scale)
        x, y = self._call(0, 0, 2880, 1560, 144, pw, ph)
        self.assertEqual(x, int((2880 - pw - 12) / scale))
        self.assertEqual(y, int((1560 - ph - 12) / scale))

    def test_taskbar_on_left(self):
        """When the taskbar is on the left, the popup goes to the left edge."""
        x, y = self._call(60, 0, 1920, 1080, _BASELINE_DPI, 340, 400)
        self.assertEqual(x, 60 + 12)
        self.assertEqual(y, 1080 - 400 - 12)

    def test_taskbar_on_top(self):
        """When the taskbar is on top, the popup goes to the top edge."""
        x, y = self._call(0, 40, 1920, 1080, _BASELINE_DPI, 340, 400)
        self.assertEqual(x, 1920 - 340 - 12)
        self.assertEqual(y, 40 + 12)

    def test_popup_fits_within_work_area_at_125_percent(self):
        """The popup's physical extent must not exceed the work area at 125% scaling."""
        scale = 120 / _BASELINE_DPI
        pw, ph = int(340 * scale), int(400 * scale)
        x, y = self._call(0, 0, 2400, 1300, 120, pw, ph)
        self.assertLessEqual(x * scale + pw, 2400)
        self.assertLessEqual(y * scale + ph, 1300)

    def test_taskbar_on_bottom_when_monitor_offset_left(self):
        """Popup goes to bottom-right even when the primary monitor is not at virtual x=0.

        Regression: comparing ``work.left > 0`` instead of ``work.left >
        mon.left`` fired whenever a secondary monitor sat to the left of the
        primary, putting the popup at the left edge instead of the corner.
        """
        x, y = self._call(1920, 0, 3840, 1040, _BASELINE_DPI, 340, 400, mon_left=1920)
        self.assertEqual(x, 3840 - 340 - 12)
        self.assertEqual(y, 1040 - 400 - 12)


class TestApplyGeometry(unittest.TestCase):
    """Tests for DPI-aware resize and positioning."""

    def _call(self, css_height, dpi, keep_position=False, window_dpi=None):
        window = MagicMock()
        host = _host(window)
        with patch('ctypes.windll.user32.GetDpiForWindow', return_value=dpi if window_dpi is None else window_dpi), \
             patch('ctypes.windll.user32.GetDpiForSystem', return_value=dpi), \
             patch('ctypes.windll.user32.FindWindowW', return_value=99999), \
             patch('ctypes.windll.user32.MonitorFromWindow', return_value=11111), \
             patch('ctypes.windll.user32.GetMonitorInfoW', side_effect=_monitor_filler(0, 0, 1920, 1040)):
            host.apply_geometry(css_height, keep_position=keep_position)

        return window

    def test_resize_at_100_percent(self):
        """At 100% DPI, resize uses CSS pixels directly."""
        self._call(500, 96).resize.assert_called_once_with(WIDTH, 500)

    def test_resize_at_125_percent(self):
        """At 125% DPI, resize receives logical pixels; pywebview scales internally."""
        self._call(500, 120).resize.assert_called_once_with(WIDTH, 500)

    def test_resize_at_150_percent(self):
        """At 150% DPI, resize receives logical pixels; pywebview scales internally."""
        self._call(500, 144).resize.assert_called_once_with(WIDTH, 500)

    def test_move_receives_logical_coordinates(self):
        """move() receives logical coordinates regardless of DPI."""
        x, y = self._call(500, 120).move.call_args[0]
        self.assertLess(x, 1920)
        self.assertLess(y, 1040)

    def test_window_fits_within_work_area_at_125_percent(self):
        """After resize + move at 125% DPI, the window stays within the work area."""
        scale = 120 / _BASELINE_DPI
        window = self._call(500, 120)
        resize_w, resize_h = window.resize.call_args[0]
        move_x, move_y = window.move.call_args[0]
        self.assertLessEqual((move_x + resize_w) * scale, 1920)
        self.assertLessEqual((move_y + resize_h) * scale, 1040)

    def test_falls_back_to_system_dpi_when_window_dpi_unavailable(self):
        """A window DPI of 0 falls back to the system DPI."""
        window = MagicMock()
        host = _host(window)
        with patch('ctypes.windll.user32.GetDpiForWindow', return_value=0), \
             patch('ctypes.windll.user32.GetDpiForSystem', return_value=144) as mock_system_dpi, \
             patch('ctypes.windll.user32.FindWindowW', return_value=99999), \
             patch('ctypes.windll.user32.MonitorFromWindow', return_value=11111), \
             patch('ctypes.windll.user32.GetMonitorInfoW', side_effect=_monitor_filler(0, 0, 1920, 1040)):
            host.apply_geometry(500, keep_position=False)

        mock_system_dpi.assert_called()
        window.resize.assert_called_once_with(WIDTH, 500)

    def test_kept_position_resizes_without_moving(self):
        """A moved pinned popup keeps its position when the content height changes."""
        window = self._call(500, _BASELINE_DPI, keep_position=True)
        window.resize.assert_called_once_with(WIDTH, 500)
        window.move.assert_not_called()


def _pythonnet_stub():
    """Stand in for pythonnet's ``System`` namespace, which exists only once the CLR is loaded."""
    return patch.dict(sys.modules, {'System': MagicMock(Action=lambda function: function)})


class TestContentVisibility(unittest.TestCase):
    """Tests for hiding the WebView2 control together with the window."""

    def setUp(self):
        self.window = MagicMock()
        self.control = self.window.native.browser.webview
        self.window.native.Invoke.side_effect = lambda action: action()
        for active_patch in (_pythonnet_stub(), patch('ctypes.windll.user32')):
            active_patch.start()
            self.addCleanup(active_patch.stop)

    def test_hide_hides_the_control_before_the_window(self):
        """WinForms ignores a change to the control once its window is hidden."""
        self.control.Visible = True
        visible_during_hide = []
        self.window.hide.side_effect = lambda: visible_during_hide.append(self.control.Visible)

        _host(self.window).hide()

        self.assertEqual(visible_during_hide, [False])

    def test_hide_makes_the_window_transparent_before_emptying_it(self):
        """The user never sees the popup without its content."""
        host = _host(self.window)
        self.control.Visible = True
        visible_when_transparent = []
        with patch.object(host, '_make_transparent', side_effect=lambda: visible_when_transparent.append(self.control.Visible)):
            host.hide()

        self.assertEqual(visible_when_transparent, [True])

    def test_make_transparent_sets_zero_alpha_and_keeps_unrelated_styles(self):
        """Only the taskbar and layering bits change, and the alpha drops to zero."""
        unrelated_style = 0x00000008
        with patch('ctypes.windll.user32.GetWindowLongW', return_value=unrelated_style | _WS_EX_APPWINDOW), \
             patch('ctypes.windll.user32.SetWindowLongW') as set_style, \
             patch('ctypes.windll.user32.SetLayeredWindowAttributes') as set_alpha:
            _host(self.window)._make_transparent()

        set_style.assert_called_once_with(12345, _GWL_EXSTYLE, unrelated_style | _WS_EX_TOOLWINDOW | _WS_EX_LAYERED)
        set_alpha.assert_called_once_with(12345, 0, 0, _LWA_ALPHA)

    def test_hide_without_a_handle_touches_no_window_style(self):
        """A popup closed before it was prepared has no handle to restyle."""
        host = _host(self.window)
        host._hwnd = 0
        with patch.object(host, '_make_transparent') as make_transparent:
            host.hide()

        make_transparent.assert_not_called()
        self.window.hide.assert_called_once_with()

    def test_hide_survives_a_failing_control(self):
        """The popup still closes when the control cannot be hidden, and the failure is logged."""
        self.window.native.Invoke.side_effect = RuntimeError('disposed')

        with self.assertLogs('usage_monitor_for_claude.platforms.popup_win32', level='WARNING'):
            _host(self.window).hide()

        self.window.hide.assert_called_once_with()

    def test_prepare_shows_the_control_before_the_window(self):
        """A reopened popup gets its content back before the window is shown."""
        self.control.Visible = False
        visible_during_show = []
        self.window.show.side_effect = lambda: visible_during_show.append(self.control.Visible)

        _prepare(self.window)

        self.assertEqual(visible_during_show, [True])


def _prepare(window, dpi=96):
    """Run prepare() for a host on *window* with the popup at *dpi*, and return the host."""
    host = _host(window)
    with _pythonnet_stub(), \
         patch('ctypes.windll.user32.GetWindowLongW', return_value=0), \
         patch('ctypes.windll.user32.SetWindowLongW'), \
         patch('ctypes.windll.user32.SetLayeredWindowAttributes'), \
         patch('ctypes.windll.user32.GetDpiForWindow', return_value=dpi), \
         patch('ctypes.windll.user32.GetDpiForSystem', return_value=dpi):
        host.prepare()

    return host


def _measured_text_scale(device_ratio, dpi=96, raises=False):
    """Run prepare() against a window reporting *device_ratio* and return the measured text scale."""
    window = MagicMock()
    if raises:
        window.evaluate_js.side_effect = RuntimeError('no page')
    else:
        window.evaluate_js.return_value = device_ratio

    return _prepare(window, dpi)._text_scale


class TestTextScale(unittest.TestCase):
    """Tests for sizing the window by the Windows text scaling factor WebView2 renders with."""

    def test_no_text_scale_at_100_percent(self):
        self.assertEqual(_measured_text_scale(1.0), 1.0)

    def test_dpi_scale_alone_is_not_text_scale(self):
        """At 150% DPI a device ratio of 1.5 is the monitor scale, not text scaling."""
        self.assertEqual(_measured_text_scale(1.5, dpi=144), 1.0)

    def test_text_scale_is_measured(self):
        self.assertAlmostEqual(_measured_text_scale(1.29), 1.29)

    def test_text_scale_on_top_of_dpi_scale(self):
        self.assertAlmostEqual(_measured_text_scale(1.5 * 1.29, dpi=144), 1.29)

    def test_ratio_within_threshold_counts_as_no_text_scale(self):
        self.assertEqual(_measured_text_scale(1.0 + _TEXT_SCALE_THRESHOLD / 2), 1.0)
        self.assertEqual(_measured_text_scale(1.0 - _TEXT_SCALE_THRESHOLD / 2), 1.0)

    def test_smallest_text_size_step_is_measured(self):
        """The slider moves in 1% steps, and WebView2 scales the page by each of them."""
        self.assertAlmostEqual(_measured_text_scale(1.01), 1.01)
        self.assertAlmostEqual(_measured_text_scale(1.5 * 1.01, dpi=144), 1.01)

    def test_unreadable_ratio_keeps_no_text_scale(self):
        self.assertEqual(_measured_text_scale(None), 1.0)
        self.assertEqual(_measured_text_scale(0), 1.0)
        self.assertEqual(_measured_text_scale(-1.3), 1.0)
        self.assertEqual(_measured_text_scale('1.3'), 1.0)
        self.assertEqual(_measured_text_scale(True), 1.0)

    def test_unreadable_dpi_keeps_no_text_scale(self):
        """A DPI of 0 from both Win32 calls must not divide by zero inside prepare()."""
        self.assertEqual(_measured_text_scale(1.29, dpi=0), 1.0)

    def test_each_opening_measures_again(self):
        """A text size changed while the app runs applies from the next opening on."""
        window = MagicMock()
        window.evaluate_js.return_value = 1.29
        host = _prepare(window)
        self.assertAlmostEqual(host._text_scale, 1.29)

        window.evaluate_js.return_value = 1.0
        with _pythonnet_stub(), \
             patch('ctypes.windll.user32.GetWindowLongW', return_value=0), \
             patch('ctypes.windll.user32.SetWindowLongW'), \
             patch('ctypes.windll.user32.SetLayeredWindowAttributes'), \
             patch('ctypes.windll.user32.GetDpiForWindow', return_value=96):
            host.prepare()

        self.assertEqual(host._text_scale, 1.0)

    def test_failing_evaluate_js_keeps_no_text_scale(self):
        self.assertEqual(_measured_text_scale(None, raises=True), 1.0)

    def test_apply_geometry_sizes_window_by_text_scale(self):
        """resize() gets the scaled logical size and the anchor the scaled physical size."""
        window = MagicMock()
        host = _host(window)
        host._text_scale = 1.29
        with patch('ctypes.windll.user32.GetDpiForWindow', return_value=96), \
             patch.object(host, '_anchor', return_value=(10, 20)) as mock_anchor:
            host.apply_geometry(500, keep_position=False)

        window.resize.assert_called_once_with(round(WIDTH * 1.29), round(500 * 1.29))
        mock_anchor.assert_called_once_with(int(round(WIDTH * 1.29)), int(round(500 * 1.29)), 1.0)
        window.move.assert_called_once_with(10, 20)

    def test_apply_geometry_text_scale_at_150_percent_dpi(self):
        window = MagicMock()
        host = _host(window)
        host._text_scale = 1.29
        with patch('ctypes.windll.user32.GetDpiForWindow', return_value=144), \
             patch.object(host, '_anchor', return_value=(1, 2)) as mock_anchor:
            host.apply_geometry(500, keep_position=False)

        logical = (round(WIDTH * 1.29), round(500 * 1.29))
        window.resize.assert_called_once_with(*logical)
        mock_anchor.assert_called_once_with(int(logical[0] * 1.5), int(logical[1] * 1.5), 1.5)

    def test_end_drag_after_dpi_change_resizes_with_text_scale(self):
        window = MagicMock()
        host = _host(window)
        host._text_scale = 1.29
        host._dragging = True
        host._drag_start_dpi = 96
        with patch('ctypes.windll.user32.GetDpiForWindow', return_value=144):
            host.end_drag(500)

        window.resize.assert_called_once_with(round(WIDTH * 1.29), round(500 * 1.29))


class TestDrag(unittest.TestCase):
    """Tests for the pinned-popup drag."""

    @staticmethod
    def _cursor_filler(x, y):
        def fill(ptr):
            point = ctypes.cast(ptr, ctypes.POINTER(ctypes.wintypes.POINT)).contents
            point.x = x
            point.y = y

        return fill

    @staticmethod
    def _rect_filler(left, top):
        def fill(_hwnd, ptr):
            rect = ctypes.cast(ptr, ctypes.POINTER(ctypes.wintypes.RECT)).contents
            rect.left = left
            rect.top = top
            rect.right = left + WIDTH
            rect.bottom = top + 400

        return fill

    def test_begin_drag_anchors_physical_cursor_offset(self):
        """The grab offset is recorded in physical pixels."""
        host = _host()
        with patch('ctypes.windll.user32.GetCursorPos', side_effect=self._cursor_filler(660, 580)), \
             patch('ctypes.windll.user32.GetWindowRect', side_effect=self._rect_filler(620, 540)), \
             patch('ctypes.windll.user32.GetDpiForWindow', return_value=96):
            self.assertTrue(host.begin_drag())

        self.assertTrue(host._dragging)
        self.assertEqual(host._drag_offset, (40, 40))
        self.assertEqual(host._drag_start_dpi, 96)

    def test_begin_drag_without_window_is_refused(self):
        """No window handle means nothing to drag."""
        host = _host()
        host._hwnd = 0
        self.assertFalse(host.begin_drag())

    def test_drag_ignored_when_not_dragging(self):
        """Drag steps outside a drag must not move the window."""
        host = _host()
        with patch('ctypes.windll.user32.SetWindowPos') as mock_set_pos:
            self.assertFalse(host.drag())
        mock_set_pos.assert_not_called()

    def test_drag_moves_popup_to_physical_cursor(self):
        """Each step positions the window from the absolute cursor position."""
        host = _host()
        host._dragging = True
        host._drag_offset = (40, 40)

        with patch('ctypes.windll.user32.GetCursorPos', side_effect=self._cursor_filler(700, 620)), \
             patch('ctypes.windll.user32.SetWindowPos') as mock_set_pos:
            self.assertTrue(host.drag())

        mock_set_pos.assert_called_once_with(
            12345, 0, 660, 580, 0, 0, _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE,
        )

    def test_end_drag_reasserts_size_on_dpi_change(self):
        """Crossing a monitor boundary needs the size re-asserted once."""
        window = MagicMock()
        host = _host(window)
        host._dragging = True
        host._drag_start_dpi = 96

        with patch('ctypes.windll.user32.GetDpiForWindow', return_value=144):
            host.end_drag(500)

        self.assertFalse(host._dragging)
        window.resize.assert_called_once_with(WIDTH, 500)

    def test_end_drag_keeps_size_without_dpi_change(self):
        """A drag within one monitor needs no correction."""
        window = MagicMock()
        host = _host(window)
        host._dragging = True
        host._drag_start_dpi = 96

        with patch('ctypes.windll.user32.GetDpiForWindow', return_value=96):
            host.end_drag(500)

        self.assertFalse(host._dragging)
        window.resize.assert_not_called()


class TestHookSignatures(unittest.TestCase):
    """Tests for the Win32 signatures behind the dismiss watch.

    A low-level hook procedure returns ``LRESULT``, which is pointer-sized.
    Declared narrower, the upper half of the return register is left
    undefined on 64-bit Windows, and any nonzero value makes Windows drop the
    keystroke or click as consumed.
    """

    def test_hook_proc_returns_pointer_sized_lresult(self):
        """Regression: a ``c_long`` return type swallowed keystrokes system-wide while the popup was open."""
        self.assertEqual(ctypes.sizeof(_HOOKPROC._restype_), ctypes.sizeof(ctypes.c_void_p))

    def test_hook_proc_takes_code_wparam_lparam(self):
        """The hook procedure signature matches ``HOOKPROC``."""
        self.assertEqual(_HOOKPROC._argtypes_, (ctypes.c_int, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM))

    def test_call_next_hook_returns_pointer_sized_lresult(self):
        """The next hook's result passes through untruncated."""
        self.assertEqual(ctypes.sizeof(ctypes.windll.user32.CallNextHookEx.restype), ctypes.sizeof(ctypes.c_void_p))

    def test_hook_handles_are_pointer_sized(self):
        """Hook handles are not truncated to ``c_int`` on 64-bit."""
        for name in ('SetWindowsHookExW', 'SetWinEventHook'):
            with self.subTest(name=name):
                self.assertEqual(ctypes.sizeof(getattr(ctypes.windll.user32, name).restype), ctypes.sizeof(ctypes.c_void_p))


class TestWindowOptions(unittest.TestCase):
    """Tests for the platform's window creation options."""

    def test_popup_url_is_a_plain_path(self):
        self.assertEqual(popup_url(Path(r'C:\app dir\popup.html')), r'C:\app dir\popup.html')

    def test_reloads_only_the_bundled_document(self):
        window = MagicMock()
        with patch('usage_monitor_for_claude.platforms.popup_win32.monotonic_ns', side_effect=(1, 2)):
            reload_popup(window, Path(r'C:\app dir\popup.html'))
            reload_popup(window, Path(r'C:\app dir\popup.html'))

        window.get_current_url.assert_not_called()
        self.assertEqual(
            [call.args[0] for call in window.load_url.call_args_list],
            [r'C:\app dir\popup.html?open=1', r'C:\app dir\popup.html?open=2'],
        )


if __name__ == '__main__':
    unittest.main()
