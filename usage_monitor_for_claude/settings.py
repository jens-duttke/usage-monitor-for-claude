"""
Settings
=========

Centralizes all user-tunable constants.  Structural constants (API URLs,
registry keys, file paths) remain in their respective modules.

Loads an optional ``usage-monitor-settings.json`` to let users override
any constant.  Search order:

1. ``$CLAUDE_CONFIG_DIR/usage-monitor-settings.json`` (if set and different from ``~/.claude/``)
2. Next to the executable (frozen) or project root (source)
3. ``~/.claude/usage-monitor-settings.json``

The app never creates this file - users place it manually.
"""
from __future__ import annotations

import json
import locale as _locale
import math
import sys
from pathlib import Path

from .instance_id import effective_config_dir, is_default_config_dir
from .platforms import show_warning_box, system_time_format

__all__ = [
    'ACTIVE_SCHEDULE', 'ACTIVE_SCHEDULE_FIELDS',
    'ALERT_EXTRA_USAGE_SPENT', 'ALERT_TIME_AWARE', 'ALERT_TIME_AWARE_BELOW',
    'BAR_BG', 'BAR_DIVIDER', 'BAR_FG', 'BAR_FG_WARN', 'BAR_MARKER', 'BG',
    'CLI_COMMAND', 'COMPACT_HIDE', 'CURRENCY_SYMBOL',
    'FG', 'FG_DIM', 'FG_HEADING', 'FG_LINK', 'FORECAST_CHART',
    'ICON_DARK', 'ICON_FIELDS', 'ICON_LIGHT', 'ICON_STYLE', 'IDLE_INTERVAL', 'IDLE_PAUSE',
    'LANGUAGE', 'MAX_BACKOFF', 'MCP_SERVER', 'NOTIFY_CLAUDE_UPDATE',
    'ON_RESET_COMMAND', 'ON_STARTUP_COMMAND', 'ON_THRESHOLD_COMMAND', 'QUICK_ACTION_COMMAND',
    'POLL_ERROR', 'POLL_FAST', 'POLL_FAST_EXTRA', 'POLL_INTERVAL',
    'POPUP_FIELDS', 'SETTINGS_FILENAME', 'TIME_FORMAT', 'TOOLTIP_FIELDS',
    'get_alert_thresholds',
]

SETTINGS_FILENAME = 'usage-monitor-settings.json'

_NUMERIC_BOUNDS: dict[str, int] = {
    'poll_interval': 1,
    'poll_fast': 1,
    'poll_fast_extra': 1,
    'poll_error': 1,
    'max_backoff': 1,
    'idle_pause': 0,
    'idle_interval': 1,
}
_COLOR_KEYS = frozenset({'bg', 'fg', 'fg_dim', 'fg_heading', 'fg_link', 'bar_bg', 'bar_fg', 'bar_fg_warn', 'bar_divider', 'bar_marker'})
_ICON_KEYS = frozenset({'icon_light', 'icon_dark'})
_THRESHOLD_KEY_PREFIX = 'alert_thresholds_'
_PERCENT_KEYS = frozenset({'alert_time_aware_below'})
_STRING_KEYS = frozenset({'currency_symbol', 'language'})
_VALID_TIME_FORMATS = frozenset({'24h', '12h'})
_VALID_ICON_STYLES = frozenset({'number+bars', 'numbers'})
_COMMAND_KEYS = frozenset({
    'quick_action_command', 'on_double_click_command', 'on_reset_command', 'on_startup_command', 'on_threshold_command',
})
_BOOL_KEYS = frozenset({'alert_time_aware', 'forecast_chart', 'mcp_server', 'notify_claude_update'})
_STRING_LIST_KEYS = frozenset({'tooltip_fields', 'compact_hide'})
_WILDCARD_STRING_LIST_KEYS = frozenset({'popup_fields'})
_VALID_BAR_MODES = frozenset({'utilization', 'overage'})
_WEEKDAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')


def _quick_action_command(settings: dict) -> list[str]:
    """Resolve the quick action, accepting its former name as an alias.

    ``on_double_click_command`` named the input method rather than the
    feature, and that method does not exist on every supported system.  The
    old key still works, but the new one wins whenever it is present - even
    set to nothing, which is how a user turns the action off without
    deleting the old key.
    """
    if 'quick_action_command' in settings:
        return settings['quick_action_command']

    return settings.get('on_double_click_command', [])


def _load_settings() -> dict:
    """Read the first ``usage-monitor-settings.json`` found, or return ``{}``."""
    if getattr(sys, 'frozen', False):
        app_dir = Path(sys.executable).parent
    else:
        app_dir = Path(__file__).resolve().parent.parent

    home_claude = Path.home() / '.claude'

    # A custom config dir takes precedence over the exe-adjacent file so
    # each instance (one per Claude account) can have its own settings.
    search_paths = []
    if not is_default_config_dir():
        search_paths.append(effective_config_dir() / SETTINGS_FILENAME)
    search_paths.append(app_dir / SETTINGS_FILENAME)
    search_paths.append(home_claude / SETTINGS_FILENAME)

    for path in search_paths:
        if path.is_file():
            try:
                # utf-8-sig reads BOM-less UTF-8 identically and strips a BOM
                # when present (written by e.g. PowerShell 5 or legacy Notepad).
                text = path.read_text(encoding='utf-8-sig').strip()
                if not text:
                    return {}
                data = json.loads(text)
                if not isinstance(data, dict):
                    raise ValueError(f'Expected a JSON object, got {type(data).__name__}')
                return _validate(data, path)
            except (json.JSONDecodeError, ValueError) as exc:
                show_warning_box(
                    f'Invalid JSON in settings file:\n{path}\n\n{exc}',
                    'Usage Monitor for Claude - Settings Error',
                )
                return {}
            except OSError:
                return {}

    return {}


def _valid_rgba(value: object) -> bool:
    """Return True if *value* is a list of exactly 4 integers in 0\u2013255."""
    return (
        isinstance(value, list) and len(value) == 4
        and all(isinstance(c, int) and not isinstance(c, bool) and 0 <= c <= 255 for c in value)
    )


def _valid_hour(value: object) -> bool:
    """Return True if *value* is a finite JSON number (booleans excluded)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False

    return not isinstance(value, float) or math.isfinite(value)


def _schedule_errors(value: object) -> list[str]:
    """Validate local weekday slots without partially accepting a bad schedule."""
    if not isinstance(value, dict):
        return ['  active_schedule: expected an object keyed by weekday']

    errors: list[str] = []
    for day, slots in value.items():
        path = f'active_schedule.{day}'
        if day not in _WEEKDAYS:
            errors.append(f'  {path}: expected a weekday key from mon to sun')
            continue
        if not isinstance(slots, list):
            errors.append(f'  {path}: expected a slot [start, end] or an array of slots')
            continue
        if not slots:
            continue

        ranges = slots if isinstance(slots[0], list) else [slots]
        for index, slot in enumerate(ranges):
            location = f'{path}[{index}]'
            if not isinstance(slot, list) or len(slot) != 2:
                errors.append(f'  {location}: expected a slot [start, end]')
                continue

            start, end = slot
            if not (_valid_hour(start) and _valid_hour(end)):
                errors.append(f'  {location}: hours must be finite numbers')
            elif not (0 <= start < 24 and 0 <= end <= 24):
                errors.append(f'  {location}: start must be >= 0 and < 24; end must be >= 0 and <= 24')
            elif start == end:
                errors.append(f'  {location}: start and end must differ; use [0, 24] for a full day')

    return errors


def _active_schedule(settings: dict) -> dict[str, list[tuple[float, float]]] | None:
    """Normalize validated weekday slots for the shared pacing calculation."""
    value = settings.get('active_schedule')
    if value is None:
        return None

    normalized: dict[str, list[tuple[float, float]]] = {}
    for day, slots in value.items():
        ranges = slots if not slots or isinstance(slots[0], list) else [slots]
        normalized[day] = [(float(start), float(end)) for start, end in ranges]

    return normalized


def _validate(data: dict, path: Path) -> dict:
    """Drop entries with invalid types or values and show a MessageBox listing errors."""
    errors: list[str] = []
    drop: list[str] = []

    for key, value in data.items():
        if key == 'active_schedule':
            schedule_errors = _schedule_errors(value)
            if schedule_errors:
                errors.extend(schedule_errors)
                drop.append(key)

        elif key in _NUMERIC_BOUNDS:
            min_val = _NUMERIC_BOUNDS[key]
            if isinstance(value, bool) or not isinstance(value, int):
                errors.append(f'  {key}: expected an integer, got {type(value).__name__}')
                drop.append(key)
            elif value < min_val:
                errors.append(f'  {key}: must be >= {min_val}, got {value}')
                drop.append(key)

        elif key in _COLOR_KEYS:
            if not isinstance(value, str):
                errors.append(f'  {key}: expected a color string, got {type(value).__name__}')
                drop.append(key)

        elif key.startswith(_THRESHOLD_KEY_PREFIX):
            if not isinstance(value, list):
                errors.append(f'  {key}: expected an array, got {type(value).__name__}')
                drop.append(key)
            else:
                bad = [v for v in value if isinstance(v, bool) or not isinstance(v, (int, float)) or not (1 <= v <= 100)]
                if bad:
                    errors.append(f'  {key}: all values must be numbers between 1 and 100')
                    drop.append(key)
                else:
                    data[key] = sorted(set(value))

        elif key == 'alert_extra_usage_spent':
            if not isinstance(value, list):
                errors.append(f'  {key}: expected an array, got {type(value).__name__}')
                drop.append(key)
            else:
                bad = [v for v in value if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0]
                if bad:
                    errors.append(f'  {key}: all values must be numbers greater than 0')
                    drop.append(key)
                else:
                    data[key] = sorted(set(value))

        elif key in _PERCENT_KEYS:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f'  {key}: expected a number, got {type(value).__name__}')
                drop.append(key)
            elif not (1 <= value <= 100):
                errors.append(f'  {key}: must be between 1 and 100, got {value}')
                drop.append(key)

        elif key in _STRING_KEYS:
            if not isinstance(value, str):
                errors.append(f'  {key}: expected a string, got {type(value).__name__}')
                drop.append(key)

        elif key == 'time_format':
            if value not in _VALID_TIME_FORMATS:
                errors.append(f'  {key}: must be "24h" or "12h", got {value!r}')
                drop.append(key)

        elif key == 'icon_style':
            if value not in _VALID_ICON_STYLES:
                errors.append(f'  {key}: must be "number+bars" or "numbers", got {value!r}')
                drop.append(key)

        elif key in _COMMAND_KEYS:
            if isinstance(value, str):
                # An empty or whitespace-only string means "not set" (like [])
                # so it never activates the command machinery, e.g. the
                # double-click handler with its deferred single click.
                data[key] = [value] if value.strip() else []
            elif isinstance(value, list):
                if any(not isinstance(item, str) or not item.strip() for item in value):
                    errors.append(f'  {key}: all items must be non-empty strings')
                    drop.append(key)
            else:
                errors.append(f'  {key}: expected a string or array of strings, got {type(value).__name__}')
                drop.append(key)

        elif key in _BOOL_KEYS:
            if not isinstance(value, bool):
                errors.append(f'  {key}: expected true or false, got {type(value).__name__}')
                drop.append(key)

        elif key in _STRING_LIST_KEYS:
            if not isinstance(value, list):
                errors.append(f'  {key}: expected an array, got {type(value).__name__}')
                drop.append(key)
            elif any(not isinstance(item, str) or not item for item in value):
                errors.append(f'  {key}: all entries must be non-empty strings')
                drop.append(key)
            else:
                seen: set[str] = set()
                deduped: list[str] = []
                for item in value:
                    if item not in seen:
                        seen.add(item)
                        deduped.append(item)
                data[key] = deduped

        elif key in _WILDCARD_STRING_LIST_KEYS:
            if not isinstance(value, list):
                errors.append(f'  {key}: expected an array, got {type(value).__name__}')
                drop.append(key)
            elif any(not isinstance(item, str) or not item for item in value):
                errors.append(f'  {key}: all entries must be non-empty strings')
                drop.append(key)
            elif any(item in ('-', '-*') for item in value):
                errors.append(f'  {key}: exclusions must name a field (e.g. "-iguana_necktie")')
                drop.append(key)
            elif value.count('*') > 1:
                errors.append(f'  {key}: "*" may appear at most once')
                drop.append(key)
            else:
                seen_wc: set[str] = set()
                deduped_wc: list[str] = []
                for item in value:
                    if item == '*' or item not in seen_wc:
                        seen_wc.add(item)
                        deduped_wc.append(item)
                data[key] = deduped_wc

        elif key == 'active_schedule_fields':
            # Entries are glob patterns, not popup_fields tokens: "*" matches
            # inside a name and there are no "-field" exclusions.
            if not isinstance(value, list):
                errors.append(f'  {key}: expected an array, got {type(value).__name__}')
                drop.append(key)
            elif any(not isinstance(item, str) or not item for item in value):
                errors.append(f'  {key}: all entries must be non-empty strings')
                drop.append(key)
            elif any(item.startswith('-') for item in value):
                errors.append(f'  {key}: exclusions are not supported - list the fields to include (e.g. "seven_day*")')
                drop.append(key)
            else:
                data[key] = list(dict.fromkeys(value))

        elif key == 'icon_fields':
            if not isinstance(value, list):
                errors.append(f'  {key}: expected an array, got {type(value).__name__}')
                drop.append(key)
            elif len(value) != 2:
                errors.append(f'  {key}: expected exactly 2 entries, got {len(value)}')
                drop.append(key)
            elif any(not isinstance(item, str) or not item for item in value):
                errors.append(f'  {key}: all entries must be non-empty strings')
                drop.append(key)
            else:
                invalid_modes = [
                    item for item in value
                    if ':' in item and item.split(':', 1)[1] not in _VALID_BAR_MODES
                ]
                if invalid_modes:
                    errors.append(
                        f'  {key}: unknown bar mode in: {", ".join(invalid_modes)}'
                        f' (valid: {", ".join(sorted(_VALID_BAR_MODES))})'
                    )
                    drop.append(key)

        elif key in _ICON_KEYS:
            if not isinstance(value, dict):
                errors.append(f'  {key}: expected an object, got {type(value).__name__}')
                drop.append(key)
            else:
                bad = [k for k, v in value.items() if not _valid_rgba(v)]
                for k in bad:
                    errors.append(f'  {key}.{k}: expected [R, G, B, A] with integers 0\u2013255')
                    del value[k]

        elif key == 'cli_command':
            # An empty object is valid and means "not set" - the native CLI
            # auto-detection stays active.
            if not isinstance(value, dict):
                errors.append(f'  {key}: expected an object mapping a name to a command array, got {type(value).__name__}')
                drop.append(key)
            else:
                invalid = False
                for name, command in value.items():
                    if not name.strip():
                        errors.append(f'  {key}: names must be non-empty strings')
                        invalid = True
                        break
                    if not isinstance(command, list) or not command or any(not isinstance(item, str) or not item.strip() for item in command):
                        errors.append(f'  {key}.{name}: expected a non-empty array of non-empty strings')
                        invalid = True
                        break
                if invalid:
                    drop.append(key)

    for key in drop:
        del data[key]

    if errors:
        show_warning_box(
            f'Invalid values in settings file:\n{path}\n\n' + '\n'.join(errors),
            'Usage Monitor for Claude - Settings Error',
        )

    return data


def _icon_colors(key: str, defaults: dict[str, tuple]) -> dict[str, tuple]:
    """Merge icon color overrides from settings, converting JSON arrays to tuples."""
    overrides = _S.get(key, {})
    return {k: tuple(overrides[k]) if k in overrides else v for k, v in defaults.items()}


_S = _load_settings()

# Polling intervals (seconds)
POLL_INTERVAL = _S.get('poll_interval', 180)
POLL_FAST = _S.get('poll_fast', 120)
POLL_FAST_EXTRA = _S.get('poll_fast_extra', 2)
POLL_ERROR = _S.get('poll_error', 30)
MAX_BACKOFF = _S.get('max_backoff', 900)
IDLE_PAUSE = _S.get('idle_pause', 300)
IDLE_INTERVAL = _S.get('idle_interval', 900)

# Popup theme
BG = _S.get('bg', '#1e1e1e')
FG = _S.get('fg', '#cccccc')
FG_DIM = _S.get('fg_dim', '#888888')
FG_HEADING = _S.get('fg_heading', '#ffffff')
FG_LINK = _S.get('fg_link', '#4a9eff')
BAR_BG = _S.get('bar_bg', '#333333')
BAR_FG = _S.get('bar_fg', '#4a9eff')
BAR_FG_WARN = _S.get('bar_fg_warn', '#e05050')
BAR_DIVIDER = _S.get('bar_divider', '#000c')
BAR_MARKER = _S.get('bar_marker', '#fffc')

# Tray icon colors
ICON_LIGHT = _icon_colors('icon_light', {
    'fg': (255, 255, 255, 255),
    'fg_half': (255, 255, 255, 80),
    'fg_dim': (255, 255, 255, 140),
    'fg_warn': (224, 80, 80, 255),
})
ICON_DARK = _icon_colors('icon_dark', {
    'fg': (0, 0, 0, 255),
    'fg_half': (0, 0, 0, 80),
    'fg_dim': (0, 0, 0, 140),
    'fg_warn': (224, 80, 80, 255),
})

# Tray icon fields
ICON_FIELDS: list[str] = _S.get('icon_fields', ['five_hour', 'seven_day'])

# Tray icon layout: 'number+bars' shows the top field's percentage above two
# usage bars, 'numbers' shows both fields as two stacked percentages
ICON_STYLE: str = _S.get('icon_style', 'number+bars')

# Tooltip fields
TOOLTIP_FIELDS: list[str] = _S.get('tooltip_fields', ['five_hour', 'seven_day'])

# Popup fields
POPUP_FIELDS: list[str] = _S.get('popup_fields', ['*'])

# Draw the popup entry of the tray icon's top quota, or of one about to run out, as a forecast chart instead of a bar
FORECAST_CHART: bool = _S.get('forecast_chart', False)

# Work-hour pacing: a missing schedule keeps wall-clock pacing, a missing field
# list applies it to every quota of a day or longer, an empty one to none
ACTIVE_SCHEDULE: dict[str, list[tuple[float, float]]] | None = _active_schedule(_S)
ACTIVE_SCHEDULE_FIELDS: list[str] | None = _S.get('active_schedule_fields')

# Sections and usage bars hidden while the popup is pinned (compact view)
COMPACT_HIDE: list[str] = _S.get('compact_hide', [])

# Alert thresholds
ALERT_TIME_AWARE: bool = _S.get('alert_time_aware', True)
ALERT_TIME_AWARE_BELOW: float = _S.get('alert_time_aware_below', 90)

# Notify when a background token refresh installs a new Claude CLI version
NOTIFY_CLAUDE_UPDATE: bool = _S.get('notify_claude_update', True)

# Serve the local channel the --mcp bridge connects to.  Off by default, so an
# installation that never registered the MCP server opens no IPC endpoint.
MCP_SERVER: bool = _S.get('mcp_server', False)

# Currency

def _detect_currency_symbol() -> str:
    """Detect the system locale currency symbol for monetary formatting."""
    try:
        _locale.setlocale(_locale.LC_MONETARY, '')
        return _locale.localeconv().get('currency_symbol', '') or ''
    except _locale.Error:
        return ''


_SYSTEM_CURRENCY_SYMBOL = _detect_currency_symbol()
# None when the user set no override: presence must be explicit, because an
# override that happens to equal the system symbol still has to win over the
# API billing currency.
CURRENCY_SYMBOL: str | None = _S.get('currency_symbol')

# Language override
LANGUAGE: str = _S.get('language', '')

# Clock format for reset times: '24h' (e.g. 14:30) or '12h' (e.g. 2:30 PM)
_SYSTEM_TIME_FORMAT = system_time_format()
TIME_FORMAT: str = _S.get('time_format', _SYSTEM_TIME_FORMAT)

# Extra Claude CLI command(s) to report a version for - name -> base command
# (e.g. run the version check inside WSL).  Display only: these are listed in
# addition to the auto-detected native binary and the IDE extensions, and never
# take part in authentication (see claude_cli.py).
CLI_COMMAND: dict[str, list[str]] = _S.get('cli_command', {})

# Event commands.  The quick action is the one a user triggers directly - by
# double-clicking the tray icon where the system reports that, and from the
# tray menu everywhere else.
QUICK_ACTION_COMMAND: list[str] = _quick_action_command(_S)
ON_RESET_COMMAND: list[str] = _S.get('on_reset_command', [])
ON_STARTUP_COMMAND: list[str] = _S.get('on_startup_command', [])
ON_THRESHOLD_COMMAND: list[str] = _S.get('on_threshold_command', [])

_ALERT_THRESHOLDS: dict[str, list[float]] = {
    'five_hour': [50, 80, 95],
    'seven_day': [95],
    'extra_usage': [50, 80, 95],
}

# Absolute extra-usage spending amounts (in major currency units, e.g. dollars)
# that trigger a notification.  Complements the percentage thresholds and is
# the only alert that can fire when extra usage has no monthly limit.  Empty
# by default - sensible amounts depend on the account's currency and budget.
ALERT_EXTRA_USAGE_SPENT: list[float] = _S.get('alert_extra_usage_spent', [])


def get_alert_thresholds(variant_key: str) -> list[float]:
    """Return the alert thresholds for a usage variant.

    Uses a fallback chain: exact user override, built-in default for
    the exact key, user override for the base period, built-in default
    for the base period, then empty list (alerts disabled).

    Parameters
    ----------
    variant_key : str
        API variant key, e.g. ``'five_hour'``, ``'seven_day_sonnet'``,
        or ``'extra_usage'``.
    """
    exact_settings_key = f'{_THRESHOLD_KEY_PREFIX}{variant_key}'
    if exact_settings_key in _S:
        return _S[exact_settings_key]

    if variant_key in _ALERT_THRESHOLDS:
        return _ALERT_THRESHOLDS[variant_key]

    # Fallback to base period (strip variant suffix)
    parts = variant_key.split('_', 2)
    if len(parts) >= 3:
        base_key = f'{parts[0]}_{parts[1]}'
        base_settings_key = f'{_THRESHOLD_KEY_PREFIX}{base_key}'
        if base_settings_key in _S:
            return _S[base_settings_key]
        if base_key in _ALERT_THRESHOLDS:
            return _ALERT_THRESHOLDS[base_key]

    return []
