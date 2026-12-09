"""
Forecast Tests
===============

Unit tests for record_samples(), record_activity() and usage_forecast().
"""
from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from usage_monitor_for_claude.forecast import (
    _MAX_SPREAD_SECONDS, MAX_SAMPLES, _approximate_time, _usual_usage, record_activity, record_samples, usage_forecast,
)
from usage_monitor_for_claude.formatting import PERIOD_5H, PERIOD_7D, format_clock
from usage_monitor_for_claude.i18n import LOCALE_DIR, T
from usage_monitor_for_claude.settings import TIME_FORMAT

RESET = datetime(2026, 11, 5, 19, 0, tzinfo=timezone.utc)
START = RESET - timedelta(days=7)
RESET_ISO = RESET.isoformat()


def _weekly(pct: float, resets_at: str = RESET_ISO) -> dict:
    return {'utilization': pct, 'resets_at': resets_at}


def _at(days: float) -> datetime:
    """Instant *days* into the weekly window."""
    return START + timedelta(days=days)


def _local(hour: int, minute: int = 0) -> float:
    """Unix time of a local wall-clock time on a day inside the weekly window."""
    return datetime(2026, 11, 2, hour, minute).astimezone().timestamp()


def _log(*samples: tuple[float, float], resets_at: str = RESET_ISO) -> dict:
    return {'seven_day': {'resets_at': resets_at, 'samples': samples}}


def _profile(gain_per_hour: dict[int, float], days: int = 7) -> dict:
    """Activity profile observed for *days* days, gaining the given points in each listed local hour."""
    return {
        'usage': tuple(gain_per_hour.get(hour, 0.0) * days for hour in range(24)),
        'seconds': (3600.0 * days,) * 24,
    }


# Two points an hour from 9:00 to 17:00 local time, nothing at night.
DAY_PROFILE = _profile({hour: 2.0 for hour in range(9, 17)})
# A tenth of a point in every hour of the day.
UNIFORM_PROFILE = _profile({hour: 0.1 for hour in range(24)})


# ---------------------------------------------------------------------------
# record_samples
# ---------------------------------------------------------------------------

class TestRecordSamples(unittest.TestCase):
    """Tests for record_samples()."""

    def test_first_reading_starts_log(self):
        """A quota seen for the first time gets a one-reading log."""
        history = record_samples({}, {'seven_day': _weekly(10.0)}, 100.0)
        self.assertEqual(history, {'seven_day': {'resets_at': RESET_ISO, 'samples': ((100.0, 10.0),)}})

    def test_rising_readings_append(self):
        """Readings of the same window are appended in order."""
        history = record_samples({}, {'seven_day': _weekly(10.0)}, 100.0)
        history = record_samples(history, {'seven_day': _weekly(12.0)}, 200.0)
        self.assertEqual(history['seven_day']['samples'], ((100.0, 10.0), (200.0, 12.0)))

    def test_flat_run_keeps_only_its_ends(self):
        """Unchanged readings move the end of the flat run instead of piling up."""
        history = {}
        for timestamp in (100.0, 200.0, 300.0, 400.0):
            history = record_samples(history, {'seven_day': _weekly(10.0)}, timestamp)
        self.assertEqual(history['seven_day']['samples'], ((100.0, 10.0), (400.0, 10.0)))

    def test_flat_run_after_rise_keeps_rise(self):
        """The reading where usage changed stays, only the flat tail collapses."""
        history = {}
        for timestamp, pct in ((100.0, 5.0), (200.0, 10.0), (300.0, 10.0), (400.0, 10.0)):
            history = record_samples(history, {'seven_day': _weekly(pct)}, timestamp)
        self.assertEqual(history['seven_day']['samples'], ((100.0, 5.0), (200.0, 10.0), (400.0, 10.0)))

    def test_drop_starts_over(self):
        """A lower utilization (a reset or another account) starts a new log."""
        history = record_samples({}, {'seven_day': _weekly(80.0)}, 100.0)
        history = record_samples(history, {'seven_day': _weekly(3.0)}, 200.0)
        self.assertEqual(history['seven_day']['samples'], ((200.0, 3.0),))

    def test_moved_reset_starts_over(self):
        """A reset time more than an hour away from the logged one is a new window."""
        history = record_samples({}, {'seven_day': _weekly(10.0)}, 100.0)
        moved = (RESET + timedelta(days=7)).isoformat()
        history = record_samples(history, {'seven_day': _weekly(20.0, moved)}, 200.0)
        self.assertEqual(history['seven_day'], {'resets_at': moved, 'samples': ((200.0, 20.0),)})

    def test_reset_jitter_keeps_log(self):
        """Sub-second differences in the reported reset time are the same window."""
        history = record_samples({}, {'seven_day': _weekly(10.0, '2026-11-05T18:59:59.738715+00:00')}, 100.0)
        history = record_samples(history, {'seven_day': _weekly(12.0, '2026-11-05T19:00:00+00:00')}, 200.0)
        self.assertEqual(len(history['seven_day']['samples']), 2)

    def test_skips_entries_without_reset_window(self):
        """Null fields, quotas without a reset window and extra_usage are not logged."""
        usage = {
            'five_hour': None,
            'seven_day_sonnet': {'utilization': 0.0, 'resets_at': None},
            'extra_usage': {'utilization': 12.0, 'resets_at': RESET_ISO},
            'seven_day': _weekly(10.0),
        }
        self.assertEqual(list(record_samples({}, usage, 100.0)), ['seven_day'])

    def test_quota_gone_from_response_is_dropped(self):
        """A quota no longer reported loses its log."""
        history = record_samples({}, {'seven_day': _weekly(10.0)}, 100.0)
        self.assertEqual(record_samples(history, {'five_hour': None}, 200.0), {})

    def test_changed_value_type_is_skipped(self):
        """A utilization of an unexpected type must not raise into the poll loop."""
        usage = {'seven_day': {'utilization': 'high', 'resets_at': RESET_ISO}, 'seven_day_sonnet': _weekly(10.0)}
        self.assertEqual(list(record_samples({}, usage, 100.0)), ['seven_day_sonnet'])

    def test_unparseable_reset_starts_over(self):
        """A reset time that cannot be compared counts as a new window."""
        history = record_samples({}, {'seven_day': _weekly(10.0)}, 100.0)
        history = record_samples(history, {'seven_day': _weekly(20.0, 'not a date')}, 200.0)
        self.assertEqual(history['seven_day']['samples'], ((200.0, 20.0),))

    def test_input_history_not_modified(self):
        """The previous history is left untouched, so existing snapshots stay valid."""
        history = record_samples({}, {'seven_day': _weekly(10.0)}, 100.0)
        before = dict(history)
        record_samples(history, {'seven_day': _weekly(20.0)}, 200.0)
        self.assertEqual(history, before)

    def test_log_is_capped(self):
        """The oldest readings are dropped beyond MAX_SAMPLES."""
        history = {}
        for index in range(MAX_SAMPLES + 5):
            history = record_samples(history, {'seven_day': _weekly(float(index))}, float(index))
        samples = history['seven_day']['samples']
        self.assertEqual(len(samples), MAX_SAMPLES)
        self.assertEqual(samples[-1], (float(MAX_SAMPLES + 4), float(MAX_SAMPLES + 4)))


# ---------------------------------------------------------------------------
# usage_forecast
# ---------------------------------------------------------------------------

class TestUsageForecast(unittest.TestCase):
    """Tests for usage_forecast()."""

    def test_runs_out_before_reset(self):
        """50% after a quarter of the window runs out halfway; the weekly summary names only the day."""
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(50.0)}, {}, _at(1.75))

        self.assertTrue(forecast['runs_out'])
        end_x, end_y = forecast['projection'][-1]
        self.assertAlmostEqual(end_x, 0.5, places=4)
        self.assertAlmostEqual(end_y, 100.0, places=2)
        day = T['weekdays'][_at(3.5).astimezone().weekday()]
        self.assertEqual(forecast['summary'], T['forecast_runs_out'].format(when=day))

    def test_session_run_out_rounded_to_the_hour(self):
        """A session that runs out more than an hour from now names the nearest hour, never the minute."""
        reset = datetime(2026, 11, 1, 15, 0, tzinfo=timezone.utc)
        usage = {'five_hour': {'utilization': 30.0, 'resets_at': reset.isoformat()}}
        forecast = usage_forecast('five_hour', usage, {}, reset - timedelta(hours=4))

        # 30% after a fifth of the window runs out at two thirds of it, 2h 20m from now.
        self.assertTrue(forecast['runs_out'])
        run_out = (reset - timedelta(hours=5) + timedelta(hours=10 / 3)).astimezone()
        nearest_hour = (run_out + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
        self.assertEqual(forecast['summary'], T['forecast_runs_out'].format(when=format_clock(nearest_hour, TIME_FORMAT == '24h')))
        self.assertIn(':00', forecast['summary'])

    def test_stays_below_limit(self):
        """20% at half the window projects 40% at the reset."""
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(20.0)}, {}, _at(3.5))

        self.assertFalse(forecast['runs_out'])
        self.assertEqual(forecast['summary'], T['forecast_at_reset'].format(pct='40'))
        end_x, end_y = forecast['projection'][-1]
        self.assertAlmostEqual(end_x, 1.0)
        self.assertAlmostEqual(end_y, 40.0)

    def test_projection_starts_at_current_reading(self):
        """The dashed line continues from the current point."""
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(20.0)}, {}, _at(3.5))
        self.assertEqual(forecast['projection'][0], [0.5, 20.0])
        self.assertEqual(forecast['now_x'], 0.5)

    def test_exhausted_quota_has_no_projection(self):
        """A quota already at 100% is marked as run out, with nothing left to project or predict."""
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(100.0)}, {}, _at(6.0))
        self.assertTrue(forecast['runs_out'])
        self.assertEqual(forecast['projection'], [])
        self.assertEqual(forecast['summary'], '')

    def test_too_early_has_no_projection(self):
        """Right after a reset the pace is not projected."""
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(5.0)}, {}, _at(0.1))
        self.assertEqual(forecast['projection'], [])
        self.assertEqual(forecast['summary'], '')
        self.assertFalse(forecast['runs_out'])

    def test_zero_usage_projects_zero(self):
        """No usage so far projects 0% at the reset."""
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(0.0)}, {}, _at(3.5))
        self.assertEqual(forecast['summary'], T['forecast_at_reset'].format(pct='0'))

    def test_actual_line_uses_logged_readings(self):
        """Readings of this window become the measured line after the 0% start."""
        history = {'seven_day': {'resets_at': RESET_ISO, 'samples': (
            (_at(1.0).timestamp(), 10.0),
            (_at(2.0).timestamp(), 30.0),
            (_at(3.5).timestamp(), 40.0),
        )}}
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(40.0)}, history, _at(3.5))

        expected = [[0.0, 0.0], [1 / 7, 10.0], [2 / 7, 30.0], [0.5, 40.0]]
        self.assertEqual(len(forecast['actual']), len(expected))
        for point, (x, y) in zip(forecast['actual'], expected):
            self.assertAlmostEqual(point[0], x)
            self.assertAlmostEqual(point[1], y)
        self.assertAlmostEqual(forecast['measured_from'], 1 / 7)

    def test_actual_line_without_log(self):
        """Without readings the line runs from the window start to the current reading."""
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(40.0)}, {}, _at(3.5))
        self.assertEqual(forecast['actual'], [[0.0, 0.0], [0.5, 40.0]])
        self.assertEqual(forecast['measured_from'], 0.5)

    def test_log_of_other_window_ignored(self):
        """Readings logged for a previous window are not drawn."""
        previous = (RESET - timedelta(days=7)).isoformat()
        history = {'seven_day': {'resets_at': previous, 'samples': ((_at(-1.0).timestamp(), 90.0),)}}
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(40.0)}, history, _at(3.5))
        self.assertEqual(forecast['actual'], [[0.0, 0.0], [0.5, 40.0]])

    def test_flat_off_hours_in_projection(self):
        """With working-time pacing the projection stays flat while no working time passes."""
        def scheduled_fraction(at):
            # Working time only during the first and last third of the window.
            days = (at - START).total_seconds() / 86400
            return min(days, 7 / 3) / 7 * 1.5 + max(0.0, days - 14 / 3) / 7 * 1.5

        with patch('usage_monitor_for_claude.forecast.elapsed_fraction', return_value=scheduled_fraction):
            forecast = usage_forecast('seven_day', {'seven_day': _weekly(25.0)}, {}, _at(7 / 3))

        middle = [y for x, y in forecast['projection'] if 1 / 3 < x < 2 / 3]
        self.assertTrue(middle)
        self.assertTrue(all(abs(y - 25.0) < 1e-9 for y in middle))
        self.assertAlmostEqual(forecast['projection'][-1][1], 50.0)

    def test_run_out_lands_at_end_of_working_time(self):
        """A quota that runs out on a scheduled pace runs out while working time passes."""
        def scheduled_fraction(at):
            days = (at - START).total_seconds() / 86400
            return min(days, 7 / 3) / 7 * 1.5 + max(0.0, days - 14 / 3) / 7 * 1.5

        with patch('usage_monitor_for_claude.forecast.elapsed_fraction', return_value=scheduled_fraction):
            forecast = usage_forecast('seven_day', {'seven_day': _weekly(60.0)}, {}, _at(7 / 3))

        # 60% at half the working time reaches 100% at five sixths of it,
        # which falls in the last third of the window (day 6 2/9).
        self.assertTrue(forecast['runs_out'])
        end_x = forecast['projection'][-1][0]
        self.assertAlmostEqual(end_x, (14 / 3 + 14 / 9) / 7, places=4)

    def test_weekly_ticks_labelled_with_weekdays(self):
        """A weekly window gets a labelled tick at every local midnight inside it."""
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(20.0)}, {}, _at(3.5))
        self.assertIn(len(forecast['ticks']), (6, 7, 8))
        self.assertTrue(all(tick['label'] in T['weekdays'] for tick in forecast['ticks']))

    def test_session_ticks_unlabelled(self):
        """A five-hour window gets hourly ticks without labels."""
        reset = datetime(2026, 11, 1, 15, 0, tzinfo=timezone.utc)
        usage = {'five_hour': {'utilization': 30.0, 'resets_at': reset.isoformat()}}
        forecast = usage_forecast('five_hour', usage, {}, reset - timedelta(hours=2))
        self.assertEqual([tick['label'] for tick in forecast['ticks']], ['', '', '', ''])

    def test_none_without_period(self):
        """A code-named quota has no known period to forecast over."""
        self.assertIsNone(usage_forecast('iguana_necktie', {'iguana_necktie': _weekly(20.0)}, {}, _at(3.5)))

    def test_none_for_null_or_missing_field(self):
        self.assertIsNone(usage_forecast('five_hour', {'five_hour': None}, {}, _at(3.5)))
        self.assertIsNone(usage_forecast('seven_day', {}, {}, _at(3.5)))

    def test_none_without_reset_window(self):
        """A quota between windows (no reset time) has nothing to project."""
        self.assertIsNone(usage_forecast('seven_day', {'seven_day': {'utilization': 0.0, 'resets_at': None}}, {}, _at(3.5)))

    def test_none_outside_window(self):
        """A stale reset time in the past is not forecast."""
        self.assertIsNone(usage_forecast('seven_day', {'seven_day': _weekly(20.0)}, {}, RESET + timedelta(minutes=1)))

    def test_none_for_unparseable_reset(self):
        self.assertIsNone(usage_forecast('seven_day', {'seven_day': _weekly(20.0, 'not a date')}, {}, _at(3.5)))


# ---------------------------------------------------------------------------
# record_activity
# ---------------------------------------------------------------------------

class TestRecordActivity(unittest.TestCase):
    """Tests for record_activity(), the hourly usage profile."""

    def test_rise_spread_over_the_hours_it_covers(self):
        """A rise from 10:30 to 11:30 splits evenly between the 10 and 11 o'clock hours."""
        activity = record_activity({}, _log((_local(10, 30), 10.0)), _log((_local(10, 30), 10.0), (_local(11, 30), 14.0)))

        profile = activity['seven_day']
        self.assertAlmostEqual(profile['usage'][10], 2.0)
        self.assertAlmostEqual(profile['usage'][11], 2.0)
        self.assertAlmostEqual(profile['seconds'][10], 1800.0)
        self.assertAlmostEqual(profile['seconds'][11], 1800.0)
        self.assertAlmostEqual(sum(profile['usage']), 4.0)
        self.assertAlmostEqual(sum(profile['seconds']), 3600.0)

    def test_flat_reading_counts_as_idle_time(self):
        activity = record_activity({}, _log((_local(2), 30.0)), _log((_local(2), 30.0), (_local(2, 15), 30.0)))
        self.assertEqual(sum(activity['seven_day']['usage']), 0.0)
        self.assertAlmostEqual(activity['seven_day']['seconds'][2], 900.0)

    def test_first_reading_adds_nothing(self):
        self.assertEqual(record_activity({}, {}, _log((_local(10), 10.0))), {})

    def test_drop_adds_nothing(self):
        """A reset or an account switch restarts the log; the drop is no usage."""
        self.assertEqual(record_activity({}, _log((_local(10), 80.0)), _log((_local(11), 5.0))), {})

    def test_other_window_adds_nothing(self):
        previous = _log((_local(10), 10.0), resets_at=(RESET - timedelta(days=7)).isoformat())
        self.assertEqual(record_activity({}, previous, _log((_local(11), 12.0))), {})

    def test_rise_across_long_gap_is_skipped(self):
        """After a sleeping machine the hour of the rise is unknown."""
        end = _local(10) + _MAX_SPREAD_SECONDS + 60
        self.assertEqual(record_activity({}, _log((_local(10), 10.0)), _log((_local(10), 10.0), (end, 20.0))), {})

    def test_flat_long_gap_counts_as_idle_time(self):
        """No rise over a long gap is certain: every hour of it was idle."""
        end = _local(1) + 3 * 3600
        activity = record_activity({}, _log((_local(1), 10.0)), _log((_local(1), 10.0), (end, 10.0)))
        self.assertAlmostEqual(sum(activity['seven_day']['seconds']), 3 * 3600)
        self.assertEqual(sum(activity['seven_day']['usage']), 0.0)

    def test_session_gets_no_profile(self):
        """The five-hour session keeps wall-clock pacing, so recording a profile for it would only hold dead state."""
        reset = (RESET - timedelta(days=3)).isoformat()
        previous = {'five_hour': {'resets_at': reset, 'samples': ((_local(10), 10.0),)}}
        history = {'five_hour': {'resets_at': reset, 'samples': ((_local(10), 10.0), (_local(10, 30), 20.0))}}
        self.assertEqual(record_activity({}, previous, history), {})

    def test_unknown_period_gets_no_profile(self):
        reset = (RESET - timedelta(days=3)).isoformat()
        previous = {'iguana_necktie': {'resets_at': reset, 'samples': ((_local(10), 10.0),)}}
        history = {'iguana_necktie': {'resets_at': reset, 'samples': ((_local(10), 10.0), (_local(10, 30), 20.0))}}
        self.assertEqual(record_activity({}, previous, history), {})

    def test_zero_span_adds_nothing(self):
        self.assertEqual(record_activity({}, _log((_local(10), 10.0)), _log((_local(10), 11.0))), {})

    def test_accumulates_and_keeps_other_fields(self):
        """The profile outlives windows: a new reading adds to it, and fields not in the log keep theirs."""
        activity = {'seven_day': UNIFORM_PROFILE, 'seven_day_fable': DAY_PROFILE}
        result = record_activity(activity, _log((_local(10), 10.0)), _log((_local(10), 10.0), (_local(10, 30), 11.0)))

        self.assertAlmostEqual(result['seven_day']['usage'][10], UNIFORM_PROFILE['usage'][10] + 1.0)
        self.assertAlmostEqual(result['seven_day']['seconds'][10], UNIFORM_PROFILE['seconds'][10] + 1800.0)
        self.assertIs(result['seven_day_fable'], DAY_PROFILE)
        self.assertIs(activity['seven_day'], UNIFORM_PROFILE)

    def test_feeds_from_record_samples(self):
        """The log record_samples() keeps is what record_activity() reads, flat runs included."""
        log = record_samples({}, {'seven_day': _weekly(10.0)}, _local(9))
        activity: dict = {}
        for when, pct in ((_local(9, 30), 10.0), (_local(10), 10.0), (_local(10, 30), 16.0)):
            previous, log = log, record_samples(log, {'seven_day': _weekly(pct)}, when)
            activity = record_activity(activity, previous, log)

        self.assertAlmostEqual(sum(activity['seven_day']['seconds']), 5400.0)
        self.assertAlmostEqual(activity['seven_day']['usage'][10], 6.0)


# ---------------------------------------------------------------------------
# Forecast along the activity profile
# ---------------------------------------------------------------------------

def _increments_by_hour(forecast: dict, hours: range) -> list[float]:
    """Rises between projection points that both fall inside the given local hours."""
    rises = []
    points = forecast['projection']
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        first = (START + timedelta(days=7 * x0)).astimezone()
        last = (START + timedelta(days=7 * x1)).astimezone()
        if first.hour in hours and last.hour in hours and first.date() == last.date():
            rises.append(y1 - y0)

    return rises


def _end_pct(forecast: dict) -> float:
    """Projected utilization at the reset, counting a quota that runs out as above 100%."""
    return 101.0 if forecast['runs_out'] else forecast['projection'][-1][1]


class TestPatternForecast(unittest.TestCase):
    """Tests for usage_forecast() with a learned activity profile."""

    def test_night_hours_barely_rise(self):
        """With usage only by day, the projection rises by day and stays nearly flat at night."""
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(30.0)}, {}, _at(2.0), {'seven_day': DAY_PROFILE})

        night = _increments_by_hour(forecast, range(1, 6))
        day = _increments_by_hour(forecast, range(10, 16))
        self.assertTrue(night and day)
        # Projection points are evenly spaced in time, so the rises compare directly.
        self.assertLess(max(night), 0.1 * sum(day) / len(day))

    def test_rest_of_window_adds_usual_usage(self):
        """The current reading grows by what the remaining hours usually bring, not by this window's pace.

        Two days in at 30%, five days remain at a usual tenth of a point per
        hour: 30 + 120 * 0.1 = 42% at reset - the pace so far would say 105%.
        """
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(30.0)}, {}, _at(2.0), {'seven_day': UNIFORM_PROFILE})

        self.assertFalse(forecast['runs_out'])
        self.assertEqual(forecast['projection'][0], [2 / 7, 30.0])
        self.assertAlmostEqual(forecast['projection'][-1][1], 42.0, places=6)
        self.assertEqual(forecast['summary'], T['forecast_usual_at_reset'].format(pct='42'))

    def test_runs_out_at_usual_rate(self):
        """At a usual point per hour, 30% runs out 70 hours later."""
        hourly = _profile({hour: 1.0 for hour in range(24)})
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(30.0)}, {}, _at(2.0), {'seven_day': hourly})

        self.assertTrue(forecast['runs_out'])
        end_x, end_y = forecast['projection'][-1]
        self.assertAlmostEqual(end_x, (2 + 70 / 24) / 7, places=5)
        self.assertAlmostEqual(end_y, 100.0, places=4)
        day = T['weekdays'][(_at(2.0) + timedelta(hours=70)).astimezone().weekday()]
        self.assertEqual(forecast['summary'], T['forecast_usual_runs_out'].format(when=day))

    def test_projects_right_after_reset(self):
        """A learned profile needs no elapsed time of its own, so even the start of a window gets a projection."""
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(1.0)}, {}, _at(0.05), {'seven_day': UNIFORM_PROFILE})
        self.assertTrue(forecast['projection'])
        self.assertTrue(forecast['summary'])

    def test_more_working_hours_left_project_higher(self):
        """The same reading before the working day has a whole working day more to come than after it."""
        before_work = datetime(2026, 11, 1, 9, 0).astimezone()
        after_work = datetime(2026, 11, 1, 17, 0).astimezone()
        early = usage_forecast('seven_day', {'seven_day': _weekly(30.0)}, {}, before_work, {'seven_day': DAY_PROFILE})
        late = usage_forecast('seven_day', {'seven_day': _weekly(30.0)}, {}, after_work, {'seven_day': DAY_PROFILE})

        self.assertGreater(_end_pct(early), _end_pct(late))

    def test_fallback_keeps_pace_wording(self):
        """Without a profile the summary still says "At this pace", which is then literally true."""
        thin = {'usage': (1.0,) * 24, 'seconds': (60.0,) * 24}
        forecast = usage_forecast('seven_day', {'seven_day': _weekly(20.0)}, {}, _at(3.5), {'seven_day': thin})
        self.assertEqual(forecast['summary'], T['forecast_at_reset'].format(pct='40'))

    def test_usual_wording_differs_from_pace_wording(self):
        """Every locale tells the two estimates apart, so "Usual use: ~42%" is not read as this window's pace."""
        locale_files = sorted(LOCALE_DIR.glob('*.json'))
        self.assertTrue(locale_files)
        for locale_file in locale_files:
            translations = json.loads(locale_file.read_text(encoding='utf-8'))
            with self.subTest(locale=locale_file.stem):
                self.assertNotEqual(translations['forecast_usual_at_reset'], translations['forecast_at_reset'])
                self.assertNotEqual(translations['forecast_usual_runs_out'], translations['forecast_runs_out'])

    def test_thin_profile_keeps_wall_clock(self):
        """Less than a day of observed time is not enough to shape the projection."""
        thin = {'usage': (1.0,) + (0.0,) * 23, 'seconds': (3600.0,) * 12 + (0.0,) * 12}
        usage = {'seven_day': _weekly(30.0)}
        self.assertEqual(
            usage_forecast('seven_day', usage, {}, _at(2.0), {'seven_day': thin})['projection'],
            usage_forecast('seven_day', usage, {}, _at(2.0))['projection'],
        )

    def test_profile_without_usage_keeps_wall_clock(self):
        idle = _profile({})
        usage = {'seven_day': _weekly(30.0)}
        self.assertEqual(
            usage_forecast('seven_day', usage, {}, _at(2.0), {'seven_day': idle})['projection'],
            usage_forecast('seven_day', usage, {}, _at(2.0))['projection'],
        )

    def test_profile_of_other_field_ignored(self):
        usage = {'seven_day': _weekly(30.0)}
        self.assertEqual(
            usage_forecast('seven_day', usage, {}, _at(2.0), {'seven_day_fable': DAY_PROFILE})['projection'],
            usage_forecast('seven_day', usage, {}, _at(2.0))['projection'],
        )

    def test_session_keeps_wall_clock(self):
        """Periods under a day keep wall-clock time, like the active schedule."""
        reset = datetime(2026, 11, 1, 15, 0, tzinfo=timezone.utc)
        usage = {'five_hour': {'utilization': 30.0, 'resets_at': reset.isoformat()}}
        now = reset - timedelta(hours=4)
        self.assertEqual(
            usage_forecast('five_hour', usage, {}, now, {'five_hour': DAY_PROFILE})['projection'],
            usage_forecast('five_hour', usage, {}, now)['projection'],
        )

    def test_active_schedule_wins_over_profile(self):
        """Configured working hours are the user's explicit choice and take precedence."""
        def scheduled_fraction(at):
            days = (at - START).total_seconds() / 86400
            return min(days, 7 / 3) / 7 * 1.5 + max(0.0, days - 14 / 3) / 7 * 1.5

        with patch('usage_monitor_for_claude.forecast.elapsed_fraction', return_value=scheduled_fraction), \
                patch('usage_monitor_for_claude.forecast.uses_active_schedule', return_value=True):
            forecast = usage_forecast('seven_day', {'seven_day': _weekly(25.0)}, {}, _at(7 / 3), {'seven_day': DAY_PROFILE})

        self.assertAlmostEqual(forecast['projection'][-1][1], 50.0)


class TestUsualUsage(unittest.TestCase):
    """Tests for _usual_usage(), the usage the usual hourly rates add over time."""

    def test_bounds_and_monotonic(self):
        rates = [0.01 if hour < 9 or hour >= 17 else 1.0 for hour in range(24)]
        usage_until = _usual_usage(rates, START, RESET)

        self.assertEqual(usage_until(START - timedelta(hours=1)), 0.0)
        self.assertEqual(usage_until(START), 0.0)
        self.assertAlmostEqual(usage_until(RESET + timedelta(hours=1)), usage_until(RESET))
        values = [usage_until(START + timedelta(minutes=17 * step)) for step in range(7 * 24 * 60 // 17)]
        self.assertTrue(all(later >= earlier for earlier, later in zip(values, values[1:])))

    def test_uniform_rate_adds_rate_times_time(self):
        usage_until = _usual_usage([2.0 / 3600] * 24, START, RESET)
        for days in (0.3, 1.0, 3.77, 6.9):
            self.assertAlmostEqual(usage_until(_at(days)), 2.0 * 24 * days)

    def test_only_weighted_hours_add(self):
        """With a single hour carrying usage, the total only grows during that hour."""
        rates = [0.0] * 24
        rates[12] = 1.0
        usage_until = _usual_usage(rates, START, RESET)
        noon = datetime(2026, 11, 2, 12, 0).astimezone()

        self.assertAlmostEqual(usage_until(noon - timedelta(hours=3)), usage_until(noon))
        self.assertGreater(usage_until(noon + timedelta(minutes=30)), usage_until(noon))
        self.assertAlmostEqual(usage_until(noon + timedelta(hours=1)), usage_until(noon + timedelta(hours=5)))


# ---------------------------------------------------------------------------
# _approximate_time
# ---------------------------------------------------------------------------

class TestApproximateTime(unittest.TestCase):
    """Tests for _approximate_time(), the summary's run-out time.

    Instants are built as local wall-clock times, so the expected clock
    strings hold in every system timezone.
    """

    @staticmethod
    def _local(hour: int, minute: int) -> datetime:
        return datetime(2026, 11, 10, hour, minute).astimezone()

    @staticmethod
    def _clock(hour: int, minute: int) -> str:
        return format_clock(datetime(2026, 11, 10, hour, minute), TIME_FORMAT == '24h')

    def test_weekly_names_the_weekday(self):
        when = self._local(13, 20)
        self.assertEqual(_approximate_time(when, PERIOD_7D, self._local(9, 0)), T['weekdays'][when.weekday()])

    def test_session_far_away_rounds_to_the_hour(self):
        now = self._local(10, 0)
        self.assertEqual(_approximate_time(self._local(13, 20), PERIOD_5H, now), self._clock(13, 0))
        self.assertEqual(_approximate_time(self._local(13, 40), PERIOD_5H, now), self._clock(14, 0))

    def test_session_within_the_hour_rounds_to_the_quarter_hour(self):
        """Less than an hour away, a full hour would be too coarse."""
        self.assertEqual(_approximate_time(self._local(13, 20), PERIOD_5H, self._local(13, 0)), self._clock(13, 15))

    def test_session_never_rounded_to_the_past(self):
        """A run-out shortly after now never rounds down to a time that has already passed."""
        self.assertEqual(_approximate_time(self._local(13, 21), PERIOD_5H, self._local(13, 20)), self._clock(13, 30))

    def test_session_never_rounded_to_now(self):
        self.assertEqual(_approximate_time(self._local(13, 2), PERIOD_5H, self._local(13, 0)), self._clock(13, 15))

    def test_session_one_hour_away_rounds_to_the_hour(self):
        """Exactly an hour away is no longer near."""
        self.assertEqual(_approximate_time(self._local(14, 10), PERIOD_5H, self._local(13, 10)), self._clock(14, 0))


if __name__ == '__main__':
    unittest.main()
