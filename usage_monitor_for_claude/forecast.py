"""
Forecast
=========

Pure functions behind the popup's usage forecast: an in-memory log of the
readings seen while the app runs, a profile of the hours of the day in which
usage usually grows, and a projection of the current pace to the end of the
quota window.

The pace is always the window's own: the utilization gained divided by the
share of the window that elapsed meanwhile.  How that share advances decides
*when* the pace is spent, and there are three ways to count it:

- With an active schedule it is the working time of the popup's time marker
  (:func:`~usage_monitor_for_claude.formatting.elapsed_fraction`).
- Without one, a quota of a day or longer counts every hour by how much usage
  it usually brings, once the profile covers 24 hours of readings.  The night
  then counts for next to nothing, in the hours already gone as well as in
  those still to come.
- In every other case it is the wall clock.

With the profile the pace is measured over the last 24 hours, since the
current level of use says more about the rest of the window than the average
since the reset.  Otherwise it is measured over the whole window so far.

Nothing here is persisted: the log and the profile start empty on every
launch.
"""
from __future__ import annotations

from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator, Sequence

from .formatting import divider_positions, elapsed_fraction, field_period, format_clock, is_active_quota, uses_active_schedule
from .i18n import T
from .settings import TIME_FORMAT

__all__ = ['MAX_SAMPLES', 'charted_forecast', 'record_activity', 'record_samples', 'usage_forecast']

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

# With a learned profile the pace is measured over this much of the latest
# time, not over the whole window: how much is used right now says more about
# the rest of the window than the average since its reset.
_RECENT_SECONDS = 24 * 3600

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


def charted_forecast(
    preferred_field: str, other_fields: Sequence[str], usage: dict[str, Any], history: dict[str, dict[str, Any]], now: datetime,
    activity: dict[str, dict[str, tuple[float, ...]]] | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Pick the quota the popup draws as a chart, and build its forecast.

    The preferred quota keeps the chart unless it is going to last while
    another one is heading to run out before its reset.  Of several such
    quotas the one that runs out first is drawn.  An exhausted quota never
    takes the chart over: it has nothing left to forecast.

    Parameters
    ----------
    preferred_field : str
        Quota field drawn while no other quota is at risk.
    other_fields : sequence of str
        Quota fields that may take the chart over.
    usage, history, now, activity
        Passed on to :func:`usage_forecast`.

    Returns
    -------
    tuple
        The field to draw and its chart payload, or None as the payload when
        that field has no forecast.
    """
    preferred = usage_forecast(preferred_field, usage, history, now, activity)
    if preferred and preferred['runs_out']:
        return preferred_field, preferred

    chosen_field, chosen = preferred_field, preferred
    earliest_run_out = None
    for field in other_fields:
        forecast = usage_forecast(field, usage, history, now, activity)
        if not forecast or not forecast['runs_out'] or not forecast['projection']:
            continue

        # The projection ends where the quota runs out.
        seconds_left = (forecast['projection'][-1][0] - forecast['now_x']) * (field_period(field) or 0)
        if earliest_run_out is None or seconds_left < earliest_run_out:
            chosen_field, chosen = field, forecast
            earliest_run_out = seconds_left

    return chosen_field, chosen


def usage_forecast(
    field: str, usage: dict[str, Any], history: dict[str, dict[str, Any]], now: datetime,
    activity: dict[str, dict[str, tuple[float, ...]]] | None = None,
) -> dict[str, Any] | None:
    """Build the popup's forecast chart for one quota.

    The pace is the utilization gained divided by the share of the window that
    elapsed meanwhile.  Projected forward on the same scale, it gives the
    utilization at reset, or - when it would pass 100% first - the time the
    quota runs out.

    The elapsed share follows the active schedule when one applies, otherwise
    the learned activity profile once it covers 24 hours (each hour counting
    by its usual usage), otherwise the wall clock.  With the profile the pace
    is measured over the last ``_RECENT_SECONDS``, or since the reset if that
    is more recent.  Without it, or when the reading log does not reach back
    that far, it is measured over the whole window so far.  The profile only
    decides when the pace is spent, never how much, so a quiet or busy window
    is projected at its own pace.

    Usage comes in bursts, so the summary states this as an approximation at
    the current pace; an exhausted quota has nothing left to project and gets
    no summary.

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

    pct = float(entry['utilization'])
    logged = history.get(field)
    samples = logged['samples'] if logged and _same_window(logged['resets_at'], entry['resets_at']) else []

    recent_from, recent_pct = start, 0.0
    usual_rates = _hourly_rates((activity or {}).get(field))
    if usual_rates is not None and period >= _MIN_PROFILE_PERIOD and not uses_active_schedule(period, field):
        fraction_at = _usual_share(usual_rates, start, reset)
        recent = _reading_at(samples, start, now - timedelta(seconds=_RECENT_SECONDS))
        if recent is not None:
            recent_from, recent_pct = recent

    def wall_x(when: datetime) -> float:
        return max(0.0, min(1.0, (when - start).total_seconds() / period))

    now_x = wall_x(now)
    measured = []
    for timestamp, sample_pct in samples:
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

    elapsed_now = fraction_at(now)
    if elapsed_now < _MIN_ELAPSED_FRACTION:
        return forecast

    if pct >= 100:
        forecast['runs_out'] = True
        return forecast

    recent_share = elapsed_now - fraction_at(recent_from)
    rate = max(0.0, pct - recent_pct) / recent_share if recent_share > 0 else pct / elapsed_now

    def expected_at(when: datetime) -> float:
        return pct + rate * (fraction_at(when) - elapsed_now)

    at_reset = expected_at(reset)
    end = _run_out_time(fraction_at, elapsed_now + (100 - pct) / rate, now, reset) if at_reset > 100 else reset

    projection = []
    span = (end - now).total_seconds()
    for step in range(_PROJECTION_STEPS + 1):
        when = now + timedelta(seconds=span * step / _PROJECTION_STEPS)
        projection.append([wall_x(when), min(100.0, expected_at(when))])

    forecast['projection'] = projection
    forecast['runs_out'] = end < reset
    if end < reset:
        forecast['summary'] = T['forecast_runs_out'].format(when=_approximate_time(end, period, now))
    else:
        forecast['summary'] = T['forecast_at_reset'].format(pct=f'{min(100.0, at_reset):.0f}')

    return forecast


def _same_window(previous_reset: str, reset: str) -> bool:
    """Whether two reset timestamps name the same quota window."""
    try:
        moved = datetime.fromisoformat(reset) - datetime.fromisoformat(previous_reset)
        return abs(moved.total_seconds()) <= _WINDOW_TOLERANCE_SECONDS
    except (TypeError, ValueError):
        return False


def _reading_at(samples: Sequence[tuple[float, float]], start: datetime, moment: datetime) -> tuple[datetime, float] | None:
    """Return the instant and utilization the pace is measured from, at *moment* or the window start if later.

    Between two logged readings the utilization is interpolated - a flat run
    keeps only its ends, so that is exact there.  None when the log does not
    reach back to *moment* (the app started later), and the pace then covers
    the whole window.
    """
    if moment <= start:
        return start, 0.0

    target = moment.timestamp()
    earlier = None
    for timestamp, sample_pct in samples:
        if timestamp >= target:
            if earlier is None:
                return (moment, float(sample_pct)) if timestamp == target else None
            share = (target - earlier[0]) / (timestamp - earlier[0])
            return moment, earlier[1] + share * (sample_pct - earlier[1])
        earlier = (timestamp, float(sample_pct))

    return None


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


def _usual_share(rates: list[float], start: datetime, reset: datetime) -> Callable[[datetime], float]:
    """Return the elapsed share of a window, with each hour counting by its usual usage.

    It replaces the wall-clock share: an hour that usually brings no usage
    adds next to nothing, so the window's pace is spent in the hours it
    usually is.  It never decreases, which :func:`_run_out_time` relies on.
    """
    usage_until = _usual_usage(rates, start, reset)
    total = usage_until(reset)

    return lambda at: usage_until(at) / total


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


def _run_out_time(fraction_at: Callable[[datetime], float], target: float, now: datetime, reset: datetime) -> datetime:
    """Find the first instant between *now* and *reset* whose elapsed share reaches *target*.

    The elapsed share never decreases over time, so bisection converges;
    with a schedule or a learned profile it settles on the end of the active
    time that crosses the target, never inside a flat stretch.
    """
    low, high = now, reset
    for _ in range(_BISECTION_STEPS):
        middle = low + (high - low) / 2
        if fraction_at(middle) >= target:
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

    A period of a day or longer names the weekday, unless *when* is less than
    24 hours away.  Then, and for a session, it is the clock time, rounded to
    the hour - or to the quarter hour when *when* is less than an hour away -
    and never to a time at or before *now*.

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
    step = _NEAR_ROUNDING_STEP if when - now < _ROUNDING_STEP else _ROUNDING_STEP
    hour = local.replace(minute=0, second=0, microsecond=0)
    rounded = hour + step * ((local - hour + step / 2) // step)
    if rounded <= now:
        rounded += step

    # Compared after rounding: a full day ahead, the clock time would read as today's.
    if period >= 24 * 3600 and rounded - now >= timedelta(days=1):
        return T['weekdays'][local.weekday()]

    return format_clock(rounded, TIME_FORMAT == '24h')
