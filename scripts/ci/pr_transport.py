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


class Response(NamedTuple):
    status: int
    data: object


class _ConnectionFailure(RuntimeError):
    """gh reported a network failure without an HTTP answer."""


def _transient(status):
    return status == 429 or 500 <= status <= 599


def retry(send):
    """Allow two retries. The caller can reconcile a write before replaying it."""
    attempt = 0
    while True:
        try:
            response = send(attempt)
        except _ConnectionFailure:
            if attempt == 2:
                raise
        else:
            if not _transient(response.status) or attempt == 2:
                return response
        attempt += 1
        time.sleep(attempt)


def exchange(arguments):
    """Read one response, preserving HTTP status even for a proxy error page."""
    try:
        completed = subprocess.run(arguments, capture_output=True, check=False)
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
            raise _ConnectionFailure(message)
        raise RuntimeError(message)
    status = int(match.group(1))
    try:
        return Response(status, _body(lines))
    except RuntimeError:
        if _transient(status):
            return Response(status, None)
        raise


def _body(lines):
    try:
        separator = lines.index('')
    except ValueError as error:
        raise RuntimeError('could not read gh response headers') from error
    headers = {}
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
