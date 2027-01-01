"""
Popup Tests
=============

Unit tests for popup data helpers: _usage_entries, _snapshot_to_dict,
and _init_config.
"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from usage_monitor_for_claude.cache import CacheSnapshot
from usage_monitor_for_claude.popup import (
    PopupWindowCache, UsagePopup, _init_config, _readable_identifier, _snapshot_to_dict, _usage_entries, new_window_cache,
)


def _snap(
    usage=None, profile=None, prepaid=None, last_success_time=None,
    refreshing=False, last_error=None, version=1, manual_refresh_reason=None, manual_refresh_retry_at=None,
) -> CacheSnapshot:
    """Build a CacheSnapshot with convenient defaults."""
    return CacheSnapshot(
        usage=usage or {},
        profile=profile,
        prepaid=prepaid,
        last_success_time=last_success_time,
        refreshing=refreshing,
        last_error=last_error,
        version=version,
        manual_refresh_reason=manual_refresh_reason,
        manual_refresh_retry_at=manual_refresh_retry_at,
    )


# ---------------------------------------------------------------------------
# _usage_entries
# ---------------------------------------------------------------------------

class TestUsageEntries(unittest.TestCase):
    """Tests for _usage_entries - extracts labelled tuples from usage dict."""

    def test_returns_entries_for_active_fields(self):
        """Returns entries only for non-null fields with utilization."""
        usage = {
            'five_hour': {'utilization': 42, 'resets_at': '2026-01-01T00:00:00Z'},
            'seven_day': {'utilization': 10, 'resets_at': '2026-01-07T00:00:00Z'},
            'seven_day_sonnet': None,
        }
        entries = _usage_entries(usage)
        self.assertEqual(len(entries), 2)

    def test_labels_use_popup_label(self):
        """Each entry's label is generated via popup_label."""
        from usage_monitor_for_claude.formatting import popup_label

        usage = {
            'five_hour': {'utilization': 42, 'resets_at': '2026-01-01T00:00:00Z'},
            'seven_day': {'utilization': 10, 'resets_at': '2026-01-07T00:00:00Z'},
        }
        entries = _usage_entries(usage)
        labels = [e[0] for e in entries]
        self.assertEqual(labels, [popup_label('five_hour'), popup_label('seven_day')])

    def test_periods_derived_from_field_name(self):
        """Period is derived from the field name via field_period."""
        usage = {
            'five_hour': {'utilization': 42, 'resets_at': '2026-01-01T00:00:00Z'},
            'seven_day': {'utilization': 10, 'resets_at': '2026-01-07T00:00:00Z'},
        }
        entries = _usage_entries(usage)
        periods = [e[2] for e in entries]
        self.assertEqual(periods, [5 * 3600, 7 * 24 * 3600])

    def test_data_extraction(self):
        """Entry data is pulled from the correct usage dict keys."""
        five_hour = {'utilization': 42, 'resets_at': '2026-01-01T00:00:00Z'}
        seven_day = {'utilization': 10, 'resets_at': '2026-01-07T00:00:00Z'}
        usage = {'five_hour': five_hour, 'seven_day': seven_day}

        entries = _usage_entries(usage)
        self.assertEqual(len(entries), 2)
        self.assertIs(entries[0][1], five_hour)
        self.assertIs(entries[1][1], seven_day)

    def test_entry_includes_field_key(self):
        """Each entry's 4th element is the raw API field name."""
        usage = {
            'five_hour': {'utilization': 42, 'resets_at': '2026-01-01T00:00:00Z'},
            'seven_day_opus': {'utilization': 10, 'resets_at': '2026-01-07T00:00:00Z'},
        }
        entries = _usage_entries(usage)
        keys = [e[3] for e in entries]
        self.assertEqual(keys, ['five_hour', 'seven_day_opus'])

    def test_empty_usage_returns_empty(self):
        """Empty usage dict returns no entries."""
        self.assertEqual(_usage_entries({}), [])

    def test_all_null_fields_returns_empty(self):
        """All-null fields return no entries."""
        usage = {'five_hour': None, 'seven_day': None, 'seven_day_sonnet': None}
        self.assertEqual(_usage_entries(usage), [])

    def test_null_utilization_skipped(self):
        """Fields with utilization None are skipped."""
        usage = {
            'five_hour': {'utilization': None, 'resets_at': '2026-01-01T05:00:00Z'},
            'seven_day': {'utilization': 20, 'resets_at': '2026-01-07T00:00:00Z'},
        }
        entries = _usage_entries(usage)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][1]['utilization'], 20)

    @patch('usage_monitor_for_claude.popup.POPUP_FIELDS', ['fve_hour', 'seven_day'])
    def test_misspelled_popup_field_skipped(self):
        """Misspelled popup_fields entry is skipped, valid one shown."""
        usage = {
            'five_hour': {'utilization': 42, 'resets_at': '2026-01-01T05:00:00Z'},
            'seven_day': {'utilization': 20, 'resets_at': '2026-01-07T00:00:00Z'},
        }
        entries = _usage_entries(usage)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][1]['utilization'], 20)

    @patch('usage_monitor_for_claude.popup.POPUP_FIELDS', ['seven_day_sonnet'])
    def test_popup_field_pointing_to_null_skipped(self):
        """popup_fields entry pointing to a null field produces no entries."""
        usage = {'seven_day_sonnet': None, 'five_hour': {'utilization': 42, 'resets_at': ''}}
        entries = _usage_entries(usage)
        self.assertEqual(entries, [])

    def test_non_dict_values_in_usage_ignored(self):
        """Non-dict values (like error strings) in usage are ignored."""
        usage = {
            'error': 'server down',
            'five_hour': {'utilization': 42, 'resets_at': '2026-01-01T05:00:00Z'},
        }
        entries = _usage_entries(usage)
        self.assertEqual(len(entries), 1)

    def test_extra_usage_not_shown_as_bar(self):
        """extra_usage is excluded from dynamic bars (different structure)."""
        usage = {
            'five_hour': {'utilization': 42, 'resets_at': '2026-01-01T05:00:00Z'},
            'extra_usage': {'is_enabled': True, 'monthly_limit': 1000, 'used_credits': 500, 'utilization': 50},
        }
        entries = _usage_entries(usage)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][1]['utilization'], 42)


# ---------------------------------------------------------------------------
# _snapshot_to_dict
# ---------------------------------------------------------------------------

class TestSnapshotToDict(unittest.TestCase):
    """Tests for _snapshot_to_dict - converts CacheSnapshot to popup JSON."""

    # -- forecast chart --

    def _chart_usage(self):
        resets_at = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        return resets_at, {
            'five_hour': None,
            'seven_day': {'utilization': 50.0, 'resets_at': resets_at},
            'seven_day_sonnet': {'utilization': 10.0, 'resets_at': resets_at},
        }

    def _charts(self, snap):
        return {entry['key']: entry['chart'] for entry in _snapshot_to_dict(snap, installations=[])['usage']}

    def test_bar_is_the_default(self):
        """Without the setting no entry carries a chart."""
        _, usage = self._chart_usage()
        with patch('usage_monitor_for_claude.popup.FORECAST_CHART', False):
            charts = self._charts(_snap(usage=usage))
        self.assertEqual(charts, {'seven_day': None, 'seven_day_sonnet': None})

    def test_chart_replaces_bar_of_icon_top_field(self):
        """The setting gives a chart only to the quota the tray icon shows as its number."""
        _, usage = self._chart_usage()
        with patch('usage_monitor_for_claude.popup.FORECAST_CHART', True), patch('usage_monitor_for_claude.popup.ICON_FIELDS', ['five_hour', 'seven_day_sonnet']):
            charts = self._charts(_snap(usage=usage))
        self.assertIsNone(charts['seven_day'])
        self.assertIsNotNone(charts['seven_day_sonnet'])

    def _session_and_weekly_charts(self, weekly_pct, compact_hide=()):
        """Charts of a calm session next to a weekly quota at *weekly_pct*, both halfway through."""
        now = datetime.now(timezone.utc)
        usage = {
            'five_hour': {'utilization': 18, 'resets_at': (now + timedelta(hours=2.5)).isoformat()},
            'seven_day': {'utilization': weekly_pct, 'resets_at': (now + timedelta(days=3.5)).isoformat()},
        }
        with patch('usage_monitor_for_claude.popup.FORECAST_CHART', True), \
             patch('usage_monitor_for_claude.popup.ICON_FIELDS', ['five_hour', 'seven_day']), \
             patch('usage_monitor_for_claude.popup.COMPACT_HIDE', list(compact_hide)):
            return self._charts(_snap(usage=usage))

    def test_chart_moves_to_quota_about_to_run_out(self):
        """Exactly one entry carries the chart: the weekly quota once it is the one at risk."""
        charts = self._session_and_weekly_charts(weekly_pct=30)
        self.assertIsNotNone(charts['five_hour'])
        self.assertIsNone(charts['seven_day'])

        charts = self._session_and_weekly_charts(weekly_pct=80)
        self.assertIsNone(charts['five_hour'])
        self.assertTrue(charts['seven_day']['runs_out'])

    def test_bar_hidden_while_pinned_does_not_take_the_chart(self):
        """The pinned view would lose the chart to an entry it does not show."""
        charts = self._session_and_weekly_charts(weekly_pct=80, compact_hide=['seven_day'])
        self.assertIsNotNone(charts['five_hour'])
        self.assertIsNone(charts['seven_day'])

    def test_no_separate_forecast_payload(self):
        """The chart lives in its usage entry; there is no section of its own."""
        _, usage = self._chart_usage()
        with patch('usage_monitor_for_claude.popup.FORECAST_CHART', True):
            result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertNotIn('forecast', result)

    def test_chart_uses_snapshot_history(self):
        """Readings logged in the snapshot become the measured line."""
        now = datetime.now(timezone.utc)
        resets_at, usage = self._chart_usage()
        history = {'seven_day': {'resets_at': resets_at, 'samples': (((now - timedelta(days=1)).timestamp(), 20.0),)}}
        snap = CacheSnapshot(usage=usage, profile=None, prepaid=None, last_success_time=None, refreshing=False, last_error=None, version=1, history=history)
        with patch('usage_monitor_for_claude.popup.FORECAST_CHART', True), patch('usage_monitor_for_claude.popup.ICON_FIELDS', ['seven_day', 'five_hour']):
            charts = self._charts(snap)
        self.assertEqual([y for _, y in charts['seven_day']['actual']], [0.0, 20.0, 50.0])

    def test_quota_without_period_keeps_its_bar(self):
        """A code-named quota in the icon's top slot has no period, so it stays a bar."""
        usage = {'iguana_necktie': {'utilization': 5.0, 'resets_at': '2026-11-05T07:59:00+00:00'}}
        with patch('usage_monitor_for_claude.popup.FORECAST_CHART', True), patch('usage_monitor_for_claude.popup.ICON_FIELDS', ['iguana_necktie', 'five_hour']):
            charts = self._charts(_snap(usage=usage))
        self.assertEqual(charts, {'iguana_necktie': None})

    # -- profile --

    def test_no_profile(self):
        """Profile is None when snapshot has no profile."""
        result = _snapshot_to_dict(_snap(), installations=[])
        self.assertIsNone(result['profile'])

    def test_profile_extraction(self):
        """Email and plan are extracted from nested account/organization dicts."""
        profile = {
            'account': {'email': 'test@example.com'},
            'organization': {'organization_type': 'pro_team'},
        }
        result = _snapshot_to_dict(_snap(profile=profile), installations=[])
        self.assertEqual(result['profile']['email'], 'test@example.com')
        self.assertEqual(result['profile']['plan'], 'Pro Team')

    def test_plan_display_name_wins_over_organization_type(self):
        """A renamed plan shows the name claude.ai uses, not the unchanged internal type."""
        organization = {'organization_type': 'claude_max', 'rate_limit_tier': 'default_claude_max_20x', 'plan_display_name': 'Ultra'}
        result = _snapshot_to_dict(_snap(profile={'organization': organization}), installations=[])
        self.assertEqual(result['profile']['plan'], 'Ultra')

    def test_plan_display_name_is_stripped(self):
        result = _snapshot_to_dict(_snap(profile={'organization': {'plan_display_name': '  Ultra '}}), installations=[])
        self.assertEqual(result['profile']['plan'], 'Ultra')

    def test_unusable_plan_display_name_falls_back_to_organization_type(self):
        """A null, blank or non-string display name keeps the formatted organization type."""
        for display_name in (None, '', '   ', 42, ['Ultra'], {'name': 'Ultra'}):
            with self.subTest(display_name=display_name):
                organization = {'organization_type': 'claude_max', 'plan_display_name': display_name}
                result = _snapshot_to_dict(_snap(profile={'organization': organization}), installations=[])
                self.assertEqual(result['profile']['plan'], 'Claude Max')

    def test_non_string_organization_type_gives_empty_plan(self):
        """A null or non-string organization type without a display name hides the plan instead of crashing."""
        for organization_type in (None, 7, ['claude_max']):
            with self.subTest(organization_type=organization_type):
                result = _snapshot_to_dict(_snap(profile={'organization': {'organization_type': organization_type}}), installations=[])
                self.assertEqual(result['profile']['plan'], '')

    def test_plan_details_list_raw_identifiers(self):
        """The tooltip carries the internal identifiers behind the shown plan name."""
        organization = {'organization_type': 'claude_max', 'rate_limit_tier': 'default_claude_max_20x', 'plan_display_name': 'Ultra'}
        result = _snapshot_to_dict(_snap(profile={'organization': organization}), installations=[])
        self.assertEqual(result['profile']['plan_details'], 'Organization Type: Claude Max\nRate Limit Tier: Default Claude Max 20x')

    def test_readable_identifier(self):
        """Underscores become spaces and each word starts upper-case, without changing the rest of the word."""
        cases = {
            'default_claude_max_20x': 'Default Claude Max 20x',
            'organization_type': 'Organization Type',
            'pro': 'Pro',
            'claude__max_': 'Claude Max',
            '': '',
            '_': '',
        }
        for identifier, expected in cases.items():
            with self.subTest(identifier=identifier):
                self.assertEqual(_readable_identifier(identifier), expected)

    def test_plan_details_skip_missing_and_unusable_identifiers(self):
        organization = {'organization_type': 'pro', 'rate_limit_tier': None}
        result = _snapshot_to_dict(_snap(profile={'organization': organization}), installations=[])
        self.assertEqual(result['profile']['plan_details'], 'Organization Type: Pro')

        for rate_limit_tier in ('', 5, {'tier': 'x'}):
            with self.subTest(rate_limit_tier=rate_limit_tier):
                result = _snapshot_to_dict(_snap(profile={'organization': {'rate_limit_tier': rate_limit_tier}}), installations=[])
                self.assertEqual(result['profile']['plan_details'], '')

    def test_empty_profile_hidden(self):
        """Empty profile dict from API is treated as absent (no broken UI)."""
        result = _snapshot_to_dict(_snap(profile={}), installations=[])
        self.assertIsNone(result['profile'])

    def test_profile_missing_nested_keys(self):
        """Present but incomplete profile defaults missing fields to empty strings."""
        result = _snapshot_to_dict(_snap(profile={'account': {}}), installations=[])
        self.assertEqual(result['profile']['email'], '')
        self.assertEqual(result['profile']['plan'], '')

    def test_profile_with_null_account_and_organization(self):
        """A profile carrying account/organization as null must not crash the popup."""
        result = _snapshot_to_dict(_snap(profile={'account': None, 'organization': None}), installations=[])
        self.assertEqual(result['profile']['email'], '')
        self.assertEqual(result['profile']['plan'], '')
        self.assertEqual(result['profile']['plan_details'], '')

    # -- usage bars --

    def test_active_schedule_drives_marker_and_warning(self):
        """Popup pacing follows the same working-time reference as alerts and tray bars."""
        schedule = {day: [(9.0, 17.0)] for day in ('mon', 'tue', 'wed', 'thu', 'fri')}
        snap = _snap(usage={'seven_day': {'utilization': 45.0, 'resets_at': '2026-01-15T10:00:00+00:00'}})
        with (
            patch('usage_monitor_for_claude.formatting.ACTIVE_SCHEDULE', schedule),
            patch('usage_monitor_for_claude.formatting.ACTIVE_SCHEDULE_FIELDS', None),
            patch('usage_monitor_for_claude.formatting._local_date', side_effect=lambda when: when.date()),
            patch(
                'usage_monitor_for_claude.formatting._local_boundary',
                side_effect=lambda day, hour: datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(hours=hour),
            ),
            patch('usage_monitor_for_claude.formatting.datetime', wraps=datetime) as clock,
        ):
            clock.now.return_value = datetime(2026, 1, 12, 9, tzinfo=timezone.utc)
            data = _snapshot_to_dict(snap, installations=[])

        self.assertAlmostEqual(data['usage'][0]['marker_rel'], .375)
        self.assertTrue(data['usage'][0]['warn'])
        self.assertEqual(data['usage'][0]['pct_text'], '45%')

    def test_no_usage_data(self):
        """Empty usage dict produces empty usage list."""
        result = _snapshot_to_dict(_snap(), installations=[])
        self.assertEqual(result['usage'], [])

    def test_skips_entries_without_utilization(self):
        """Entries with None utilization are omitted."""
        usage = {'five_hour': {'utilization': None}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertEqual(result['usage'], [])

    def test_skips_missing_entries(self):
        """Missing usage keys produce no bar entries."""
        usage = {'five_hour': None}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertEqual(result['usage'], [])

    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=None)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='5h 0m')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[])
    def test_usage_bar_fields(self, _mock_dividers, _mock_time_until, _mock_elapsed):
        """Each usage bar dict has all required fields with correct types."""
        usage = {'five_hour': {'utilization': 42, 'resets_at': '2026-01-01T05:00:00Z'}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])

        self.assertEqual(len(result['usage']), 1)
        bar = result['usage'][0]
        self.assertEqual(bar['pct_text'], '42%')
        self.assertAlmostEqual(bar['fill_pct'], 0.42)
        self.assertFalse(bar['warn'])
        self.assertIsNone(bar['marker_rel'])
        self.assertEqual(bar['reset_text'], '5h 0m')
        self.assertEqual(bar['dividers'], [])

    def test_field_with_null_resets_at(self):
        """An inactive scoped limit (resets_at None) renders a 0% bar with no reset text."""
        usage = {'seven_day_fable': {'utilization': 0.0, 'resets_at': None}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])

        self.assertEqual(len(result['usage']), 1)
        bar = result['usage'][0]
        self.assertEqual(bar['key'], 'seven_day_fable')
        self.assertEqual(bar['pct_text'], '0%')
        self.assertEqual(bar['fill_pct'], 0.0)
        self.assertEqual(bar['reset_text'], '')
        self.assertEqual(bar['dividers'], [])
        self.assertIsNone(bar['marker_rel'])
        self.assertFalse(bar['warn'])

    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=30.0)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='3h 30m')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[0.5])
    def test_warn_when_usage_ahead_of_time(self, _mock_dividers, _mock_time_until, _mock_elapsed):
        """Bar is marked warn when utilization exceeds elapsed percentage."""
        usage = {'five_hour': {'utilization': 60, 'resets_at': '2026-01-01T05:00:00Z'}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])

        bar = result['usage'][0]
        self.assertTrue(bar['warn'])
        self.assertAlmostEqual(bar['marker_rel'], 0.3)

    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=80.0)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='1h 0m')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[])
    def test_no_warn_when_usage_behind_time(self, _mock_dividers, _mock_time_until, _mock_elapsed):
        """Bar is not warn when utilization is below elapsed percentage."""
        usage = {'five_hour': {'utilization': 40, 'resets_at': '2026-01-01T05:00:00Z'}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])

        bar = result['usage'][0]
        self.assertFalse(bar['warn'])

    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=50.0)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='2h 30m')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[])
    def test_no_warn_when_equal(self, _mock_dividers, _mock_time_until, _mock_elapsed):
        """Exactly equal usage and elapsed is not a warning (strictly greater)."""
        usage = {'five_hour': {'utilization': 50, 'resets_at': '2026-01-01T05:00:00Z'}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertFalse(result['usage'][0]['warn'])

    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=None)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[])
    def test_warn_at_100_without_time_period(self, _mock_dividers, _mock_time_until, _mock_elapsed):
        """Bar at 100% is warn even when no time period (time_pct is None)."""
        usage = {'five_hour': {'utilization': 100, 'resets_at': ''}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertTrue(result['usage'][0]['warn'])

    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=100.0)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[])
    def test_warn_at_100_when_time_also_100(self, _mock_dividers, _mock_time_until, _mock_elapsed):
        """Bar at 100% is warn even when elapsed time is also 100% (strict > would miss this)."""
        usage = {'five_hour': {'utilization': 100, 'resets_at': '2026-01-01T05:00:00Z'}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertTrue(result['usage'][0]['warn'])

    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=None)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[])
    def test_fill_pct_clamped_to_0_1(self, _mock_dividers, _mock_time_until, _mock_elapsed):
        """Fill percentage is clamped between 0.0 and 1.0, and over-quota is always warn."""
        usage = {'five_hour': {'utilization': 150, 'resets_at': '2026-01-01T05:00:00Z'}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertEqual(result['usage'][0]['fill_pct'], 1.0)
        self.assertTrue(result['usage'][0]['warn'])

    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=None)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[])
    def test_zero_utilization(self, _mock_dividers, _mock_time_until, _mock_elapsed):
        """Zero utilization produces 0% text and 0.0 fill."""
        usage = {'five_hour': {'utilization': 0, 'resets_at': '2026-01-01T05:00:00Z'}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        # utilization 0 is falsy, so `or 0` kicks in - entry is still shown
        bar = result['usage'][0]
        self.assertEqual(bar['pct_text'], '0%')
        self.assertAlmostEqual(bar['fill_pct'], 0.0)

    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=None)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[])
    def test_multiple_usage_entries(self, _mock_dividers, _mock_time_until, _mock_elapsed):
        """Multiple usage types each produce a bar entry."""
        usage = {
            'five_hour': {'utilization': 10, 'resets_at': '2026-01-01T05:00:00Z'},
            'seven_day': {'utilization': 20, 'resets_at': '2026-01-07T00:00:00Z'},
            'seven_day_sonnet': {'utilization': 30, 'resets_at': '2026-01-07T00:00:00Z'},
        }
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertEqual(len(result['usage']), 3)
        pcts = [b['pct_text'] for b in result['usage']]
        self.assertEqual(pcts, ['10%', '20%', '30%'])

    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=None)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[])
    def test_usage_bar_includes_field_key(self, _mock_div, _mock_tu, _mock_ep):
        """Each usage bar dict carries its API field name for compact hiding."""
        usage = {
            'five_hour': {'utilization': 10, 'resets_at': '2026-01-01T05:00:00Z'},
            'seven_day_opus': {'utilization': 30, 'resets_at': '2026-01-07T00:00:00Z'},
        }
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        keys = [bar['key'] for bar in result['usage']]
        self.assertEqual(keys, ['five_hour', 'seven_day_opus'])

    @patch('usage_monitor_for_claude.popup.POPUP_FIELDS', ['*', '-iguana_necktie'])
    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=None)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[])
    def test_excluded_active_code_named_quota_not_rendered(self, _mock_div, _mock_tu, _mock_ep):
        """The wildcard keeps other and newly introduced quotas after one is hidden."""
        usage = {
            'iguana_necktie': {'utilization': 40, 'resets_at': '2026-01-01T05:00:00Z'},
            'nimbus_quill': {'utilization': 30, 'resets_at': '2026-01-01T05:00:00Z'},
            'seven_day_fable': {'utilization': 20, 'resets_at': None},
            'five_hour': {'utilization': 10, 'resets_at': '2026-01-01T05:00:00Z'},
        }
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertEqual([bar['key'] for bar in result['usage']], ['five_hour', 'seven_day_fable', 'nimbus_quill'])
        self.assertEqual([bar['pct_text'] for bar in result['usage']], ['10%', '20%', '30%'])

    @patch('usage_monitor_for_claude.popup.POPUP_FIELDS', ['typo_field', 'seven_day'])
    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=None)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[])
    def test_misspelled_popup_field_skipped_in_dict(self, _mock_div, _mock_tu, _mock_ep):
        """Misspelled popup_fields entry produces no bar, valid one shown."""
        usage = {
            'five_hour': {'utilization': 42, 'resets_at': '2026-01-01T05:00:00Z'},
            'seven_day': {'utilization': 20, 'resets_at': '2026-01-07T00:00:00Z'},
        }
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertEqual(len(result['usage']), 1)
        self.assertEqual(result['usage'][0]['pct_text'], '20%')

    def test_all_null_fields_no_bars(self):
        """All-null quota fields produce no usage bars."""
        usage = {'five_hour': None, 'seven_day': None, 'seven_day_sonnet': None}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertEqual(result['usage'], [])

    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=None)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[])
    def test_non_dict_values_in_response_ignored(self, _mock_div, _mock_tu, _mock_ep):
        """Non-dict values in the API response are not shown as bars."""
        usage = {
            'error': 'temporary',
            'rate_limited': True,
            'five_hour': {'utilization': 42, 'resets_at': '2026-01-01T05:00:00Z'},
        }
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertEqual(len(result['usage']), 1)
        self.assertEqual(result['usage'][0]['pct_text'], '42%')

    # -- extra usage --

    def test_no_extra_usage(self):
        """Extra is None when no extra_usage key in usage dict."""
        result = _snapshot_to_dict(_snap(), installations=[])
        self.assertIsNone(result['extra'])

    def test_extra_usage_disabled(self):
        """Extra is None when extra usage is not enabled."""
        usage = {'extra_usage': {'is_enabled': False, 'monthly_limit': 1000, 'used_credits': 500}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertIsNone(result['extra'])

    def test_extra_usage_enabled_no_used_credits_key(self):
        """Extra is None when used_credits is absent, even if enabled."""
        usage = {'extra_usage': {'is_enabled': True, 'monthly_limit': 1000}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertIsNone(result['extra'])

    @patch('usage_monitor_for_claude.popup.format_credits', side_effect=lambda c, *_: f'${c / 100:.2f}')
    def test_extra_usage_zero_limit_shows_no_cap_variant(self, _mock_credits):
        """A zero monthly limit shows the no-cap spent text instead of hiding the section."""
        usage = {'extra_usage': {'is_enabled': True, 'monthly_limit': 0, 'used_credits': 0}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        extra = result['extra']
        self.assertIsNotNone(extra)
        self.assertFalse(extra['has_limit'])
        self.assertEqual(extra['pct_text'], '')
        self.assertIn('$0.00', extra['spent_text'])

    @patch('usage_monitor_for_claude.popup.format_credits', side_effect=lambda c, *_: f'${c / 100:.2f}')
    def test_extra_usage_null_limit_shows_no_cap_variant(self, _mock_credits):
        """A null monthly_limit (uncapped pay-as-you-go credits) shows what has been spent."""
        usage = {'extra_usage': {'is_enabled': True, 'monthly_limit': None, 'used_credits': 2981}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        extra = result['extra']
        self.assertIsNotNone(extra)
        self.assertFalse(extra['has_limit'])
        self.assertIn('$29.81', extra['spent_text'])

    @patch('usage_monitor_for_claude.popup.format_credits', side_effect=lambda c, *_: f'${c / 100:.2f}')
    def test_extra_usage_calculation(self, _mock_credits):
        """Extra usage computes percentage and formatted text correctly."""
        usage = {'extra_usage': {'is_enabled': True, 'monthly_limit': 10000, 'used_credits': 2500}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])

        extra = result['extra']
        self.assertIsNotNone(extra)
        self.assertTrue(extra['has_limit'])
        self.assertEqual(extra['pct_text'], '25%')
        self.assertAlmostEqual(extra['fill_pct'], 0.25)
        self.assertIn('$25.00', extra['spent_text'])
        self.assertIn('$100.00', extra['spent_text'])

    @patch('usage_monitor_for_claude.popup.format_credits', side_effect=lambda c, *_: f'${c / 100:.2f}')
    def test_extra_usage_fill_clamped(self, _mock_credits):
        """Extra usage fill is clamped to 1.0 when over limit."""
        usage = {'extra_usage': {'is_enabled': True, 'monthly_limit': 1000, 'used_credits': 2000}}
        result = _snapshot_to_dict(_snap(usage=usage), installations=[])
        self.assertEqual(result['extra']['fill_pct'], 1.0)

    # -- prepaid balance --

    @patch('usage_monitor_for_claude.popup.format_credits', side_effect=lambda c, *_: f'${c / 100:.2f}')
    def test_prepaid_balance_rendered_with_limit(self, _mock_credits):
        """The balance is rendered as an extra line next to the spent text."""
        from usage_monitor_for_claude.i18n import T

        usage = {'extra_usage': {'is_enabled': True, 'monthly_limit': 10000, 'used_credits': 2500}}
        prepaid = {'amount_minor': 5597, 'currency': 'EUR', 'decimal_places': 2}

        result = _snapshot_to_dict(_snap(usage=usage, prepaid=prepaid), installations=[])

        self.assertEqual(result['extra']['balance_text'], T['extra_usage_balance'].format(balance='$55.97'))

    @patch('usage_monitor_for_claude.popup.format_credits', side_effect=lambda c, *_: f'${c / 100:.2f}')
    def test_prepaid_balance_rendered_without_limit(self, _mock_credits):
        """The balance is also rendered for uncapped extra usage."""
        from usage_monitor_for_claude.i18n import T

        usage = {'extra_usage': {'is_enabled': True, 'monthly_limit': None, 'used_credits': 2981}}
        prepaid = {'amount_minor': 5597, 'currency': 'EUR', 'decimal_places': 2}

        result = _snapshot_to_dict(_snap(usage=usage, prepaid=prepaid), installations=[])

        self.assertEqual(result['extra']['balance_text'], T['extra_usage_balance'].format(balance='$55.97'))

    @patch('usage_monitor_for_claude.popup.format_credits', side_effect=lambda c, *_: f'${c / 100:.2f}')
    def test_zero_prepaid_balance_rendered(self, _mock_credits):
        """A depleted balance is shown rather than hidden."""
        from usage_monitor_for_claude.i18n import T

        usage = {'extra_usage': {'is_enabled': True, 'monthly_limit': 10000, 'used_credits': 2500}}

        result = _snapshot_to_dict(_snap(usage=usage, prepaid={'amount_minor': 0}), installations=[])

        self.assertEqual(result['extra']['balance_text'], T['extra_usage_balance'].format(balance='$0.00'))

    @patch('usage_monitor_for_claude.popup.format_credits', side_effect=lambda c, *_: f'${c / 100:.2f}')
    def test_missing_prepaid_balance_renders_empty(self, _mock_credits):
        """Without a balance the extra section keeps exactly its previous content."""
        usage = {'extra_usage': {'is_enabled': True, 'monthly_limit': 10000, 'used_credits': 2500}}

        for prepaid in (None, {}, {'amount_minor': None}):
            with self.subTest(prepaid=prepaid):
                result = _snapshot_to_dict(_snap(usage=usage, prepaid=prepaid), installations=[])
                self.assertEqual(result['extra']['balance_text'], '')

    def test_prepaid_balance_without_extra_usage_shows_nothing(self):
        """The balance line lives in the extra-usage section, so it needs that section."""
        prepaid = {'amount_minor': 5597, 'currency': 'EUR', 'decimal_places': 2}

        result = _snapshot_to_dict(_snap(prepaid=prepaid), installations=[])

        self.assertIsNone(result['extra'])

    # -- installations --

    def test_installations_passthrough(self):
        """Pre-computed installations list is passed through unchanged."""
        installs = [{'name': 'VS Code', 'version': '1.0.0'}]
        result = _snapshot_to_dict(_snap(), installations=installs)
        self.assertEqual(result['installations'], installs)

    @patch('usage_monitor_for_claude.popup.find_installations')
    def test_installations_auto_detected(self, mock_find):
        """When installations is None, find_installations() is called."""
        inst = MagicMock()
        inst.name = 'Cursor'
        inst.version = '2.0.0'
        mock_find.return_value = [inst]

        result = _snapshot_to_dict(_snap(), installations=None)
        mock_find.assert_called_once()
        self.assertEqual(result['installations'], [{'name': 'Cursor', 'version': '2.0.0'}])

    # -- status --

    def test_status_error_when_no_usage(self):
        """Shows error text when there's no usage data but there's an error."""
        result = _snapshot_to_dict(_snap(usage={}, last_error='Connection failed'), installations=[])
        self.assertEqual(result['status']['text'], 'Connection failed')
        self.assertTrue(result['status']['is_error'])

    def test_status_error_truncated(self):
        """Error messages are truncated to 120 characters."""
        long_error = 'x' * 200
        result = _snapshot_to_dict(_snap(usage={}, last_error=long_error), installations=[])
        self.assertEqual(len(result['status']['text']), 120)

    def test_status_refreshing_when_no_usage_no_error(self):
        """Shows refreshing status when no usage data and no error."""
        from usage_monitor_for_claude.i18n import T

        result = _snapshot_to_dict(_snap(usage={}, last_error=None), installations=[])
        self.assertEqual(result['status']['text'], T['status_refreshing'])
        self.assertFalse(result['status']['is_error'])

    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=None)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[])
    def test_status_live_mode_keys(self, _mock_div, _mock_tu, _mock_ep):
        """Live mode status contains all required keys for the JS timer."""
        usage = {'five_hour': {'utilization': 50, 'resets_at': '2026-01-01T05:00:00Z'}}
        result = _snapshot_to_dict(
            _snap(usage=usage, last_success_time=1000.0, refreshing=True, last_error='Server down'),
            installations=[], next_poll_time=1180.0,
        )
        self.assertEqual(set(result['status'].keys()), {
            'last_success_time', 'next_poll_time', 'refreshing', 'error', 'manual_refresh_reason', 'manual_refresh_retry_at',
        })

    def test_refresh_wait_state_preserved_without_usage(self):
        """Empty and failed caches still tell the popup when refresh is available."""
        for reason, error in [('reset', None), ('cooldown', 'Connection failed'), ('backoff', 'Rate limited')]:
            with self.subTest(reason=reason):
                result = _snapshot_to_dict(_snap(
                    last_error=error, manual_refresh_reason=reason, manual_refresh_retry_at=1234.0,
                ), installations=[])
                self.assertEqual(result['status']['manual_refresh_reason'], reason)
                self.assertEqual(result['status']['manual_refresh_retry_at'], 1234.0)
                self.assertFalse(result['status']['refreshing'])

    def test_refresh_wait_state_preserved_with_usage(self):
        """Cached values retain their refresh delay without becoming a loading state."""
        result = _snapshot_to_dict(_snap(
            usage={'five_hour': {'utilization': 42}}, manual_refresh_reason='reset', manual_refresh_retry_at=1234.0,
        ), installations=[])
        self.assertEqual(result['status']['manual_refresh_reason'], 'reset')
        self.assertEqual(result['status']['manual_refresh_retry_at'], 1234.0)
        self.assertFalse(result['status']['refreshing'])

    @patch('usage_monitor_for_claude.popup.elapsed_pct', return_value=None)
    @patch('usage_monitor_for_claude.popup.time_until', return_value='')
    @patch('usage_monitor_for_claude.popup.divider_positions', return_value=[])
    def test_status_error_truncated_in_live_mode(self, _mock_div, _mock_tu, _mock_ep):
        """Error messages are truncated to 120 characters in live mode."""
        usage = {'five_hour': {'utilization': 50, 'resets_at': '2026-01-01T05:00:00Z'}}
        long_error = 'x' * 200
        result = _snapshot_to_dict(
            _snap(usage=usage, last_error=long_error),
            installations=[],
        )
        self.assertEqual(len(result['status']['error']), 120)

    # -- top-level dict structure --

    def test_all_top_level_keys_present(self):
        """Result always has profile, usage, extra, installations, status."""
        result = _snapshot_to_dict(_snap(), installations=[])
        self.assertEqual(set(result.keys()), {'profile', 'usage', 'extra', 'installations', 'status'})


# ---------------------------------------------------------------------------
# _init_config
# ---------------------------------------------------------------------------

class TestInitConfig(unittest.TestCase):
    """Tests for _init_config - builds the JS init() config object."""

    def test_top_level_keys(self):
        """Config has colors, t (translations), app_version, compact_hide, and data."""
        config = _init_config(_snap())
        self.assertEqual(set(config.keys()), {'colors', 't', 'app_version', 'compact_hide', 'data'})

    @patch('usage_monitor_for_claude.popup.COMPACT_HIDE', ['account', 'seven_day_opus'])
    def test_compact_hide_from_settings(self):
        """compact_hide is taken from the COMPACT_HIDE setting."""
        config = _init_config(_snap())
        self.assertEqual(config['compact_hide'], ['account', 'seven_day_opus'])

    def test_colors_from_settings(self):
        """Color values come from settings module constants."""
        from usage_monitor_for_claude.settings import BAR_BG, BAR_DIVIDER, BAR_FG, BAR_FG_WARN, BAR_MARKER, BG, FG, FG_DIM, FG_HEADING, FG_LINK

        config = _init_config(_snap())
        colors = config['colors']
        self.assertEqual(colors['bg'], BG)
        self.assertEqual(colors['fg'], FG)
        self.assertEqual(colors['fg_dim'], FG_DIM)
        self.assertEqual(colors['fg_heading'], FG_HEADING)
        self.assertEqual(colors['fg_link'], FG_LINK)
        self.assertEqual(colors['bar_bg'], BAR_BG)
        self.assertEqual(colors['bar_fg'], BAR_FG)
        self.assertEqual(colors['bar_fg_warn'], BAR_FG_WARN)
        self.assertEqual(colors['bar_divider'], BAR_DIVIDER)
        self.assertEqual(colors['bar_marker'], BAR_MARKER)

    def test_translations_from_i18n(self):
        """Translation values come from the T dict."""
        from usage_monitor_for_claude.i18n import T

        config = _init_config(_snap())
        t = config['t']
        self.assertEqual(t['title'], T['popup_title'])
        self.assertEqual(t['account'], T['account'])
        self.assertEqual(t['email'], T['email'])
        self.assertEqual(t['plan'], T['plan'])
        self.assertEqual(t['usage'], T['usage'])
        self.assertEqual(t['extra_usage'], T['extra_usage'])
        self.assertEqual(t['claude_code'], T['claude_code'])
        self.assertEqual(t['changelog'], T['changelog'])
        self.assertEqual(t['pin_popup'], T['pin_popup'])
        self.assertEqual(t['unpin_popup'], T['unpin_popup'])
        self.assertEqual(t['status_updated_s'], T['status_updated_s'])
        self.assertEqual(t['status_updated'], T['status_updated'])
        self.assertEqual(t['status_refreshing'], T['status_refreshing'])
        self.assertEqual(t['status_next_update'], T['status_next_update'])
        self.assertEqual(t['duration_hm'], T['duration_hm'])
        self.assertEqual(t['duration_m'], T['duration_m'])
        self.assertEqual(t['duration_s'], T['duration_s'])

    def test_app_version(self):
        """app_version matches the package version."""
        from usage_monitor_for_claude import __version__

        config = _init_config(_snap())
        self.assertEqual(config['app_version'], __version__)

    def test_data_is_snapshot_to_dict_output(self):
        """The data key contains the output of _snapshot_to_dict."""
        snap = _snap(profile={'account': {'email': 'a@b.com'}, 'organization': {}})
        config = _init_config(snap)
        self.assertEqual(config['data']['profile']['email'], 'a@b.com')
        self.assertEqual(set(config['data'].keys()), {'profile', 'usage', 'extra', 'installations', 'status'})


# ---------------------------------------------------------------------------
# Pin state
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Height reporting and reveal
# ---------------------------------------------------------------------------

class TestReportHeight(unittest.TestCase):
    """Tests for _PopupApi.report_height - the first report must always reveal the window."""

    def _build_popup(self):
        """Run the real UsagePopup.__init__ with webview and the host mocked.

        __init__ blocks on _closed.wait(), so it runs on a worker thread; the
        _PopupApi instance is captured from the js_api argument passed to
        webview.create_window.
        """
        patcher_watch = patch.object(UsagePopup, '_dismiss_watch', lambda self: None)
        patcher_webview = patch('usage_monitor_for_claude.popup.webview')
        patcher_host = patch('usage_monitor_for_claude.popup.PopupHost')
        patcher_watch.start()
        mock_webview = patcher_webview.start()
        patcher_host.start()
        self.addCleanup(patcher_host.stop)
        self.addCleanup(patcher_webview.stop)
        self.addCleanup(patcher_watch.stop)

        app = MagicMock()
        thread = threading.Thread(target=lambda: UsagePopup(app), daemon=True)
        thread.start()

        deadline = time.time() + 2.0
        while not mock_webview.create_window.called and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(mock_webview.create_window.called)

        api = mock_webview.create_window.call_args.kwargs['js_api']
        popup = api._popup
        popup._prepared = True
        self.addCleanup(popup._closed.set)

        return popup, api

    def test_first_report_at_initial_window_height_reveals_popup(self):
        """A first content height equal to the initial window height must still reveal the window."""
        popup, api = self._build_popup()

        api.report_height(UsagePopup._INITIAL_HEIGHT, popup._opening_id)

        popup._host.apply_geometry.assert_called_once_with(UsagePopup._INITIAL_HEIGHT, keep_position=False)
        popup._host.reveal.assert_called_once()

    def test_first_report_at_other_height_reveals_popup(self):
        """A first content height different from the window height reveals the window."""
        popup, api = self._build_popup()

        api.report_height(523, popup._opening_id)

        popup._host.apply_geometry.assert_called_once_with(523, keep_position=False)
        popup._host.reveal.assert_called_once()

    def test_repeated_height_is_ignored(self):
        """An unchanged height must not resize or reveal again."""
        popup, api = self._build_popup()

        api.report_height(523, popup._opening_id)
        api.report_height(523, popup._opening_id)

        popup._host.apply_geometry.assert_called_once()
        popup._host.reveal.assert_called_once()

    def test_changed_height_resizes_without_revealing_again(self):
        """A later height change resizes but does not restart the reveal path."""
        popup, api = self._build_popup()

        api.report_height(523, popup._opening_id)
        api.report_height(610, popup._opening_id)

        self.assertEqual(popup._host.apply_geometry.call_count, 2)
        popup._host.reveal.assert_called_once()

    def test_zero_height_is_ignored(self):
        """A zero height carries no layout information."""
        popup, api = self._build_popup()

        api.report_height(0, popup._opening_id)

        popup._host.apply_geometry.assert_not_called()
        popup._host.reveal.assert_not_called()

    def test_height_report_before_preparation_is_ignored(self):
        popup, api = self._build_popup()
        popup._prepared = False

        api.report_height(400, popup._opening_id)

        popup._host.reveal.assert_not_called()

    def test_moved_pinned_popup_keeps_its_position(self):
        """A pinned popup the user dragged must not snap back to the tray."""
        popup, api = self._build_popup()
        api.report_height(400, popup._opening_id)
        popup._pinned = True
        popup._moved_while_pinned = True

        api.report_height(500, popup._opening_id)

        self.assertTrue(popup._host.apply_geometry.call_args.kwargs['keep_position'])

    def test_pinned_popup_that_was_not_moved_still_anchors(self):
        """Pinning alone does not detach the popup from the tray anchor."""
        popup, api = self._build_popup()
        api.report_height(400, popup._opening_id)
        popup._pinned = True

        api.report_height(500, popup._opening_id)

        self.assertFalse(popup._host.apply_geometry.call_args.kwargs['keep_position'])


# ---------------------------------------------------------------------------
# Dismiss-watch shutdown
# ---------------------------------------------------------------------------

class TestDismissWatchShutdown(unittest.TestCase):
    """Tests that closing the popup terminates the platform host's dismiss watch.

    The Windows host installs system-wide input hooks and only removes them
    when its message pump exits.  Closing the window must wake the watch in
    every state - especially while pinned, where the user-dismissal path
    never fires.
    """

    def _start_watch(self, pinned):
        """Build a minimal popup whose host blocks until stop_watch() is called."""
        released = threading.Event()

        host = MagicMock()
        host.watch_dismiss.side_effect = lambda should_dismiss, is_running: released.wait(2)
        host.stop_watch.side_effect = released.set

        popup = object.__new__(UsagePopup)
        popup._running = True
        popup._close_started = False
        popup._pinned = pinned
        popup._shown = True
        popup._closed = threading.Event()
        popup._opening_finished = threading.Event()
        popup._startup_lock = threading.Lock()
        popup._window = MagicMock()
        popup._window_cache = None
        popup._host = host

        thread = threading.Thread(target=popup._dismiss_watch, daemon=True)
        thread.start()

        deadline = time.time() + 1.0
        while not host.watch_dismiss.called and time.time() < deadline:
            time.sleep(0.01)

        return popup, thread

    def test_close_while_pinned_ends_watch(self):
        """_close() on a pinned popup must end the watch so hooks are removed."""
        popup, thread = self._start_watch(pinned=True)
        popup._close()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())

    def test_close_while_unpinned_ends_watch(self):
        """_close() must end the watch immediately, not on the next outside click."""
        popup, thread = self._start_watch(pinned=False)
        popup._close()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())

    def test_window_closed_event_ends_watch(self):
        """The pywebview closed event must end the watch even while pinned."""
        popup, thread = self._start_watch(pinned=True)
        popup._on_window_closed()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())

    def test_watch_return_closes_the_popup(self):
        """When the host reports a dismissal, the popup closes itself."""
        popup, thread = self._start_watch(pinned=False)
        popup._host.stop_watch()
        thread.join(timeout=2)
        self.assertTrue(popup._closed.is_set())


class TestShouldDismiss(unittest.TestCase):
    """Tests for the predicate the platform host asks before dismissing."""

    def _popup(self, shown, pinned):
        popup = object.__new__(UsagePopup)
        popup._shown = shown
        popup._pinned = pinned
        return popup

    def test_shown_and_unpinned_dismisses(self):
        self.assertTrue(self._popup(shown=True, pinned=False)._should_dismiss())

    def test_pinned_does_not_dismiss(self):
        """A pinned popup stays open until the user unpins or closes it."""
        self.assertFalse(self._popup(shown=True, pinned=True)._should_dismiss())

    def test_not_yet_shown_does_not_dismiss(self):
        """A window still being measured must not be closed by a stray event."""
        self.assertFalse(self._popup(shown=False, pinned=False)._should_dismiss())


# ---------------------------------------------------------------------------
# Pin state
# ---------------------------------------------------------------------------

class TestPinState(unittest.TestCase):
    """Tests for pinning and the drag it enables."""

    def _popup(self, pinned=False):
        popup = object.__new__(UsagePopup)
        popup._pinned = pinned
        popup._moved_while_pinned = False
        popup._last_height = 500
        popup._geometry_lock = threading.Lock()
        popup._host = MagicMock()
        return popup

    def test_set_pinned_reports_what_was_applied(self):
        """popup.js assigns the result back to its own state."""
        popup = self._popup()
        self.assertTrue(popup._set_pinned(True))
        self.assertFalse(popup._set_pinned(False))

    def test_unpinning_clears_the_moved_flag(self):
        """After unpinning, the popup anchors to the tray again."""
        popup = self._popup(pinned=True)
        popup._moved_while_pinned = True
        popup._set_pinned(False)
        self.assertFalse(popup._moved_while_pinned)

    def test_drag_requires_pinning(self):
        """An unpinned popup is positioned by the app, not the user."""
        popup = self._popup(pinned=False)
        self.assertFalse(popup._begin_drag())
        self.assertFalse(popup._drag())
        popup._host.begin_drag.assert_not_called()

    def test_begin_drag_delegates_to_host(self):
        popup = self._popup(pinned=True)
        popup._host.begin_drag.return_value = True
        self.assertTrue(popup._begin_drag())

    def test_drag_marks_the_popup_as_moved(self):
        """A successful drag detaches the popup from the tray anchor."""
        popup = self._popup(pinned=True)
        popup._host.drag.return_value = True
        self.assertTrue(popup._drag())
        self.assertTrue(popup._moved_while_pinned)

    def test_refused_drag_does_not_mark_as_moved(self):
        """A drag the host refused must not detach the anchor."""
        popup = self._popup(pinned=True)
        popup._host.drag.return_value = False
        self.assertFalse(popup._drag())
        self.assertFalse(popup._moved_while_pinned)

    def test_end_drag_passes_the_current_height(self):
        """The host may need the height to re-assert the size after the drag."""
        popup = self._popup(pinned=True)
        popup._end_drag()
        popup._host.end_drag.assert_called_once_with(500)


# ---------------------------------------------------------------------------
# _update_loop resilience
# ---------------------------------------------------------------------------

class TestUpdateLoopResilience(unittest.TestCase):
    """Tests that a transient failure does not end the popup's update stream."""

    def test_transient_failure_does_not_end_update_loop(self):
        """One failing evaluate_js (or snapshot conversion) must not stop updates -
        a pinned popup can live for days and would show stale bars forever."""
        popup = object.__new__(UsagePopup)
        popup._running = True
        popup._last_version = 0
        popup._window = MagicMock()

        class FakeCache:
            def __init__(self):
                self.version_counter = 0

            @property
            def snapshot(self):
                self.version_counter += 1
                snap = MagicMock()
                snap.version = self.version_counter
                return snap

        popup.app = MagicMock()
        popup.app.cache = FakeCache()
        popup.app._next_poll_time = 100.0

        def eval_js(_script):
            if popup._window.evaluate_js.call_count == 1:
                raise RuntimeError('transient WebView2 hiccup')
            popup._running = False

        popup._window.evaluate_js.side_effect = eval_js

        iterations = [0]

        def guarded_sleep(_seconds):
            iterations[0] += 1
            if iterations[0] > 10:
                popup._running = False

        with patch('usage_monitor_for_claude.popup.time.sleep', side_effect=guarded_sleep), \
             patch('usage_monitor_for_claude.popup.find_installations', return_value=[]), \
             patch('usage_monitor_for_claude.popup._snapshot_to_dict', return_value={}):
            popup._update_loop()

        self.assertEqual(popup._window.evaluate_js.call_count, 2)

    def test_failed_update_is_retried_on_next_tick(self):
        """An update that failed to push is retried even when the data did not
        change again - the version marker advances only on success."""
        popup = object.__new__(UsagePopup)
        popup._running = True
        popup._last_version = 0
        popup._window = MagicMock()

        snap = MagicMock()
        snap.version = 1
        popup.app = MagicMock()
        popup.app.cache.snapshot = snap
        popup.app._next_poll_time = 100.0

        def eval_js(_script):
            if popup._window.evaluate_js.call_count == 1:
                raise RuntimeError('transient WebView2 hiccup')
            popup._running = False

        popup._window.evaluate_js.side_effect = eval_js

        iterations = [0]

        def guarded_sleep(_seconds):
            iterations[0] += 1
            if iterations[0] > 10:
                popup._running = False

        with patch('usage_monitor_for_claude.popup.time.sleep', side_effect=guarded_sleep), \
             patch('usage_monitor_for_claude.popup.find_installations', return_value=[]), \
             patch('usage_monitor_for_claude.popup._snapshot_to_dict', return_value={}):
            popup._update_loop()

        self.assertEqual(popup._window.evaluate_js.call_count, 2)
        self.assertEqual(popup._last_version, 1)

    def test_time_only_refresh_transitions_are_pushed_without_installation_scan(self):
        """Clock-driven reset and backoff changes do not need a cache version bump."""
        initial = _snap(version=7)
        states = [
            initial,
            replace(initial, manual_refresh_reason='reset', manual_refresh_retry_at=2000.0),
            replace(initial, manual_refresh_reason='backoff', manual_refresh_retry_at=2020.0),
            replace(initial, manual_refresh_reason='cooldown', manual_refresh_retry_at=2030.0001),
            replace(initial, manual_refresh_reason='cooldown', manual_refresh_retry_at=2030.0002),
            initial,
        ]
        popup = object.__new__(UsagePopup)
        popup._running = True
        popup._last_version = initial.version
        popup._window = MagicMock()
        popup.app = MagicMock()
        popup.app._next_poll_time = 2100.0
        state_index = -1

        def advance_clock(_seconds):
            nonlocal state_index
            state_index += 1
            if state_index == len(states):
                popup._running = False
                return
            popup.app.cache.snapshot = states[state_index]

        with patch('usage_monitor_for_claude.popup.time.sleep', side_effect=advance_clock), \
             patch('usage_monitor_for_claude.popup.find_installations', return_value=[]) as find, \
             patch('usage_monitor_for_claude.popup._snapshot_to_dict', return_value={}) as serialize:
            popup._update_loop()

        self.assertEqual(popup._window.evaluate_js.call_count, 5)
        self.assertEqual([call.args[0] for call in serialize.call_args_list], [states[index] for index in (0, 1, 2, 3, 5)])
        find.assert_called_once_with()


# ---------------------------------------------------------------------------
# Window reuse
# ---------------------------------------------------------------------------

class _FakeEvent:
    """Stands in for a pywebview event: ``+=`` registers a handler, fire() delivers."""

    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def fire(self):
        for handler in list(self.handlers):
            handler()


def _fake_window():
    window = MagicMock()
    window.events.loaded = _FakeEvent()
    window.events.closed = _FakeEvent()

    return window


class TestPopupWindowCache(unittest.TestCase):
    """Tests for keeping one popup window alive between openings.

    On GTK every destroyed window leaves its WebKit processes behind, so the
    cache must create the window once and only hide and reload it afterwards.
    """

    def setUp(self):
        self.windows = []
        patcher = patch('usage_monitor_for_claude.popup.OPEN_TIMEOUT', None)
        patcher.start()
        self.addCleanup(patcher.stop)

        def create_window(*_args, **_kwargs):
            window = _fake_window()
            self.windows.append(window)

            return window

        for target in ('webview', 'PopupHost'):
            patcher = patch(f'usage_monitor_for_claude.popup.{target}')
            mock = patcher.start()
            self.addCleanup(patcher.stop)
            setattr(self, target, mock)

        self.webview.create_window.side_effect = create_window
        self.host = self.PopupHost.return_value
        self.cache = PopupWindowCache()

    def test_first_attach_creates_the_window_and_hands_it_over(self):
        popup = MagicMock()
        self.cache.attach(popup)
        self.webview.create_window.assert_called_once()
        self.assertIs(popup._window, self.windows[0])
        self.assertIs(popup._host, self.host)

    def test_first_attach_does_not_reload(self):
        """A new window loads its document on its own."""
        self.cache.attach(MagicMock())
        self.windows[0].load_url.assert_not_called()

    def test_prewarmed_document_is_initialized_once_on_first_open(self):
        self.cache.prewarm()
        self.windows[0].events.loaded.fire()
        popup = MagicMock()

        self.cache.attach(popup)

        self.webview.create_window.assert_called_once()
        self.windows[0].load_url.assert_not_called()
        popup._on_loaded.assert_called_once()

    def test_first_click_during_prewarm_waits_for_the_initial_document(self):
        self.cache.prewarm()
        popup = MagicMock()
        self.cache.attach(popup)
        popup._on_loaded.assert_not_called()

        self.windows[0].events.loaded.fire()

        popup._on_loaded.assert_called_once()
        self.windows[0].load_url.assert_not_called()

    def test_failed_prewarm_retries_on_the_first_attach(self):
        window = _fake_window()
        self.webview.create_window.side_effect = (RuntimeError('window creation failed'), window)
        with self.assertLogs('usage_monitor_for_claude.popup', level='WARNING') as logs:
            self.cache.prewarm()

        self.assertIn('Usage popup prewarm failed (RuntimeError)', logs.output[0])
        popup = MagicMock()
        self.cache.attach(popup)
        window.events.loaded.fire()

        self.assertEqual(self.webview.create_window.call_count, 2)
        self.assertIs(popup._window, window)
        window.load_url.assert_not_called()
        popup._on_loaded.assert_called_once()

    def test_missing_loaded_event_discards_prewarmed_window_for_next_click(self):
        self.cache.prewarm()
        destroyed = threading.Event()
        failed_window = self.windows[0]
        failed_window.destroy.side_effect = destroyed.set
        with patch('usage_monitor_for_claude.popup.OPEN_TIMEOUT', 0), \
             patch.object(UsagePopup, '_dismiss_watch', lambda self: None), \
             self.assertLogs('usage_monitor_for_claude.popup', level='WARNING') as logs:
            UsagePopup(MagicMock(), self.cache)

        self.assertTrue(destroyed.wait(1))
        self.assertIn('did not become visible', logs.output[0])
        self.host.stop_watch.assert_called_once()

        next_popup = MagicMock()
        self.cache.attach(next_popup)
        failed_window.events.loaded.fire()
        next_popup._on_loaded.assert_not_called()
        self.assertIs(next_popup._window, self.windows[1])
        self.windows[1].events.loaded.fire()
        next_popup._on_loaded.assert_called_once()

    def test_later_attach_reuses_the_window_and_reloads_it(self):
        """A fresh document resets popup.js, whose init() cannot run twice."""
        first, second = MagicMock(), MagicMock()
        self.cache.attach(first)
        self.cache.release(first)
        self.cache.attach(second)

        self.webview.create_window.assert_called_once()
        self.assertIs(second._window, self.windows[0])
        self.assertIs(second._host, self.host)
        self.windows[0].load_url.assert_called_once()
        self.assertTrue(self.windows[0].load_url.call_args.args[0].partition('?')[0].endswith('popup.html'))

    def test_reopens_get_fresh_hosts_when_required(self):
        first, second = MagicMock(), MagicMock()
        first_host, second_host = MagicMock(), MagicMock()
        self.PopupHost.side_effect = (first_host, second_host)
        self.cache.attach(first)
        self.cache.release(first)

        with patch('usage_monitor_for_claude.popup.FRESH_HOST_ON_OPEN', True):
            self.cache.attach(second)

        self.assertIs(first._host, first_host)
        self.assertIs(second._host, second_host)
        self.assertIs(second._window, first._window)

    def test_navigation_failure_allows_the_next_click_to_create_a_window(self):
        first = MagicMock()
        self.cache.attach(first)
        self.cache.release(first)
        failed_window = self.windows[0]
        failed_window.load_url.side_effect = RuntimeError('navigation failed')
        destroyed = threading.Event()
        failed_window.destroy.side_effect = destroyed.set

        with patch('usage_monitor_for_claude.popup.OPEN_TIMEOUT', 3), \
             patch.object(UsagePopup, '_dismiss_watch', lambda self: None), \
             self.assertLogs('usage_monitor_for_claude.popup', level='WARNING') as logs:
            UsagePopup(MagicMock(), self.cache)

        self.assertTrue(destroyed.wait(1))
        self.assertIn('navigation failed (RuntimeError)', logs.output[0])
        self.assertIn('Restart the app', logs.output[0])
        next_popup = MagicMock()
        self.cache.attach(next_popup)
        self.assertIs(next_popup._window, self.windows[1])

    def test_old_document_height_cannot_resize_the_next_opening(self):
        first, second = MagicMock(), MagicMock()
        first._opening_id, second._opening_id = 1, 2
        first._prepared = second._prepared = True
        self.cache.attach(first)
        api = self.webview.create_window.call_args.kwargs['js_api']
        self.cache.release(first)
        api.report_height(500, 1)
        self.cache.attach(second)
        api.report_height(500, 1)

        first._apply_height.assert_not_called()
        second._apply_height.assert_not_called()
        api.report_height(520, 2)
        second._apply_height.assert_called_once_with(520)

    def test_js_api_follows_the_current_popup(self):
        """The JS bridge was bound when the window was created and must now serve the new popup."""
        first, second = MagicMock(), MagicMock()
        self.cache.attach(first)
        api = self.webview.create_window.call_args.kwargs['js_api']
        self.assertIs(api._popup, first)

        self.cache.release(first)
        self.cache.attach(second)
        self.assertIs(api._popup, second)

    def test_release_hides_the_window_instead_of_destroying_it(self):
        popup = MagicMock()
        self.cache.attach(popup)
        self.cache.release(popup)
        self.host.hide.assert_called_once()
        self.windows[0].destroy.assert_not_called()

    def test_release_by_a_superseded_popup_leaves_the_window_alone(self):
        """A late close of the old popup must not hide the window a newer one is using."""
        old, new = MagicMock(), MagicMock()
        self.cache.attach(old)
        self.cache.attach(new)
        self.cache.release(old)
        self.host.hide.assert_not_called()

    def test_loaded_event_reaches_only_the_current_popup(self):
        popup = MagicMock()
        self.cache.attach(popup)
        self.windows[0].events.loaded.fire()
        popup._on_loaded.assert_called_once()

        self.cache.release(popup)
        self.windows[0].events.loaded.fire()
        popup._on_loaded.assert_called_once()

    def test_closed_window_is_replaced_on_the_next_opening(self):
        """When the window is gone for good, the next opening builds a new one."""
        first, second = MagicMock(), MagicMock()
        self.cache.attach(first)
        self.windows[0].events.closed.fire()
        first._on_window_closed.assert_called_once()

        self.cache.attach(second)
        self.assertEqual(self.webview.create_window.call_count, 2)
        self.assertIs(second._window, self.windows[1])

    def test_window_that_cannot_be_reloaded_is_replaced(self):
        first, second = MagicMock(), MagicMock()
        self.cache.attach(first)
        self.cache.release(first)
        self.windows[0].load_url.side_effect = RuntimeError('shown event never arrived')

        self.cache.attach(second)

        self.windows[0].destroy.assert_called_once()
        self.assertEqual(self.webview.create_window.call_count, 2)
        self.assertIs(second._window, self.windows[1])

    def test_closed_event_of_a_discarded_window_is_ignored(self):
        """Only the window currently in use may take the popup down with it."""
        first, second = MagicMock(), MagicMock()
        self.cache.attach(first)
        self.cache.release(first)
        self.windows[0].load_url.side_effect = RuntimeError('reload failed')
        self.cache.attach(second)

        self.windows[0].events.closed.fire()

        second._on_window_closed.assert_not_called()
        self.assertIs(second._window, self.windows[1])

    def test_loaded_event_of_a_discarded_window_is_ignored(self):
        """A late load of the replaced window must not initialise the popup a second time."""
        first, second = MagicMock(), MagicMock()
        self.cache.attach(first)
        self.cache.release(first)
        self.windows[0].load_url.side_effect = RuntimeError('reload failed')
        self.cache.attach(second)

        self.windows[0].events.loaded.fire()
        second._on_loaded.assert_not_called()

        self.windows[1].events.loaded.fire()
        second._on_loaded.assert_called_once()


class TestPopupWithWindowCache(unittest.TestCase):
    """Tests for how UsagePopup treats a kept window."""

    def _popup(self, cache):
        popup = object.__new__(UsagePopup)
        popup._running = True
        popup._close_started = False
        popup._shown = True
        popup._last_height = 0
        popup._closed = threading.Event()
        popup._opening_finished = threading.Event()
        popup._startup_lock = threading.Lock()
        popup._geometry_lock = threading.Lock()
        popup._window = MagicMock()
        popup._host = MagicMock()
        popup._window_cache = cache

        return popup

    def test_close_releases_the_window_to_the_cache(self):
        cache = MagicMock()
        popup = self._popup(cache)
        popup._close()
        cache.release.assert_called_once_with(popup)
        popup._window.destroy.assert_not_called()
        self.assertTrue(popup._closed.is_set())

    def test_close_without_a_cache_destroys_the_window(self):
        popup = self._popup(None)
        popup._close()
        popup._window.destroy.assert_called_once()

    def test_second_close_does_nothing(self):
        """The dismiss watch closes again after waking; by then a newer popup may own the window."""
        cache = MagicMock()
        popup = self._popup(cache)
        popup._close()
        popup._close()
        cache.release.assert_called_once()
        popup._host.stop_watch.assert_called_once()

    def test_height_report_after_close_is_ignored(self):
        """A kept window keeps reporting; a closed popup must not move it."""
        popup = self._popup(MagicMock())
        popup._close()
        popup._apply_height(500)
        popup._host.apply_geometry.assert_not_called()
        popup._host.reveal.assert_not_called()

    def test_already_revealed_pinned_popup_skips_the_startup_timeout(self):
        cache = MagicMock()
        visible = threading.Event()
        popups = []

        def attach(popup):
            popups.append(popup)
            popup._host = MagicMock()
            popup._set_pinned(True)
            popup._apply_height(450)
            visible.set()

        cache.attach.side_effect = attach
        with patch('usage_monitor_for_claude.popup.OPEN_TIMEOUT', 0), \
             patch.object(UsagePopup, '_dismiss_watch'), \
             patch.object(UsagePopup, '_update_loop'), \
             patch.object(UsagePopup, '_expire_open', autospec=True, side_effect=UsagePopup._expire_open) as expire:
            worker = threading.Thread(target=UsagePopup, args=(MagicMock(), cache), daemon=True)
            worker.start()
            self.assertTrue(visible.wait(1))
            popup = popups[0]
            try:
                self.assertTrue(worker.is_alive())
                popup._host.reveal.assert_called_once()
                popup._host.hide.assert_not_called()
                popup._host.stop_watch.assert_not_called()
                cache.discard.assert_not_called()
            finally:
                popup._close()
                worker.join(1)
            self.assertFalse(worker.is_alive())
            expire.assert_not_called()

    def test_timeout_wins_while_height_is_being_applied(self):
        cache = MagicMock()
        popup = self._popup(cache)
        popup._shown = False
        popup._pinned = False
        in_geometry, resume = threading.Event(), threading.Event()

        def apply_geometry(_height, *, keep_position):
            in_geometry.set()
            resume.wait(2)

        popup._host.apply_geometry.side_effect = apply_geometry
        worker = threading.Thread(target=popup._apply_height, args=(450,), daemon=True)
        worker.start()
        try:
            self.assertTrue(in_geometry.wait(1))
            with self.assertLogs('usage_monitor_for_claude.popup', level='WARNING'):
                popup._expire_open('did not become visible')
        finally:
            resume.set()
            worker.join(1)

        self.assertFalse(worker.is_alive())
        cache.discard.assert_called_once_with(popup)
        popup._host.reveal.assert_not_called()
        self.assertTrue(popup._closed.is_set())

    def test_second_opening_reuses_the_window(self):
        """The constructor blocks until the popup closes, so each opening runs on its own thread."""
        windows = []

        def create_window(*_args, **_kwargs):
            windows.append(_fake_window())

            return windows[-1]

        cache = PopupWindowCache()
        with patch('usage_monitor_for_claude.popup.OPEN_TIMEOUT', None), \
             patch.object(UsagePopup, '_dismiss_watch', lambda self: None), \
             patch('usage_monitor_for_claude.popup.PopupHost'), \
             patch('usage_monitor_for_claude.popup.webview') as mock_webview:
            mock_webview.create_window.side_effect = create_window

            def open_popup():
                previous = cache._popup
                thread = threading.Thread(target=lambda: UsagePopup(MagicMock(), cache), daemon=True)
                thread.start()
                deadline = time.time() + 2.0
                while cache._popup in (None, previous) and time.time() < deadline:
                    time.sleep(0.01)
                self.assertIsNot(cache._popup, previous)

                return cache._popup, thread

            first, first_thread = open_popup()
            first._close()
            first_thread.join(timeout=2)
            self.assertFalse(first_thread.is_alive())

            second, second_thread = open_popup()
            self.addCleanup(second._closed.set)

            self.assertEqual(mock_webview.create_window.call_count, 1)
            windows[0].load_url.assert_called_once()
            self.assertIsNot(first, second)
            self.assertIs(second._window, windows[0])

            second._close()
            second_thread.join(timeout=2)


class TestNewWindowCache(unittest.TestCase):
    """Tests for choosing between a kept window and one window per opening."""

    def test_platform_decides(self):
        with patch('usage_monitor_for_claude.popup.REUSE_WINDOW', True):
            self.assertIsInstance(new_window_cache(), PopupWindowCache)
        with patch('usage_monitor_for_claude.popup.REUSE_WINDOW', False):
            self.assertIsNone(new_window_cache())

    def test_only_windows_prewarms_its_reused_window(self):
        from usage_monitor_for_claude.platforms.popup import PREWARM_WINDOW, REUSE_WINDOW

        self.assertTrue(REUSE_WINDOW)
        self.assertEqual(PREWARM_WINDOW, sys.platform == 'win32')


# ---------------------------------------------------------------------------
# _PopupApi.refresh
# ---------------------------------------------------------------------------

class TestPopupApiRefresh(unittest.TestCase):
    """Tests for the refresh command exposed to JavaScript."""

    def test_bridge_requests_refresh_without_returning_snapshot(self) -> None:
        """The update loop is the only channel that serializes cache snapshots."""
        from usage_monitor_for_claude.popup import _PopupApi

        popup = MagicMock()
        with patch('usage_monitor_for_claude.popup._snapshot_to_dict') as serialize, \
             patch('usage_monitor_for_claude.popup.find_installations') as find:
            result = _PopupApi(popup).refresh()
        popup.app.refresh_now.assert_called_once_with()
        serialize.assert_not_called()
        find.assert_not_called()
        self.assertIsNone(result)
