"""
Forecast
=========

Pure functions behind the popup's usage forecast: an in-memory log of the
readings seen while the app runs, a profile of how much usage usually grows
in each hour of the day, and a projection from the current reading to the
end of the quota window.

Once the profile covers a day of readings, the rest of a quota window of a
day or longer is projected from it: each remaining hour adds the usage that
hour usually brings, so the night adds next to nothing and the working day
adds what it usually does.  Before that - and with an active schedule, which
states the working hours explicitly - the average pace of the window so far
is carried on along the same elapsed-time scale as the popup's time marker
(:func:`~usage_monitor_for_claude.formatting.elapsed_fraction`).  Nothing
here is persisted: the log and the profile start empty on every launch.
"""
from __future__ import annotations

from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator

from .formatting import divider_positions, elapsed_fraction, field_period, format_clock, is_active_quota, uses_active_schedule
from .i18n import T
from .settings import TIME_FORMAT

__all__ = ['MAX_SAMPLES', 'record_activity', 'record_samples', 'usage_forecast']

# Readings kept per quota - more than a week of polls at the normal cadence,
# since unchanged readings collapse into the ends of a flat run.
MAX_SAMPLES = 2000

# A reset window that moves by more than this is a new window, not jitter
# (the API reports the same reset with varying sub-second precision).
_WINDOW_TOLERANCE_SECONDS = 3600

# Below this share of elapsed time the pace is too noisy to project.
_MIN_ELAPSED_FRACTION = 0.02

# Points of the projected line; enough for flat off-hour steps to stay sharp.
_PROJECTION_STEPS = 120

# Bisection steps for the run-out instant - below a second over a week.
_BISECTION_STEPS = 40

# Rounding of a session's run-out time: to the hour, or to the quarter hour
# when it is less than an hour away and a full hour would be too coarse.
_ROUNDING_STEP = timedelta(hours=1)
_NEAR_ROUNDING_STEP = timedelta(minutes=15)

# A rise between two readings further apart than this cannot be placed in an
# hour - the app was not running, or the machine slept - so it is skipped.
# Polling while the user is away stays well below it.
_MAX_SPREAD_SECONDS = 2 * 3600

# The activity profile replaces the wall clock only after this much observed
# time, so a single burst does not decide the shape of the whole week.
_MIN_OBSERVED_SECONDS = 24 * 3600

# Shorter quota windows (the five-hour session) keep wall-clock pacing, like
# the active schedule, so they neither record nor read a profile.
_MIN_PROFILE_PERIOD = 24 * 3600

# Every hour of the day starts with this much observed time at the average
# rate, so an hour seen idle once still counts for something and a rarely
# seen hour stays close to the average.
_PRIOR_SECONDS = 3600


def record_samples(history: dict[str, dict[str, Any]], usage: dict[str, Any], now: float) -> dict[str, dict[str, Any]]:
    """Return *history* extended by the readings in a successful usage response.

    Each active quota with a reset window keeps the readings of its current
    window as ``(unix_time, utilization)`` pairs.  A new window - a reset
    time that moved, or a utilization that dropped (a reset or an account
    switch) - starts the log over.  A reading equal to the two before it
    only moves the end of that flat run, so a quiet week stays small.

    Parameters
    ----------
    history : dict
        Previous result of this function (``{}`` initially).  Not modified.
    usage : dict
        Raw API response dict.
    now : float
        Unix time of the reading.

    Returns
    -------
    dict
        ``{field: {'resets_at': str, 'samples': tuple}}`` for every quota
        in *usage* that has a reset window.
    """
    result: dict[str, dict[str, Any]] = {}
    for field, entry in usage.items():
        if field == 'extra_usage' or not is_active_quota(field, entry) or not entry.get('resets_at'):
            continue

        # The response reaches this function unguarded from the poll loop, so a
        # changed value type must skip the reading instead of raising.
        utilization = entry.get('utilization')
        if not isinstance(utilization, (int, float)):
            continue

        resets_at = entry['resets_at']
        pct = float(utilization)
        previous = history.get(field)
        samples: tuple[tuple[float, float], ...] = ()
        if previous and _same_window(previous['resets_at'], resets_at) and pct >= previous['samples'][-1][1]:
            samples = previous['samples']

        if len(samples) >= 2 and samples[-1][1] == pct and samples[-2][1] == pct:
            samples = samples[:-1] + ((now, pct),)
        else:
            samples = (samples + ((now, pct),))[-MAX_SAMPLES:]

        result[field] = {'resets_at': resets_at, 'samples': samples}

    return result


def record_activity(
    activity: dict[str, dict[str, tuple[float, ...]]], previous: dict[str, dict[str, Any]], history: dict[str, dict[str, Any]],
) -> dict[str, dict[str, tuple[float, ...]]]:
    """Return *activity* extended by the readings :func:`record_samples` just logged.

    For each quota, the time between its last two readings and the rise in
    utilization over it are spread evenly over the local hours of the day
    they cover.  The profile outlives quota windows, so it keeps learning
    week after week while the app runs.  A drop (a reset or an account
    switch) adds nothing, and a rise across a gap longer than
    ``_MAX_SPREAD_SECONDS`` is skipped because its hour is unknown - a gap
    without a rise still counts as observed idle time.  Quotas with a period
    under a day get no profile, since their projection never reads one.

    Parameters
    ----------
    activity : dict
        Previous result of this function (``{}`` initially).  Not modified.
    previous : dict
        Reading log before the latest reading.
    history : dict
        Reading log including the latest reading.

    Returns
    -------
    dict
        ``{field: {'usage': tuple, 'seconds': tuple}}`` - utilization points
        gained and seconds observed in each of the 24 local hours.
    """
    result = dict(activity)
    for field, logged in history.items():
        period = field_period(field)
        if period is None or period < _MIN_PROFILE_PERIOD:
            continue

        before = previous.get(field)
        if not before or not _same_window(before['resets_at'], logged['resets_at']):
            continue

        start, start_pct = before['samples'][-1]
        end, end_pct = logged['samples'][-1]
        span = end - start
        rise = end_pct - start_pct
        if span <= 0 or rise < 0 or (rise > 0 and span > _MAX_SPREAD_SECONDS):
            continue

        profile = activity.get(field) or {'usage': (0.0,) * 24, 'seconds': (0.0,) * 24}
        gained, observed = list(profile['usage']), list(profile['seconds'])
        for chunk_start, chunk_end, hour in _hour_chunks(start, end):
            observed[hour] += chunk_end - chunk_start
            gained[hour] += rise * (chunk_end - chunk_start) / span
        result[field] = {'usage': tuple(gained), 'seconds': tuple(observed)}

    return result


def usage_forecast(
    field: str, usage: dict[str, Any], history: dict[str, dict[str, Any]], now: datetime,
    activity: dict[str, dict[str, tuple[float, ...]]] | None = None,
) -> dict[str, Any] | None:
    """Build the popup's forecast chart for one quota.

    With a learned activity profile, the usage still to come is the usual
    usage of each remaining local hour, added to the current reading.
    Otherwise - no profile yet, a session, or an active schedule - the
    average pace of the window so far (the current utilization divided by
    the elapsed share of the window) is carried on along the same scale.
    Either way the projection gives the utilization at reset, or - when it
    would pass 100% first - the time the quota runs out.  The summary names
    which of the two estimates it states ("Usual use" or "At this pace"),
    since the usual usage can differ widely from a window that runs ahead
    of the time marker.  Usage comes in bursts, so it states the estimate
    as an approximation; an exhausted quota has nothing left to project and
    gets no summary.

    Parameters
    ----------
    field : str
        Quota field to forecast.
    usage : dict
        Raw API response dict.
    history : dict
        Readings logged by :func:`record_samples`.
    now : datetime
        Timezone-aware current time.
    activity : dict or None
        Hourly profile built by :func:`record_activity`.

    Returns
    -------
    dict or None
        Chart payload with ``x`` as the wall-clock share of the window
        (0.0-1.0) and ``y`` as utilization (0-100), or None when the field
        has no period, no reset window, or no utilization.
    """
    entry = usage.get(field)
    period = field_period(field)
    if not period or not isinstance(entry, dict) or entry.get('utilization') is None or not entry.get('resets_at'):
        return None

    fraction_at = elapsed_fraction(entry['resets_at'], period, field=field)
    if fraction_at is None:
        return None

    reset = datetime.fromisoformat(entry['resets_at'])
    start = reset - timedelta(seconds=period)
    if not start <= now < reset:
        return None

    usual_rates = _hourly_rates((activity or {}).get(field))
    if period < _MIN_PROFILE_PERIOD or uses_active_schedule(period, field):
        usual_rates = None

    pct = float(entry['utilization'])

    def wall_x(when: datetime) -> float:
        return max(0.0, min(1.0, (when - start).total_seconds() / period))

    now_x = wall_x(now)
    measured = []
    logged = history.get(field)
    if logged and _same_window(logged['resets_at'], entry['resets_at']):
        for timestamp, sample_pct in logged['samples']:
            sample_time = datetime.fromtimestamp(timestamp, timezone.utc)
            if start <= sample_time <= now:
                measured.append([wall_x(sample_time), min(100.0, sample_pct)])
    # The current reading is usually the last logged one; draw it once.
    if measured and measured[-1][0] >= now_x - 1e-6:
        measured.pop()
    measured.append([now_x, min(100.0, pct)])

    forecast: dict[str, Any] = {
        'actual': [[0.0, 0.0]] + measured,
        # Before the first logged reading only the window start (0%) is known.
        'measured_from': measured[0][0],
        'now_x': now_x,
        'ticks': _ticks(start, reset, period),
        'projection': [],
        'runs_out': False,
        'summary': '',
    }

    if usual_rates is None and fraction_at(now) < _MIN_ELAPSED_FRACTION:
        return forecast

    if pct >= 100:
        forecast['runs_out'] = True
        return forecast

    expected_at = _expected_usage(pct, now, reset, fraction_at, usual_rates)
    at_reset = expected_at(reset)
    end = _run_out_time(expected_at, 100.0, now, reset) if at_reset > 100 else reset

    projection = []
    span = (end - now).total_seconds()
    for step in range(_PROJECTION_STEPS + 1):
        when = now + timedelta(seconds=span * step / _PROJECTION_STEPS)
        projection.append([wall_x(when), min(100.0, expected_at(when))])

    forecast['projection'] = projection
    forecast['runs_out'] = end < reset
    if usual_rates is not None:
        runs_out_key, at_reset_key = 'forecast_usual_runs_out', 'forecast_usual_at_reset'
    else:
        runs_out_key, at_reset_key = 'forecast_runs_out', 'forecast_at_reset'

    if end < reset:
        forecast['summary'] = T[runs_out_key].format(when=_approximate_time(end, period, now))
    else:
        forecast['summary'] = T[at_reset_key].format(pct=f'{min(100.0, at_reset):.0f}')

    return forecast


def _same_window(previous_reset: str, reset: str) -> bool:
    """Whether two reset timestamps name the same quota window."""
    try:
        moved = datetime.fromisoformat(reset) - datetime.fromisoformat(previous_reset)
        return abs(moved.total_seconds()) <= _WINDOW_TOLERANCE_SECONDS
    except (TypeError, ValueError):
        return False


def _hour_chunks(start: float, end: float) -> Iterator[tuple[float, float, int]]:
    """Split the span between two Unix times at local hour boundaries.

    Yields ``(chunk_start, chunk_end, local_hour)`` for each piece.
    """
    cursor = start
    while cursor < end:
        local = datetime.fromtimestamp(cursor, timezone.utc).astimezone()
        next_hour = (local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)).timestamp()
        chunk_end = min(end, next_hour)
        yield cursor, chunk_end, local.hour
        cursor = chunk_end


def _hourly_rates(profile: dict[str, tuple[float, ...]] | None) -> list[float] | None:
    """Return the usual utilization rate of each local hour, or None while the profile is too thin.

    Each hour's rate is its gain over its observed time, both padded with
    ``_PRIOR_SECONDS`` at the average rate - an hour seen idle many times
    approaches zero, one barely seen stays near the average.  A profile
    without any gain has no shape to follow.
    """
    if not profile:
        return None

    total_seconds = sum(profile['seconds'])
    total_usage = sum(profile['usage'])
    if total_seconds < _MIN_OBSERVED_SECONDS or total_usage <= 0:
        return None

    average = total_usage / total_seconds
    rates = []
    for gained, observed in zip(profile['usage'], profile['seconds']):
        rates.append((gained + _PRIOR_SECONDS * average) / (observed + _PRIOR_SECONDS))

    return rates


def _expected_usage(
    pct: float, now: datetime, reset: datetime, fraction_at: Callable[[datetime], float], usual_rates: list[float] | None,
) -> Callable[[datetime], float]:
    """Return the projected utilization at any instant between *now* and *reset*.

    With *usual_rates* the current reading grows by the usual usage of the
    hours still to come; without, the average pace so far carries on along
    *fraction_at*, the elapsed share of the window.
    """
    if usual_rates is not None:
        usual_since_now = _usual_usage(usual_rates, now, reset)
        return lambda when: pct + usual_since_now(when)

    rate = pct / fraction_at(now)

    return lambda when: rate * fraction_at(when)


def _usual_usage(rates: list[float], since: datetime, until: datetime) -> Callable[[datetime], float]:
    """Return the usage the usual hourly rates add between *since* and any later instant up to *until*.

    The usage is summed once per local hour of the span, so the returned
    function only interpolates within one hour.  It never decreases, which
    :func:`_run_out_time` relies on.
    """
    bounds = [since.timestamp()]
    cumulative = [0.0]
    for chunk_start, chunk_end, hour in _hour_chunks(since.timestamp(), until.timestamp()):
        bounds.append(chunk_end)
        cumulative.append(cumulative[-1] + rates[hour] * (chunk_end - chunk_start))

    def usage_until(at: datetime) -> float:
        moment = at.timestamp()
        if moment <= bounds[0]:
            return 0.0
        if moment >= bounds[-1]:
            return cumulative[-1]

        index = bisect_right(bounds, moment) - 1
        share = (moment - bounds[index]) / (bounds[index + 1] - bounds[index])

        return cumulative[index] + share * (cumulative[index + 1] - cumulative[index])

    return usage_until


def _run_out_time(expected_at: Callable[[datetime], float], target: float, now: datetime, reset: datetime) -> datetime:
    """Find the first instant between *now* and *reset* whose projected value reaches *target*.

    The projection never decreases over time, so bisection converges; with
    a schedule or a learned profile it settles on the end of the active time
    that crosses the target, never inside a flat stretch.
    """
    low, high = now, reset
    for _ in range(_BISECTION_STEPS):
        middle = low + (high - low) / 2
        if expected_at(middle) >= target:
            high = middle
        else:
            low = middle

    return high


def _ticks(start: datetime, reset: datetime, period: int) -> list[dict[str, Any]]:
    """Return x-axis ticks: local midnights labelled with the day they start, or unlabelled hours."""
    positions = divider_positions(reset.isoformat(), period)
    if period < 24 * 3600:
        return [{'x': position, 'label': ''} for position in positions]

    ticks = []
    for position in positions:
        midnight = (start + timedelta(seconds=period * position)).astimezone()
        ticks.append({'x': position, 'label': T['weekdays'][midnight.weekday()]})

    return ticks


def _approximate_time(when: datetime, period: int, now: datetime) -> str:
    """Format a projected instant no finer than the projection deserves.

    A period of a day or longer names the weekday.  A session names the
    clock time, rounded to the hour - or to the quarter hour when *when* is
    less than an hour away - and never to a time at or before *now*.

    Parameters
    ----------
    when : datetime
        Timezone-aware projected instant, after *now*.
    period : int
        Length of the quota period in seconds.
    now : datetime
        Timezone-aware current time.

    Returns
    -------
    str
        Localized weekday or clock time.
    """
    local = when.astimezone()
    if period >= 24 * 3600:
        return T['weekdays'][local.weekday()]

    step = _NEAR_ROUNDING_STEP if when - now < _ROUNDING_STEP else _ROUNDING_STEP
    hour = local.replace(minute=0, second=0, microsecond=0)
    rounded = hour + step * ((local - hour + step / 2) // step)
    if rounded <= now:
        rounded += step

    return format_clock(rounded, TIME_FORMAT == '24h')
