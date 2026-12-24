"""Run GitHub CLI requests and retry temporary transport or service failures."""
import json
import re
import subprocess
import time
from http import HTTPStatus
from typing import NamedTuple

_STATUS_LINE = re.compile(r'^HTTP/\S+ ([0-9]{3})(?: |$)')
_REFUSALS = '|'.join(
    status.phrase for status in HTTPStatus if status == 429 or status >= 500)
_CONNECTION = re.compile(
    r'error connecting to |connection (?:refused|reset)|timed out|\btimeout\b|'
    r'no such host|temporary failure in name resolution|context deadline exceeded|'
    r'dial tcp: lookup |could not resolve host|\b(?:wsarecv|wsasend|connectex): |'
    r'\bunexpected EOF\b|(?:^|: )EOF\s*$|\bGOAWAY\b|broken pipe|'
    # Go reports a proxy's refused CONNECT by its reason phrase alone.
    rf': (?:{_REFUSALS}|Gateway Time-out|Service Temporarily Unavailable)\s*$',
    re.I | re.M)


# Seconds; together they fit the five-minute job in README.md.
RUN_WINDOW = 240
RETRY_WINDOW = 120
CALL_TIMEOUT = 60
REPEAT_TIMEOUT = 10  # GitHub ends a request after this long


class Response(NamedTuple):
    status: int
    data: object


class _Retryable(RuntimeError):
    """A failure to retry after `wait` seconds, None when GitHub names none."""

    def __init__(self, message, wait: int | None = 0):
        super().__init__(message)
        self.wait = wait


def _transient(status):
    return 500 <= status <= 599


class Retry:
    """Allow each call two retries, and the run one window for them and one end.

    The caller can reconcile a write before replaying it.
    """

    def __init__(self):
        self.left: float = RETRY_WINDOW
        self.end = time.monotonic() + RUN_WINDOW
        self.deadline = self.end

    def __call__(self, send):
        nested = self.deadline < self.end
        try:
            return self._repeat(send)
        finally:
            if not nested and self.deadline < self.end:
                self.left = self.deadline - time.monotonic()
                self.deadline = self.end

    def call_timeout(self):
        now = time.monotonic()
        if now > self.end:
            raise RuntimeError(f'the run took longer than {RUN_WINDOW} s')
        return min(CALL_TIMEOUT, max(REPEAT_TIMEOUT, self.deadline - now))

    def _repeat(self, send):
        attempt = 0
        while True:
            # A failed attempt counts as retrying, with any retries inside it.
            limit = time.monotonic() + self.left
            attempt += 1
            try:
                response = send(attempt - 1)
            except _Retryable as error:
                # GitHub's rule for an unnamed wait: a minute, then longer.
                asked = 60 * attempt if error.wait is None else error.wait
                if not self._pause(limit, attempt, asked):
                    raise
            else:
                if not _transient(response.status) or not self._pause(limit, attempt):
                    return response

    def _pause(self, limit, attempt, asked=0):
        """Sleep before the next attempt; False when none is left."""
        self.deadline = min(self.deadline, limit)
        wait = max(attempt, asked)
        if attempt == 3 or time.monotonic() + wait > self.deadline:
            return False
        time.sleep(wait)
        return True


def exchange(arguments, timeout):
    """Read one response, preserving HTTP status even for a proxy error page."""
    try:
        completed = subprocess.run(
            arguments, capture_output=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise _Retryable(f'gh did not finish within {timeout:.0f} s') from error
    except OSError as error:
        raise RuntimeError(f'could not run gh: {error}') from error
    # Decode here: Windows text-mode pipe readers can lose decoding exceptions.
    try:
        lines = completed.stdout.decode('utf-8').splitlines()
        stderr = completed.stderr.decode('utf-8')
    except UnicodeError as error:
        raise RuntimeError('could not decode gh response as UTF-8') from error
    match = _STATUS_LINE.match(lines[0]) if lines else None
    if match is None:
        detail = ' '.join(stderr.split()) or 'no HTTP status in output'
        message = f'could not read gh response: {detail}'
        if completed.returncode and _CONNECTION.search(stderr):
            raise _Retryable(message)
        raise RuntimeError(message)
    status = int(match.group(1))
    headers, data, unreadable = {}, None, None
    try:
        data = None if status == 204 else _body(lines, headers)
    except RuntimeError as error:
        unreadable = error
    _refuse_rate_limit(status, headers, data, arguments[5])
    if unreadable and not _transient(status):
        raise unreadable
    return Response(status, data)


def _refuse_rate_limit(status, headers, data, endpoint):
    said = data.get('message') if isinstance(data, dict) else None
    said = ' '.join(said.split()) if isinstance(said, str) else ''
    after = headers.get('retry-after', '')
    spent = headers.get('x-ratelimit-remaining') == '0'
    if status != 429 and not (
            status == 403 and (after or spent or 'rate limit' in said.lower())):
        return
    reset = headers.get('x-ratelimit-reset', '')
    wait = None
    if after.isdecimal():
        wait = int(after)
    elif spent and reset.isdecimal():
        wait = max(0, int(reset) - int(time.time()) + 1)
    asked = 'gives no wait' if wait is None else f'asks for a wait of {wait} s'
    raise _Retryable(
        f'GitHub returned {status} for {endpoint}: '
        f'{said[:300] or "rate limited"}; GitHub {asked}', wait)


def _body(lines, headers):
    try:
        separator = lines.index('')
    except ValueError as error:
        raise RuntimeError('could not read gh response headers') from error
    for line in lines[1:separator]:
        name, found, value = line.partition(':')
        if found:
            key = name.lower()
            if key == 'content-type' and key in headers:
                raise RuntimeError(
                    'duplicate gh response header: content-type')
            headers[key] = value.strip()
    body = '\n'.join(lines[separator + 1:])
    media_type = headers.get('content-type', '').partition(';')[0].lower()
    if media_type == 'text/html':
        data = body
    elif media_type == 'application/json' or media_type.endswith('+json'):
        try:
            data = json.loads(body) if body else None
        except json.JSONDecodeError as error:
            raise RuntimeError(
                'could not parse gh response body') from error
    else:
        detail = media_type or 'missing'
        raise RuntimeError(
            f'unsupported gh response media type: {detail}')
    return data
