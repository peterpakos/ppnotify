"""This module implements sending MS Teams messages.

Copyright (c) 2019-2026 Peter Pakos. All rights reserved.

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""

import logging
import math
import random
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests
from ppconfig import Config
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError, RequestException, SSLError, Timeout

log = logging.getLogger(__name__)

MAX_RETRY_DELAY_SECONDS = 10.0
MAX_TOTAL_RETRY_DELAY_SECONDS = 30.0


class Teams:
    """Sends Adaptive Card notifications to Microsoft Teams."""

    def __init__(self, channel):
        """Initialises Teams using the configured channel and webhook."""
        self._team_id = None
        self._channel_id = None

        try:
            self._config = Config('ppnotify')
            channel_config = self._config.get(channel, section='teams')

            if channel_config.startswith('https://'):
                self._webhook_url = channel_config
                log.debug('Using dedicated webhook URL')
            else:
                self._webhook_url = self._config.get('webhook_url', section='teams')
                parts = channel_config.split(',')
                if len(parts) != 2:
                    raise ValueError(f'Invalid channel config format: {channel_config!r}')
                self._team_id, self._channel_id = parts
                log.debug('Using default webhook URL, team ID and channel ID')
        except Exception as e:
            safe_message = Teams._redact_url_in_text(str(e))
            e.args = (safe_message,)
            log.debug('Failed to initialise Teams configuration: %s', safe_message)
            raise
        else:
            channel_name = (
                '[redacted webhook URL]'
                if channel.lower().startswith(('http://', 'https://'))
                else channel
            )
            log.debug(f'Successfully initialized Teams configuration for channel: {channel_name}')

    @staticmethod
    def _post_with_retry(url, payload, headers=None, max_attempts=5, base_delay=1.0, timeout=5.0):
        headers = headers or {'Content-Type': 'application/json'}
        last_exception = None
        total_retry_delay = 0.0

        for attempt in range(1, max_attempts + 1):
            try:
                response = requests.post(url, json=payload, headers=headers, timeout=timeout)

                if 200 <= response.status_code < 300:
                    log.debug(f'POST successful on attempt #{attempt}: {response.status_code}')
                    return response

                if response.status_code in (408, 429, 500, 502, 503, 504):
                    log.debug(f'POST failed on attempt #{attempt}: {response.status_code}')
                    last_exception = RuntimeError(f'Retryable HTTP {response.status_code}')
                    if attempt == max_attempts:
                        raise last_exception

                    retry_after = None
                    if response.status_code == 429:
                        retry_after = Teams._retry_after_seconds(response.headers.get('Retry-After'))
                    delay = retry_after if retry_after is not None else Teams._retry_delay(attempt, base_delay)
                    total_retry_delay = Teams._wait_before_retry(delay, total_retry_delay)
                    if total_retry_delay is None:
                        raise last_exception
                    continue

                raise HTTPError(f'HTTP {response.status_code} response', response=response)

            except RequestException as e:
                last_exception = e
                message = str(e).replace(url, '[redacted webhook URL]')
                e.args = (Teams._redact_url_in_text(message),)
                retryable = isinstance(e, (Timeout, RequestsConnectionError)) and not isinstance(e, SSLError)
                if not retryable or attempt == max_attempts:
                    raise e.with_traceback(None) from None
                total_retry_delay = Teams._wait_before_retry(
                    Teams._retry_delay(attempt, base_delay),
                    total_retry_delay,
                )
                if total_retry_delay is None:
                    raise e.with_traceback(None) from None

        raise RuntimeError('post_with_retry exited unexpectedly') from last_exception

    @staticmethod
    def _wait_before_retry(delay, total_delay):
        if (delay < 0 or not math.isfinite(delay)
                or delay > MAX_RETRY_DELAY_SECONDS
                or total_delay + delay > MAX_TOTAL_RETRY_DELAY_SECONDS):
            log.debug('Retry delay exceeds the bounded retry budget; stopping retries')
            return None

        time.sleep(delay)
        return total_delay + delay

    @staticmethod
    def _redact_url_in_text(text):
        return re.sub(r'https?://\S+', '[redacted webhook URL]', text)

    @staticmethod
    def _retry_delay(attempt, base_delay):
        delay = base_delay * (2 ** (attempt - 1))
        return delay + random.uniform(0, delay * 0.1)

    @staticmethod
    def _retry_after_seconds(value):
        if not value:
            return None

        try:
            delay = float(value)
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(value)
            except (TypeError, ValueError, OverflowError):
                return None
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            delay = (retry_at - datetime.now(timezone.utc)).total_seconds()

        if delay < 0 or not math.isfinite(delay):
            return None
        return delay

    @staticmethod
    def _url_replacer(match):
        url = match.group(0)
        # Check if the URL is already in [URL](URL) format
        # Get the string being processed from match.string
        start = match.start()
        end = match.end()
        before = match.string[max(0, start-1):start]
        after = match.string[end:end+1]
        # If the URL is already inside []() pattern, skip replacement
        if before == '(' and after == ')':
            return url
        return f'[{url}]({url})'

    # Workaround for Teams Adaptive Cards: preserve indentation by
    # prepending a zero-width space and replacing spaces with figure spaces
    @staticmethod
    def _preserve_indentation(line):
        return '\u200B' + line.replace(' ', '\u00A0')

    def send(self, sender, subject, message, code=False):
        """Sends a notification and returns True after a successful post.

        Args:
            sender: The message sender.
            subject: The notification subject.
            message: The notification body.
            code: Whether to format the body as code.

        Returns:
            True when the notification is sent successfully.

        Raises:
            RequestException: If the webhook request fails.
            RuntimeError: If transient HTTP failures exhaust the retry budget.
        """
        body = []

        message = re.sub(r'(?<!]\()https?://[^\s)]+', self._url_replacer, message)
        message = '   \n'.join(self._preserve_indentation(ln) for ln in message.splitlines())

        if sender:
            body.append({
                'type': 'TextBlock',
                'text': sender,
                'weight': 'Lighter',
                'size': 'Small',
                'spacing': 'None',
                'wrap': True,
                'isSubtle': True
            })

        if subject:
            body.append({
                'type': 'TextBlock',
                'text': subject,
                'weight': 'Bolder',
                'size': 'Small',
                'spacing': 'ExtraSmall',
                'wrap': True,
                'separator': True
            })

        if message:
            body.append({
                'type': 'TextBlock',
                'text': message,
                'weight': 'Lighter',
                'size': 'Small',
                'spacing': 'ExtraSmall',
                'wrap': True,
                'fontType': 'Monospace' if code else 'Default'
            })

        payload = {
            '$schema': 'http://adaptivecards.io/schemas/adaptive-card.json',
            'type': 'AdaptiveCard',
            'version': '1.5',
            'msTeams': {
                'width': 'Full'
            },
            'body': body
        }

        if self._team_id and self._channel_id:
            payload['teamId'] = self._team_id
            payload['channelId'] = self._channel_id

        self._post_with_retry(self._webhook_url, payload)

        return True
