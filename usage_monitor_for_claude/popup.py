"""
Popup Window
=============

Dark-themed HTML popup window showing account info and usage bars.

This module owns the data flow: what the popup shows, how a cache snapshot
becomes the payload for the JavaScript side, and when an update is pushed.
Everything about the window itself - styles, transparency while measuring,
anchoring, dismissal and the pinned drag - belongs to the platform host in
:mod:`usage_monitor_for_claude.platforms.popup`.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import webbrowser
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, Any

import webview  # type: ignore[import-untyped]  # no type stubs available

from . import __version__
from .claude_cli import CHANGELOG_URL, find_installations
from .forecast import charted_forecast
from .formatting import (
    divider_positions, elapsed_pct, expand_popup_fields, field_period, format_credits, popup_label, resolve_icon_fields, time_until,
)
from .i18n import T
from .platforms.popup import FRESH_HOST_ON_OPEN, OPEN_TIMEOUT, REUSE_WINDOW, WINDOW_KWARGS, PopupHost, popup_url, reload_popup
from .settings import (
    BAR_BG, BAR_DIVIDER, BAR_FG, BAR_FG_WARN, BAR_MARKER, BG, COMPACT_HIDE, FG, FG_DIM, FG_HEADING, FG_LINK, FORECAST_CHART, ICON_FIELDS, POPUP_FIELDS,
)

_POPUP_DOCUMENT = Path(__file__).parent / 'popup' / 'popup.html'
_PLAN_DETAIL_KEYS = ('organization_type', 'rate_limit_tier')
_OPENING_IDS = count()

log = logging.getLogger(__name__)

__all__ = ['PopupWindowCache', 'UsagePopup', 'new_window_cache']

if TYPE_CHECKING:
    from .app import UsageMonitorForClaude
    from .cache import CacheSnapshot


# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------

def _usage_entries(usage: dict[str, Any]) -> list[tuple[str, dict[str, Any] | None, int | None, str]]:
    """Return ``(label, data, period, field)`` tuples from the given usage data.

    The raw *field* name is included so the popup can hide individual bars
    by field name when the pinned compact view is configured.
    """
    fields = expand_popup_fields(POPUP_FIELDS, usage)
    return [(popup_label(key), usage.get(key), field_period(key), key) for key in fields]


def _plan_name(organization: dict[str, Any]) -> str:
    """Return the plan name shown in the popup, or '' when the profile names none.

    ``plan_display_name`` is the name claude.ai shows (e.g. "Ultra").  The
    internal ``organization_type`` stays the same when a plan is renamed, so
    it is only the fallback for a response without a display name.
    """
    display_name = organization.get('plan_display_name')
    if isinstance(display_name, str) and display_name.strip():
        return display_name.strip()

    organization_type = organization.get('organization_type')
    if not isinstance(organization_type, str):
        return ''

    return _readable_identifier(organization_type)


def _plan_details(organization: dict[str, Any]) -> str:
    """Return the plan identifiers as readable tooltip lines, or '' when there are none."""
    lines = []
    for key in _PLAN_DETAIL_KEYS:
        value = organization.get(key)
        if isinstance(value, str) and value:
            lines.append(f'{_readable_identifier(key)}: {_readable_identifier(value)}')

    return '\n'.join(lines)


def _readable_identifier(identifier: str) -> str:
    """Turn a snake_case identifier into capitalized words, e.g. ``default_claude_max_20x`` -> ``Default Claude Max 20x``.

    Only the first letter of each word is raised, so a suffix like ``20x``
    keeps its case (``str.title()`` would turn it into ``20X``).
    """
    words = [word for word in identifier.split('_') if word]

    return ' '.join(word[:1].upper() + word[1:] for word in words)


def _prepaid_balance_text(prepaid: dict[str, Any] | None) -> str:
    """Return the rendered prepaid-credit balance line, or '' when unavailable."""
    if not prepaid:
        return ''

    amount = prepaid.get('amount_minor')
    if amount is None:
        return ''

    balance = format_credits(amount, prepaid.get('currency'), prepaid.get('decimal_places'))

    return T['extra_usage_balance'].format(balance=balance)


def _snapshot_to_dict(
    snap: CacheSnapshot, installations: list[dict[str, str]] | None = None, next_poll_time: float | None = None,
) -> dict[str, Any]:
    """Convert a CacheSnapshot to a JSON-serializable dict for the popup JS.

    Parameters
    ----------
    snap : CacheSnapshot
        Immutable snapshot of the cache state.
    installations : list or None
        Pre-computed installation list, or None to detect now.
    next_poll_time : float or None
        Unix timestamp of the next scheduled API poll.
    """
    # Profile - truthiness check (not `is not None`): hides the account section when the API
    # returns an empty or incomplete response, instead of rendering empty Email/Plan fields.
    profile = None
    if snap.profile:
        account = snap.profile.get('account') or {}
        org = snap.profile.get('organization') or {}
        profile = {
            'email': account.get('email', ''),
            'plan': _plan_name(org),
            'plan_details': _plan_details(org),
        }

    # Usage bars
    usage = []
    if snap.usage:
        entries = _usage_entries(snap.usage)
        chart_field, chart = None, None
        if FORECAST_CHART:
            # The quota the tray icon shows as its number, unless another one is
            # about to run out.  A bar hidden in the pinned view cannot take the
            # chart over, or that view would lose it.
            icon_field = resolve_icon_fields(ICON_FIELDS, POPUP_FIELDS, snap.usage)[0][0]
            other_fields = [field for _, _, _, field in entries if field != icon_field and field not in COMPACT_HIDE]
            chart_field, chart = charted_forecast(icon_field, other_fields, snap.usage, snap.history, datetime.now(timezone.utc), snap.activity)
        for label, entry, period, field in entries:
            if not entry or entry.get('utilization') is None:
                continue
            pct = entry.get('utilization', 0) or 0
            resets_at = entry.get('resets_at', '')
            time_pct = elapsed_pct(resets_at, period, field=field) if period else None
            warn = pct >= 100 or (time_pct is not None and pct > time_pct)
            marker_rel = max(0.0, min(1.0, time_pct / 100)) if time_pct is not None else None

            usage.append({
                'key': field,
                'label': label,
                'pct_text': f'{pct:.0f}%',
                'fill_pct': max(0.0, min(1.0, pct / 100)),
                'warn': warn,
                'reset_text': time_until(resets_at) if resets_at else '',
                'dividers': divider_positions(resets_at, period, field=field) if period else [],
                'marker_rel': marker_rel,
                # Without a forecast (no period, no reset window) the entry keeps its bar.
                'chart': chart if field == chart_field else None,
            })

    # Extra usage
    extra = None
    if snap.usage:
        extra_data = snap.usage.get('extra_usage')
        if extra_data and extra_data.get('is_enabled'):
            used = extra_data.get('used_credits')
            if used is not None:
                limit = extra_data.get('monthly_limit', 0) or 0
                currency = extra_data.get('currency')
                decimal_places = extra_data.get('decimal_places')
                balance_text = _prepaid_balance_text(snap.prepaid)
                if limit > 0:
                    pct = used / limit * 100
                    extra = {
                        'has_limit': True,
                        'pct_text': f'{pct:.0f}%',
                        'fill_pct': max(0.0, min(1.0, pct / 100)),
                        'spent_text': T['extra_usage_spent'].format(
                            used=format_credits(used, currency, decimal_places),
                            limit=format_credits(limit, currency, decimal_places),
                        ),
                        'balance_text': balance_text,
                    }
                else:
                    # No monthly cap (e.g. uncapped pay-as-you-go credits) - show
                    # what has been spent without a percentage bar to imply a limit.
                    extra = {
                        'has_limit': False,
                        'pct_text': '',
                        'fill_pct': 0.0,
                        'spent_text': T['extra_usage_spent_no_limit'].format(
                            used=format_credits(used, currency, decimal_places),
                        ),
                        'balance_text': balance_text,
                    }

    # Installations
    if installations is None:
        installations = [{'name': i.name, 'version': i.version} for i in find_installations()]

    # Status - pass raw timestamps for JS live timer; fallback text for initial load
    if not snap.usage:
        if snap.last_error:
            status: dict[str, Any] = {'text': snap.last_error[:120], 'is_error': True}
        else:
            status = {'text': T['status_refreshing'], 'is_error': False, 'refreshing': True}
    else:
        status = {
            'last_success_time': snap.last_success_time,
            'next_poll_time': next_poll_time,
            'refreshing': snap.refreshing,
            'error': snap.last_error[:120] if snap.last_error else None,
        }
    status['refreshing'] = snap.refreshing
    status['manual_refresh_reason'] = snap.manual_refresh_reason
    status['manual_refresh_retry_at'] = snap.manual_refresh_retry_at

    return {
        'profile': profile,
        'usage': usage,
        'extra': extra,
        'installations': installations,
        'status': status,
    }


def _init_config(snap: CacheSnapshot, next_poll_time: float | None = None) -> dict[str, Any]:
    """Build the config object passed to JS ``init()`` after the page loads."""
    return {
        'colors': {
            'bg': BG, 'fg': FG, 'fg_dim': FG_DIM, 'fg_heading': FG_HEADING, 'fg_link': FG_LINK,
            'bar_bg': BAR_BG, 'bar_fg': BAR_FG, 'bar_fg_warn': BAR_FG_WARN, 'bar_divider': BAR_DIVIDER, 'bar_marker': BAR_MARKER,
        },
        't': {
            'title': T['popup_title'], 'account': T['account'], 'email': T['email'], 'plan': T['plan'],
            'usage': T['usage'], 'extra_usage': T['extra_usage'], 'forecast_now': T['forecast_now'],
            'claude_code': T['claude_code'], 'changelog': T['changelog'],
            'refresh': T['refresh'],
            'pin_popup': T['pin_popup'], 'unpin_popup': T['unpin_popup'],
            'status_updated_s': T['status_updated_s'], 'status_updated': T['status_updated'],
            'status_next_update': T['status_next_update'], 'status_refreshing': T['status_refreshing'],
            'refresh_deferred_reset': T['refresh_deferred_reset'],
            'refresh_cooldown': T['refresh_cooldown'], 'refresh_backoff': T['refresh_backoff'],
            'duration_hm': T['duration_hm'], 'duration_m': T['duration_m'], 'duration_s': T['duration_s'],
        },
        'app_version': __version__,
        'compact_hide': COMPACT_HIDE,
        'data': _snapshot_to_dict(snap, next_poll_time=next_poll_time),
    }


# ---------------------------------------------------------------------------
# JS-callable API
# ---------------------------------------------------------------------------

class _PopupApi:
    """Methods exposed to JavaScript via pywebview's JS bridge."""

    def __init__(self, popup: UsagePopup | None) -> None:
        self._popup = popup

    def close(self) -> None:
        if (popup := self._popup) is not None:
            popup._close()

    def open_url(self) -> None:
        webbrowser.open(CHANGELOG_URL)

    def refresh(self) -> None:
        """Request a refresh; the update loop supplies the resulting snapshot."""
        if (popup := self._popup) is not None:
            popup.app.refresh_now()

    def set_pinned(self, pinned: bool) -> bool:
        popup = self._popup
        return popup is not None and popup._set_pinned(pinned)

    def begin_drag(self) -> bool:
        popup = self._popup
        return popup is not None and popup._begin_drag()

    def drag(self) -> bool:
        popup = self._popup
        return popup is not None and popup._drag()

    def end_drag(self) -> None:
        if (popup := self._popup) is not None:
            popup._end_drag()

    def report_height(self, height: int, opening_id: int) -> None:
        """Called by JS ResizeObserver when content height changes."""
        popup = self._popup
        if height and popup is not None and popup._prepared and opening_id == popup._opening_id:
            popup._apply_height(height)


def _create_window(api: _PopupApi) -> Any:
    """Create the hidden, frameless popup window.  Its document loads on its own."""
    return webview.create_window(
        '', url=popup_url(_POPUP_DOCUMENT),
        width=UsagePopup.WIDTH, height=UsagePopup._INITIAL_HEIGHT,
        frameless=True, easy_drag=False,
        on_top=True, hidden=True,
        background_color=BG,
        js_api=api,
        **WINDOW_KWARGS,
    )


class PopupWindowCache:
    """Keeps one popup window alive between openings.

    Every pywebview window brings up its own WebKit web and network process on
    GTK, and ``destroy()`` does not stop them, so each destroyed window would
    hold roughly 200 MB until the app quits.  Windows creates its controller
    at startup because creating another after a WebView2 runtime update may
    fail with RPC_E_DISCONNECTED.  Both platforms hide the window on close
    and reload it on reopen.

    The reload hands popup.js a fresh document.  That is deliberate: ``init()``
    registers its listeners without removing any, so calling it a second time
    on the same document would double every click and drag handler.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._window: Any = None
        self._host: Any = None
        self._api: _PopupApi | None = None
        self._popup: UsagePopup | None = None
        self._prewarmed = False
        self._loaded = False

    def prewarm(self) -> None:
        """Register a hidden popup at startup if one can be created."""
        with self._lock:
            try:
                self._create(None)
            except Exception as exc:
                log.warning('Usage popup prewarm failed (%s). The first tray click will retry.', type(exc).__name__)
                return
            self._prewarmed = True

    def attach(self, popup: UsagePopup) -> None:
        """Give *popup* the shared window, creating it on first use.

        ``popup._window`` and ``popup._host`` are set before the window can
        deliver any event to the popup.
        """
        with self._lock:
            self._popup = popup
            window = self._window
            if window is None:
                self._create(popup)
                return

            self._api._popup = popup  # type: ignore[union-attr]  # set together with the window
            if FRESH_HOST_ON_OPEN:
                # A prior Win32 dismiss pump may still be tearing down its hooks.
                self._host = PopupHost(window, UsagePopup.WIDTH)
            popup._window, popup._host = window, self._host
            prewarmed, self._prewarmed = self._prewarmed, False
            loaded = self._loaded

        if prewarmed:
            if loaded:
                popup._on_loaded()
            return

        if OPEN_TIMEOUT is not None:
            # The reveal deadline must still run if native navigation blocks.
            threading.Thread(target=popup._reload, daemon=True).start()
            return

        try:
            reload_popup(window, _POPUP_DOCUMENT)
        except Exception:
            # A window that cannot be reloaded is no use; start over with a new one.
            self.discard(popup, defer_destroy=False)
            with self._lock:
                self._popup = popup
                self._create(popup)

    def release(self, popup: UsagePopup) -> None:
        """Hide the window after *popup* closed, keeping it for the next opening."""
        with self._lock:
            if self._popup is not popup:
                return

            self._popup = None
            self._api._popup = None  # type: ignore[union-attr]  # set together with the active popup
            host = self._host

        if host is not None:
            host.hide()

    def _create(self, popup: UsagePopup | None) -> None:
        """Create the shared window for *popup*.  The caller holds the lock."""
        api = _PopupApi(popup)
        window = _create_window(api)
        self._window, self._api = window, api
        self._loaded = False
        self._host = PopupHost(window, UsagePopup.WIDTH)
        if popup is not None:
            popup._window, popup._host = window, self._host
        window.events.loaded += lambda: self._on_loaded(window)
        window.events.closed += lambda: self._on_closed(window)

    def discard(self, popup: UsagePopup, *, defer_destroy: bool = True) -> None:
        """Detach the window owned by *popup* and attempt to destroy it."""
        with self._lock:
            if self._popup is not popup:
                return
            window = self._window
            self._popup = None
            self._api._popup = None  # type: ignore[union-attr]  # set together with the window
            self._window = self._host = self._api = None
            self._prewarmed = False

        if defer_destroy:
            threading.Thread(target=self._destroy, args=(window,), daemon=True).start()
        else:
            self._destroy(window)

    @staticmethod
    def _destroy(window: Any) -> None:
        try:
            window.destroy()
        except Exception:
            pass

    def _on_loaded(self, window: Any) -> None:
        with self._lock:
            if window is not self._window:
                return
            self._loaded = True
            popup = self._popup
        if popup is not None:
            popup._on_loaded()

    def _on_closed(self, window: Any) -> None:
        """The window is gone for good (app shutdown); the next opening makes a new one."""
        with self._lock:
            if window is not self._window:
                return

            popup, self._popup = self._popup, None
            self._window = self._host = self._api = None
            self._prewarmed = False

        if popup is not None:
            popup._on_window_closed()


def new_window_cache() -> PopupWindowCache | None:
    """Return the window cache for this platform, or None where windows are not reused."""
    return PopupWindowCache() if REUSE_WINDOW else None


# ---------------------------------------------------------------------------
# Popup window
# ---------------------------------------------------------------------------

class UsagePopup:
    """Dark-themed HTML popup window showing account info and usage bars."""

    WIDTH = 340
    _CHECK_MS = 2000
    _INITIAL_HEIGHT = 400

    def __init__(self, app: UsageMonitorForClaude, window_cache: PopupWindowCache | None = None) -> None:
        """Create and display a popup window with usage details.

        Blocks the calling thread until the window is closed.
        Requires ``webview.start()`` to be running on the main thread.

        Parameters
        ----------
        app : UsageMonitorForClaude
            Parent application providing ``cache`` for data access.
        window_cache : PopupWindowCache, optional
            Keeps the window alive between openings.  Without it the window is
            created here and destroyed again when the popup closes.
        """
        self.app = app
        self._window_cache = window_cache
        self._running = True
        self._close_started = False
        self._pinned = False
        self._moved_while_pinned = False
        self._shown = False
        self._prepared = False
        self._opening_id = next(_OPENING_IDS)
        self._opening_finished = threading.Event()
        self._closed = threading.Event()
        self._startup_lock = threading.Lock()
        # Serializes the resize/show geometry path across pywebview's
        # per-call bridge threads.
        self._geometry_lock = threading.Lock()
        # 0 means "no height reported yet": the first report must always count
        # as a change so the window gets resized, positioned and shown even
        # when the content is exactly _INITIAL_HEIGHT tall.
        self._last_height = 0
        self._last_version = app.cache.snapshot.version

        if window_cache is None:
            self._window = _create_window(_PopupApi(self))
            self._host = PopupHost(self._window, self.WIDTH)
            self._window.events.loaded += self._on_loaded
            self._window.events.closed += self._on_window_closed
        else:
            window_cache.attach(self)
        threading.Thread(target=self._dismiss_watch, daemon=True).start()
        if OPEN_TIMEOUT is not None and window_cache is not None and not self._opening_finished.wait(OPEN_TIMEOUT):
            self._expire_open(f'did not become visible within {OPEN_TIMEOUT:g} seconds')
        self._closed.wait()

    def _reload(self) -> None:
        try:
            reload_popup(self._window, _POPUP_DOCUMENT)
        except Exception as exc:
            self._expire_open(f'navigation failed ({type(exc).__name__})')

    def _expire_open(self, reason: str) -> None:
        """Release a cached popup that never reached its visible state."""
        cache = self._window_cache
        if cache is None:
            return

        with self._startup_lock:
            if self._shown or not self._running:
                return
            self._close_started = True
            self._running = False

        log.warning('Usage popup %s. Restart the app if the next tray click also fails.', reason)
        self._host.stop_watch()
        cache.discard(self)
        self._finish_close()

    def _on_loaded(self) -> None:
        """Hand initialisation to a worker thread.

        The GTK backend delivers this event on its main loop, where every
        pywebview call blocks waiting for that same loop.  Initialising
        inline would deadlock the session.
        """
        threading.Thread(target=self._initialise, daemon=True).start()

    def _initialise(self) -> None:
        """Inject the config, then size and show the window."""
        if not self._running:
            return
        config = _init_config(self.app.cache.snapshot, next_poll_time=self.app._next_poll_time)
        config['opening_id'] = self._opening_id
        self._window.evaluate_js(f'init({json.dumps(config)})')
        if not self._running:
            return

        self._host.prepare()
        self._prepared = True

        # The height is read here rather than waited for: popup.js reports it
        # through a ResizeObserver guarded by the pywebview bridge, and that
        # observer's single firing can precede the bridge being ready.  A
        # later report of the same height is a no-op.
        height = int(self._window.evaluate_js('document.body.scrollHeight') or 0)
        if height:
            self._apply_height(height)

    def _apply_height(self, height: int) -> None:
        """Resize and position for *height*, revealing the window the first time.

        pywebview dispatches every bridge call on a fresh thread, so two rapid
        reports could interleave and apply the earlier resize after the later
        one, or both start the reveal path.  The geometry lock serializes the
        whole check-resize-reveal sequence.
        """
        with self._geometry_lock:
            # A kept window can still report a height after this popup closed.
            if not self._running or height == self._last_height:
                return

            self._last_height = height
            self._host.apply_geometry(height, keep_position=self._pinned and self._moved_while_pinned)

            with self._startup_lock:
                if self._shown or not self._running:
                    return
                self._shown = True

            self._host.reveal()
            self._opening_finished.set()
            threading.Thread(target=self._update_loop, daemon=True).start()

    def _dismiss_watch(self) -> None:
        """Close the popup once the platform host reports a dismissal."""
        self._host.watch_dismiss(self._should_dismiss, lambda: self._running)
        self._close()

    def _should_dismiss(self) -> bool:
        """Whether a dismissal gesture should close the popup right now."""
        return self._shown and not self._pinned

    def _on_window_closed(self) -> None:
        with self._startup_lock:
            self._close_started = True
            self._running = False
        self._host.stop_watch()
        self._finish_close()

    def _close(self) -> None:
        # The dismiss watch calls this again once the first call has woken it.
        # With a kept window that second call must not hide the window a
        # newer popup has taken over by then.
        with self._startup_lock:
            if self._close_started:
                return
            self._close_started = True
            self._running = False

        self._host.stop_watch()
        if self._window_cache is not None:
            self._window_cache.release(self)
        else:
            try:
                self._window.destroy()
            except Exception:
                pass
        self._finish_close()

    def _finish_close(self) -> None:
        self._closed.set()
        self._opening_finished.set()

    def _set_pinned(self, pinned: bool) -> bool:
        """Apply the pin state and report what was applied.

        popup.js assigns the returned value back to its own state, so this
        must report reality rather than a constant.
        """
        self._pinned = bool(pinned)
        if not self._pinned:
            self._moved_while_pinned = False

        return self._pinned

    def _begin_drag(self) -> bool:
        if not self._pinned:
            return False

        return self._host.begin_drag()

    def _drag(self) -> bool:
        if not self._pinned:
            return False

        moved = self._host.drag()
        if moved:
            self._moved_while_pinned = True

        return moved

    def _end_drag(self) -> None:
        with self._geometry_lock:
            self._host.end_drag(self._last_height)

    def _update_loop(self) -> None:
        """Poll for data changes and push updates to the popup."""
        cached_installations = [{'name': i.name, 'version': i.version} for i in find_installations()]
        last_next_poll_time = self.app._next_poll_time
        last_refresh_state: tuple[str | None, float | None] | None = None
        while self._running:
            time.sleep(self._CHECK_MS / 1000)
            if not self._running:
                break
            try:
                snap = self.app.cache.snapshot
                next_poll_time = self.app._next_poll_time
                retry_at = snap.manual_refresh_retry_at
                refresh_state = (snap.manual_refresh_reason, round(retry_at, 0) if retry_at is not None else None)
                if (
                    snap.version == self._last_version
                    and next_poll_time == last_next_poll_time
                    and refresh_state == last_refresh_state
                ):
                    continue
                if snap.version != self._last_version:
                    cached_installations = [{'name': i.name, 'version': i.version} for i in find_installations()]
                data = _snapshot_to_dict(snap, installations=cached_installations, next_poll_time=next_poll_time)
                self._window.evaluate_js(f'updateData({json.dumps(data)})')
                # Commit the markers only after a successful push, so a failed
                # update is retried on the next tick instead of being skipped
                # by the dedup check until the next data change.
                self._last_version = snap.version
                last_next_poll_time = next_poll_time
                last_refresh_state = refresh_state
            except Exception:
                # A transient failure (snapshot conversion, filesystem scan,
                # one-off evaluate_js hiccup) must not end the update stream -
                # a pinned popup can live for days.  The destroyed-window
                # case exits via the _running flag on the next iteration.
                continue
