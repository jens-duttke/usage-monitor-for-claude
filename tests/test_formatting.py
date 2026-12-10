"""
Formatting Tests
=================

Unit tests for parse_field_name(), tooltip_label(), elapsed_pct(),
time_until(), format_tooltip(), fit_tooltip(), format_credits(), and
resolve_icon_fields().
"""
from __future__ import annotations

import json
import struct
import unittest
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone, tzinfo
from io import BytesIO
from typing import Iterator
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from usage_monitor_for_claude.formatting import (
    PERIOD_5H, PERIOD_7D,
    blocks_all_usage, divider_positions, elapsed_fraction, elapsed_pct, expand_popup_fields, field_period, fit_tooltip, format_credits,
    format_tooltip, parse_field_name, popup_label, resolve_icon_fields, time_until, tooltip_label,
    _local_boundary, _local_date, _schedule_period,
)
from usage_monitor_for_claude.i18n import LOCALE_DIR

EN = json.loads((LOCALE_DIR / 'en.json').read_text(encoding='utf-8'))


@contextmanager
def _active_schedule(
    schedule: dict[str, list[tuple[float, float]]] | None,
    fields: list[str] | None = None,
    local_zone: tzinfo = timezone.utc,
) -> Iterator[None]:
    """Use a deterministic local timezone without changing the host's settings."""
    def local_boundary(day: date, hour: float) -> datetime:
        return (datetime(day.year, day.month, day.day) + timedelta(hours=hour)).replace(tzinfo=local_zone).astimezone(timezone.utc)

    with (
        patch('usage_monitor_for_claude.formatting.ACTIVE_SCHEDULE', schedule),
        patch('usage_monitor_for_claude.formatting.ACTIVE_SCHEDULE_FIELDS', fields),
        patch('usage_monitor_for_claude.formatting._local_boundary', side_effect=local_boundary),
        patch('usage_monitor_for_claude.formatting._local_date', side_effect=lambda value: value.astimezone(local_zone).date()),
    ):
        yield


def _workweek() -> dict[str, list[tuple[float, float]]]:
    """Return the normalized Monday-Friday 09:00-17:00 review example."""
    return {day: [(9.0, 17.0)] for day in ('mon', 'tue', 'wed', 'thu', 'fri')}


def _numeric_elapsed_pct(resets_at: str, period_seconds: int, field: str | None = None) -> float:
    """Require a calculable elapsed fraction before numeric comparisons."""
    result = elapsed_pct(resets_at, period_seconds, field)
    assert result is not None
    return result


def _dst_test_zone() -> ZoneInfo:
    """Build a tiny European DST timezone using only the standard library."""
    transitions = [
        int(datetime(2026, 3, 29, 1, tzinfo=timezone.utc).timestamp()),
        int(datetime(2026, 10, 25, 1, tzinfo=timezone.utc).timestamp()),
    ]
    header = b'TZif\0' + b'\0' * 15 + struct.pack('>6l', 0, 0, 0, 2, 2, 9)
    body = (
        struct.pack('>2l', *transitions) + bytes([1, 0])
        + struct.pack('>lbb', 3600, 0, 0) + struct.pack('>lbb', 7200, 1, 4) + b'CET\0CEST\0'
    )
    return ZoneInfo.from_file(BytesIO(header + body), key='Test/Europe')


# ---------------------------------------------------------------------------
# parse_field_name
# ---------------------------------------------------------------------------

class TestParseFieldName(unittest.TestCase):
    """Tests for parse_field_name()."""

    def test_five_hour(self):
        self.assertEqual(parse_field_name('five_hour'), (5, 'hour', None))

    def test_seven_day(self):
        self.assertEqual(parse_field_name('seven_day'), (7, 'day', None))

    def test_seven_day_sonnet(self):
        self.assertEqual(parse_field_name('seven_day_sonnet'), (7, 'day', 'sonnet'))

    def test_seven_day_opus(self):
        self.assertEqual(parse_field_name('seven_day_opus'), (7, 'day', 'opus'))

    def test_three_day_cowork(self):
        self.assertEqual(parse_field_name('three_day_cowork'), (3, 'day', 'cowork'))

    def test_variant_with_underscores(self):
        """Multi-word variant is preserved as a single string."""
        self.assertEqual(parse_field_name('seven_day_oauth_apps'), (7, 'day', 'oauth_apps'))

    def test_one_hour(self):
        self.assertEqual(parse_field_name('one_hour'), (1, 'hour', None))

    def test_twelve_day(self):
        self.assertEqual(parse_field_name('twelve_day'), (12, 'day', None))

    def test_unknown_number_word(self):
        """Unrecognized number word returns None."""
        self.assertIsNone(parse_field_name('iguana_day'))

    def test_unknown_unit(self):
        """Unrecognized unit returns None."""
        self.assertIsNone(parse_field_name('one_year_cowork'))

    def test_no_underscore(self):
        """Word without underscore returns None."""
        self.assertIsNone(parse_field_name('foobar'))

    def test_unknown_number_and_unit(self):
        """Both number word and unit unrecognized returns None."""
        self.assertIsNone(parse_field_name('extra_usage'))

    def test_empty_string(self):
        self.assertIsNone(parse_field_name(''))


# ---------------------------------------------------------------------------
# tooltip_label
# ---------------------------------------------------------------------------

class TestTooltipLabel(unittest.TestCase):
    """Tests for tooltip_label()."""

    def test_five_hour(self):
        self.assertEqual(tooltip_label('five_hour'), '5h')

    def test_seven_day(self):
        self.assertEqual(tooltip_label('seven_day'), '7d')

    def test_seven_day_sonnet(self):
        self.assertEqual(tooltip_label('seven_day_sonnet'), 'Sonnet 7d')

    def test_seven_day_opus(self):
        self.assertEqual(tooltip_label('seven_day_opus'), 'Opus 7d')

    def test_three_day_cowork(self):
        self.assertEqual(tooltip_label('three_day_cowork'), 'Cowork 3d')

    def test_five_hour_something(self):
        self.assertEqual(tooltip_label('five_hour_something'), 'Something 5h')

    def test_multi_word_variant(self):
        self.assertEqual(tooltip_label('seven_day_oauth_apps'), 'OAuth Apps 7d')

    def test_unknown_number_fallback(self):
        """Unrecognized number word falls back to title case."""
        self.assertEqual(tooltip_label('iguana_necktie'), 'Iguana Necktie')

    def test_unknown_unit_fallback(self):
        """Unrecognized unit falls back to title case."""
        self.assertEqual(tooltip_label('one_year_cowork'), 'One Year Cowork')

    def test_no_underscore_fallback(self):
        """Word without underscore falls back to title case."""
        self.assertEqual(tooltip_label('foobar'), 'Foobar')

    def test_unknown_number_and_unit_fallback(self):
        self.assertEqual(tooltip_label('extra_usage'), 'Extra Usage')

    def test_abbreviation_oauth(self):
        """oauth is title-cased as OAuth."""
        self.assertEqual(tooltip_label('seven_day_oauth'), 'OAuth 7d')

    def test_abbreviation_api(self):
        """api is title-cased as API."""
        self.assertEqual(tooltip_label('seven_day_api'), 'API 7d')


# ---------------------------------------------------------------------------
# popup_label
# ---------------------------------------------------------------------------

@patch('usage_monitor_for_claude.formatting.T', EN)
class TestPopupLabel(unittest.TestCase):
    """Tests for popup_label()."""

    def test_five_hour(self):
        self.assertEqual(popup_label('five_hour'), 'Session (5hr)')

    def test_seven_day(self):
        self.assertEqual(popup_label('seven_day'), 'Weekly (7 day)')

    def test_seven_day_sonnet(self):
        self.assertEqual(popup_label('seven_day_sonnet'), 'Weekly (Sonnet)')

    def test_seven_day_opus(self):
        self.assertEqual(popup_label('seven_day_opus'), 'Weekly (Opus)')

    def test_seven_day_cowork(self):
        self.assertEqual(popup_label('seven_day_cowork'), 'Weekly (Cowork)')

    def test_seven_day_oauth_apps(self):
        self.assertEqual(popup_label('seven_day_oauth_apps'), 'Weekly (OAuth Apps)')

    def test_three_day_foo(self):
        self.assertEqual(popup_label('three_day_foo'), 'Weekly (Foo)')

    def test_unknown_fallback(self):
        self.assertEqual(popup_label('extra_usage'), 'Extra Usage')

    def test_unknown_with_abbreviation(self):
        self.assertEqual(popup_label('some_api_thing'), 'Some API Thing')


# ---------------------------------------------------------------------------
# field_period
# ---------------------------------------------------------------------------

class TestFieldPeriod(unittest.TestCase):
    """Tests for field_period()."""

    def test_five_hour(self):
        self.assertEqual(field_period('five_hour'), 5 * 3600)

    def test_seven_day(self):
        self.assertEqual(field_period('seven_day'), 7 * 24 * 3600)

    def test_seven_day_sonnet(self):
        self.assertEqual(field_period('seven_day_sonnet'), 7 * 24 * 3600)

    def test_three_day(self):
        self.assertEqual(field_period('three_day'), 3 * 24 * 3600)

    def test_unknown_returns_none(self):
        self.assertIsNone(field_period('extra_usage'))

    def test_unknown_unit_returns_none(self):
        self.assertIsNone(field_period('one_year'))


# ---------------------------------------------------------------------------
# expand_popup_fields
# ---------------------------------------------------------------------------

class TestExpandPopupFields(unittest.TestCase):
    """Tests for expand_popup_fields()."""

    def _usage(self, **kwargs):
        """Build a usage dict with given field names as active quota fields."""
        return {k: {'utilization': v, 'resets_at': ''} for k, v in kwargs.items()}

    def test_wildcard_only(self):
        """Wildcard returns all fields in default order."""
        usage = self._usage(seven_day=20, five_hour=10, seven_day_sonnet=30)
        result = expand_popup_fields(['*'], usage)
        self.assertEqual(result, ['five_hour', 'seven_day', 'seven_day_sonnet'])

    def test_explicit_fields(self):
        """Explicit field names shown in listed order."""
        usage = self._usage(five_hour=10, seven_day=20, seven_day_sonnet=30)
        result = expand_popup_fields(['seven_day_sonnet', 'five_hour'], usage)
        self.assertEqual(result, ['seven_day_sonnet', 'five_hour'])

    def test_wildcard_after_explicit(self):
        """Wildcard fills in remaining fields after explicit ones."""
        usage = self._usage(five_hour=10, seven_day=20, seven_day_sonnet=30)
        result = expand_popup_fields(['seven_day_sonnet', '*'], usage)
        self.assertEqual(result, ['seven_day_sonnet', 'five_hour', 'seven_day'])

    def test_exclusion_applies_before_or_after_wildcard(self):
        """An exclusion hides an active code-named quota wherever it appears."""
        usage = self._usage(seven_day=20, five_hour=10)
        usage['iguana_necktie'] = {'utilization': 30, 'resets_at': '2026-01-01T00:00:00Z'}
        for fields in (['*', '-iguana_necktie'], ['-iguana_necktie', '*']):
            with self.subTest(popup_fields=fields):
                self.assertEqual(expand_popup_fields(fields, usage), ['five_hour', 'seven_day'])

    def test_exclusion_overrides_explicit_inclusion(self):
        """Explicitly naming a field cannot restore a globally excluded quota."""
        usage = self._usage(five_hour=10, seven_day=20)
        for fields in (
            ['five_hour', '-five_hour', 'seven_day'],
            ['-five_hour', 'five_hour', 'seven_day'],
            ['five_hour', '*', '-five_hour'],
            ['-five_hour', '*', 'five_hour'],
        ):
            with self.subTest(popup_fields=fields):
                self.assertEqual(expand_popup_fields(fields, usage), ['seven_day'])

    def test_exclusion_preserves_explicit_and_wildcard_order(self):
        """Removing one quota preserves the configured positions of the others."""
        usage = self._usage(seven_day_sonnet=30, seven_day_opus=40, seven_day=20, five_hour=10)
        for fields in (
            ['seven_day_sonnet', '*', '-seven_day'],
            ['-seven_day', 'seven_day_sonnet', '*'],
            ['seven_day_sonnet', '-seven_day', '*'],
        ):
            with self.subTest(popup_fields=fields):
                self.assertEqual(expand_popup_fields(fields, usage), ['seven_day_sonnet', 'five_hour', 'seven_day_opus'])

    def test_exclusions_match_exact_field_names(self):
        """Excluding a base quota leaves variants and similarly named quotas visible."""
        usage = self._usage(five_hour=10, five_hour_sonnet=20, seven_day=30)
        self.assertEqual(expand_popup_fields(['*', '-five_hour'], usage), ['five_hour_sonnet', 'seven_day'])

    def test_multiple_duplicate_and_unknown_exclusions(self):
        """Repeated or unavailable exclusions do not disturb the remaining quotas."""
        usage = self._usage(seven_day_sonnet=30, seven_day=20, five_hour=10)
        fields = ['-five_hour', '*', '-seven_day', '-five_hour', '-unknown_quota']
        self.assertEqual(expand_popup_fields(fields, usage), ['seven_day_sonnet'])

    def test_exclusions_without_inclusions_show_no_fields(self):
        """An exclusion-only list does not implicitly add a wildcard."""
        usage = self._usage(five_hour=10, seven_day=20)
        self.assertEqual(expand_popup_fields(['-five_hour'], usage), [])

    def test_exclusions_with_empty_null_and_malformed_usage(self):
        """Exclusions keep the existing filtering of unavailable quota data."""
        for value in (None, {}, {'utilization': None, 'resets_at': ''}, 'error', [], 42, False):
            with self.subTest(value=value):
                usage = {'five_hour': value, 'seven_day': value}
                self.assertEqual(expand_popup_fields(['*', '-five_hour'], usage), [])
        self.assertEqual(expand_popup_fields(['*', '-five_hour'], {}), [])

    def test_null_fields_skipped(self):
        """Fields with None utilization are skipped."""
        usage = {'five_hour': {'utilization': 10, 'resets_at': ''}, 'seven_day': {'utilization': None, 'resets_at': ''}}
        result = expand_popup_fields(['*'], usage)
        self.assertEqual(result, ['five_hour'])

    def test_missing_fields_skipped(self):
        """Explicitly listed fields missing from API are skipped."""
        usage = self._usage(five_hour=10)
        result = expand_popup_fields(['five_hour', 'seven_day_sonnet'], usage)
        self.assertEqual(result, ['five_hour'])

    def test_duplicates_removed(self):
        """Explicit field followed by wildcard does not duplicate."""
        usage = self._usage(five_hour=10, seven_day=20)
        result = expand_popup_fields(['five_hour', '*'], usage)
        self.assertEqual(result, ['five_hour', 'seven_day'])

    def test_empty_setting(self):
        """Empty field list returns nothing."""
        usage = self._usage(five_hour=10)
        result = expand_popup_fields([], usage)
        self.assertEqual(result, [])

    def test_default_order_hour_before_day(self):
        """Default order puts hour fields before day fields."""
        usage = self._usage(seven_day=20, five_hour=10)
        result = expand_popup_fields(['*'], usage)
        self.assertEqual(result[0], 'five_hour')
        self.assertEqual(result[1], 'seven_day')

    def test_default_order_base_before_variant(self):
        """Default order puts base field before variants."""
        usage = self._usage(seven_day_sonnet=30, seven_day=20)
        result = expand_popup_fields(['*'], usage)
        self.assertEqual(result, ['seven_day', 'seven_day_sonnet'])

    def test_default_order_variants_alphabetical(self):
        """Default order sorts variants alphabetically."""
        usage = self._usage(seven_day_opus=30, seven_day_cowork=20, seven_day_sonnet=10)
        result = expand_popup_fields(['*'], usage)
        self.assertEqual(result, ['seven_day_cowork', 'seven_day_opus', 'seven_day_sonnet'])

    def test_misspelled_field_skipped(self):
        """Misspelled field names are silently skipped."""
        usage = self._usage(five_hour=10, seven_day=20)
        result = expand_popup_fields(['fve_hour', 'seven_day'], usage)
        self.assertEqual(result, ['seven_day'])

    def test_non_dict_values_ignored(self):
        """Non-dict values in usage data (e.g. error strings) are ignored."""
        usage = {'error': 'Connection failed', 'five_hour': {'utilization': 42, 'resets_at': ''}}
        result = expand_popup_fields(['*'], usage)
        self.assertEqual(result, ['five_hour'])

    def test_extra_usage_excluded(self):
        """extra_usage is excluded (no resets_at key, different structure)."""
        usage = {
            'five_hour': {'utilization': 10, 'resets_at': ''},
            'extra_usage': {'is_enabled': True, 'monthly_limit': 1000, 'used_credits': 500, 'utilization': 50},
        }
        result = expand_popup_fields(['*'], usage)
        self.assertEqual(result, ['five_hour'])

    def test_field_with_utilization_none_skipped(self):
        """Fields where utilization is None are skipped even when explicitly listed."""
        usage = {'five_hour': {'utilization': None, 'resets_at': '2026-01-01T00:00:00Z'}}
        result = expand_popup_fields(['five_hour'], usage)
        self.assertEqual(result, [])

    def test_field_without_resets_at_skipped(self):
        """Fields without resets_at key are skipped (not a quota bar)."""
        usage = {'five_hour': {'utilization': 42}}
        result = expand_popup_fields(['*'], usage)
        self.assertEqual(result, [])

    def test_code_named_field_without_reset_window_skipped(self):
        """A quota the API announces under a code name, before it applies, is not shown."""
        usage = {
            'five_hour': {'utilization': 10, 'resets_at': '2026-01-01T00:00:00Z'},
            'nimbus_quill': {'utilization': 0.0, 'resets_at': None},
        }
        for fields in (['*'], ['nimbus_quill']):
            with self.subTest(popup_fields=fields):
                self.assertNotIn('nimbus_quill', expand_popup_fields(fields, usage))

    def test_code_named_field_with_reset_window_shown(self):
        """The same quota appears once the API gives it a reset window."""
        usage = {'nimbus_quill': {'utilization': 0.0, 'resets_at': '2026-01-01T00:00:00Z'}}
        result = expand_popup_fields(['*'], usage)
        self.assertEqual(result, ['nimbus_quill'])

    def test_parsable_field_without_reset_window_shown(self):
        """A parsable name stays visible without a reset window (inactive model-scoped limit)."""
        usage = {'seven_day_fable': {'utilization': 0.0, 'resets_at': None}}
        result = expand_popup_fields(['*'], usage)
        self.assertEqual(result, ['seven_day_fable'])

    def test_field_just_after_reset_shown(self):
        """A quota between a reset and its next use (no reset window yet) stays visible on its name."""
        usage = {'five_hour': {'utilization': 0.0, 'resets_at': None}}
        result = expand_popup_fields(['*'], usage)
        self.assertEqual(result, ['five_hour'])

    def test_all_fields_null(self):
        """All quota fields null returns empty list."""
        usage = {'five_hour': None, 'seven_day': None, 'seven_day_sonnet': None}
        result = expand_popup_fields(['*'], usage)
        self.assertEqual(result, [])

    def test_wildcard_with_all_misspelled(self):
        """Wildcard with no matching fields returns empty list."""
        usage = self._usage(five_hour=10)
        result = expand_popup_fields(['typo_field', 'another_typo'], usage)
        self.assertEqual(result, [])

    def test_empty_usage_data(self):
        """Empty usage data returns empty list."""
        result = expand_popup_fields(['*'], {})
        self.assertEqual(result, [])

    def test_utilization_zero_included(self):
        """Fields with utilization 0 are included (0 is a valid value, not null)."""
        usage = {'five_hour': {'utilization': 0, 'resets_at': ''}}
        result = expand_popup_fields(['*'], usage)
        self.assertEqual(result, ['five_hour'])


# ---------------------------------------------------------------------------
# elapsed_fraction
# ---------------------------------------------------------------------------

class TestElapsedFraction(unittest.TestCase):
    """Tests for elapsed_fraction(), the instant-based form of elapsed_pct()."""

    RESET = datetime(2026, 11, 5, 19, 0, tzinfo=timezone.utc)

    def test_wall_clock_share_at_any_instant(self):
        fraction_at = elapsed_fraction(self.RESET.isoformat(), PERIOD_7D)
        self.assertAlmostEqual(fraction_at(self.RESET - timedelta(days=7)), 0.0)
        self.assertAlmostEqual(fraction_at(self.RESET - timedelta(days=3.5)), 0.5)
        self.assertAlmostEqual(fraction_at(self.RESET), 1.0)

    def test_clamped_outside_period(self):
        fraction_at = elapsed_fraction(self.RESET.isoformat(), PERIOD_7D)
        self.assertEqual(fraction_at(self.RESET - timedelta(days=8)), 0.0)
        self.assertEqual(fraction_at(self.RESET + timedelta(days=1)), 1.0)

    def test_matches_elapsed_pct_now(self):
        """elapsed_pct() is elapsed_fraction() evaluated at the current time."""
        resets_at = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        fraction = elapsed_fraction(resets_at, PERIOD_7D)(datetime.now(timezone.utc))
        self.assertAlmostEqual(elapsed_pct(resets_at, PERIOD_7D), fraction * 100, places=3)

    def test_invalid_input_returns_none(self):
        self.assertIsNone(elapsed_fraction('', PERIOD_7D))
        self.assertIsNone(elapsed_fraction('not a date', PERIOD_7D))
        self.assertIsNone(elapsed_fraction(self.RESET.isoformat(), 0))

    def test_timestamp_without_offset_returns_none(self):
        """A naive timestamp is rejected up front instead of failing on every call."""
        self.assertIsNone(elapsed_fraction('2026-11-05T19:00:00', PERIOD_7D))

    def test_active_schedule_flat_outside_working_hours(self):
        """With a schedule the share only grows during working time."""
        reset = datetime(2026, 1, 19, 0, tzinfo=timezone.utc)
        schedule = {day: [(9.0, 17.0)] for day in ('mon', 'tue', 'wed', 'thu', 'fri')}
        with (
            patch('usage_monitor_for_claude.formatting.ACTIVE_SCHEDULE', schedule),
            patch('usage_monitor_for_claude.formatting.ACTIVE_SCHEDULE_FIELDS', None),
            patch('usage_monitor_for_claude.formatting._local_date', side_effect=lambda when: when.astimezone(timezone.utc).date()),
            patch('usage_monitor_for_claude.formatting._local_boundary',
                  side_effect=lambda day, hour: datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(hours=hour)),
        ):
            fraction_at = elapsed_fraction(reset.isoformat(), PERIOD_7D, field='seven_day')
            monday_evening = fraction_at(datetime(2026, 1, 12, 18, tzinfo=timezone.utc))
            tuesday_morning = fraction_at(datetime(2026, 1, 13, 8, tzinfo=timezone.utc))
            tuesday_noon = fraction_at(datetime(2026, 1, 13, 13, tzinfo=timezone.utc))

        self.assertAlmostEqual(monday_evening, 0.2)
        self.assertAlmostEqual(tuesday_morning, 0.2)
        self.assertAlmostEqual(tuesday_noon, 0.3)


# ---------------------------------------------------------------------------
# blocks_all_usage
# ---------------------------------------------------------------------------

class TestBlocksAllUsage(unittest.TestCase):
    """Tests for blocks_all_usage()."""

    def test_base_periods_block_everything(self):
        for field in ('five_hour', 'seven_day'):
            with self.subTest(field=field):
                self.assertTrue(blocks_all_usage(field, {'utilization': 100.0}))

    def test_named_variants_are_scoped(self):
        """A model or surface variant leaves the rest of the subscription usable."""
        for field in ('seven_day_sonnet', 'seven_day_opus', 'seven_day_oauth_apps', 'seven_day_cowork'):
            with self.subTest(field=field):
                self.assertFalse(blocks_all_usage(field, {'utilization': 100.0}))

    def test_limit_from_limits_array_is_scoped(self):
        """The marker _merge_scoped_limits() sets wins, whatever period name the field inherited."""
        self.assertFalse(blocks_all_usage('seven_day_fable', {'utilization': 100.0, 'from_account_limits': True}))
        self.assertFalse(blocks_all_usage('monthly_fable', {'utilization': 100.0, 'from_account_limits': True}))

    def test_code_name_counts_as_account_wide(self):
        """Nothing marks a code-named quota as scoped, so it keeps blocking like before."""
        self.assertTrue(blocks_all_usage('iguana_necktie', {'utilization': 100.0}))

    def test_missing_or_non_dict_entry(self):
        self.assertTrue(blocks_all_usage('seven_day', None))
        self.assertFalse(blocks_all_usage('seven_day_sonnet', []))


# ---------------------------------------------------------------------------
# resolve_icon_fields
# ---------------------------------------------------------------------------

class TestResolveIconFields(unittest.TestCase):
    """Tests for resolve_icon_fields()."""

    WEEKLY = {'utilization': 50.0, 'resets_at': '2026-11-05T19:00:00+00:00'}
    FABLE = {'utilization': 5.0, 'resets_at': '2026-11-05T19:00:00+00:00', 'from_account_limits': True}

    def test_available_fields_keep_their_slots_and_modes(self):
        """Configured fields present in the response are used unchanged."""
        usage = {'five_hour': {'utilization': 10.0, 'resets_at': ''}, 'seven_day': self.WEEKLY}
        result = resolve_icon_fields(['five_hour:overage', 'seven_day'], ['*'], usage)
        self.assertEqual(result, [('five_hour', 'overage'), ('seven_day', 'utilization')])

    def test_null_top_field_promotes_bottom_and_fills_from_popup(self):
        """A plan without a five-hour session shows the weekly quota on top."""
        usage = {'five_hour': None, 'seven_day': self.WEEKLY, 'seven_day_fable': self.FABLE, 'extra_usage': {'utilization': None}}
        result = resolve_icon_fields(['five_hour', 'seven_day'], ['*'], usage)
        self.assertEqual(result, [('seven_day', 'utilization'), ('seven_day_fable', 'utilization')])

    def test_missing_field_is_treated_like_null(self):
        """A configured field absent from the response gives up its slot."""
        usage = {'seven_day': self.WEEKLY, 'seven_day_fable': self.FABLE}
        result = resolve_icon_fields(['seven_day_opus', 'seven_day'], ['*'], usage)
        self.assertEqual(result, [('seven_day', 'utilization'), ('seven_day_fable', 'utilization')])

    def test_null_bottom_field_is_filled_without_moving_top(self):
        """Only the unavailable slot is replaced."""
        usage = {'five_hour': {'utilization': 10.0, 'resets_at': ''}, 'seven_day': self.WEEKLY, 'seven_day_sonnet': None}
        result = resolve_icon_fields(['five_hour', 'seven_day_sonnet'], ['*'], usage)
        self.assertEqual(result, [('five_hour', 'utilization'), ('seven_day', 'utilization')])

    def test_fallback_skips_fields_already_shown(self):
        """A fallback never repeats a field that already holds a slot."""
        usage = {'five_hour': None, 'seven_day': self.WEEKLY}
        result = resolve_icon_fields(['seven_day', 'five_hour'], ['*'], usage)
        self.assertEqual(result, [('seven_day', 'utilization'), ('five_hour', 'utilization')])

    def test_fallback_respects_popup_exclusions(self):
        """A field hidden from the popup is not used as a fallback either."""
        usage = {'five_hour': None, 'seven_day': self.WEEKLY, 'seven_day_fable': self.FABLE}
        result = resolve_icon_fields(['five_hour', 'seven_day'], ['*', '-seven_day_fable'], usage)
        self.assertEqual(result, [('seven_day', 'utilization'), ('five_hour', 'utilization')])

    def test_fallback_follows_popup_order(self):
        """Fallbacks are taken in the order the popup lists its bars."""
        usage = {'five_hour': None, 'seven_day': self.WEEKLY, 'seven_day_fable': self.FABLE, 'seven_day_sonnet': self.WEEKLY}
        result = resolve_icon_fields(['five_hour', 'seven_day'], ['seven_day_sonnet', '*'], usage)
        self.assertEqual(result, [('seven_day', 'utilization'), ('seven_day_sonnet', 'utilization')])

    def test_nothing_available_keeps_configured_fields(self):
        """With no quota at all the configured fields stay in place (rendered as 0%)."""
        result = resolve_icon_fields(['five_hour:overage', 'seven_day'], ['*'], {'five_hour': None})
        self.assertEqual(result, [('five_hour', 'overage'), ('seven_day', 'utilization')])

    def test_zero_utilization_between_windows_stays(self):
        """A named quota at 0% with no reset window (right after a reset) keeps its slot."""
        usage = {'five_hour': {'utilization': 0.0, 'resets_at': None}, 'seven_day': self.WEEKLY, 'seven_day_fable': self.FABLE}
        result = resolve_icon_fields(['five_hour', 'seven_day'], ['*'], usage)
        self.assertEqual(result, [('five_hour', 'utilization'), ('seven_day', 'utilization')])

    def test_non_dict_field_is_unavailable(self):
        """A field pointing at a non-dict value (e.g. the limits array) is replaced."""
        usage = {'limits': [{'percent': 12}], 'seven_day': self.WEEKLY}
        result = resolve_icon_fields(['limits', 'seven_day'], ['*'], usage)
        self.assertEqual(result, [('seven_day', 'utilization'), ('limits', 'utilization')])


# ---------------------------------------------------------------------------
# elapsed_pct
# ---------------------------------------------------------------------------

@patch('usage_monitor_for_claude.formatting.datetime')
class TestElapsedPct(unittest.TestCase):
    """Tests for elapsed_pct()."""

    def _setup(self, mock_dt, utc_now):
        mock_dt.now.return_value = utc_now
        mock_dt.fromisoformat.side_effect = datetime.fromisoformat

    def test_empty_resets_at(self, mock_dt):
        """Empty resets_at returns None."""
        self.assertIsNone(elapsed_pct('', PERIOD_5H))

    def test_zero_period(self, mock_dt):
        """period_seconds=0 returns None."""
        self.assertIsNone(elapsed_pct('2025-01-15T12:00:00+00:00', 0))

    def test_negative_period(self, mock_dt):
        """Negative period_seconds returns None."""
        self.assertIsNone(elapsed_pct('2025-01-15T12:00:00+00:00', -100))

    def test_invalid_iso_string(self, mock_dt):
        """Invalid ISO string returns None."""
        self._setup(mock_dt, datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc))
        self.assertIsNone(elapsed_pct('not-a-date', PERIOD_5H))

    def test_naive_datetime_returns_none(self, mock_dt):
        """Timezone-naive ISO string causes subtraction error, returns None."""
        self._setup(mock_dt, datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc))
        self.assertIsNone(elapsed_pct('2025-01-15T14:00:00', PERIOD_5H))

    def test_just_started_zero_percent(self, mock_dt):
        """Reset is exactly period_seconds away, 0% elapsed."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        self._setup(mock_dt, utc_now)
        reset = utc_now + timedelta(seconds=PERIOD_5H)
        result = elapsed_pct(reset.isoformat(), PERIOD_5H)

        assert result is not None
        self.assertAlmostEqual(result, 0.0)

    def test_half_elapsed(self, mock_dt):
        """Half of period elapsed, 50%."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        self._setup(mock_dt, utc_now)
        reset = utc_now + timedelta(seconds=PERIOD_5H / 2)
        result = elapsed_pct(reset.isoformat(), PERIOD_5H)

        assert result is not None
        self.assertAlmostEqual(result, 50.0)

    def test_fully_elapsed_hundred_percent(self, mock_dt):
        """Reset is now, 100% elapsed."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        self._setup(mock_dt, utc_now)
        result = elapsed_pct(utc_now.isoformat(), PERIOD_5H)

        assert result is not None
        self.assertAlmostEqual(result, 100.0)

    def test_past_reset_clamped_to_100(self, mock_dt):
        """Reset already passed, clamped to 100%."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        self._setup(mock_dt, utc_now)
        reset = utc_now - timedelta(hours=1)
        result = elapsed_pct(reset.isoformat(), PERIOD_5H)

        assert result is not None
        self.assertAlmostEqual(result, 100.0)

    def test_far_future_clamped_to_0(self, mock_dt):
        """Reset much further out than period duration, clamped to 0%."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        self._setup(mock_dt, utc_now)
        reset = utc_now + timedelta(seconds=PERIOD_5H * 3)
        result = elapsed_pct(reset.isoformat(), PERIOD_5H)

        assert result is not None
        self.assertAlmostEqual(result, 0.0)

    def test_7day_period(self, mock_dt):
        """7-day period, 3.5 days elapsed, 50%."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        self._setup(mock_dt, utc_now)
        reset = utc_now + timedelta(seconds=PERIOD_7D / 2)
        result = elapsed_pct(reset.isoformat(), PERIOD_7D)

        assert result is not None
        self.assertAlmostEqual(result, 50.0)

    def test_active_schedule_workweek_review_example(self, mock_dt):
        """Thursday 10:00 to Thursday 10:00 reaches 37.5% on Monday at 09:00."""
        self._setup(mock_dt, datetime(2025, 1, 13, 9, tzinfo=timezone.utc))
        with _active_schedule(_workweek()):
            self.assertAlmostEqual(_numeric_elapsed_pct('2025-01-16T10:00:00+00:00', PERIOD_7D, 'seven_day'), 37.5)

    def test_active_schedule_freezes_over_weekend(self, mock_dt):
        """Friday evening, Sunday, and Monday opening have the same active elapsed time."""
        with _active_schedule(_workweek()):
            for now in (datetime(2025, 1, 10, 17), datetime(2025, 1, 12, 12), datetime(2025, 1, 13, 9)):
                with self.subTest(now=now):
                    self._setup(mock_dt, now.replace(tzinfo=timezone.utc))
                    self.assertAlmostEqual(_numeric_elapsed_pct('2025-01-16T10:00:00+00:00', PERIOD_7D), 37.5)

    def test_active_schedule_freezes_during_split_slot_break(self, mock_dt):
        """A lunch break contributes no active time to a two-day quota."""
        schedule = {'mon': [(9.0, 12.0), (13.0, 17.0)], 'tue': [(8.0, 12.0)]}
        with _active_schedule(schedule):
            for hour, minute in ((12, 0), (12, 30), (13, 0)):
                with self.subTest(hour=hour, minute=minute):
                    self._setup(mock_dt, datetime(2025, 1, 13, hour, minute, tzinfo=timezone.utc))
                    self.assertAlmostEqual(_numeric_elapsed_pct('2025-01-15T00:00:00+00:00', 2 * 86400), 3 / 11 * 100)

    def test_active_schedule_overnight_slots_are_clipped_to_window(self, mock_dt):
        """A second overnight shift is clipped at the quota reset."""
        self._setup(mock_dt, datetime(2025, 1, 14, 4, tzinfo=timezone.utc))
        with _active_schedule({'mon': [(22.0, 6.0)], 'tue': [(22.0, 6.0)]}):
            self.assertAlmostEqual(_numeric_elapsed_pct('2025-01-15T00:00:00+00:00', 2 * 86400), 60.0)

    def test_active_schedule_previous_day_overnight_is_included(self, mock_dt):
        """An overnight shift beginning before the window retains its overlapping hours."""
        self._setup(mock_dt, datetime(2025, 1, 14, 3, tzinfo=timezone.utc))
        with _active_schedule({'mon': [(22.0, 6.0)]}):
            self.assertAlmostEqual(_numeric_elapsed_pct('2025-01-15T00:00:00+00:00', 86400), 50.0)

    def test_active_schedule_overlapping_slots_are_counted_once(self, mock_dt):
        """Overlapping Tuesday and Monday overnight slots form one active interval."""
        self._setup(mock_dt, datetime(2025, 1, 14, 4, tzinfo=timezone.utc))
        with _active_schedule({'mon': [(22.0, 6.0)], 'tue': [(0.0, 8.0)]}):
            self.assertAlmostEqual(_numeric_elapsed_pct('2025-01-15T00:00:00+00:00', 2 * 86400), 60.0)

    def test_active_schedule_empty_or_nonoverlapping_falls_back_to_wall_time(self, mock_dt):
        """A quota containing no scheduled work uses the ordinary elapsed fraction."""
        self._setup(mock_dt, datetime(2025, 1, 13, 12, tzinfo=timezone.utc))
        for schedule in ({}, {'fri': [(9.0, 17.0)]}):
            with self.subTest(schedule=schedule), _active_schedule(schedule):
                self.assertAlmostEqual(_numeric_elapsed_pct('2025-01-14T00:00:00+00:00', 86400), 50.0)

    def test_active_schedule_unparseable_reset_returns_none(self, mock_dt):
        """An empty or malformed resets_at stays uncalculable with a schedule, as without one."""
        self._setup(mock_dt, datetime(2025, 1, 13, 9, tzinfo=timezone.utc))
        with _active_schedule(_workweek()):
            for resets_at in ('', 'not-a-date'):
                with self.subTest(resets_at=resets_at):
                    self.assertIsNone(elapsed_pct(resets_at, PERIOD_7D, 'seven_day'))
                    self.assertEqual(divider_positions(resets_at, PERIOD_7D, 'seven_day'), [])

    def test_active_schedule_five_hour_always_uses_wall_time(self, mock_dt):
        """Even an explicit wildcard filter cannot change five-hour pacing."""
        self._setup(mock_dt, datetime(2025, 1, 13, 12, tzinfo=timezone.utc))
        with _active_schedule({'mon': [(11.0, 12.0)]}, ['*']):
            self.assertAlmostEqual(_numeric_elapsed_pct('2025-01-13T14:30:00+00:00', PERIOD_5H, 'five_hour'), 50.0)

    def test_active_schedule_other_subday_windows_use_wall_time(self, mock_dt):
        """The one-day eligibility boundary also excludes arbitrary shorter windows."""
        self._setup(mock_dt, datetime(2025, 1, 13, 12, 30, tzinfo=timezone.utc))
        with _active_schedule({'mon': [(9.0, 17.0)]}, ['*']):
            self.assertAlmostEqual(_numeric_elapsed_pct('2025-01-14T00:00:00+00:00', 23 * 3600, 'twenty_three_hour'), 50.0)

    def test_active_schedule_applies_to_daily_and_custom_durations(self, mock_dt):
        """The default filter includes all periods of at least one day."""
        self._setup(mock_dt, datetime(2025, 1, 13, 12, tzinfo=timezone.utc))
        with _active_schedule({'mon': [(9.0, 17.0)]}):
            for seconds, field in ((86400, 'one_day'), (2 * 86400, 'two_day_custom')):
                with self.subTest(seconds=seconds):
                    self.assertAlmostEqual(_numeric_elapsed_pct('2025-01-14T00:00:00+00:00', seconds, field), 37.5)

    def test_active_schedule_fields_exact_wildcard_and_disabled(self, mock_dt):
        """Only matching explicit field filters enable active-time pacing."""
        self._setup(mock_dt, datetime(2025, 1, 13, 9, tzinfo=timezone.utc))
        reset = '2025-01-16T10:00:00+00:00'
        wall_pct = 95 / 168 * 100
        cases = (
            (None, None, 37.5),
            (['seven_day'], 'seven_day', 37.5),
            (['seven_day'], 'seven_day_sonnet', wall_pct),
            (['seven_day*'], 'seven_day_sonnet', 37.5),
            (['*_sonnet'], 'seven_day_sonnet', 37.5),
            (['five_hour', 'seven_day'], 'seven_day', 37.5),
            ([], 'seven_day', wall_pct),
            (['*'], None, wall_pct),
        )
        for fields, field, expected in cases:
            with self.subTest(fields=fields, field=field), _active_schedule(_workweek(), fields):
                self.assertAlmostEqual(_numeric_elapsed_pct(reset, PERIOD_7D, field), expected)

    def test_active_schedule_clamps_before_and_after_window(self, mock_dt):
        """Scheduled elapsed time remains bounded before start and after reset."""
        with _active_schedule(_workweek()):
            for now, expected in ((datetime(2025, 1, 1), 0.0), (datetime(2025, 2, 1), 100.0)):
                with self.subTest(now=now):
                    self._setup(mock_dt, now.replace(tzinfo=timezone.utc))
                    self.assertEqual(_numeric_elapsed_pct('2025-01-16T10:00:00+00:00', PERIOD_7D), expected)

    def test_active_schedule_full_days_preserve_wall_time(self, mock_dt):
        """An unrestricted seven-day schedule gives the original elapsed fraction."""
        self._setup(mock_dt, datetime(2025, 1, 13, 9, tzinfo=timezone.utc))
        schedule = {day: [(0.0, 24.0)] for day in ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')}
        with _active_schedule(schedule):
            self.assertAlmostEqual(_numeric_elapsed_pct('2025-01-16T10:00:00+00:00', PERIOD_7D), 95 / 168 * 100)

    def test_active_schedule_measures_real_time_across_both_dst_changes(self, mock_dt):
        """Sunday 00:00-04:00 lasts three spring hours and five autumn hours."""
        local_zone = _dst_test_zone()
        for month, day, expected in ((3, 29, 2 / 3 * 100), (10, 25, 80.0)):
            now = datetime(2026, month, day, 3, tzinfo=local_zone).astimezone(timezone.utc)
            reset = datetime(2026, month, day + 1, tzinfo=local_zone).isoformat()
            with self.subTest(month=month), _active_schedule({'sun': [(0.0, 4.0)]}, local_zone=local_zone):
                self._setup(mock_dt, now)
                self.assertAlmostEqual(_numeric_elapsed_pct(reset, PERIOD_7D), expected)


# ---------------------------------------------------------------------------
# divider_positions
# ---------------------------------------------------------------------------

class TestDividerPositions(unittest.TestCase):
    """Tests for divider_positions().

    Because divider_positions converts to local time via astimezone(), tests
    construct inputs relative to the system timezone so results are predictable
    on any machine.
    """

    @staticmethod
    def _local_to_utc_iso(naive_local: datetime) -> str:
        """Convert a naive local datetime to a UTC ISO string."""
        return naive_local.astimezone(timezone.utc).isoformat()

    def test_empty_resets_at(self):
        """Empty resets_at returns empty list."""
        self.assertEqual(divider_positions('', PERIOD_7D), [])

    def test_zero_period(self):
        """period_seconds=0 returns empty list."""
        self.assertEqual(divider_positions('2025-01-15T12:00:00+00:00', 0), [])

    def test_negative_period(self):
        """Negative period_seconds returns empty list."""
        self.assertEqual(divider_positions('2025-01-15T12:00:00+00:00', -100), [])

    def test_invalid_iso_string(self):
        """Invalid ISO string returns empty list."""
        self.assertEqual(divider_positions('not-a-date', PERIOD_7D), [])
        self.assertEqual(divider_positions('not-a-date', PERIOD_5H), [])

    def test_5h_period_has_four_hour_dividers(self):
        """5h period is split into five equal sections by four dividers."""
        reset_iso = self._local_to_utc_iso(datetime(2025, 1, 15, 15, 0, 0))
        result = divider_positions(reset_iso, PERIOD_5H)
        self.assertEqual(len(result), 4)
        for pos, expected in zip(result, (0.2, 0.4, 0.6, 0.8)):
            self.assertAlmostEqual(pos, expected, places=4)

    def test_5h_dividers_independent_of_window_start(self):
        """Sub-day dividers do not shift with the window's clock alignment."""
        # Hour-aligned (15:00), mid-hour (15:30), and midnight-spanning (04:00) windows split identically
        for reset_local in (datetime(2025, 1, 15, 15, 0, 0), datetime(2025, 1, 15, 15, 30, 0), datetime(2025, 1, 16, 4, 0, 0)):
            result = divider_positions(self._local_to_utc_iso(reset_local), PERIOD_5H)
            self.assertEqual(len(result), 4)
            self.assertAlmostEqual(result[0], 0.2, places=4)

    def test_other_subday_periods_have_no_dividers(self):
        """Sub-day periods other than five hours are not subdivided."""
        reset_iso = self._local_to_utc_iso(datetime(2025, 1, 15, 15, 0, 0))
        for period_seconds in (3600, 3 * 3600, 23 * 3600):
            self.assertEqual(divider_positions(reset_iso, period_seconds), [])

    def test_7d_period_has_seven_midnights(self):
        """7-day period from noon to noon has exactly 7 internal midnight boundaries."""
        # Period: Jan 15 12:00 to Jan 22 12:00 local - midnights on Jan 16-22
        reset_iso = self._local_to_utc_iso(datetime(2025, 1, 22, 12, 0, 0))
        result = divider_positions(reset_iso, PERIOD_7D)
        self.assertEqual(len(result), 7)

    def test_exactly_one_day_period_uses_midnights(self):
        """A period of exactly 24h subdivides at midnights, not hours."""
        # Period: Jan 15 12:00 to Jan 16 12:00 local - single midnight at 0.5
        reset_iso = self._local_to_utc_iso(datetime(2025, 1, 16, 12, 0, 0))
        result = divider_positions(reset_iso, 24 * 3600)
        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(result[0], 0.5, places=4)

    def test_positions_are_sorted_ascending(self):
        """Positions must be in ascending order."""
        reset_iso = self._local_to_utc_iso(datetime(2025, 1, 22, 12, 0, 0))
        result = divider_positions(reset_iso, PERIOD_7D)
        self.assertEqual(result, sorted(result))

    def test_positions_in_valid_range(self):
        """All positions must be in the range (0.0, 1.0) exclusive."""
        reset_iso = self._local_to_utc_iso(datetime(2025, 1, 22, 12, 0, 0))
        result = divider_positions(reset_iso, PERIOD_7D)
        for pos in result:
            self.assertGreater(pos, 0.0)
            self.assertLess(pos, 1.0)

    def test_near_zero_positions_filtered(self):
        """Midnight positions very close to 0.0 (< 0.003) are filtered out."""
        # Period: Jan 15 23:59:50 to Jan 22 23:59:50 local. First midnight is 10s in ≈ 0.0000165, filtered.
        reset_iso = self._local_to_utc_iso(datetime(2025, 1, 22, 23, 59, 50))
        result = divider_positions(reset_iso, PERIOD_7D)
        self.assertEqual(len(result), 6)
        for pos in result:
            self.assertGreater(pos, 0.003)

    def _assert_dividers_on_local_midnights(self, reset_iso: str):
        """Every 7-day divider must land on a real local midnight - also when a
        DST changeover falls inside the period (the section lengths then differ,
        but each boundary is still a true midnight)."""
        positions = divider_positions(reset_iso, PERIOD_7D)
        self.assertEqual(len(positions), 7)

        start_utc = datetime.fromisoformat(reset_iso) - timedelta(seconds=PERIOD_7D)
        for rel in positions:
            local = (start_utc + timedelta(seconds=round(rel * PERIOD_7D))).astimezone()
            self.assertEqual(
                (local.hour, local.minute, local.second), (0, 0, 0),
                f'divider at {local.isoformat()} is not a local midnight',
            )

    def test_dividers_stay_on_midnights_across_autumn_dst(self):
        """A week spanning the late-October changeover (EU zones) keeps every
        divider on a local midnight instead of drifting by the DST shift."""
        self._assert_dividers_on_local_midnights('2026-10-28T11:00:00+00:00')

    def test_dividers_stay_on_midnights_across_early_november_dst(self):
        """A week spanning the early-November changeover (US zones) keeps every
        divider on a local midnight instead of drifting by the DST shift."""
        self._assert_dividers_on_local_midnights('2026-11-04T11:00:00+00:00')

    def test_dividers_stay_on_midnights_across_spring_dst(self):
        """A week spanning the late-March changeover (EU zones) keeps every
        divider on a local midnight instead of drifting by the DST shift."""
        self._assert_dividers_on_local_midnights('2027-03-31T11:00:00+00:00')

    def test_7d_first_position_approximately_correct(self):
        """First midnight in a 7d period starting at noon is at roughly 1/14 of the bar."""
        # Period: Jan 15 12:00 to Jan 22 12:00 local. First midnight is 12h into 168h = 1/14
        reset_iso = self._local_to_utc_iso(datetime(2025, 1, 22, 12, 0, 0))
        result = divider_positions(reset_iso, PERIOD_7D)
        self.assertGreater(len(result), 0)
        self.assertAlmostEqual(result[0], 12 / 168, places=2)

    def test_active_schedule_workday_dividers_use_cumulative_active_time(self):
        """The Thursday review window marks five workday starts, including its final partial day."""
        with _active_schedule(_workweek()):
            result = divider_positions('2025-01-16T10:00:00+00:00', PERIOD_7D, 'seven_day')
        self.assertEqual(result, [7 / 40, 15 / 40, 23 / 40, 31 / 40, 39 / 40])

    def test_active_schedule_split_slots_do_not_add_lunch_dividers(self):
        """Two daily slots still produce only the next workday's divider."""
        schedule = {'mon': [(9.0, 12.0), (13.0, 17.0)], 'tue': [(8.0, 12.0)]}
        with _active_schedule(schedule):
            self.assertEqual(divider_positions('2025-01-15T00:00:00+00:00', 2 * 86400), [7 / 11])

    def test_active_schedule_near_edge_dividers_are_hidden(self):
        """Fractional-hour workdays do not draw dividers on either bar edge."""
        schedules = (
            {'mon': [(23.99, 24.0)], 'tue': [(0.0, 8.0)]},
            {'mon': [(0.0, 23.99)], 'tue': [(0.0, 0.01)]},
        )
        for schedule in schedules:
            with self.subTest(schedule=schedule), _active_schedule(schedule):
                self.assertEqual(divider_positions('2025-01-15T00:00:00+00:00', 2 * 86400), [])

    def test_active_schedule_overnight_continuation_adds_no_midnight_divider(self):
        """An overnight workday is divided only when the following workday starts."""
        with _active_schedule({'mon': [(22.0, 6.0)], 'tue': [(22.0, 6.0)]}):
            self.assertEqual(divider_positions('2025-01-15T00:00:00+00:00', 2 * 86400), [0.8])

    def test_active_schedule_previous_day_overnight_has_no_invented_start(self):
        """A carried-over shift contributes time without inventing an interior workday start."""
        with _active_schedule({'mon': [(22.0, 6.0)]}):
            self.assertEqual(divider_positions('2025-01-15T00:00:00+00:00', 86400), [])

    def test_active_schedule_first_slot_is_chronological(self):
        """Unsorted split slots select the actual first daily slot for the divider."""
        with _active_schedule({'mon': [(9.0, 17.0)], 'tue': [(13.0, 17.0), (9.0, 12.0)]}):
            self.assertEqual(divider_positions('2025-01-15T00:00:00+00:00', 2 * 86400), [8 / 15])

    def test_active_schedule_overlapping_workdays_use_union_time(self):
        """A workday starting inside an overnight shift uses the union of active seconds."""
        with _active_schedule({'mon': [(22.0, 6.0)], 'tue': [(0.0, 8.0)]}):
            self.assertEqual(divider_positions('2025-01-15T00:00:00+00:00', 2 * 86400), [0.2])

    def test_active_schedule_zero_time_uses_legacy_dividers(self):
        """Empty and nonoverlapping schedules retain the ordinary calendar divider path."""
        reset = '2025-01-14T12:00:00+00:00'
        with _active_schedule(None):
            expected = divider_positions(reset, 86400)
        for schedule in ({}, {'fri': [(9.0, 17.0)]}):
            with self.subTest(schedule=schedule), _active_schedule(schedule):
                self.assertEqual(divider_positions(reset, 86400), expected)

    def test_active_schedule_unmatched_and_empty_filters_keep_legacy_dividers(self):
        """Explicit filters apply to dividers as well as to the elapsed marker."""
        reset = '2025-01-16T10:00:00+00:00'
        with _active_schedule(None):
            expected = divider_positions(reset, PERIOD_7D)
        for fields in ([], ['one_day'], ['seven_day']):
            with self.subTest(fields=fields), _active_schedule(_workweek(), fields):
                self.assertEqual(divider_positions(reset, PERIOD_7D, 'seven_day_sonnet'), expected)
        with _active_schedule(_workweek(), ['seven_day*']):
            self.assertEqual(divider_positions(reset, PERIOD_7D, 'seven_day_sonnet'), [7 / 40, 15 / 40, 23 / 40, 31 / 40, 39 / 40])

    def test_active_schedule_five_hour_dividers_are_unchanged(self):
        """Five-hour dividers remain equal hours even when the field filter matches."""
        with _active_schedule({'mon': [(11.0, 12.0)]}, ['*']):
            self.assertEqual(divider_positions('2025-01-13T14:30:00+00:00', PERIOD_5H, 'five_hour'), [0.2, 0.4, 0.6, 0.8])

    def test_active_schedule_full_days_divide_at_daily_boundaries(self):
        """An always-active UTC schedule places its daily dividers at UTC midnight."""
        reset = '2025-01-16T10:00:00+00:00'
        schedule = {day: [(0.0, 24.0)] for day in ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')}
        with _active_schedule(schedule):
            self.assertEqual(divider_positions(reset, PERIOD_7D), [(14 + 24 * index) / 168 for index in range(7)])

    def test_active_schedule_dst_workdays_use_real_local_boundaries(self):
        """A Sunday DST change makes the next workday begin at three-sevenths or five-ninths."""
        local_zone = _dst_test_zone()
        for month, day, expected in ((3, 31, 3 / 7), (10, 27, 5 / 9)):
            reset = datetime(2026, month, day, tzinfo=local_zone).isoformat()
            with self.subTest(month=month), _active_schedule({'sun': [(0.0, 4.0)], 'mon': [(0.0, 4.0)]}, local_zone=local_zone):
                self.assertEqual(divider_positions(reset, PERIOD_7D), [expected])

    def test_local_boundary_resolves_wall_time_around_dst(self):
        """The real helper maps a date and fractional hour to that local wall time
        on both sides of the EU and US changeovers, and 24 to the next midnight."""
        days = (
            date(2026, 3, 7), date(2026, 3, 9), date(2026, 3, 28), date(2026, 3, 30),
            date(2026, 10, 24), date(2026, 10, 26), date(2026, 10, 31), date(2026, 11, 2),
        )
        for day in days:
            with self.subTest(day=day):
                morning = _local_boundary(day, 9.5).astimezone()
                self.assertEqual((morning.date(), morning.hour, morning.minute), (day, 9, 30))
                end_of_day = _local_boundary(day, 24.0).astimezone()
                self.assertEqual((end_of_day.date(), end_of_day.hour, end_of_day.minute), (day + timedelta(days=1), 0, 0))
                self.assertEqual(_local_date(_local_boundary(day, 0.5)), day)
                self.assertEqual(_local_date(_local_boundary(day, 23.5)), day)

    def _assert_schedule_on_local_hours(self, reset_iso: str):
        """Every boundary of an unpatched daily 09:30-17:00 schedule must land on
        those local hours - also when a DST changeover falls inside the period.
        Unlike the other schedule tests this runs the real _local_boundary() and
        _local_date() against the system timezone."""
        schedule = {day: [(9.5, 17.0)] for day in ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')}
        end = datetime.fromisoformat(reset_iso)
        begin = end - timedelta(seconds=PERIOD_7D)
        with patch('usage_monitor_for_claude.formatting.ACTIVE_SCHEDULE', schedule):
            intervals, starts = _schedule_period(end, PERIOD_7D)

        self.assertIn(len(intervals), (7, 8))
        for lower, upper in intervals:
            local_start, local_end = lower.astimezone(), upper.astimezone()
            if lower != begin:
                self.assertEqual((local_start.hour, local_start.minute), (9, 30), f'slot starts at {local_start.isoformat()}')
            if upper != end:
                self.assertEqual((local_end.hour, local_end.minute), (17, 0), f'slot ends at {local_end.isoformat()}')

        self.assertIn(len(starts), (6, 7))
        self.assertEqual(len({start.astimezone().date() for start in starts}), len(starts))
        for start in starts:
            local_start = start.astimezone()
            self.assertEqual((local_start.hour, local_start.minute), (9, 30), f'workday starts at {local_start.isoformat()}')

    def test_schedule_stays_on_local_hours_across_autumn_dst(self):
        """A week spanning the late-October changeover (EU zones) keeps every slot on its local hours."""
        self._assert_schedule_on_local_hours('2026-10-28T11:00:00+00:00')

    def test_schedule_stays_on_local_hours_across_early_november_dst(self):
        """A week spanning the early-November changeover (US zones) keeps every slot on its local hours."""
        self._assert_schedule_on_local_hours('2026-11-04T11:00:00+00:00')

    def test_schedule_stays_on_local_hours_across_spring_dst(self):
        """A week spanning the late-March changeover (EU zones) keeps every slot on its local hours."""
        self._assert_schedule_on_local_hours('2027-03-31T11:00:00+00:00')


# ---------------------------------------------------------------------------
# time_until
# ---------------------------------------------------------------------------

@patch('usage_monitor_for_claude.formatting.TIME_FORMAT', '24h')
@patch('usage_monitor_for_claude.formatting.T', EN)
@patch('usage_monitor_for_claude.formatting.datetime')
class TestTimeUntil(unittest.TestCase):
    """Tests for time_until().

    Uses MagicMock for fromisoformat's return value so that
    astimezone() returns a controlled local datetime, making
    tests timezone-independent.  ``TIME_FORMAT`` is pinned to ``'24h'`` so the
    default-format assertions do not depend on the test machine's locale.
    """

    def _setup(self, mock_dt, utc_now, local_now, reset_local, remaining):
        mock_dt.now.side_effect = lambda tz=None: utc_now if tz else local_now

        mock_reset = MagicMock()
        mock_reset.__sub__.return_value = remaining
        mock_reset.astimezone.return_value = reset_local
        mock_dt.fromisoformat.return_value = mock_reset

    def test_empty_string(self, mock_dt):
        mock_dt.fromisoformat.side_effect = datetime.fromisoformat
        self.assertEqual(time_until(''), '')

    def test_invalid_string(self, mock_dt):
        mock_dt.fromisoformat.side_effect = datetime.fromisoformat
        self.assertEqual(time_until('not-a-date'), '')

    def test_past_reset_returns_empty(self, mock_dt):
        """Reset in the past (0 remaining minutes) returns empty string."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 12, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 11, 0, 0), timedelta(seconds=-3600))
        self.assertEqual(time_until('ignored'), '')

    def test_same_day_hours_and_minutes(self, mock_dt):
        """Reset today with >60 min remaining."""
        utc_now = datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 10, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 12, 30, 0), timedelta(hours=2, minutes=30))
        self.assertEqual(time_until('ignored'), 'Resets in 2h 30m (12:30)')

    def test_same_day_minutes_only(self, mock_dt):
        """Reset today with <60 min remaining."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 12, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 12, 45, 0), timedelta(minutes=45))
        self.assertEqual(time_until('ignored'), 'Resets in 45m (12:45)')

    def test_same_day_exactly_60_minutes(self, mock_dt):
        """Exactly 60 minutes uses hours+minutes format."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 12, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 13, 0, 0), timedelta(hours=1))
        self.assertEqual(time_until('ignored'), 'Resets in 1h 0m (13:00)')

    def test_same_day_one_minute(self, mock_dt):
        """One minute remaining."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 12, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 12, 1, 0), timedelta(minutes=1))
        self.assertEqual(time_until('ignored'), 'Resets in 1m (12:01)')

    def test_imminent_last_minute(self, mock_dt):
        """Under a minute before the reset shows the imminent marker, not empty."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 12, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 12, 0, 30), timedelta(seconds=30))
        self.assertEqual(time_until('ignored'), 'Reset imminent')

    def test_imminent_just_after_reset(self, mock_dt):
        """Just past the reset (server not caught up yet) still shows the marker."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 12, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 11, 59, 30), timedelta(seconds=-30))
        self.assertEqual(time_until('ignored'), 'Reset imminent')

    def test_long_past_reset_returns_empty(self, mock_dt):
        """A clearly stale (long-past) reset time collapses to empty."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 12, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 11, 58, 0), timedelta(seconds=-120))
        self.assertEqual(time_until('ignored'), '')

    def test_tomorrow(self, mock_dt):
        """Reset tomorrow."""
        utc_now = datetime(2025, 1, 15, 22, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 22, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 16, 10, 0, 0), timedelta(hours=12))
        self.assertEqual(time_until('ignored'), 'Resets tomorrow, 10:00')

    def test_future_weekday(self, mock_dt):
        """Reset in a few days shows weekday name."""
        # 2025-01-18 is Saturday (weekday index 5)
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 12, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 18, 14, 0, 0), timedelta(days=3, hours=2))
        self.assertEqual(time_until('ignored'), 'Resets on Sat, 14:00')

    def test_seconds_rounded_up(self, mock_dt):
        """Seconds >= 30 round up the displayed minute."""
        utc_now = datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 10, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 12, 30, 45), timedelta(hours=2, minutes=30, seconds=45))
        self.assertEqual(time_until('ignored'), 'Resets in 2h 30m (12:31)')

    def test_seconds_rounded_down(self, mock_dt):
        """Seconds < 30 keep the displayed minute unchanged."""
        utc_now = datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 10, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 12, 30, 15), timedelta(hours=2, minutes=30, seconds=15))
        self.assertEqual(time_until('ignored'), 'Resets in 2h 30m (12:30)')

    def test_seconds_exactly_30_rounds_up(self, mock_dt):
        """Exactly 30 seconds rounds up (>= boundary)."""
        utc_now = datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 10, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 12, 30, 30), timedelta(hours=2, minutes=30, seconds=30))
        self.assertIn('12:31', time_until('ignored'))

    def test_less_than_60_seconds_shows_imminent(self, mock_dt):
        """Under a minute before the reset shows the imminent marker instead of empty."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 12, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 12, 0, 59), timedelta(seconds=59))
        self.assertEqual(time_until('ignored'), 'Reset imminent')

    def test_exactly_60_seconds_shows_one_minute(self, mock_dt):
        """Exactly 60 seconds remaining rounds to 1 minute, shown."""
        utc_now = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 12, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 12, 1, 0), timedelta(seconds=60))
        self.assertIn('1m', time_until('ignored'))

    def test_rounding_crosses_midnight_changes_branch(self, mock_dt):
        """Second rounding at 23:59:45 rolls over to 00:00 next day, changing branch."""
        utc_now = datetime(2025, 1, 15, 21, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 21, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 23, 59, 45), timedelta(hours=2, minutes=59, seconds=45))

        result = time_until('ignored')

        self.assertIn('00:00', result)
        self.assertIn('tomorrow', result)

    def test_twelve_hour_pm(self, mock_dt):
        """clock_24h=False formats an afternoon reset in 12-hour style."""
        utc_now = datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 10, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 14, 30, 0), timedelta(hours=4, minutes=30))
        result = time_until('ignored', clock_24h=False)
        self.assertIn('2:30', result)
        self.assertNotIn('14:30', result)

    def test_twelve_hour_strips_leading_zero(self, mock_dt):
        """12-hour morning reset drops the leading zero from the hour."""
        utc_now = datetime(2025, 1, 15, 5, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 5, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 9, 5, 0), timedelta(hours=4, minutes=5))
        result = time_until('ignored', clock_24h=False)
        self.assertIn('9:05', result)
        self.assertNotIn('09:05', result)

    def test_twenty_four_hour_explicit(self, mock_dt):
        """clock_24h=True keeps the existing 24-hour clock string."""
        utc_now = datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
        local_now = datetime(2025, 1, 15, 10, 0, 0)
        self._setup(mock_dt, utc_now, local_now,
            datetime(2025, 1, 15, 14, 30, 0), timedelta(hours=4, minutes=30))
        self.assertEqual(time_until('ignored', clock_24h=True), 'Resets in 4h 30m (14:30)')


# ---------------------------------------------------------------------------
# format_tooltip
# ---------------------------------------------------------------------------

@patch('usage_monitor_for_claude.formatting.T', EN)
class TestFormatTooltip(unittest.TestCase):
    """Tests for format_tooltip()."""

    def setUp(self):
        # A default the per-test patches override - the real value comes from the user's settings file.
        popup_fields = patch('usage_monitor_for_claude.formatting.POPUP_FIELDS', ['*'])
        popup_fields.start()
        self.addCleanup(popup_fields.stop)

    def test_error(self):
        result = format_tooltip({'error': 'Connection failed'})
        self.assertEqual(result, 'Usage Monitor: Error\nConnection failed')

    def test_stale_since_adds_line_below_title(self):
        """Stale numbers name their time right below the title, so fit_tooltip() drops quota lines first."""
        data = {'five_hour': {'utilization': 42.0, 'resets_at': '2026-11-05T19:00:00+00:00'}}
        stale_since = datetime(2026, 11, 5, 18, 12).timestamp()
        with (
            patch('usage_monitor_for_claude.formatting.TOOLTIP_FIELDS', ['five_hour']),
            patch('usage_monitor_for_claude.formatting.TIME_FORMAT', '24h'),
        ):
            result = format_tooltip(data, stale_since=stale_since)

        self.assertEqual(result.split('\n'), [EN['tooltip_title'], EN['tooltip_rate_limited'].format(time='18:12'), '5h: 42%'])

    def test_stale_since_follows_12h_clock(self):
        data = {'five_hour': {'utilization': 42.0, 'resets_at': '2026-11-05T19:00:00+00:00'}}
        stale_since = datetime(2026, 11, 5, 18, 12).timestamp()
        with (
            patch('usage_monitor_for_claude.formatting.TOOLTIP_FIELDS', ['five_hour']),
            patch('usage_monitor_for_claude.formatting.TIME_FORMAT', '12h'),
        ):
            result = format_tooltip(data, stale_since=stale_since)

        self.assertIn('6:12 PM', result.split('\n')[1])

    def test_without_stale_since_no_extra_line(self):
        data = {'five_hour': {'utilization': 42.0, 'resets_at': '2026-11-05T19:00:00+00:00'}}
        with patch('usage_monitor_for_claude.formatting.TOOLTIP_FIELDS', ['five_hour']):
            self.assertEqual(format_tooltip(data), f"{EN['tooltip_title']}\n5h: 42%")

    def test_auth_error(self):
        data = {'error': 'Unauthorized', 'auth_error': True}
        result = format_tooltip(data)
        self.assertEqual(result, f"{EN['auth_expired_label']}\n{EN['auth_expired_short']}")

    def test_error_with_server_message(self):
        data = {'error': 'API request failed (HTTP 429).', 'server_message': 'Rate limited.'}
        result = format_tooltip(data)
        self.assertEqual(result, 'Usage Monitor: Error\nAPI request failed (HTTP 429). Rate limited.')

    def test_error_with_server_message_truncated_to_80_chars(self):
        data = {'error': 'API request failed (HTTP 429).', 'server_message': 'x' * 200}
        error_line = format_tooltip(data).split('\n')[1]
        self.assertEqual(len(error_line), 80)

    def test_error_message_truncated_to_80_chars(self):
        result = format_tooltip({'error': 'x' * 200})
        error_line = result.split('\n')[1]
        self.assertEqual(len(error_line), 80)

    def test_both_periods(self):
        data = {
            'five_hour': {'utilization': 42.0, 'resets_at': ''},
            'seven_day': {'utilization': 15.0, 'resets_at': ''},
        }
        self.assertEqual(format_tooltip(data), 'Claude Usage\n5h: 42%\n7d: 15%')

    def test_reset_time_not_shown(self):
        """Lines carry no reset time, so their length does not depend on the locale."""
        data = {'five_hour': {'utilization': 42.0, 'resets_at': '2025-01-15T14:30:00+00:00'}}
        self.assertEqual(format_tooltip(data), 'Claude Usage\n5h: 42%')

    def test_utilization_none_skipped(self):
        data = {
            'five_hour': {'utilization': None, 'resets_at': ''},
            'seven_day': {'utilization': 80.0, 'resets_at': ''},
        }
        self.assertEqual(format_tooltip(data), 'Claude Usage\n7d: 80%')

    def test_empty_data_shows_title_only(self):
        self.assertEqual(format_tooltip({}), 'Claude Usage')

    def test_zero_percent(self):
        data = {'five_hour': {'utilization': 0.0, 'resets_at': ''}}
        self.assertEqual(format_tooltip(data), 'Claude Usage\n5h: 0%')

    def test_hundred_percent(self):
        data = {'five_hour': {'utilization': 100.0, 'resets_at': ''}}
        self.assertEqual(format_tooltip(data), 'Claude Usage\n5h: 100%')

    def test_entry_none_skipped(self):
        """Entry that is None is skipped by the guard clause."""
        data = {'five_hour': None, 'seven_day': {'utilization': 50.0, 'resets_at': ''}}
        self.assertEqual(format_tooltip(data), 'Claude Usage\n7d: 50%')

    def test_entry_empty_dict_skipped(self):
        """Entry with no utilization key is skipped."""
        data = {'five_hour': {}, 'seven_day': {'utilization': 50.0, 'resets_at': ''}}
        self.assertEqual(format_tooltip(data), 'Claude Usage\n7d: 50%')

    def test_only_seven_day(self):
        """Only seven_day present, five_hour absent."""
        data = {'seven_day': {'utilization': 25.0, 'resets_at': ''}}
        self.assertEqual(format_tooltip(data), 'Claude Usage\n7d: 25%')

    def test_auth_error_false_shows_normal_error(self):
        """auth_error=False with error shows normal error, not auth message."""
        data = {'error': 'Something broke', 'auth_error': False}
        result = format_tooltip(data)
        self.assertEqual(result, 'Usage Monitor: Error\nSomething broke')

    def test_extra_usage_ignored(self):
        """Extra usage data is not shown in tooltip."""
        data = {
            'five_hour': {'utilization': 26.0, 'resets_at': ''},
            'extra_usage': {'is_enabled': True, 'monthly_limit': 1000, 'used_credits': 420.0},
        }
        self.assertEqual(format_tooltip(data), 'Claude Usage\n5h: 26%')

    @patch('usage_monitor_for_claude.formatting.TOOLTIP_FIELDS', ['seven_day_sonnet', 'five_hour'])
    def test_custom_fields_and_order(self):
        """Custom tooltip_fields controls which fields appear and in what order."""
        data = {
            'five_hour': {'utilization': 10.0, 'resets_at': ''},
            'seven_day': {'utilization': 20.0, 'resets_at': ''},
            'seven_day_sonnet': {'utilization': 30.0, 'resets_at': ''},
        }
        self.assertEqual(format_tooltip(data), 'Claude Usage\nSonnet 7d: 30%\n5h: 10%')

    @patch('usage_monitor_for_claude.formatting.TOOLTIP_FIELDS', ['seven_day_sonnet'])
    def test_custom_field_null_gives_up_its_line(self):
        """Configured field that is null in API response gives its line to the next popup bar."""
        data = {'seven_day_sonnet': None, 'five_hour': {'utilization': 50.0, 'resets_at': ''}}
        self.assertEqual(format_tooltip(data), 'Claude Usage\n5h: 50%')

    @patch('usage_monitor_for_claude.formatting.TOOLTIP_FIELDS', ['nonexistent_field'])
    def test_custom_field_missing_from_response_gives_up_its_line(self):
        """Configured field not present in API response gives its line to the next popup bar."""
        data = {'five_hour': {'utilization': 50.0, 'resets_at': ''}}
        self.assertEqual(format_tooltip(data), 'Claude Usage\n5h: 50%')

    @patch('usage_monitor_for_claude.formatting.TOOLTIP_FIELDS', ['nonexistent_field', 'five_hour'])
    def test_unavailable_field_skipped_when_no_other_quota_left(self):
        """Without a popup bar to take its place the unavailable field is skipped."""
        data = {'five_hour': {'utilization': 50.0, 'resets_at': ''}}
        self.assertEqual(format_tooltip(data), 'Claude Usage\n5h: 50%')

    def test_plan_without_session_quota_lists_the_icon_quotas(self):
        """With five_hour null the default tooltip names the quotas the tray icon shows."""
        data = {
            'five_hour': None,
            'seven_day': {'utilization': 50.0, 'resets_at': '2026-11-05T19:00:00+00:00'},
            'seven_day_fable': {'utilization': 5.0, 'resets_at': '2026-11-05T19:00:00+00:00', 'from_account_limits': True},
            'extra_usage': {'is_enabled': False, 'utilization': None},
        }
        self.assertEqual(format_tooltip(data), 'Claude Usage\n7d: 50%\nFable 7d: 5%')

    @patch('usage_monitor_for_claude.formatting.POPUP_FIELDS', ['*', '-seven_day_fable'])
    def test_fallback_respects_popup_exclusions(self):
        """A bar hidden from the popup does not take a free tooltip line either."""
        data = {
            'five_hour': None,
            'seven_day': {'utilization': 50.0, 'resets_at': ''},
            'seven_day_fable': {'utilization': 5.0, 'resets_at': ''},
        }
        self.assertEqual(format_tooltip(data), 'Claude Usage\n7d: 50%')

    @patch('usage_monitor_for_claude.formatting.POPUP_FIELDS', ['seven_day_opus', '*'])
    def test_fallback_follows_popup_order(self):
        """Free lines are filled in the order the popup lists its bars."""
        data = {
            'five_hour': None,
            'seven_day': {'utilization': 50.0, 'resets_at': ''},
            'seven_day_fable': {'utilization': 5.0, 'resets_at': ''},
            'seven_day_opus': {'utilization': 7.0, 'resets_at': ''},
        }
        self.assertEqual(format_tooltip(data), 'Claude Usage\n7d: 50%\nOpus 7d: 7%')

    @patch('usage_monitor_for_claude.formatting.TOOLTIP_FIELDS', ['seven_day', 'five_hour'])
    def test_fallback_never_repeats_a_listed_field(self):
        """A field already in the tooltip is not used to fill a free line."""
        data = {'five_hour': None, 'seven_day': {'utilization': 50.0, 'resets_at': ''}}
        self.assertEqual(format_tooltip(data), 'Claude Usage\n7d: 50%')

    @patch('usage_monitor_for_claude.formatting.TOOLTIP_FIELDS', ['nimbus_quill', 'seven_day'])
    def test_quota_not_yet_applying_gives_up_its_line(self):
        """A code-named quota listed before it applies is treated like a missing one."""
        data = {
            'nimbus_quill': {'utilization': 0.0, 'resets_at': None},
            'seven_day': {'utilization': 50.0, 'resets_at': ''},
            'seven_day_sonnet': {'utilization': 9.0, 'resets_at': ''},
        }
        self.assertEqual(format_tooltip(data), 'Claude Usage\n7d: 50%\nSonnet 7d: 9%')

    def test_zero_percent_between_windows_keeps_its_line(self):
        """The session right after a reset (0%, no window) is still listed."""
        data = {'five_hour': {'utilization': 0.0, 'resets_at': None}, 'seven_day': {'utilization': 50.0, 'resets_at': ''}}
        self.assertEqual(format_tooltip(data), 'Claude Usage\n5h: 0%\n7d: 50%')

    @patch('usage_monitor_for_claude.formatting.TOOLTIP_FIELDS', [])
    def test_empty_fields_shows_title_only(self):
        """Empty tooltip_fields shows only the title."""
        data = {'five_hour': {'utilization': 50.0, 'resets_at': ''}}
        self.assertEqual(format_tooltip(data), 'Claude Usage')

    @patch('usage_monitor_for_claude.formatting.TOOLTIP_FIELDS', ['five_hour', 'limits'])
    def test_custom_field_pointing_to_non_dict_skipped(self):
        """A configured field holding a non-dict response value (e.g. the limits
        array) is skipped instead of crashing the poll loop."""
        data = {
            'five_hour': {'utilization': 50.0, 'resets_at': ''},
            'limits': [{'percent': 12, 'group': 'weekly'}],
        }
        self.assertEqual(format_tooltip(data), 'Claude Usage\n5h: 50%')


# ---------------------------------------------------------------------------
# tooltip length - Windows limits tooltip text to 127 characters
# ---------------------------------------------------------------------------

class TestTooltipMaxLength(unittest.TestCase):
    """Verify the tooltip stays within Windows' 127-char limit for all locales."""

    TOOLTIP_MAX = 127
    KNOWN_FIELDS = [
        'five_hour', 'seven_day', 'seven_day_sonnet', 'seven_day_opus',
        'seven_day_cowork', 'seven_day_oauth_apps', 'seven_day_fable',
    ]

    def test_all_known_quotas_fit_in_every_locale(self):
        """Every known quota at 100% in one tooltip still fits, whatever the locale."""
        data = {field: {'utilization': 100.0, 'resets_at': '2026-11-05T19:00:00+00:00'} for field in self.KNOWN_FIELDS}
        for locale_file in sorted(LOCALE_DIR.glob('*.json')):
            with self.subTest(locale=locale_file.stem):
                locale_strings = json.loads(locale_file.read_text(encoding='utf-8'))
                with (
                    patch('usage_monitor_for_claude.formatting.T', locale_strings),
                    patch('usage_monitor_for_claude.formatting.TOOLTIP_FIELDS', self.KNOWN_FIELDS),
                    patch('usage_monitor_for_claude.formatting.POPUP_FIELDS', ['*']),
                ):
                    tooltip = format_tooltip(data)

                self.assertEqual(tooltip.count('\n'), len(self.KNOWN_FIELDS))
                self.assertLessEqual(len(tooltip), self.TOOLTIP_MAX, f"Locale '{locale_file.stem}' tooltip is {len(tooltip)} chars:\n{tooltip}")

    def test_default_tooltip_with_stale_line_fits_in_every_locale(self):
        """The default fields plus the rate-limit line, with the longest 12-hour time, fit without dropping a line."""
        data = {field: {'utilization': 100.0, 'resets_at': '2026-11-05T19:00:00+00:00'} for field in ('five_hour', 'seven_day')}
        stale_since = datetime(2026, 11, 5, 22, 59).timestamp()
        for locale_file in sorted(LOCALE_DIR.glob('*.json')):
            with self.subTest(locale=locale_file.stem):
                locale_strings = json.loads(locale_file.read_text(encoding='utf-8'))
                with (
                    patch('usage_monitor_for_claude.formatting.T', locale_strings),
                    patch('usage_monitor_for_claude.formatting.TOOLTIP_FIELDS', ['five_hour', 'seven_day']),
                    patch('usage_monitor_for_claude.formatting.POPUP_FIELDS', ['*']),
                    patch('usage_monitor_for_claude.formatting.TIME_FORMAT', '12h'),
                ):
                    tooltip = format_tooltip(data, stale_since=stale_since)

                self.assertEqual(tooltip.count('\n'), 3)
                self.assertLessEqual(len(tooltip.encode('utf-16-le')) // 2, self.TOOLTIP_MAX, tooltip)


# ---------------------------------------------------------------------------
# fit_tooltip
# ---------------------------------------------------------------------------

class TestFitTooltip(unittest.TestCase):
    """Tests for fit_tooltip()."""

    def test_no_limit_returns_text_unchanged(self):
        text = 'Claude Usage\n' + '\n'.join(f'{number}d: 100%' for number in range(100))
        self.assertEqual(fit_tooltip(text, None), text)

    def test_text_within_limit_unchanged(self):
        self.assertEqual(fit_tooltip('Claude Usage\n5h: 42%', 127), 'Claude Usage\n5h: 42%')

    def test_text_exactly_at_limit_unchanged(self):
        text = 'Claude Usage\n5h: 42%'
        self.assertEqual(fit_tooltip(text, len(text)), text)

    def test_drops_whole_lines_from_the_end(self):
        """No line is shown cut off - a line that does not fit is left out entirely."""
        self.assertEqual(fit_tooltip('Claude Usage\n5h: 42%\n7d: 15%', 22), 'Claude Usage\n5h: 42%')

    def test_drops_several_lines(self):
        self.assertEqual(fit_tooltip('Claude Usage\n5h: 42%\n7d: 15%\nOpus 7d: 3%', 13), 'Claude Usage')

    def test_cuts_a_first_line_that_is_too_long_alone(self):
        """A long account prefix in the first line is the one case that is cut."""
        self.assertEqual(fit_tooltip('[' + 'x' * 200 + '] Claude Usage\n5h: 42%', 10), '[xxxxxxxxx')

    def test_counts_utf16_code_units(self):
        """An emoji takes two units of the Windows buffer - 25 characters here, but 27 units."""
        text = '[\U0001F600\U0001F600] Claude Usage\n5h: 42%'
        self.assertEqual(fit_tooltip(text, 26), '[\U0001F600\U0001F600] Claude Usage')

    def test_cut_never_splits_a_character(self):
        """Cutting a too-long first line removes whole characters, even two-unit ones."""
        self.assertEqual(fit_tooltip('\U0001F600' * 10, 5), '\U0001F600\U0001F600')

    def test_zero_limit(self):
        self.assertEqual(fit_tooltip('Claude Usage\n5h: 42%', 0), '')

    def test_empty_text(self):
        self.assertEqual(fit_tooltip('', 127), '')


# ---------------------------------------------------------------------------
# format_credits
# ---------------------------------------------------------------------------

class TestFormatCredits(unittest.TestCase):
    """Tests for format_credits()."""

    @patch('usage_monitor_for_claude.formatting._SYSTEM_CURRENCY_SYMBOL', '$')
    @patch('usage_monitor_for_claude.formatting.CURRENCY_SYMBOL', None)
    @patch('usage_monitor_for_claude.formatting._locale.currency', return_value='$4.20')
    def test_uses_locale_currency(self, mock_currency):
        """Uses locale.currency() for formatting."""
        self.assertEqual(format_credits(420.0), '$4.20')
        mock_currency.assert_called_once_with(4.2, grouping=True)

    @patch('usage_monitor_for_claude.formatting._SYSTEM_CURRENCY_SYMBOL', '€')
    @patch('usage_monitor_for_claude.formatting.CURRENCY_SYMBOL', '$')
    @patch('usage_monitor_for_claude.formatting._locale.currency', return_value='10,00 €')
    def test_symbol_override_replaces(self, mock_currency):
        """Settings override replaces system symbol in formatted output."""
        self.assertEqual(format_credits(1000.0), '10,00 $')

    @patch('usage_monitor_for_claude.formatting._SYSTEM_CURRENCY_SYMBOL', '')
    @patch('usage_monitor_for_claude.formatting.CURRENCY_SYMBOL', None)
    @patch('usage_monitor_for_claude.formatting._locale.currency', side_effect=ValueError)
    def test_no_symbol_plain_number(self, mock_currency):
        """No currency symbol falls back to plain number."""
        self.assertEqual(format_credits(420.0), '4.20')

    @patch('usage_monitor_for_claude.formatting._SYSTEM_CURRENCY_SYMBOL', '')
    @patch('usage_monitor_for_claude.formatting.CURRENCY_SYMBOL', '¥')
    @patch('usage_monitor_for_claude.formatting._locale.currency', side_effect=ValueError)
    def test_locale_error_uses_symbol_fallback(self, mock_currency):
        """Locale error falls back to manual formatting with symbol."""
        self.assertEqual(format_credits(420.0), '¥\u00a04.20')

    @patch('usage_monitor_for_claude.formatting._SYSTEM_CURRENCY_SYMBOL', '$')
    @patch('usage_monitor_for_claude.formatting.CURRENCY_SYMBOL', None)
    @patch('usage_monitor_for_claude.formatting._locale.currency', return_value='$0.00')
    def test_zero_cents(self, mock_currency):
        """Zero cents formats correctly."""
        self.assertEqual(format_credits(0.0), '$0.00')

    @patch('usage_monitor_for_claude.formatting._SYSTEM_CURRENCY_SYMBOL', '$')
    @patch('usage_monitor_for_claude.formatting.CURRENCY_SYMBOL', None)
    @patch('usage_monitor_for_claude.formatting._locale.currency', return_value='$10.00')
    def test_api_currency_overrides_system_symbol(self, mock_currency):
        """The API billing currency replaces the system symbol when they differ."""
        self.assertEqual(format_credits(1000.0, 'EUR'), '€10.00')

    @patch('usage_monitor_for_claude.formatting._SYSTEM_CURRENCY_SYMBOL', '€')
    @patch('usage_monitor_for_claude.formatting.CURRENCY_SYMBOL', 'CHF')
    @patch('usage_monitor_for_claude.formatting._locale.currency', return_value='10,00 €')
    def test_user_override_wins_over_api_currency(self, mock_currency):
        """An explicit currency_symbol override takes precedence over the API currency."""
        self.assertEqual(format_credits(1000.0, 'USD'), '10,00 CHF')

    @patch('usage_monitor_for_claude.formatting._SYSTEM_CURRENCY_SYMBOL', '$')
    @patch('usage_monitor_for_claude.formatting.CURRENCY_SYMBOL', '$')
    @patch('usage_monitor_for_claude.formatting._locale.currency', return_value='$10.00')
    def test_override_equal_to_system_symbol_wins_over_api_currency(self, mock_currency):
        """An override that happens to equal the system symbol still takes
        precedence over the API billing currency (e.g. forcing dollars on an
        en-US system for an account billed in EUR)."""
        self.assertEqual(format_credits(1000.0, 'EUR'), '$10.00')

    @patch('usage_monitor_for_claude.formatting._SYSTEM_CURRENCY_SYMBOL', '€')
    @patch('usage_monitor_for_claude.formatting.CURRENCY_SYMBOL', '')
    @patch('usage_monitor_for_claude.formatting._locale.currency', return_value='10,00 €')
    def test_empty_override_suppresses_symbol(self, mock_currency):
        """An empty currency_symbol override means "no symbol" in the locale
        formatting path too, not only in the fallback path."""
        self.assertEqual(format_credits(1000.0), '10,00')

    @patch('usage_monitor_for_claude.formatting._SYSTEM_CURRENCY_SYMBOL', '')
    @patch('usage_monitor_for_claude.formatting.CURRENCY_SYMBOL', None)
    @patch('usage_monitor_for_claude.formatting._locale.currency', side_effect=ValueError)
    def test_decimal_places_zero_divides_by_one(self, mock_currency):
        """decimal_places=0 treats the amount as whole units (no /100)."""
        self.assertEqual(format_credits(1000.0, 'JPY', 0), '¥ 1000')

    @patch('usage_monitor_for_claude.formatting._SYSTEM_CURRENCY_SYMBOL', '$')
    @patch('usage_monitor_for_claude.formatting.CURRENCY_SYMBOL', None)
    @patch('usage_monitor_for_claude.formatting._locale.currency', side_effect=ValueError)
    def test_unknown_currency_uses_iso_code(self, mock_currency):
        """An unmapped currency code is shown verbatim as the symbol."""
        self.assertEqual(format_credits(500.0, 'XYZ'), 'XYZ 5.00')

    @patch('usage_monitor_for_claude.formatting._SYSTEM_CURRENCY_SYMBOL', '$')
    @patch('usage_monitor_for_claude.formatting.CURRENCY_SYMBOL', None)
    @patch('usage_monitor_for_claude.formatting._locale.currency', return_value='$1.00')
    def test_decimal_places_scales_amount(self, mock_currency):
        """decimal_places controls the minor-unit divisor passed to locale.currency."""
        format_credits(1000.0, 'USD', 3)
        mock_currency.assert_called_once_with(1.0, grouping=True)


if __name__ == '__main__':
    unittest.main()
