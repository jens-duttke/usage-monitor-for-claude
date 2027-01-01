"""
Cache Tests
=============

Unit tests for UsageCache: lock, cooldown, error tracking, token refresh,
snapshot consistency, and state management.
"""
from __future__ import annotations

import threading
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from usage_monitor_for_claude.api import PrepaidCreditsUnavailable
from usage_monitor_for_claude.cache import (
    MAX_RETRY_AFTER, PREPAID_INTERVAL, CacheSnapshot, UpdateResult, UsageCache, _profile_log_summary, reset_offsets,
)
from usage_monitor_for_claude.claude_cli import RefreshResult

_SUCCESS_DATA = {'five_hour': {'utilization': 42.0}}
_ERROR_DATA = {'error': 'server down'}
_AUTH_ERROR_DATA = {'error': 'expired', 'auth_error': True}
_SERVER_MSG_DATA = {'error': 'HTTP 429', 'server_message': 'Rate limited.'}


def _make_cache() -> UsageCache:
    """Create a fresh UsageCache instance."""
    return UsageCache()


# ---------------------------------------------------------------------------
# Lock behavior
# ---------------------------------------------------------------------------

class TestLockBehavior(unittest.TestCase):
    """Tests for non-blocking lock acquisition in update()."""

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_concurrent_update_skipped(self, _mock_fetch):
        """Second update() returns None data when lock is held."""
        cache = _make_cache()
        # Manually acquire the lock to simulate a concurrent call
        cache._lock.acquire()
        try:
            result = cache.update()
            self.assertIsNone(result.data)
        finally:
            cache._lock.release()

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_update_succeeds_when_lock_free(self, _mock_fetch):
        """update() returns data when lock is not held."""
        cache = _make_cache()
        result = cache.update()
        self.assertIsNotNone(result.data)

    def test_lock_released_on_exception(self):
        """Lock is released even when fetch_usage raises an exception."""
        cache = _make_cache()
        with patch('usage_monitor_for_claude.cache.fetch_usage', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                cache.update()

        # Lock must be free for the next call
        self.assertFalse(cache._lock.locked())

    def test_refreshing_reset_on_exception(self):
        """refreshing is False after fetch_usage raises an exception."""
        cache = _make_cache()
        with patch('usage_monitor_for_claude.cache.fetch_usage', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                cache.update()

        self.assertFalse(cache.refreshing)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_AUTH_ERROR_DATA)
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='token-abc')
    def test_refreshing_reset_on_refresh_exception(self, _mock_token, _mock_fetch):
        """refreshing is False when _try_token_refresh raises an exception."""
        cache = _make_cache()
        with patch('usage_monitor_for_claude.cache.refresh_token', side_effect=RuntimeError('cli crash')):
            with self.assertRaises(RuntimeError):
                cache.update()

        self.assertFalse(cache.refreshing)
        self.assertFalse(cache._lock.locked())


# ---------------------------------------------------------------------------
# Cooldown behavior
# ---------------------------------------------------------------------------

class TestCooldownBehavior(unittest.TestCase):
    """Tests for POLL_FAST cooldown between updates."""

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_second_call_within_cooldown_skipped(self, mock_fetch):
        """update() within cooldown returns None data."""
        cache = _make_cache()
        cache.update()
        mock_fetch.reset_mock()

        result = cache.update()
        self.assertIsNone(result.data)
        mock_fetch.assert_not_called()

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    @patch('usage_monitor_for_claude.cache.time')
    def test_call_after_cooldown_proceeds(self, mock_time, mock_fetch):
        """update() after cooldown expires fetches fresh data."""
        cache = _make_cache()
        mock_time.time.return_value = 1000.0
        cache.update()
        mock_fetch.reset_mock()

        mock_time.time.return_value = 1000.0 + 121  # > POLL_FAST (120s)
        result = cache.update()
        self.assertIsNotNone(result.data)

    def test_first_call_always_proceeds(self):
        """First update() always proceeds (no prior success time)."""
        cache = _make_cache()
        with patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA):
            result = cache.update()
        self.assertIsNotNone(result.data)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_ERROR_DATA)
    def test_no_cooldown_after_error(self, mock_fetch):
        """Cooldown only applies after success, not after error."""
        cache = _make_cache()
        cache.update()
        mock_fetch.reset_mock()

        # Second call should proceed since error doesn't set last_success_time
        result = cache.update()
        self.assertIsNotNone(result.data)
        mock_fetch.assert_called_once()

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_force_bypasses_cooldown(self, mock_fetch):
        """update(force=True) fetches again within the cooldown window."""
        cache = _make_cache()
        cache.update()
        mock_fetch.reset_mock()

        result = cache.update(force=True)
        self.assertIsNotNone(result.data)
        mock_fetch.assert_called_once()

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    @patch('usage_monitor_for_claude.cache.time')
    def test_backward_clock_jump_does_not_stall_cooldown(self, mock_time, mock_fetch):
        """A backward clock jump (manual correction, VM restore) must not block
        fetches until the wall clock catches up with the pre-jump timestamp."""
        cache = _make_cache()
        mock_time.time.return_value = 10000.0
        cache.update()
        mock_fetch.reset_mock()

        # Clock jumps back one hour; without a clamp the cooldown would block
        # for that whole hour (time since "last success" stays negative).
        mock_time.time.return_value = 6400.0
        result = cache.update()

        self.assertIsNotNone(result.data)
        mock_fetch.assert_called_once()

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    @patch('usage_monitor_for_claude.cache.time')
    def test_backward_clock_jump_caps_rate_limit_backoff(self, mock_time, _mock_fetch):
        """After a backward clock jump, the remaining 429 backoff is capped to
        the longest honored Retry-After instead of lasting until the pre-jump timestamp."""
        cache = _make_cache()
        cache._rate_limit_until = 20000.0

        mock_time.time.return_value = 5000.0
        cache.update()

        self.assertLessEqual(cache._rate_limit_until - 5000.0, MAX_RETRY_AFTER)


# ---------------------------------------------------------------------------
# Success state management
# ---------------------------------------------------------------------------

class TestSuccessState(unittest.TestCase):
    """Tests for state updates after successful API calls."""

    @patch('usage_monitor_for_claude.cache.FORECAST_CHART', True)
    def test_success_logs_readings_in_snapshot(self):
        """Every successful fetch adds its readings to the snapshot's in-memory history."""
        cache = _make_cache()
        weekly = {'seven_day': {'utilization': 10.0, 'resets_at': '2026-11-05T19:00:00+00:00'}}
        rising = {'seven_day': {'utilization': 12.0, 'resets_at': '2026-11-05T19:00:00+00:00'}}
        with patch('usage_monitor_for_claude.cache.fetch_usage', return_value=weekly):
            cache.update()
        first = cache.snapshot
        cache._last_success_time = 0  # lift the cooldown for the second fetch
        with patch('usage_monitor_for_claude.cache.fetch_usage', return_value=rising):
            cache.update()

        self.assertEqual([pct for _, pct in cache.snapshot.history['seven_day']['samples']], [10.0, 12.0])
        self.assertEqual([pct for _, pct in first.history['seven_day']['samples']], [10.0])

    @patch('usage_monitor_for_claude.cache.FORECAST_CHART', True)
    def test_success_learns_activity_profile(self):
        """The rise between two fetches lands in the activity profile of the snapshot."""
        cache = _make_cache()
        clock = [1_793_000_000.0]
        resets_at = '2026-11-05T19:00:00+00:00'
        with patch('usage_monitor_for_claude.cache.time.time', side_effect=lambda: clock[0]):
            with patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'seven_day': {'utilization': 10.0, 'resets_at': resets_at}}):
                cache.update()
            clock[0] += 600
            with patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'seven_day': {'utilization': 13.0, 'resets_at': resets_at}}):
                cache.update()

        profile = cache.snapshot.activity['seven_day']
        self.assertAlmostEqual(sum(profile['usage']), 3.0)
        self.assertAlmostEqual(sum(profile['seconds']), 600.0)

    @patch('usage_monitor_for_claude.cache.FORECAST_CHART', True)
    def test_restart_history_clears_activity_profile(self):
        """After an account switch the previous account's rhythm no longer shapes the projection."""
        cache = _make_cache()
        cache._activity = {'seven_day': {'usage': (1.0,) * 24, 'seconds': (3600.0,) * 24}}
        cache.restart_history()
        self.assertEqual(cache.snapshot.activity, {})

    @patch('usage_monitor_for_claude.cache.FORECAST_CHART', False)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'seven_day': {'utilization': 10.0, 'resets_at': '2026-11-05T19:00:00+00:00'}})
    def test_no_readings_logged_without_forecast_chart(self, _mock):
        """With the chart disabled nothing reads the log, so a fetch records nothing."""
        cache = _make_cache()
        cache.update()
        self.assertEqual(cache.snapshot.history, {})
        self.assertEqual(cache.snapshot.activity, {})

    @patch('usage_monitor_for_claude.cache.FORECAST_CHART', False)
    def test_restart_history_without_forecast_chart(self):
        """With the chart disabled a restart neither records a reading nor bumps the version."""
        cache = _make_cache()
        with patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'seven_day': {'utilization': 10.0, 'resets_at': '2026-11-05T19:00:00+00:00'}}):
            cache.update()
        version_before = cache.snapshot.version

        cache.restart_history()

        self.assertEqual(cache.snapshot.history, {})
        self.assertEqual(cache.snapshot.version, version_before)

    @patch('usage_monitor_for_claude.cache.FORECAST_CHART', False)
    def test_forecast_chart_turned_on_at_runtime(self):
        """Turning the chart on logs the reading at hand and every later one."""
        cache = _make_cache()
        resets_at = '2026-11-05T19:00:00+00:00'
        with patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'seven_day': {'utilization': 10.0, 'resets_at': resets_at}}):
            cache.update()
        self.assertFalse(cache.snapshot.forecast_chart)
        version_before = cache.snapshot.version

        cache.set_forecast_chart(True)

        self.assertTrue(cache.snapshot.forecast_chart)
        self.assertGreater(cache.snapshot.version, version_before)
        self.assertEqual([pct for _, pct in cache.snapshot.history['seven_day']['samples']], [10.0])
        cache._last_success_time = 0  # lift the cooldown for the second fetch
        with patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'seven_day': {'utilization': 12.0, 'resets_at': resets_at}}):
            cache.update()
        self.assertEqual([pct for _, pct in cache.snapshot.history['seven_day']['samples']], [10.0, 12.0])

    @patch('usage_monitor_for_claude.cache.FORECAST_CHART', False)
    def test_forecast_chart_turned_on_before_the_first_fetch(self):
        cache = _make_cache()
        cache.set_forecast_chart(True)
        self.assertTrue(cache.snapshot.forecast_chart)
        self.assertEqual(cache.snapshot.history, {})

    @patch('usage_monitor_for_claude.cache.FORECAST_CHART', True)
    def test_forecast_chart_turned_off_keeps_the_log(self):
        """Switching off stops the recording, but not at the price of what was learned."""
        cache = _make_cache()
        resets_at = '2026-11-05T19:00:00+00:00'
        with patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'seven_day': {'utilization': 10.0, 'resets_at': resets_at}}):
            cache.update()
        cache.set_forecast_chart(False)
        cache._last_success_time = 0  # lift the cooldown for the second fetch
        with patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'seven_day': {'utilization': 12.0, 'resets_at': resets_at}}):
            cache.update()

        self.assertFalse(cache.snapshot.forecast_chart)
        self.assertEqual([pct for _, pct in cache.snapshot.history['seven_day']['samples']], [10.0])

    @patch('usage_monitor_for_claude.cache.FORECAST_CHART', True)
    def test_account_switch_while_turned_off_drops_the_log(self):
        """The kept log belongs to the previous account, so turning the chart back on must not show it."""
        cache = _make_cache()
        with patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'seven_day': {'utilization': 10.0, 'resets_at': '2026-11-05T19:00:00+00:00'}}):
            cache.update()
        cache._activity = {'seven_day': {'usage': (1.0,) * 24, 'seconds': (3600.0,) * 24}}
        cache.set_forecast_chart(False)

        cache.restart_history()

        self.assertEqual(cache.snapshot.history, {})
        self.assertEqual(cache.snapshot.activity, {})

    @patch('usage_monitor_for_claude.cache.FORECAST_CHART', True)
    def test_restart_history_keeps_only_the_latest_reading(self):
        """After an account switch the log holds only the new account's first reading."""
        cache = _make_cache()
        resets_at = '2026-11-05T19:00:00+00:00'
        with patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'seven_day': {'utilization': 10.0, 'resets_at': resets_at}}):
            cache.update()
        cache._last_success_time = 0  # lift the cooldown for the second fetch
        with patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'seven_day': {'utilization': 60.0, 'resets_at': resets_at}}):
            cache.update()
        version_before = cache.snapshot.version

        cache.restart_history()

        self.assertEqual([pct for _, pct in cache.snapshot.history['seven_day']['samples']], [60.0])
        self.assertGreater(cache.snapshot.version, version_before)

    @patch('usage_monitor_for_claude.cache.FORECAST_CHART', True)
    def test_restart_history_without_data(self):
        """Restarting before the first successful fetch leaves an empty log."""
        cache = _make_cache()
        cache.restart_history()
        self.assertEqual(cache.snapshot.history, {})

    @patch('usage_monitor_for_claude.cache.FORECAST_CHART', True)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_ERROR_DATA)
    def test_error_leaves_history_unchanged(self, _mock):
        cache = _make_cache()
        cache.update()
        self.assertEqual(cache.snapshot.history, {})

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_success_stores_usage_data(self, _mock):
        cache = _make_cache()
        cache.update()
        self.assertEqual(cache.usage, _SUCCESS_DATA)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_success_sets_last_success_time(self, _mock):
        cache = _make_cache()
        self.assertIsNone(cache.last_success_time)
        cache.update()
        self.assertIsNotNone(cache.last_success_time)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_success_clears_error(self, _mock):
        cache = _make_cache()
        cache._last_error = 'old error'
        cache.update()
        self.assertIsNone(cache.last_error)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_success_resets_consecutive_errors(self, _mock):
        cache = _make_cache()
        cache._consecutive_errors = 5
        cache.update()
        self.assertEqual(cache.consecutive_errors, 0)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_success_clears_refreshing_flag(self, _mock):
        cache = _make_cache()
        cache.update()
        self.assertFalse(cache.refreshing)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_success_increments_version_twice(self, _mock):
        """Version increments once for refreshing=True, once for success."""
        cache = _make_cache()
        cache.update()
        # refreshing sets version to 1, _record_success sets version to 2
        self.assertEqual(cache.version, 2)

    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='tok-a')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_success_reports_the_token_used(self, _mock_fetch, _mock_token):
        """The result carries the token the request was sent with, so the caller
        can tell whether the data still matches the current credentials."""
        cache = _make_cache()

        result = cache.update()

        self.assertEqual(result.token, 'tok-a')

    @patch('usage_monitor_for_claude.cache.refresh_token')
    @patch('usage_monitor_for_claude.cache.read_access_token', side_effect=['tok-a', 'tok-b'])
    @patch('usage_monitor_for_claude.cache.fetch_usage')
    def test_retry_after_auth_error_reports_the_retry_token(self, mock_fetch, _mock_token, mock_refresh):
        """After a 401 recovered on a changed token, the result carries the retry's token."""
        mock_fetch.side_effect = [_AUTH_ERROR_DATA, _SUCCESS_DATA]
        cache = _make_cache()

        result = cache.update()

        mock_refresh.assert_not_called()
        self.assertEqual(result.data, _SUCCESS_DATA)
        self.assertEqual(result.token, 'tok-b')

    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='new-token')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_success_clears_failed_token_guard(self, _mock_fetch, _mock_token):
        """Successful response clears a stale _last_failed_token."""
        cache = _make_cache()
        cache._last_failed_token = 'stale-token'
        cache.update()
        self.assertIsNone(cache._last_failed_token)


# ---------------------------------------------------------------------------
# Error state management
# ---------------------------------------------------------------------------

class TestErrorState(unittest.TestCase):
    """Tests for state updates after API errors."""

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_ERROR_DATA)
    def test_error_increments_consecutive_errors(self, _mock):
        cache = _make_cache()
        cache.update()
        self.assertEqual(cache.consecutive_errors, 1)
        cache.update()
        self.assertEqual(cache.consecutive_errors, 2)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_ERROR_DATA)
    def test_error_sets_last_error(self, _mock):
        cache = _make_cache()
        cache.update()
        self.assertEqual(cache.last_error, 'server down')

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SERVER_MSG_DATA)
    def test_server_message_appended_to_last_error(self, _mock):
        cache = _make_cache()
        cache.update()
        self.assertEqual(cache.last_error, 'HTTP 429\nRate limited.')

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'error': 'HTTP 500'})
    def test_no_server_message_leaves_error_unchanged(self, _mock):
        cache = _make_cache()
        cache.update()
        self.assertEqual(cache.last_error, 'HTTP 500')

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_ERROR_DATA)
    def test_error_preserves_cached_usage(self, _mock):
        """API error does not overwrite previously cached successful data."""
        cache = _make_cache()
        cache._usage = {'five_hour': {'utilization': 42.0}}
        cache.update()
        self.assertEqual(cache.usage, {'five_hour': {'utilization': 42.0}})

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_ERROR_DATA)
    def test_error_clears_refreshing_flag(self, _mock):
        cache = _make_cache()
        cache.update()
        self.assertFalse(cache.refreshing)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_ERROR_DATA)
    def test_error_increments_version_twice(self, _mock):
        """Version increments for refreshing=True, then for error completion."""
        cache = _make_cache()
        cache.update()
        self.assertEqual(cache.version, 2)


# ---------------------------------------------------------------------------
# Refreshing flag
# ---------------------------------------------------------------------------

class TestRefreshingFlag(unittest.TestCase):
    """Tests for the refreshing flag behavior during update."""

    def test_refreshing_true_during_api_call(self):
        """refreshing is True while fetch_usage is executing."""
        cache = _make_cache()
        observed = []

        def capture():
            observed.append(cache.refreshing)
            return _SUCCESS_DATA

        with patch('usage_monitor_for_claude.cache.fetch_usage', side_effect=capture):
            cache.update()

        self.assertTrue(observed[0])
        self.assertFalse(cache.refreshing)


# ---------------------------------------------------------------------------
# Failed token guard
# ---------------------------------------------------------------------------

class TestFailedTokenGuard(unittest.TestCase):
    """Tests for _last_failed_token preventing repeated auth failures."""

    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='same-token')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_AUTH_ERROR_DATA)
    def test_same_token_skips_update(self, mock_fetch, _mock_token):
        """When current token matches last failed token, update is skipped."""
        cache = _make_cache()
        cache._last_failed_token = 'same-token'

        result = cache.update()
        self.assertIsNone(result.data)
        mock_fetch.assert_not_called()

    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='new-token')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_new_token_proceeds(self, mock_fetch, _mock_token):
        """When current token differs from failed token, update proceeds."""
        cache = _make_cache()
        cache._last_failed_token = 'old-token'

        result = cache.update()
        self.assertIsNotNone(result.data)
        mock_fetch.assert_called_once()

    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='new-token')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_new_token_clears_failed_guard(self, _mock_fetch, _mock_token):
        """Proceeding with a new token clears the failed token guard."""
        cache = _make_cache()
        cache._last_failed_token = 'old-token'
        cache.update()
        self.assertIsNone(cache._last_failed_token)

    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='token-123')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_AUTH_ERROR_DATA)
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_auth_error_sets_failed_token_when_no_refresh(self, mock_refresh, _mock_fetch, _mock_token):
        """Auth error without successful refresh sets failed token guard."""
        mock_refresh.return_value = RefreshResult(success=False, updated=False, old_version='', new_version='', error='CLI not found')
        cache = _make_cache()
        cache.update()
        self.assertEqual(cache._last_failed_token, 'token-123')


# ---------------------------------------------------------------------------
# Rate limit guard
# ---------------------------------------------------------------------------

class TestRateLimitGuard(unittest.TestCase):
    """Tests for _rate_limit_until preventing calls during 429 backoff."""

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'error': 'HTTP 429', 'rate_limited': True})
    @patch('usage_monitor_for_claude.cache.time')
    def test_rate_limit_blocks_subsequent_call(self, mock_time, mock_fetch):
        """After a 429, non-forced update within the backoff window is skipped."""
        cache = _make_cache()
        mock_time.time.return_value = 1000.0
        cache.update()
        mock_fetch.reset_mock()

        # Still within backoff window
        mock_time.time.return_value = 1050.0
        result = cache.update()
        self.assertIsNone(result.data)
        mock_fetch.assert_not_called()

    @patch('usage_monitor_for_claude.cache.fetch_usage')
    @patch('usage_monitor_for_claude.cache.time')
    def test_force_bypasses_rate_limit_backoff(self, mock_time, mock_fetch):
        """update(force=True) fetches even while the 429 backoff window is active."""
        mock_fetch.return_value = {'error': 'HTTP 429', 'rate_limited': True}
        cache = _make_cache()
        mock_time.time.return_value = 1000.0
        cache.update()
        mock_fetch.reset_mock()

        # Still within backoff, but a forced fetch proceeds anyway
        mock_fetch.return_value = _SUCCESS_DATA
        mock_time.time.return_value = 1050.0
        result = cache.update(force=True)
        self.assertIsNotNone(result.data)
        mock_fetch.assert_called_once()

    @patch('usage_monitor_for_claude.cache.fetch_usage')
    @patch('usage_monitor_for_claude.cache.time')
    def test_rate_limit_expires(self, mock_time, mock_fetch):
        """After the backoff window expires, update proceeds normally."""
        mock_fetch.return_value = {'error': 'HTTP 429', 'rate_limited': True}
        cache = _make_cache()
        mock_time.time.return_value = 1000.0
        cache.update()

        mock_fetch.return_value = _SUCCESS_DATA
        mock_time.time.return_value = 1000.0 + 190  # Well past POLL_INTERVAL (180s)
        result = cache.update()
        self.assertIsNotNone(result.data)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'error': 'HTTP 429', 'rate_limited': True, 'retry_after': 300})
    @patch('usage_monitor_for_claude.cache.time')
    def test_retry_after_used_for_backoff(self, mock_time, mock_fetch):
        """Rate limit with retry_after uses that value (clamped to at least POLL_INTERVAL)."""
        cache = _make_cache()
        mock_time.time.return_value = 1000.0
        cache.update()
        mock_fetch.reset_mock()

        # At 200s: within retry_after (300s) window
        mock_time.time.return_value = 1200.0
        result = cache.update()
        self.assertIsNone(result.data)

        # At 301s: past retry_after window
        mock_time.time.return_value = 1301.0
        mock_fetch.return_value = _SUCCESS_DATA
        result = cache.update()
        self.assertIsNotNone(result.data)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'error': 'HTTP 429', 'rate_limited': True, 'retry_after': 86400})
    @patch('usage_monitor_for_claude.cache.time')
    def test_retry_after_capped_by_max_retry_after(self, mock_time, mock_fetch):
        """Unreasonably large retry_after is capped to MAX_RETRY_AFTER (one hour)."""
        cache = _make_cache()
        mock_time.time.return_value = 1000.0
        cache.update()
        mock_fetch.reset_mock()

        mock_time.time.return_value = 1000.0 + MAX_RETRY_AFTER - 1
        self.assertIsNone(cache.update().data)
        mock_fetch.assert_not_called()

        mock_time.time.return_value = 1000.0 + MAX_RETRY_AFTER + 1
        mock_fetch.return_value = _SUCCESS_DATA
        result = cache.update()
        self.assertIsNotNone(result.data)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'error': 'HTTP 429', 'rate_limited': True, 'retry_after': 3598})
    @patch('usage_monitor_for_claude.cache.time')
    def test_retry_after_beyond_max_backoff_is_honored(self, mock_time, mock_fetch):
        """A one-hour lockout is waited out in one go instead of retried every MAX_BACKOFF (900s)."""
        cache = _make_cache()
        mock_time.time.return_value = 1000.0
        cache.update()
        mock_fetch.reset_mock()

        for elapsed in (901, 1801, 2701, 3597):
            with self.subTest(elapsed=elapsed):
                mock_time.time.return_value = 1000.0 + elapsed
                self.assertIsNone(cache.update().data)
        mock_fetch.assert_not_called()
        self.assertAlmostEqual(cache.rate_limit_remaining, 1.0)

        mock_time.time.return_value = 1000.0 + 3599
        mock_fetch.return_value = _SUCCESS_DATA
        self.assertIsNotNone(cache.update().data)

    @patch('usage_monitor_for_claude.cache.MAX_BACKOFF', 7200)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'error': 'HTTP 429', 'rate_limited': True, 'retry_after': 86400})
    @patch('usage_monitor_for_claude.cache.time')
    def test_larger_max_backoff_setting_raises_the_retry_after_cap(self, mock_time, _mock_fetch):
        """A max_backoff configured above one hour is never lowered by MAX_RETRY_AFTER."""
        cache = _make_cache()
        mock_time.time.return_value = 1000.0
        cache.update()

        self.assertEqual(cache.rate_limit_remaining, 7200)

    @patch('usage_monitor_for_claude.cache.fetch_usage')
    @patch('usage_monitor_for_claude.cache.time')
    def test_exponential_backoff_on_repeated_429(self, mock_time, mock_fetch):
        """Repeated 429s without retry_after use exponential backoff."""
        mock_fetch.return_value = {'error': 'HTTP 429', 'rate_limited': True}
        cache = _make_cache()

        # First 429: backoff = POLL_INTERVAL (180s)
        mock_time.time.return_value = 1000.0
        cache.update()
        self.assertEqual(cache.consecutive_errors, 1)

        # At 190s: past first backoff (180s) - proceed to second 429
        mock_time.time.return_value = 1190.0
        cache.update()
        self.assertEqual(cache.consecutive_errors, 2)

        mock_fetch.reset_mock()
        # At 250s: within second backoff (360s from 1190)
        mock_time.time.return_value = 1440.0
        result = cache.update()
        self.assertIsNone(result.data)
        mock_fetch.assert_not_called()

    @patch('usage_monitor_for_claude.cache.fetch_usage')
    @patch('usage_monitor_for_claude.cache.time')
    def test_success_clears_rate_limit(self, mock_time, mock_fetch):
        """Successful response clears the rate limit guard."""
        mock_fetch.return_value = {'error': 'HTTP 429', 'rate_limited': True}
        cache = _make_cache()
        mock_time.time.return_value = 1000.0
        cache.update()

        # Wait past backoff, then succeed
        mock_time.time.return_value = 1200.0
        mock_fetch.return_value = _SUCCESS_DATA
        cache.update()

        mock_fetch.reset_mock()
        # Next call after cooldown should proceed (rate limit cleared by success)
        mock_time.time.return_value = 1200.0 + 121
        result = cache.update()
        self.assertIsNotNone(result.data)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_ERROR_DATA)
    @patch('usage_monitor_for_claude.cache.time')
    def test_non_429_error_does_not_set_rate_limit(self, mock_time, mock_fetch):
        """Non-rate-limit errors do not trigger the rate limit guard."""
        cache = _make_cache()
        mock_time.time.return_value = 1000.0
        cache.update()
        mock_fetch.reset_mock()

        # Immediate second call should proceed (no rate limit, no success cooldown)
        mock_time.time.return_value = 1001.0
        result = cache.update()
        self.assertIsNotNone(result.data)
        mock_fetch.assert_called_once()


# ---------------------------------------------------------------------------
# rate_limit_remaining property
# ---------------------------------------------------------------------------

class TestRateLimitRemaining(unittest.TestCase):
    """Tests for the rate_limit_remaining property."""

    @patch('usage_monitor_for_claude.cache.time')
    def test_active_rate_limit(self, mock_time):
        """Returns remaining seconds when rate limit is active."""
        cache = _make_cache()
        cache._rate_limit_until = 1300.0
        mock_time.time.return_value = 1000.0
        self.assertAlmostEqual(cache.rate_limit_remaining, 300.0)

    @patch('usage_monitor_for_claude.cache.time')
    def test_expired_rate_limit(self, mock_time):
        """Returns 0 when rate limit has expired."""
        cache = _make_cache()
        cache._rate_limit_until = 1000.0
        mock_time.time.return_value = 1100.0
        self.assertEqual(cache.rate_limit_remaining, 0)

    def test_no_rate_limit(self):
        """Returns 0 when no rate limit was ever set."""
        cache = _make_cache()
        self.assertEqual(cache.rate_limit_remaining, 0)


# ---------------------------------------------------------------------------
# Token refresh
# ---------------------------------------------------------------------------

class TestTokenRefresh(unittest.TestCase):
    """Tests for _try_token_refresh() automatic token renewal."""

    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='old-token')
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_refresh_failure_returns_none(self, mock_refresh, _mock_token):
        """When the token is unchanged and refresh_token() fails, returns None."""
        mock_refresh.return_value = RefreshResult(success=False, updated=False, old_version='', new_version='', error='CLI not found')
        cache = _make_cache()
        self.assertEqual(cache._try_token_refresh('old-token'), (None, None))

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    @patch('usage_monitor_for_claude.cache.read_access_token', side_effect=['old-token', 'new-token'])
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_refresh_success_with_new_token_retries(self, mock_refresh, _mock_token, _mock_fetch):
        """When the CLI refresh changes the token, retries API and returns RefreshResult on success."""
        mock_refresh.return_value = RefreshResult(success=True, updated=False, old_version='2.1.69', new_version='2.1.69', error='')
        cache = _make_cache()

        result, retry_data = cache._try_token_refresh('old-token')

        assert result is not None
        self.assertTrue(result.success)
        self.assertEqual(retry_data, _SUCCESS_DATA)
        self.assertEqual(cache.usage, _SUCCESS_DATA)
        self.assertIsNone(cache.last_error)
        self.assertEqual(cache.consecutive_errors, 0)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='new-token')
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_token_already_changed_skips_cli_refresh(self, mock_refresh, _mock_token, mock_fetch):
        """When the credentials already hold a different token (account switch), retry directly without claude update."""
        cache = _make_cache()

        result, _retry_data = cache._try_token_refresh('old-token')

        mock_refresh.assert_not_called()
        mock_fetch.assert_called_once()
        assert result is not None
        self.assertTrue(result.success)
        self.assertFalse(result.updated)
        self.assertEqual(cache.usage, _SUCCESS_DATA)

    @patch('usage_monitor_for_claude.cache.fetch_usage')
    @patch('usage_monitor_for_claude.cache.read_access_token', side_effect=['old-token', 'new-token'])
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_switch_recovers_without_cli_refresh(self, mock_refresh, _mock_token, mock_fetch):
        """A 401 whose token already changed recovers via a direct retry, not the slow claude update.

        read_access_token calls: (1) token_before in _fetch_and_process,
        (2) already-changed check in _try_token_refresh (returns the new token,
        so the CLI refresh is skipped).
        """
        mock_fetch.side_effect = [_AUTH_ERROR_DATA, _SUCCESS_DATA]
        cache = _make_cache()

        result = cache.update()

        mock_refresh.assert_not_called()
        self.assertEqual(result.data, _SUCCESS_DATA)
        self.assertIsNone(cache.last_error)

    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='same-token')
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_refresh_success_but_token_unchanged(self, mock_refresh, _mock_token):
        """When token doesn't change after refresh, returns None without retry."""
        mock_refresh.return_value = RefreshResult(success=True, updated=False, old_version='2.1.69', new_version='2.1.69', error='')
        cache = _make_cache()

        self.assertEqual(cache._try_token_refresh('same-token'), (None, None))

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='same-token')
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_token_unchanged_skips_retry_fetch(self, mock_refresh, _mock_token, mock_fetch):
        """When token doesn't change after refresh, no retry fetch_usage() call is made."""
        mock_refresh.return_value = RefreshResult(success=True, updated=False, old_version='2.1.69', new_version='2.1.69', error='')
        cache = _make_cache()

        cache._try_token_refresh('same-token')

        mock_fetch.assert_not_called()

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_AUTH_ERROR_DATA)
    @patch('usage_monitor_for_claude.cache.read_access_token', side_effect=['old-token', 'new-token'])
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_refresh_success_but_retry_fails(self, mock_refresh, _mock_token, _mock_fetch):
        """When the CLI refresh changes the token but retry still fails, returns RefreshResult and records error."""
        mock_refresh.return_value = RefreshResult(success=True, updated=False, old_version='2.1.69', new_version='2.1.69', error='')
        cache = _make_cache()

        result, retry_data = cache._try_token_refresh('old-token')
        assert result is not None
        self.assertTrue(result.success)
        self.assertEqual(retry_data, _AUTH_ERROR_DATA)
        self.assertEqual(cache.last_error, 'expired')
        # _try_token_refresh does not increment _consecutive_errors (caller already did)
        self.assertEqual(cache.consecutive_errors, 0)

    @patch('usage_monitor_for_claude.cache.fetch_usage')
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='token-123')
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_auth_error_triggers_refresh_via_update(self, mock_refresh, _mock_token, mock_fetch):
        """update() calls _try_token_refresh on 401 auth error."""
        mock_refresh.return_value = RefreshResult(success=False, updated=False, old_version='', new_version='', error='')
        mock_fetch.return_value = _AUTH_ERROR_DATA
        cache = _make_cache()

        with patch.object(cache, '_try_token_refresh', wraps=cache._try_token_refresh) as spy:
            cache.update()
            spy.assert_called_once_with('token-123', with_prepaid=False)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_ERROR_DATA)
    def test_non_auth_error_skips_refresh(self, _mock_fetch):
        """Non-auth errors do not trigger token refresh."""
        cache = _make_cache()

        with patch.object(cache, '_try_token_refresh') as spy:
            cache.update()
            spy.assert_not_called()

    @patch('usage_monitor_for_claude.cache.fetch_usage')
    @patch('usage_monitor_for_claude.cache.read_access_token', side_effect=['old-token', 'old-token', 'new-token'])
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_successful_refresh_clears_error(self, mock_refresh, _mock_token, mock_fetch):
        """Auth error + successful token refresh + successful retry clears error state.

        read_access_token calls: (1) token_before in _fetch_and_process,
        (2) unchanged-token check and (3) post-refresh comparison in
        _try_token_refresh.
        """
        mock_refresh.return_value = RefreshResult(success=True, updated=False, old_version='2.1.69', new_version='2.1.69', error='')
        mock_fetch.side_effect = [_AUTH_ERROR_DATA, _SUCCESS_DATA]
        cache = _make_cache()

        result = cache.update()

        self.assertIsNone(cache.last_error)
        self.assertEqual(cache.consecutive_errors, 0)
        self.assertIsNotNone(result.token_refresh)
        # Returns cached success data, not the error
        self.assertEqual(result.data, _SUCCESS_DATA)

    @patch('usage_monitor_for_claude.cache.fetch_usage')
    @patch('usage_monitor_for_claude.cache.read_access_token', side_effect=['old-token', 'old-token', 'new-token'])
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_refresh_success_retry_fail_returns_retry_data(self, mock_refresh, _mock_token, mock_fetch):
        """Auth error + successful refresh + failed retry returns the retry's error
        data, so the caller reacts to the current failure, not the repaired 401.

        read_access_token calls: (1) token_before in _fetch_and_process,
        (2) unchanged-token check and (3) post-refresh comparison in
        _try_token_refresh.
        """
        mock_refresh.return_value = RefreshResult(success=True, updated=True, old_version='2.1.38', new_version='2.1.69', error='')
        retry_error = {'error': 'still broken', 'auth_error': True}
        mock_fetch.side_effect = [_AUTH_ERROR_DATA, retry_error]
        cache = _make_cache()

        result = cache.update()

        self.assertEqual(result.data, retry_error)
        assert result.token_refresh is not None

    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage')
    @patch('usage_monitor_for_claude.cache.read_access_token', side_effect=['old-token', 'old-token', 'new-token'])
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_rate_limited_retry_arms_backoff(self, mock_refresh, _mock_token, mock_fetch, _mock_time):
        """A 429 on the post-refresh retry must arm the rate-limit backoff and be
        reported to the caller, instead of re-polling an already limited endpoint
        at the error cadence while showing the stale 401 state.

        read_access_token calls: (1) token_before in _fetch_and_process,
        (2) unchanged-token check and (3) post-refresh comparison in
        _try_token_refresh.
        """
        mock_refresh.return_value = RefreshResult(success=True, updated=True, old_version='2.1.38', new_version='2.1.69', error='')
        mock_fetch.side_effect = [_AUTH_ERROR_DATA, {'error': 'HTTP 429', 'rate_limited': True, 'retry_after': 300}]
        cache = _make_cache()

        result = cache.update()

        self.assertGreater(cache.rate_limit_remaining, 0)
        assert result.data is not None
        self.assertTrue(result.data.get('rate_limited'))
        assert result.token_refresh is not None
        self.assertTrue(result.token_refresh.updated)
        self.assertIsNotNone(cache.last_error)

    @patch('usage_monitor_for_claude.cache.fetch_usage')
    @patch('usage_monitor_for_claude.cache.read_access_token', side_effect=['old-token', 'old-token', 'new-token'])
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_refresh_retry_fail_does_not_block_new_token(self, mock_refresh, _mock_token, mock_fetch):
        """Auth error + successful refresh + failed retry does NOT set _last_failed_token.

        The new token may be valid - the retry failure could be transient (500, network).
        Blocking the new token would prevent all future polls until manual refresh.
        """
        mock_refresh.return_value = RefreshResult(success=True, updated=False, old_version='2.1.69', new_version='2.1.69', error='')
        mock_fetch.side_effect = [_AUTH_ERROR_DATA, {'error': 'still broken', 'auth_error': True}]
        cache = _make_cache()

        cache.update()

        self.assertIsNone(cache._last_failed_token)

    @patch('usage_monitor_for_claude.cache.fetch_usage')
    @patch('usage_monitor_for_claude.cache.read_access_token', side_effect=['old-token', 'old-token', 'new-token'])
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_auth_retry_fail_increments_errors_once(self, mock_refresh, _mock_token, mock_fetch):
        """Auth error + successful refresh + failed retry increments _consecutive_errors only once."""
        mock_refresh.return_value = RefreshResult(success=True, updated=False, old_version='2.1.69', new_version='2.1.69', error='')
        mock_fetch.side_effect = [_AUTH_ERROR_DATA, {'error': 'still broken', 'auth_error': True}]
        cache = _make_cache()

        cache.update()

        self.assertEqual(cache.consecutive_errors, 1)

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_AUTH_ERROR_DATA)
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='token-123')
    @patch('usage_monitor_for_claude.cache.refresh_token')
    def test_failed_refresh_returns_none_token_refresh(self, mock_refresh, _mock_token, _mock_fetch):
        """When refresh CLI is not available, token_refresh is None in result."""
        mock_refresh.return_value = RefreshResult(success=False, updated=False, old_version='', new_version='', error='not found')
        cache = _make_cache()

        result = cache.update()
        self.assertIsNone(result.token_refresh)


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------

class TestSnapshot(unittest.TestCase):
    """Tests for the CacheSnapshot property."""

    def test_snapshot_type(self):
        cache = _make_cache()
        self.assertIsInstance(cache.snapshot, CacheSnapshot)

    def test_snapshot_reflects_current_state(self):
        cache = _make_cache()
        cache._usage = _SUCCESS_DATA
        cache._last_error = 'some error'
        cache._version = 42

        snap = cache.snapshot
        self.assertEqual(snap.usage, _SUCCESS_DATA)
        self.assertEqual(snap.last_error, 'some error')
        self.assertEqual(snap.version, 42)

    def test_manual_refresh_feedback_defaults_to_empty(self) -> None:
        """A fresh cache has no deferred-manual-action message or retry timestamp."""
        snapshot = _make_cache().snapshot

        self.assertIsNone(snapshot.manual_refresh_reason)
        self.assertIsNone(snapshot.manual_refresh_retry_at)

    def test_snapshot_is_frozen(self):
        cache = _make_cache()
        snap = cache.snapshot
        with self.assertRaises(AttributeError):
            snap.version = 99  # type: ignore[misc]  # intentional test


# ---------------------------------------------------------------------------
# ensure_profile
# ---------------------------------------------------------------------------

class TestEnsureProfile(unittest.TestCase):
    """Tests for ensure_profile() lazy loading."""

    @patch('usage_monitor_for_claude.cache.fetch_profile', return_value={'name': 'Test User'})
    def test_fetches_profile_when_none(self, mock_fetch):
        cache = _make_cache()
        cache.ensure_profile()
        self.assertEqual(cache.profile, {'name': 'Test User'})
        mock_fetch.assert_called_once()

    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='token-x')
    @patch('usage_monitor_for_claude.cache.fetch_profile')
    def test_skips_when_already_loaded(self, mock_fetch, _mock_token):
        cache = _make_cache()
        cache._profile = {'name': 'Cached'}
        cache._profile_token = 'token-x'
        cache.ensure_profile()
        mock_fetch.assert_not_called()

    @patch('usage_monitor_for_claude.cache.fetch_profile', return_value={'name': 'Test User'})
    @patch('usage_monitor_for_claude.cache.time')
    def test_skips_during_rate_limit_backoff(self, mock_time, mock_fetch):
        """ensure_profile() does not fetch while the 429 backoff window is active."""
        cache = _make_cache()
        cache._rate_limit_until = 1300.0
        mock_time.time.return_value = 1000.0

        cache.ensure_profile()

        mock_fetch.assert_not_called()
        self.assertIsNone(cache.profile)

    @patch('usage_monitor_for_claude.cache.fetch_profile', return_value={'name': 'Test User'})
    @patch('usage_monitor_for_claude.cache.time')
    def test_bypass_rate_limit_fetches_during_backoff(self, mock_time, mock_fetch):
        """ensure_profile(bypass_rate_limit=True) fetches even while the 429 backoff is active."""
        cache = _make_cache()
        cache._rate_limit_until = 1300.0
        mock_time.time.return_value = 1000.0

        cache.ensure_profile(bypass_rate_limit=True)

        mock_fetch.assert_called_once()
        self.assertEqual(cache.profile, {'name': 'Test User'})

    @patch('usage_monitor_for_claude.cache.fetch_profile', return_value={'name': 'Test User'})
    @patch('usage_monitor_for_claude.cache.time')
    def test_fetches_after_rate_limit_expires(self, mock_time, mock_fetch):
        """ensure_profile() fetches once the 429 backoff window has elapsed."""
        cache = _make_cache()
        cache._rate_limit_until = 1300.0
        mock_time.time.return_value = 1400.0

        cache.ensure_profile()

        mock_fetch.assert_called_once()
        self.assertEqual(cache.profile, {'name': 'Test User'})

    @patch('usage_monitor_for_claude.cache.fetch_profile', return_value={'name': 'New User'})
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='token-b')
    @patch('usage_monitor_for_claude.cache.time')
    def test_token_change_refetch_skipped_during_backoff(self, mock_time, _mock_token, mock_fetch):
        """A token-change re-fetch is also suppressed while the 429 backoff is active."""
        cache = _make_cache()
        cache._profile = {'name': 'Old User'}
        cache._profile_token = 'token-a'
        cache._rate_limit_until = 1300.0
        mock_time.time.return_value = 1000.0

        cache.ensure_profile()

        mock_fetch.assert_not_called()
        self.assertEqual(cache.profile, {'name': 'Old User'})

    @patch('usage_monitor_for_claude.cache.fetch_profile', return_value={'name': 'Test User'})
    def test_concurrent_calls_fetch_only_once(self, mock_fetch):
        """Two threads calling ensure_profile result in only one fetch_profile call."""
        import threading
        cache = _make_cache()
        barrier = threading.Barrier(2)

        def call():
            barrier.wait()
            cache.ensure_profile()

        t1 = threading.Thread(target=call)
        t2 = threading.Thread(target=call)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        mock_fetch.assert_called_once()
        self.assertEqual(cache.profile, {'name': 'Test User'})

    @patch('usage_monitor_for_claude.cache.fetch_profile')
    def test_logs_plan_identifiers(self, mock_fetch):
        """The verbose log names the plan identifiers the API reported, so a wrong plan name can be traced."""
        mock_fetch.return_value = {
            'account': {'email': 'secret@example.com'},
            'organization': {'organization_type': 'claude_max', 'rate_limit_tier': 'default_claude_max_20x', 'plan_display_name': 'Ultra'},
        }
        cache = _make_cache()
        with self.assertLogs('usage_monitor_for_claude.cache', level='INFO') as logs:
            cache.ensure_profile()

        self.assertIn(
            "fetch_profile -> OK (organization_type='claude_max', rate_limit_tier='default_claude_max_20x', plan_display_name='Ultra')",
            logs.output[-1],
        )
        self.assertNotIn('secret@example.com', '\n'.join(logs.output))


class TestProfileLogSummary(unittest.TestCase):
    """Tests for _profile_log_summary()."""

    def test_failed_fetch(self):
        self.assertEqual(_profile_log_summary(None), 'failed')
        self.assertEqual(_profile_log_summary({}), 'failed')

    def test_missing_identifiers_show_as_none(self):
        """A missing or null identifier is logged as None, apart from an empty string."""
        summary = _profile_log_summary({'organization': {'organization_type': 'pro', 'rate_limit_tier': ''}})
        self.assertEqual(summary, "OK (organization_type='pro', rate_limit_tier='', plan_display_name=None)")

    def test_unusable_organization_block(self):
        """An organization block that is null or not a dict logs plain OK instead of raising."""
        for organization in (None, [], 'claude_max'):
            with self.subTest(organization=organization):
                self.assertEqual(_profile_log_summary({'organization': organization}), 'OK')

    def test_non_dict_profile(self):
        self.assertEqual(_profile_log_summary(['unexpected']), 'OK')  # type: ignore[arg-type]  # undocumented response shape


# ---------------------------------------------------------------------------
# UpdateResult
# ---------------------------------------------------------------------------

class TestUpdateResult(unittest.TestCase):
    """Tests for UpdateResult dataclass."""

    def test_default_token_refresh_is_none(self):
        result = UpdateResult(data={'key': 'value'})
        self.assertIsNone(result.token_refresh)

    def test_default_token_is_none(self):
        result = UpdateResult(data={'key': 'value'})
        self.assertIsNone(result.token)

    def test_skipped_result(self):
        result = UpdateResult(data=None)
        self.assertIsNone(result.data)

    def test_with_token_refresh(self):
        refresh = RefreshResult(success=True, updated=True, old_version='1.0', new_version='2.0', error='')
        result = UpdateResult(data=_SUCCESS_DATA, token_refresh=refresh)
        self.assertEqual(result.data, _SUCCESS_DATA)
        assert result.token_refresh is not None
        self.assertTrue(result.token_refresh.updated)


# ---------------------------------------------------------------------------
# API response edge cases
# ---------------------------------------------------------------------------

class TestNullQuotaFields(unittest.TestCase):
    """Tests for API responses with null/None quota field values (issue #26)."""

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'five_hour': None, 'seven_day': None})
    def test_null_quota_fields_do_not_crash(self, _mock):
        """update() succeeds when quota fields are explicitly None."""
        cache = _make_cache()
        result = cache.update()
        self.assertIsNotNone(result.data)
        self.assertEqual(cache.usage, {'five_hour': None, 'seven_day': None})

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'five_hour': None, 'seven_day': {'utilization': 30.0}})
    def test_mixed_null_and_valid_quota_fields(self, _mock):
        """update() succeeds when some quota fields are None and others are valid."""
        cache = _make_cache()
        result = cache.update()
        self.assertIsNotNone(result.data)
        self.assertEqual(cache.usage, {'five_hour': None, 'seven_day': {'utilization': 30.0}})

    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value={})
    def test_empty_response_treated_as_success(self, _mock):
        """Empty dict without 'error' key is treated as success."""
        cache = _make_cache()
        result = cache.update()
        self.assertIsNotNone(result.data)
        self.assertIsNone(cache.last_error)
        self.assertEqual(cache.consecutive_errors, 0)


# ---------------------------------------------------------------------------
# Prepaid credit balance
# ---------------------------------------------------------------------------

_PREPAID_BALANCE = {'amount_minor': 5597.0, 'currency': 'EUR', 'decimal_places': 2}
_ORG_PROFILE = {'organization': {'uuid': 'org-uuid-1'}}
# The balance is only read while extra usage is enabled, so the usage data of
# these tests carries the section that renders it.
_EXTRA_USAGE_DATA = {**_SUCCESS_DATA, 'extra_usage': {'is_enabled': True, 'used_credits': 0.0}}


class TestPrepaidBalance(unittest.TestCase):
    """Tests for fetching the prepaid credit balance alongside the usage data while the popup is open."""

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_EXTRA_USAGE_DATA)
    def test_success_stores_balance(self, _mock_fetch, mock_prepaid):
        """A successful usage fetch with the popup open stores the balance for the same cycle."""
        cache = _make_cache()
        cache._profile = _ORG_PROFILE

        cache.update(with_prepaid=True)

        mock_prepaid.assert_called_once_with('org-uuid-1')
        self.assertEqual(cache.prepaid, _PREPAID_BALANCE)
        self.assertEqual(cache.snapshot.prepaid, _PREPAID_BALANCE)

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_EXTRA_USAGE_DATA)
    def test_unknown_org_uuid_skips_request(self, _mock_fetch, mock_prepaid):
        """Without a profile - or without an organization uuid in it - no request is made."""
        for profile in (None, {}, {'organization': None}, {'organization': {}}):
            with self.subTest(profile=profile):
                cache = _make_cache()
                cache._profile = profile

                cache.update(with_prepaid=True)

                mock_prepaid.assert_not_called()
                self.assertIsNone(cache.prepaid)

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=None)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_EXTRA_USAGE_DATA)
    def test_unavailable_balance_leaves_usage_intact(self, _mock_fetch, _mock_prepaid):
        """An unavailable balance never affects the usage result."""
        cache = _make_cache()
        cache._profile = _ORG_PROFILE

        result = cache.update(with_prepaid=True)

        self.assertEqual(result.data, _EXTRA_USAGE_DATA)
        self.assertEqual(cache.usage, _EXTRA_USAGE_DATA)
        self.assertIsNone(cache.last_error)
        self.assertEqual(cache.consecutive_errors, 0)
        self.assertIsNone(cache.prepaid)

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=None)
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='tok')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_EXTRA_USAGE_DATA)
    def test_balance_cleared_when_no_longer_available(self, _mock_fetch, _mock_token, mock_prepaid):
        """A balance that disappears is cleared instead of being shown stale."""
        cache = _make_cache()
        cache._profile = _ORG_PROFILE
        cache._prepaid = _PREPAID_BALANCE
        cache._prepaid_token = 'tok'

        cache.update(with_prepaid=True)

        self.assertIsNone(cache.prepaid)
        mock_prepaid.assert_called_once()

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', side_effect=PrepaidCreditsUnavailable())
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='tok')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_EXTRA_USAGE_DATA)
    def test_failed_read_keeps_last_balance(self, _mock_fetch, _mock_token, mock_prepaid):
        """A read that fails without an answer (429, server error, no connection) keeps the balance on screen."""
        cache = _make_cache()
        cache._profile = _ORG_PROFILE
        cache._prepaid = _PREPAID_BALANCE
        cache._prepaid_token = 'tok'

        result = cache.update(with_prepaid=True)

        self.assertEqual(cache.prepaid, _PREPAID_BALANCE)
        self.assertEqual(result.data, _EXTRA_USAGE_DATA)
        mock_prepaid.assert_called_once()

    @patch('usage_monitor_for_claude.cache.time')
    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', side_effect=PrepaidCreditsUnavailable())
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='tok')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_EXTRA_USAGE_DATA)
    def test_failed_read_waits_a_full_interval(self, _mock_fetch, _mock_token, mock_prepaid, mock_time):
        """A failed read is not retried with the next usage fetch - it counts against the rate limit too."""
        cache = _make_cache()
        cache._profile = _ORG_PROFILE
        mock_time.time.return_value = 1000.0
        cache.update(with_prepaid=True)

        mock_time.time.return_value = 1000.0 + 121  # > POLL_FAST (120s)
        cache.update(with_prepaid=True)

        mock_prepaid.assert_called_once()

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', side_effect=PrepaidCreditsUnavailable())
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='tok-b')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_EXTRA_USAGE_DATA)
    def test_failed_read_does_not_keep_another_tokens_balance(self, _mock_fetch, _mock_token, _mock_prepaid):
        """A balance read with another token may belong to another account and is not carried over."""
        cache = _make_cache()
        cache._profile = _ORG_PROFILE
        cache._prepaid = _PREPAID_BALANCE
        cache._prepaid_token = 'tok-a'

        cache.update(with_prepaid=True)

        self.assertIsNone(cache.prepaid)

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_ERROR_DATA)
    def test_failed_usage_fetch_skips_balance(self, _mock_fetch, mock_prepaid):
        """No balance request is made when the usage fetch failed."""
        cache = _make_cache()
        cache._profile = _ORG_PROFILE

        cache.update(with_prepaid=True)

        mock_prepaid.assert_not_called()
        self.assertIsNone(cache.prepaid)

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    @patch('usage_monitor_for_claude.cache.refresh_token')
    @patch('usage_monitor_for_claude.cache.read_access_token', side_effect=['tok-a', 'tok-b'])
    @patch('usage_monitor_for_claude.cache.fetch_usage')
    def test_balance_fetched_after_recovered_auth_error(self, mock_fetch, _mock_token, _mock_refresh, mock_prepaid):
        """The retry that recovers a 401 also stores the balance."""
        mock_fetch.side_effect = [_AUTH_ERROR_DATA, _EXTRA_USAGE_DATA]
        cache = _make_cache()
        cache._profile = _ORG_PROFILE

        cache.update(with_prepaid=True)

        mock_prepaid.assert_called_once_with('org-uuid-1')
        self.assertEqual(cache.prepaid, _PREPAID_BALANCE)

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    @patch('usage_monitor_for_claude.cache.refresh_token')
    @patch('usage_monitor_for_claude.cache.read_access_token', side_effect=['tok-a', 'tok-b'])
    @patch('usage_monitor_for_claude.cache.fetch_usage')
    def test_recovered_auth_error_in_background_skips_balance(self, mock_fetch, _mock_token, _mock_refresh, mock_prepaid):
        """A background poll that recovers a 401 sends no balance request either."""
        mock_fetch.side_effect = [_AUTH_ERROR_DATA, _EXTRA_USAGE_DATA]
        cache = _make_cache()
        cache._profile = _ORG_PROFILE

        cache.update()

        mock_prepaid.assert_not_called()
        self.assertEqual(cache.usage, _EXTRA_USAGE_DATA)

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='tok-new')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_EXTRA_USAGE_DATA)
    def test_changed_token_rereads_balance_within_cooldown(self, _mock_fetch, _mock_token, mock_prepaid):
        """With the popup open, a balance read with another token is replaced in the same cycle despite the cooldown."""
        cache = _make_cache()
        cache._profile = _ORG_PROFILE
        cache._prepaid = {'amount_minor': 1.0, 'currency': 'USD', 'decimal_places': 2}
        cache._prepaid_token = 'tok-old'
        cache._prepaid_read_at = time.time()

        cache.update(with_prepaid=True)

        mock_prepaid.assert_called_once_with('org-uuid-1')
        self.assertEqual(cache.prepaid, _PREPAID_BALANCE)
        self.assertEqual(cache._prepaid_token, 'tok-new')

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits')
    @patch('usage_monitor_for_claude.cache.fetch_usage')
    def test_disabled_extra_usage_skips_request(self, mock_fetch, mock_prepaid):
        """Without extra usage the balance cannot be shown, so it is not requested."""
        for extra_usage in (None, {}, {'is_enabled': False}):
            with self.subTest(extra_usage=extra_usage):
                mock_fetch.return_value = {**_SUCCESS_DATA, 'extra_usage': extra_usage}
                cache = _make_cache()
                cache._profile = _ORG_PROFILE

                cache.update(with_prepaid=True)

                mock_prepaid.assert_not_called()
                self.assertIsNone(cache.prepaid)

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='tok')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_EXTRA_USAGE_DATA)
    def test_background_poll_skips_request_and_keeps_balance(self, _mock_fetch, _mock_token, mock_prepaid):
        """With the popup closed only the usage is fetched; the last balance of the same account is kept."""
        cache = _make_cache()
        cache._profile = _ORG_PROFILE
        cache._prepaid = _PREPAID_BALANCE
        cache._prepaid_token = 'tok'

        cache.update()

        mock_prepaid.assert_not_called()
        self.assertEqual(cache.prepaid, _PREPAID_BALANCE)

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='tok-new')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_EXTRA_USAGE_DATA)
    def test_balance_of_other_token_dropped(self, _mock_fetch, _mock_token, _mock_prepaid):
        """A balance read with another token is not shown next to the new account's usage, and is due again."""
        cache = _make_cache()
        cache._profile = _ORG_PROFILE
        cache._prepaid = _PREPAID_BALANCE
        cache._prepaid_token = 'tok-old'
        cache._prepaid_read_at = 10 ** 12

        cache.update()

        self.assertIsNone(cache.prepaid)
        self.assertIsNone(cache._prepaid_read_at)

    @patch('usage_monitor_for_claude.cache.time')
    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='tok')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_EXTRA_USAGE_DATA)
    def test_update_within_balance_cooldown_skips_request(self, mock_fetch, _mock_token, mock_prepaid, mock_time):
        """A usage fetch less than POLL_FAST after the last balance read does not read it again."""
        cache = _make_cache()
        cache._profile = _ORG_PROFILE
        cache._usage = _EXTRA_USAGE_DATA
        cache._usage_token = 'tok'
        mock_time.time.return_value = 1000.0
        cache.ensure_prepaid()

        mock_time.time.return_value = 1050.0
        cache.update(with_prepaid=True)

        mock_fetch.assert_called_once()
        mock_prepaid.assert_called_once()
        self.assertEqual(cache.prepaid, _PREPAID_BALANCE)

    @patch('usage_monitor_for_claude.cache.time')
    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='tok')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_EXTRA_USAGE_DATA)
    def test_update_after_balance_cooldown_reads_again(self, _mock_fetch, _mock_token, mock_prepaid, mock_time):
        """An open popup reads the balance with a usage fetch only once PREPAID_INTERVAL has passed."""
        cache = _make_cache()
        cache._profile = _ORG_PROFILE
        mock_time.time.return_value = 1000.0
        cache.update(with_prepaid=True)

        # Usage fetches at the fast cadence within the interval leave the balance alone.
        for offset in range(121, PREPAID_INTERVAL, 121):
            mock_time.time.return_value = 1000.0 + offset
            cache.update(with_prepaid=True)
        self.assertEqual(mock_prepaid.call_count, 1)

        mock_time.time.return_value = 1000.0 + PREPAID_INTERVAL + 121
        cache.update(with_prepaid=True)

        self.assertEqual(mock_prepaid.call_count, 2)


# ---------------------------------------------------------------------------
# ensure_prepaid (popup opening)
# ---------------------------------------------------------------------------

def _cache_with_extra_usage() -> UsageCache:
    """Return a cache holding usage with extra usage enabled and a known organization."""
    cache = _make_cache()
    cache._profile = _ORG_PROFILE
    cache._usage = _EXTRA_USAGE_DATA
    cache._usage_token = 'tok'

    return cache


class TestEnsurePrepaid(unittest.TestCase):
    """Tests for reading the prepaid credit balance when the popup opens."""

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    def test_reads_balance(self, mock_prepaid):
        """Opening the popup reads the balance at once and publishes it to the snapshot."""
        cache = _cache_with_extra_usage()
        version_before = cache.version

        cache.ensure_prepaid()

        mock_prepaid.assert_called_once_with('org-uuid-1')
        self.assertEqual(cache.snapshot.prepaid, _PREPAID_BALANCE)
        self.assertGreater(cache.version, version_before)

    @patch('usage_monitor_for_claude.cache.fetch_usage')
    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    def test_does_not_fetch_usage(self, _mock_prepaid, mock_fetch):
        """Reading the balance leaves the usage cooldown untouched, so reset alignment is unaffected."""
        cache = _cache_with_extra_usage()

        cache.ensure_prepaid()

        mock_fetch.assert_not_called()
        self.assertIsNone(cache.last_success_time)

    @patch('usage_monitor_for_claude.cache.time')
    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    def test_within_cooldown_skips_request(self, mock_prepaid, mock_time):
        """A second opening within PREPAID_INTERVAL reuses the balance; the next one after it reads again."""
        cache = _cache_with_extra_usage()
        mock_time.time.return_value = 1000.0
        cache.ensure_prepaid()

        mock_time.time.return_value = 1000.0 + PREPAID_INTERVAL - 1
        cache.ensure_prepaid()
        self.assertEqual(mock_prepaid.call_count, 1)

        mock_time.time.return_value = 1000.0 + PREPAID_INTERVAL
        cache.ensure_prepaid()
        self.assertEqual(mock_prepaid.call_count, 2)

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', side_effect=PrepaidCreditsUnavailable())
    def test_failed_read_on_opening_keeps_last_balance(self, mock_prepaid):
        """Opening the popup during a 429 on the balance endpoint still shows the balance read before."""
        cache = _cache_with_extra_usage()
        cache._prepaid = _PREPAID_BALANCE
        cache._prepaid_token = 'tok'

        cache.ensure_prepaid()

        mock_prepaid.assert_called_once()
        self.assertEqual(cache.prepaid, _PREPAID_BALANCE)
        self.assertIsNotNone(cache._prepaid_read_at)

    @patch('usage_monitor_for_claude.cache.time')
    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    def test_backward_clock_jump_reads_again(self, mock_prepaid, mock_time):
        """A read timestamp in the future after a clock jump does not block the next read."""
        cache = _cache_with_extra_usage()
        cache._prepaid_read_at = 5000.0
        mock_time.time.return_value = 1000.0

        cache.ensure_prepaid()

        mock_prepaid.assert_called_once()
        self.assertEqual(cache._prepaid_read_at, 1000.0)

    @patch('usage_monitor_for_claude.cache.time')
    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    def test_skipped_during_rate_limit_backoff(self, mock_prepaid, mock_time):
        """No balance request is sent against an endpoint that answered 429."""
        cache = _cache_with_extra_usage()
        cache._prepaid = _PREPAID_BALANCE
        mock_time.time.return_value = 1000.0
        cache._rate_limit_until = 1500.0

        cache.ensure_prepaid()

        mock_prepaid.assert_not_called()
        self.assertEqual(cache.prepaid, _PREPAID_BALANCE)
        self.assertIsNone(cache._prepaid_read_at)

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    def test_without_extra_usage_makes_no_request(self, mock_prepaid):
        """Without usage data or with extra usage disabled, no request is made and the next read stays due."""
        for usage in ({}, _SUCCESS_DATA, {**_SUCCESS_DATA, 'extra_usage': {'is_enabled': False}}):
            with self.subTest(usage=usage):
                cache = _cache_with_extra_usage()
                cache._usage = usage

                cache.ensure_prepaid()

                mock_prepaid.assert_not_called()
                self.assertIsNone(cache.prepaid)
                self.assertIsNone(cache._prepaid_read_at)

    @patch('usage_monitor_for_claude.cache.fetch_prepaid_credits', return_value=_PREPAID_BALANCE)
    def test_waits_for_update_in_flight(self, mock_prepaid):
        """A balance read by the update holding the lock is not read a second time."""
        cache = _cache_with_extra_usage()
        cache._lock.acquire()
        opener = threading.Thread(target=cache.ensure_prepaid)
        opener.start()
        opener.join(0.1)
        cache._prepaid_read_at = time.time()
        cache._lock.release()
        opener.join(5)

        self.assertFalse(opener.is_alive())
        mock_prepaid.assert_not_called()


# ---------------------------------------------------------------------------
# ensure_profile token-change re-fetch
# ---------------------------------------------------------------------------

class TestEnsureProfileTokenChange(unittest.TestCase):
    """Tests for ensure_profile() re-fetching when the access token changes."""

    @patch('usage_monitor_for_claude.cache.fetch_profile', return_value={'account': {'uuid': 'uuid-1'}})
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='token-a')
    def test_initial_fetch(self, _mock_token, mock_profile):
        """ensure_profile() fetches profile on first call."""
        cache = _make_cache()
        cache.ensure_profile()
        mock_profile.assert_called_once()
        self.assertEqual(cache.profile, {'account': {'uuid': 'uuid-1'}})

    @patch('usage_monitor_for_claude.cache.fetch_profile', return_value={'account': {'uuid': 'uuid-1'}})
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='token-a')
    def test_no_refetch_when_token_unchanged(self, _mock_token, mock_profile):
        """ensure_profile() does not re-fetch when profile is loaded and token unchanged."""
        cache = _make_cache()
        cache.ensure_profile()
        mock_profile.reset_mock()

        cache.ensure_profile()

        mock_profile.assert_not_called()

    @patch('usage_monitor_for_claude.cache.fetch_profile')
    @patch('usage_monitor_for_claude.cache.read_access_token')
    def test_refetch_when_token_changes(self, mock_token, mock_profile):
        """ensure_profile() re-fetches profile when the access token has changed."""
        mock_token.return_value = 'token-a'
        mock_profile.return_value = {'account': {'uuid': 'uuid-1'}}
        cache = _make_cache()
        cache.ensure_profile()

        mock_token.return_value = 'token-b'
        mock_profile.return_value = {'account': {'uuid': 'uuid-2'}}
        cache.ensure_profile()

        self.assertEqual(mock_profile.call_count, 2)
        self.assertEqual(cache.profile, {'account': {'uuid': 'uuid-2'}})

    @patch('usage_monitor_for_claude.cache.fetch_profile')
    @patch('usage_monitor_for_claude.cache.read_access_token')
    def test_profile_token_updated_after_refetch(self, mock_token, mock_profile):
        """After re-fetching, the new token is stored so subsequent calls are skipped."""
        mock_token.return_value = 'token-a'
        mock_profile.return_value = {'account': {'uuid': 'uuid-1'}}
        cache = _make_cache()
        cache.ensure_profile()

        mock_token.return_value = 'token-b'
        mock_profile.return_value = {'account': {'uuid': 'uuid-2'}}
        cache.ensure_profile()
        mock_profile.reset_mock()

        # Third call: same token-b, should not re-fetch
        cache.ensure_profile()
        mock_profile.assert_not_called()


# ---------------------------------------------------------------------------
# reset_offsets
# ---------------------------------------------------------------------------

class TestResetOffsets(unittest.TestCase):
    """Seconds until each quota reset, shared by the poll loop and the manual refresh."""

    _NOW = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)

    def test_future_and_past_resets(self) -> None:
        """Every quota with a reset time yields one offset, negative once it has passed."""
        usage = {
            'five_hour': {'utilization': 50.0, 'resets_at': '2025-01-15T12:30:00+00:00'},
            'seven_day': {'utilization': 30.0, 'resets_at': '2025-01-15T11:00:00+00:00'},
        }
        self.assertEqual(sorted(reset_offsets(usage, self._NOW)), [-3600.0, 1800.0])

    def test_other_offsets_are_converted(self) -> None:
        """A reset time in another UTC offset is compared as the same instant."""
        usage = {'five_hour': {'utilization': 50.0, 'resets_at': '2025-01-15T14:00:00+02:00'}}
        self.assertEqual(reset_offsets(usage, self._NOW), [0.0])

    def test_unusable_entries_are_skipped(self) -> None:
        """Entries of other shapes, null, malformed and timezone-naive timestamps never raise."""
        usage = {
            'extra_usage': {'is_enabled': True},
            'limits': [{'resets_at': '2025-01-15T12:30:00+00:00'}],
            'null_quota': None,
            'no_window': {'utilization': 0.0, 'resets_at': None},
            'empty': {'utilization': 0.0, 'resets_at': ''},
            'malformed': {'utilization': 0.0, 'resets_at': 'not-a-date'},
            'number': {'utilization': 0.0, 'resets_at': 1060},
            'naive': {'utilization': 0.0, 'resets_at': '2025-01-15T12:30:00'},
        }
        self.assertEqual(reset_offsets(usage, self._NOW), [])

    def test_empty_usage(self) -> None:
        self.assertEqual(reset_offsets({}, self._NOW), [])


# ---------------------------------------------------------------------------
# Manual refresh
# ---------------------------------------------------------------------------

class _SignedInTestCase(unittest.TestCase):
    """Base for manual refresh tests: the credentials hold a token, so every fetch is sent."""

    def setUp(self) -> None:
        token_patcher = patch('usage_monitor_for_claude.cache.read_access_token', return_value='token-abc')
        token_patcher.start()
        self.addCleanup(token_patcher.stop)


class TestManualRefreshAfterSignIn(unittest.TestCase):
    """A lookup without a token sends nothing, so it holds back no manual refresh."""

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage')
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value=None)
    def test_click_right_after_sign_in_is_sent(self, mock_token, mock_fetch, mock_time, mock_monotonic) -> None:
        """An automatic poll without a token, then a sign-in: the next click fetches at once."""
        cache = _make_cache()
        mock_fetch.return_value = {'error': 'no token'}
        cache.update()
        self.assertEqual(cache.last_error, 'no token')

        mock_token.return_value = 'token-new'
        mock_fetch.return_value = _SUCCESS_DATA
        mock_time.return_value = 1001.0
        mock_monotonic.return_value = 501.0

        self.assertEqual(cache.update(manual=True).data, _SUCCESS_DATA)
        self.assertEqual(mock_fetch.call_count, 2)

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value={'error': 'no token'})
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value=None)
    def test_lookup_without_token_sets_no_cooldown(self, _mock_token, _mock_fetch, _mock_time, _mock_monotonic) -> None:
        """Neither an automatic nor a manual lookup without a token makes the button wait."""
        for manual in (False, True):
            with self.subTest(manual=manual):
                cache = _make_cache()
                cache.update(manual=manual)
                self.assertIsNone(cache.snapshot.manual_refresh_reason)
                self.assertIsNone(cache.snapshot.manual_refresh_retry_at)

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_ERROR_DATA)
    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='token-abc')
    def test_failed_send_still_sets_the_floor(self, _mock_token, mock_fetch, mock_time, mock_monotonic) -> None:
        """A request that was sent and failed keeps the 15-second floor."""
        cache = _make_cache()
        cache.update()

        mock_time.return_value = 1010.0
        mock_monotonic.return_value = 510.0
        self.assertIsNone(cache.update(manual=True).data)
        mock_fetch.assert_called_once()
        self.assertEqual(cache.snapshot.manual_refresh_reason, 'cooldown')


class TestManualRefreshBackoff(_SignedInTestCase):
    """Manual refresh observes the completion floor, send budget, and existing guards."""

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_cooldown_bypass_and_automatic_floor(self, mock_fetch, mock_time, mock_monotonic) -> None:
        """A first manual request bypasses POLL_FAST after 15 seconds; automatic polling retains it."""
        cache = _make_cache()
        cache.update()

        mock_time.return_value = 1015.0
        mock_monotonic.return_value = 515.0
        self.assertIsNone(cache.update().data)
        self.assertEqual(mock_fetch.call_count, 1)

        self.assertEqual(cache.update(manual=True).data, _SUCCESS_DATA)
        self.assertEqual(mock_fetch.call_count, 2)
        self.assertEqual(cache.last_success_time, 1015.0)

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage')
    def test_manual_floor_before_and_at_boundary(self, mock_fetch, mock_time, mock_monotonic) -> None:
        """A successful or failed automatic operation blocks manual sends for exactly 15 seconds."""
        for data in (_SUCCESS_DATA, _ERROR_DATA):
            with self.subTest(data=data):
                cache = _make_cache()
                mock_time.return_value = 1000.0
                mock_monotonic.return_value = 500.0
                mock_fetch.reset_mock()
                mock_fetch.return_value = data
                cache.update()

                mock_time.return_value = 1014.999
                mock_monotonic.return_value = 514.999
                self.assertIsNone(cache.update(manual=True).data)
                mock_fetch.assert_called_once()
                self.assertEqual(cache.snapshot.manual_refresh_reason, 'cooldown')
                self.assertEqual(cache.snapshot.manual_refresh_retry_at, 1015.0)

                mock_time.return_value = 1015.0
                mock_monotonic.return_value = 515.0
                self.assertEqual(cache.update(manual=True).data, data)
                self.assertEqual(mock_fetch.call_count, 2)

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_ERROR_DATA)
    def test_failed_manual_send_consumes_budget_but_blocked_clicks_do_not(self, mock_fetch, mock_time, mock_monotonic) -> None:
        """An actual failed send retains old data and uses the budget; skipped clicks do not extend it."""
        cache = _make_cache()
        cache._usage = _SUCCESS_DATA
        cache._last_success_time = 800.0
        self.assertEqual(cache.update(manual=True).data, _ERROR_DATA)

        for elapsed in (1.0, 15.0, 119.999):
            with self.subTest(elapsed=elapsed):
                mock_time.return_value = 1000.0 + elapsed
                mock_monotonic.return_value = 500.0 + elapsed
                self.assertIsNone(cache.update(manual=True).data)
                mock_fetch.assert_called_once()
                self.assertEqual(cache.snapshot.manual_refresh_reason, 'cooldown')
                self.assertEqual(cache.snapshot.manual_refresh_retry_at, 1120.0)
        self.assertEqual(cache.usage, _SUCCESS_DATA)
        self.assertEqual(cache.last_success_time, 800.0)
        self.assertEqual(cache.last_error, 'server down')
        self.assertEqual(cache.consecutive_errors, 1)
        self.assertFalse(cache.refreshing)

        mock_time.return_value = 1120.0
        mock_monotonic.return_value = 620.0
        self.assertEqual(cache.update(manual=True).data, _ERROR_DATA)
        self.assertEqual(mock_fetch.call_count, 2)

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.read_access_token', side_effect=[None, 'token-abc'])
    @patch('usage_monitor_for_claude.cache.fetch_usage', side_effect=[{'error': 'no token'}, _SUCCESS_DATA])
    def test_signed_out_operation_uses_neither_floor_nor_send_budget(self, mock_fetch, _mock_token, mock_time, mock_monotonic) -> None:
        """Missing credentials send nothing, so the click after signing in is sent at once."""
        cache = _make_cache()

        self.assertIsNotNone(cache.update(manual=True).data)
        self.assertIsNotNone(cache.last_error)

        mock_time.return_value = 1001.0
        mock_monotonic.return_value = 501.0
        self.assertEqual(cache.update(manual=True).data, _SUCCESS_DATA)
        self.assertEqual(mock_fetch.call_count, 2)

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage')
    def test_floor_starts_when_slow_attempt_completes(self, mock_fetch, mock_time, mock_monotonic) -> None:
        """Time spent fetching does not consume the interval before another manual attempt."""
        cache = _make_cache()

        def complete_slow_fetch():
            mock_time.return_value = 1020.0
            mock_monotonic.return_value = 520.0
            return _SUCCESS_DATA

        mock_fetch.side_effect = complete_slow_fetch
        cache.update()
        mock_fetch.side_effect = None
        mock_fetch.return_value = _SUCCESS_DATA

        mock_time.return_value = 1034.999
        mock_monotonic.return_value = 534.999
        self.assertIsNone(cache.update(manual=True).data)
        self.assertEqual(mock_fetch.call_count, 1)

        mock_time.return_value = 1035.0
        mock_monotonic.return_value = 535.0
        self.assertEqual(cache.update(manual=True).data, _SUCCESS_DATA)
        self.assertEqual(mock_fetch.call_count, 2)

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage')
    def test_slow_manual_send_uses_start_for_budget_and_longer_gate_for_retry(self, mock_fetch, mock_time, mock_monotonic) -> None:
        """The budget counts from send start; a later completion deadline still controls eligibility."""
        for duration, retry_at in ((20.0, 1120.0), (110.0, 1125.0)):
            with self.subTest(duration=duration):
                cache = _make_cache()
                mock_time.return_value = 1000.0
                mock_monotonic.return_value = 500.0
                mock_fetch.reset_mock()

                def complete_slow_fetch():
                    mock_time.return_value = 1000.0 + duration
                    mock_monotonic.return_value = 500.0 + duration
                    return _SUCCESS_DATA

                mock_fetch.side_effect = complete_slow_fetch
                self.assertEqual(cache.update(manual=True).data, _SUCCESS_DATA)
                mock_fetch.side_effect = None
                mock_fetch.return_value = _SUCCESS_DATA

                mock_time.return_value = retry_at - 0.001
                mock_monotonic.return_value = retry_at - 500.001
                self.assertIsNone(cache.update(manual=True).data)
                mock_fetch.assert_called_once()
                self.assertEqual(cache.snapshot.manual_refresh_reason, 'cooldown')
                self.assertEqual(cache.snapshot.manual_refresh_retry_at, retry_at)

                mock_time.return_value = retry_at
                mock_monotonic.return_value = retry_at - 500.0
                self.assertEqual(cache.update(manual=True).data, _SUCCESS_DATA)
                self.assertEqual(mock_fetch.call_count, 2)

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_ERROR_DATA)
    def test_manual_floor_does_not_change_automatic_error_polling(self, mock_fetch, mock_time, mock_monotonic) -> None:
        """The manual-only floor does not impose a new cooldown on automatic error retries."""
        cache = _make_cache()
        cache.update(manual=True)
        mock_time.return_value = 1001.0
        mock_monotonic.return_value = 501.0

        self.assertEqual(cache.update().data, _ERROR_DATA)

        self.assertEqual(mock_fetch.call_count, 2)

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage')
    def test_manual_preserves_rate_limit_backoff(self, mock_fetch, mock_time, mock_monotonic) -> None:
        """Refresh neither bypasses nor extends a server-provided Retry-After window."""
        cache = _make_cache()
        cache._usage = _SUCCESS_DATA
        mock_fetch.return_value = {'error': 'HTTP 429', 'rate_limited': True, 'retry_after': 300}
        cache.update()
        backoff_until = cache._rate_limit_until
        mock_time.return_value = backoff_until - 1.0
        mock_monotonic.return_value = backoff_until - 501.0

        self.assertIsNone(cache.update(manual=True).data)

        self.assertEqual(mock_fetch.call_count, 1)
        self.assertEqual(cache._rate_limit_until, backoff_until)
        self.assertEqual(cache.snapshot.manual_refresh_reason, 'backoff')
        self.assertEqual(cache.snapshot.manual_refresh_retry_at, backoff_until)
        self.assertEqual(cache.usage, _SUCCESS_DATA)
        self.assertIsNone(cache.last_success_time)

        mock_time.return_value = backoff_until
        mock_monotonic.return_value = backoff_until - 500.0
        mock_fetch.side_effect = None
        mock_fetch.return_value = _SUCCESS_DATA
        self.assertEqual(cache.update(manual=True).data, _SUCCESS_DATA)
        self.assertEqual(mock_fetch.call_count, 2)

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_force_bypasses_manual_floor_backoff_and_reset(self, mock_fetch, mock_time, mock_monotonic) -> None:
        """A confirmed account switch keeps force semantics even with all manual guards active."""
        cache = _make_cache()
        cache.update(manual=True)
        mock_time.return_value = 1001.0
        mock_monotonic.return_value = 501.0
        cache._usage = {'five_hour': {'utilization': 100.0, 'resets_at': datetime.fromtimestamp(1060, timezone.utc).isoformat()}}
        cache._rate_limit_until = 1300.0

        self.assertEqual(cache.update(force=True, manual=True).data, _SUCCESS_DATA)

        self.assertEqual(mock_fetch.call_count, 2)
        mock_time.return_value = 1120.0
        mock_monotonic.return_value = 620.0
        self.assertEqual(cache.update(manual=True).data, _SUCCESS_DATA)
        self.assertEqual(mock_fetch.call_count, 3)

    @patch('usage_monitor_for_claude.cache.read_access_token', return_value='same-token')
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_manual_keeps_unchanged_failed_token_guard(self, mock_fetch, mock_token) -> None:
        """Refresh never retries credentials already confirmed to fail authentication."""
        cache = _make_cache()
        cache._usage = _SUCCESS_DATA
        cache._last_failed_token = 'same-token'

        self.assertIsNone(cache.update(manual=True).data)

        mock_fetch.assert_not_called()
        self.assertEqual(cache.usage, _SUCCESS_DATA)
        self.assertEqual(cache._last_failed_token, 'same-token')

        mock_token.return_value = 'changed-token'
        self.assertEqual(cache.update(manual=True).data, _SUCCESS_DATA)
        mock_fetch.assert_called_once()

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_wall_clock_change_does_not_bypass_manual_floor(self, mock_fetch, mock_time, mock_monotonic) -> None:
        """Clock correction cannot turn a just-completed request into a permitted manual retry."""
        cache = _make_cache()
        cache.update()
        mock_time.return_value = 10000.0
        mock_monotonic.return_value = 501.0

        self.assertIsNone(cache.update(manual=True).data)

        self.assertEqual(mock_fetch.call_count, 1)
        self.assertEqual(cache.snapshot.manual_refresh_reason, 'cooldown')
        self.assertEqual(cache.snapshot.manual_refresh_retry_at, 10014.0)


class TestManualRefreshResetProtection(_SignedInTestCase):
    """Refreshing shortly before a quota reset preserves the scheduled confirming poll."""

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_reset_deferral_preserves_post_reset_fetch(self, mock_fetch, mock_time, mock_monotonic) -> None:
        """T-60 refresh preserves the T+5 poll and does not consume the manual budget."""
        cache = _make_cache()
        cached = {'five_hour': {'utilization': 100.0, 'resets_at': datetime.fromtimestamp(1060, timezone.utc).isoformat()}}
        cache._usage = cached
        cache._last_success_time = 800.0

        self.assertIsNone(cache.update(manual=True).data)

        mock_fetch.assert_not_called()
        self.assertEqual(cache.usage, cached)
        self.assertEqual(cache.last_success_time, 800.0)
        self.assertEqual(cache.snapshot.manual_refresh_reason, 'reset')
        self.assertEqual(cache.snapshot.manual_refresh_retry_at, 1065.0)
        self.assertFalse(cache.refreshing)

        mock_time.return_value = 1065.0
        mock_monotonic.return_value = 565.0
        self.assertEqual(cache.update().data, _SUCCESS_DATA)
        mock_fetch.assert_called_once()
        self.assertEqual(cache.last_success_time, 1065.0)

        mock_time.return_value = 1080.0
        mock_monotonic.return_value = 580.0
        self.assertEqual(cache.update(manual=True).data, _SUCCESS_DATA)
        self.assertEqual(mock_fetch.call_count, 2)

    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_reset_exactly_poll_fast_away_allows_manual_fetch(self, mock_fetch, _mock_time) -> None:
        """Exactly POLL_FAST before a reset does not enter the protected final window."""
        cache = _make_cache()
        cache._usage = {'five_hour': {'utilization': 90.0, 'resets_at': datetime.fromtimestamp(1120, timezone.utc).isoformat()}}
        cache._last_success_time = 800.0

        self.assertEqual(cache.update(manual=True).data, _SUCCESS_DATA)

        mock_fetch.assert_called_once()

    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_reset_buffer_before_and_at_boundary(self, mock_fetch, _mock_time) -> None:
        """The confirming request waits through the propagation buffer, then runs at T+5."""
        for reset, deferred in ((1000.0, True), (995.001, True), (995.0, False), (994.0, False)):
            with self.subTest(reset=reset):
                mock_fetch.reset_mock()
                cache = _make_cache()
                cache._usage = {'five_hour': {'utilization': 100.0, 'resets_at': datetime.fromtimestamp(reset, timezone.utc).isoformat()}}
                cache._last_success_time = 800.0

                result = cache.update(manual=True)

                if deferred:
                    self.assertIsNone(result.data)
                    mock_fetch.assert_not_called()
                    self.assertEqual(cache.snapshot.manual_refresh_reason, 'reset')
                    self.assertEqual(cache.snapshot.manual_refresh_retry_at, reset + 5.0)
                else:
                    self.assertEqual(result.data, _SUCCESS_DATA)
                    mock_fetch.assert_called_once()

    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_first_fetch_is_not_deferred_by_reset(self, mock_fetch, _mock_time) -> None:
        """A cache without any completed success must be able to fetch initial data."""
        cache = _make_cache()
        cache._usage = {'five_hour': {'utilization': 100.0, 'resets_at': datetime.fromtimestamp(1060, timezone.utc).isoformat()}}

        self.assertEqual(cache.update(manual=True).data, _SUCCESS_DATA)

        mock_fetch.assert_called_once()

    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_unknown_quota_reset_is_protected(self, mock_fetch, _mock_time) -> None:
        """A quota need not be one of the two usual windows for its reset to be protected."""
        cache = _make_cache()
        cache._usage = {'announced_quota': {'utilization': 12.0, 'resets_at': datetime.fromtimestamp(1060, timezone.utc).isoformat()}}
        cache._last_success_time = 800.0

        self.assertIsNone(cache.update(manual=True).data)

        mock_fetch.assert_not_called()
        self.assertEqual(cache.snapshot.manual_refresh_reason, 'reset')

    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage', return_value=_SUCCESS_DATA)
    def test_malformed_and_null_resets_do_not_block_refresh(self, mock_fetch, _mock_time) -> None:
        """Absent, malformed and timezone-naive timestamps are skipped without crashing."""
        invalid = (None, {}, [], 'not-a-quota', {'utilization': 10}, {'utilization': 10, 'resets_at': None},
                   {'utilization': 10, 'resets_at': ''}, {'utilization': 10, 'resets_at': 'invalid'},
                   {'utilization': 10, 'resets_at': 1060}, {'utilization': 10, 'resets_at': '1970-01-01T00:17:40'})
        for entry in invalid:
            with self.subTest(entry=entry):
                mock_fetch.reset_mock()
                cache = _make_cache()
                cache._usage = {'five_hour': entry}
                cache._last_success_time = 800.0

                self.assertEqual(cache.update(manual=True).data, _SUCCESS_DATA)

                mock_fetch.assert_called_once()


class TestManualRefreshCoalescing(_SignedInTestCase):
    """Manual requests wait for existing updates without issuing a second usage request."""

    @patch('usage_monitor_for_claude.cache.time.monotonic', return_value=500.0)
    @patch('usage_monitor_for_claude.cache.time.time', return_value=1000.0)
    @patch('usage_monitor_for_claude.cache.fetch_usage')
    def test_manual_waits_for_automatic_update_success_or_failure(self, mock_fetch, mock_time, mock_monotonic) -> None:
        """Coalescing uses an in-flight automatic result and does not consume the manual budget."""
        for data in (_SUCCESS_DATA, _ERROR_DATA):
            with self.subTest(data=data):
                cache = _make_cache()
                mock_time.return_value = 1000.0
                mock_monotonic.return_value = 500.0
                fetch_started = threading.Event()
                release_fetch = threading.Event()
                manual_started = threading.Event()
                manual_done = threading.Event()
                results = []
                errors = []

                def blocking_fetch():
                    fetch_started.set()
                    if not release_fetch.wait(5):
                        raise TimeoutError('test did not release automatic fetch')
                    return data

                def automatic_update():
                    try:
                        cache.update()
                    except Exception as error:
                        errors.append(error)

                def manual_update():
                    manual_started.set()
                    try:
                        results.append(cache.update(manual=True))
                    except Exception as error:
                        errors.append(error)
                    finally:
                        manual_done.set()

                mock_fetch.reset_mock()
                mock_fetch.side_effect = blocking_fetch
                automatic = threading.Thread(target=automatic_update)
                manual = threading.Thread(target=manual_update)
                automatic.start()
                try:
                    self.assertTrue(fetch_started.wait(5))
                    manual.start()
                    self.assertTrue(manual_started.wait(5))
                    self.assertFalse(manual_done.wait(0.1))
                    self.assertTrue(cache.refreshing)
                finally:
                    release_fetch.set()
                    automatic.join(5)
                    if manual.ident is not None:
                        manual.join(5)

                self.assertFalse(automatic.is_alive())
                self.assertFalse(manual.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(len(results), 1)
                self.assertIsNone(results[0].data)
                mock_fetch.assert_called_once()
                self.assertFalse(cache.refreshing)
                self.assertEqual(cache.last_error, data.get('error'))

                mock_fetch.side_effect = None
                mock_fetch.return_value = _SUCCESS_DATA
                mock_time.return_value = 1015.0
                mock_monotonic.return_value = 515.0
                self.assertEqual(cache.update(manual=True).data, _SUCCESS_DATA)
                self.assertEqual(mock_fetch.call_count, 2)

    @patch('usage_monitor_for_claude.cache.fetch_usage')
    def test_automatic_call_stays_nonblocking_during_manual_update(self, mock_fetch) -> None:
        """Background polling still skips a busy cache instead of joining the manual request."""
        cache = _make_cache()
        fetch_started = threading.Event()
        release_fetch = threading.Event()
        errors = []

        def blocking_fetch():
            fetch_started.set()
            if not release_fetch.wait(5):
                raise TimeoutError('test did not release manual fetch')
            return _SUCCESS_DATA

        def manual_update():
            try:
                cache.update(manual=True)
            except Exception as error:
                errors.append(error)

        mock_fetch.side_effect = blocking_fetch
        manual = threading.Thread(target=manual_update)
        manual.start()
        try:
            self.assertTrue(fetch_started.wait(5))
            self.assertIsNone(cache.update().data)
            self.assertTrue(cache.refreshing)
        finally:
            release_fetch.set()
            manual.join(5)

        self.assertFalse(manual.is_alive())
        self.assertEqual(errors, [])
        mock_fetch.assert_called_once()


if __name__ == '__main__':
    unittest.main()
