"""Offline tests for Teams webhook delivery."""

import argparse
import importlib
import io
import sys
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import patch

from requests.exceptions import HTTPError, SSLError, Timeout

from ppnotify.teams import Teams

WEBHOOK_URL = 'https://teams.example.test/webhook/private-token'


def response(status_code, headers=None, text=''):
    """Creates a minimal response object for an offline webhook test."""
    return type('Response', (), {
        'status_code': status_code,
        'headers': headers or {},
        'text': text,
    })()


class TeamsRetryTests(unittest.TestCase):
    """Checks retry selection, timing and URL redaction."""

    @patch('ppnotify.teams.requests.post')
    def test_success_returns_response_without_retry(self, post):
        """Checks successful posts return their response without retrying."""
        success = response(200)
        post.return_value = success

        result = Teams._post_with_retry(WEBHOOK_URL, {'text': 'message'})

        self.assertIs(result, success)
        post.assert_called_once()

    @patch('ppnotify.teams.time.sleep')
    @patch('ppnotify.teams.requests.post')
    def test_client_error_is_not_retried_or_exposed(self, post, sleep):
        """Checks permanent client errors are not retried or exposed."""
        post.return_value = response(400, text=WEBHOOK_URL)

        with self.assertRaises(HTTPError) as raised:
            Teams._post_with_retry(WEBHOOK_URL, {'text': 'message'})

        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()
        self.assertNotIn(WEBHOOK_URL, str(raised.exception))

    @patch('ppnotify.teams.time.sleep')
    @patch('ppnotify.teams.requests.post')
    def test_non_transient_server_error_is_not_retried(self, post, sleep):
        """Checks non-transient server errors are not retried."""
        post.return_value = response(501)

        with self.assertRaises(HTTPError):
            Teams._post_with_retry(WEBHOOK_URL, {'text': 'message'})

        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()

    @patch('ppnotify.teams.random.uniform', return_value=0)
    @patch('ppnotify.teams.time.sleep')
    @patch('ppnotify.teams.requests.post')
    def test_server_error_retries_then_succeeds(self, post, sleep, _uniform):
        """Checks transient server errors retry and can then succeed."""
        success = response(200)
        post.side_effect = [response(503), success]

        result = Teams._post_with_retry(WEBHOOK_URL, {'text': 'message'})

        self.assertIs(result, success)
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(1.0)

    @patch('ppnotify.teams.time.sleep')
    @patch('ppnotify.teams.requests.post')
    def test_rate_limit_honours_retry_after(self, post, sleep):
        """Checks a numeric Retry-After value controls the wait."""
        success = response(200)
        post.side_effect = [response(429, {'Retry-After': '3'}), success]

        Teams._post_with_retry(WEBHOOK_URL, {'text': 'message'})

        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(3.0)

    @patch('ppnotify.teams.time.sleep')
    @patch('ppnotify.teams.requests.post')
    def test_retry_after_over_per_wait_limit_stops_without_sleep(self, post, sleep):
        """Checks an excessive Retry-After value stops retries without sleeping."""
        post.return_value = response(429, {'Retry-After': '3600'})

        with self.assertRaises(RuntimeError):
            Teams._post_with_retry(WEBHOOK_URL, {'text': 'message'})

        post.assert_called_once()
        sleep.assert_not_called()

    @patch('ppnotify.teams.MAX_TOTAL_RETRY_DELAY_SECONDS', 5.0)
    @patch('ppnotify.teams.time.sleep')
    @patch('ppnotify.teams.requests.post')
    def test_retry_waits_stop_at_total_budget(self, post, sleep):
        """Checks cumulative retry waits stop at the configured budget."""
        post.side_effect = [
            response(429, {'Retry-After': '3'}),
            response(429, {'Retry-After': '3'}),
        ]

        with self.assertRaises(RuntimeError):
            Teams._post_with_retry(WEBHOOK_URL, {'text': 'message'})

        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(3.0)

    def test_retry_after_accepts_http_date(self):
        """Checks an HTTP-date Retry-After value is parsed."""
        retry_at = datetime.now(timezone.utc) + timedelta(seconds=30)
        retry_after = format_datetime(retry_at, usegmt=True)

        delay = Teams._retry_after_seconds(retry_after)

        self.assertGreater(delay, 0)
        self.assertLessEqual(delay, 30)

    @patch('ppnotify.teams.random.uniform', return_value=0)
    @patch('ppnotify.teams.time.sleep')
    @patch('ppnotify.teams.requests.post')
    def test_timeout_retries_and_redacts_webhook_url(self, post, sleep, _uniform):
        """Checks transient timeouts retry and redact the webhook URL."""
        post.side_effect = Timeout(f'Connection timed out for {WEBHOOK_URL}')

        with self.assertRaises(Timeout) as raised:
            Teams._post_with_retry(WEBHOOK_URL, {'text': 'message'})

        self.assertEqual(post.call_count, 5)
        self.assertEqual(sleep.call_count, 4)
        self.assertNotIn(WEBHOOK_URL, str(raised.exception))
        self.assertIn('[redacted webhook URL]', str(raised.exception))

    @patch('ppnotify.teams.time.sleep')
    @patch('ppnotify.teams.requests.post')
    def test_ssl_error_is_not_retried_and_redacts_webhook_url(self, post, sleep):
        """Checks SSL errors are not retried and redact the webhook URL."""
        post.side_effect = SSLError(f'Certificate validation failed for {WEBHOOK_URL}')

        with self.assertRaises(SSLError) as raised:
            Teams._post_with_retry(WEBHOOK_URL, {'text': 'message'})

        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()
        self.assertNotIn(WEBHOOK_URL, str(raised.exception))

    @patch('ppnotify.teams.Config')
    def test_configured_webhook_url_is_not_logged(self, config):
        """Checks configured webhook URLs are omitted from debug logs."""
        config.return_value.get.return_value = WEBHOOK_URL

        with self.assertLogs('ppnotify.teams', level='DEBUG') as captured:
            Teams('alerts')

        self.assertNotIn(WEBHOOK_URL, '\n'.join(captured.output))

    @patch('ppnotify.teams.Config')
    def test_config_error_redacts_webhook_url(self, config):
        """Checks configuration errors redact webhook URLs in logs and text."""
        config.return_value.get.side_effect = RuntimeError(f'Invalid config: {WEBHOOK_URL}')

        with self.assertLogs('ppnotify.teams', level='DEBUG') as captured:
            with self.assertRaises(RuntimeError) as raised:
                Teams('alerts')

        self.assertNotIn(WEBHOOK_URL, str(raised.exception))
        self.assertNotIn(WEBHOOK_URL, '\n'.join(captured.output))


class TeamsCliContractTests(unittest.TestCase):
    """Checks CLI delivery failures preserve its successful exit status."""

    def test_failed_send_keeps_cli_exit_status_zero(self):
        """Checks failed sends continue to exit with status zero."""
        with patch.object(sys, 'argv', ['ppnotify', '--to', 'alerts']):
            cli = importlib.import_module('ppnotify.main')
        args = argparse.Namespace(
            sender='test sender',
            method='teams',
            recipients=[WEBHOOK_URL],
            subject='',
            code=False,
        )

        with patch.object(cli, 'args', args), patch('sys.stdin', io.StringIO('message\n')):
            with patch('ppnotify.teams.Teams') as teams, patch.object(cli.log, 'debug') as debug:
                teams.return_value.send.side_effect = RuntimeError('HTTP 400 response')
                with self.assertRaises(SystemExit) as raised:
                    cli.main()

        self.assertEqual(raised.exception.code, 0)
        self.assertNotIn(WEBHOOK_URL, str(debug.call_args_list))


if __name__ == '__main__':
    unittest.main()
