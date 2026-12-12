"""GitHub CLI response decoding, transient failures and comment delivery."""
import json
import os
import subprocess
import sys
from unittest import mock

import pytest

from _prgate import (FakeApi, ROOT, _execute, _gate_comment, _gate_module, _pull,
                     _valid_body, _write_gh_stub)


@pytest.fixture(name='api')
def cli_fixture():
    assert (gate := _gate_module()) is not None
    client = gate.GhApi()
    client.gh = 'gh'
    return client


def reply(status, data=None, headers=''):
    if isinstance(status, str):
        return subprocess.CompletedProcess([], 1, b'', status.encode())
    raw = f'HTTP/2 {status}\n{headers}Content-Type: application/json\n\n{json.dumps(data)}'
    return subprocess.CompletedProcess([], int(status >= 400), raw.encode(), b'')


@pytest.mark.parametrize('fault', [
    'error connecting to api.github.com', 'Get "https://api.github.com/x": connection refused',
    'wsarecv: An existing connection was forcibly closed by the remote host.',
    'wsasend: An existing connection was forcibly closed by the remote host.',
    'connectex: A connection attempt failed because the connected party did not properly '
    'respond after a period of time.',
    'connectex: No connection could be made because the target machine actively refused it.',
    'unexpected EOF', 'Get "https://api.github.com/x": EOF', 'EOF\ncheck your network',
    'connect: operation timed out', 'lookup api.github.com: no such host',
    'lookup api.github.com: Temporary failure in name resolution', 'context deadline exceeded',
    'dial tcp: lookup api.github.com: server misbehaving', 'Could not resolve host: api.github.com',
    'dial tcp: i/o timeout', 'read: connection reset by peer', 500, 503, 599,
    'Get "https://api.github.com/x": http2: server sent GOAWAY and closed the connection; '
    'LastStreamID=1, ErrCode=NO_ERROR, debug=""', 'write tcp 10.0.0.1:5->10.0.0.2:443: write: '
    'broken pipe', *(f'Get "https://api.github.com/x": {reason}\n' for reason in (
        'Internal Server Error', 'Bad Gateway', 'Service Unavailable', 'Gateway Timeout',
        'Gateway Time-out', 'Too Many Requests', 'Loop Detected',
        'Service Temporarily Unavailable'))])
def test_retry_same_page(api, fault):
    proxy = subprocess.CompletedProcess([], 1, b'HTTP/2 502\n\nBad Gateway', b'')
    replies = [reply(fault), proxy, reply(200, [7])]
    with mock.patch('subprocess.run', side_effect=replies) as run, mock.patch('time.sleep') as wait:
        assert api.paginate('comments').data == [7]
    assert run.call_args_list == [run.call_args_list[0]] * 3
    assert wait.call_args_list == [mock.call(1), mock.call(2)]


@pytest.mark.parametrize('status', [400, 403, 404, 422, 499, 503])
def test_final_status(api, status):
    with mock.patch('subprocess.run', return_value=reply(status)) as run:
        with mock.patch('time.sleep') as wait:
            assert api.request('POST', 'markdown', {'text': 'x'}).status == status
    assert run.call_count == (1 if status < 500 else 3)
    assert wait.call_count == run.call_count - 1


@pytest.mark.parametrize('exit_code, stderr, attempts', [
    (0, b'timeout', 1), (1, b'timeout', 3), (1, b'notEOF', 1), (1, b'gh: EOF in input', 1),
    (1, b'Get "x": Proxy Authentication Required', 1), (1, b'x: Bad Gateway in input', 1)])
def test_without_status(api, exit_code, stderr, attempts):
    result = subprocess.CompletedProcess([], exit_code, b'', stderr)
    with mock.patch('subprocess.run', return_value=result) as run, mock.patch('time.sleep') as wait:
        with pytest.raises(RuntimeError, match=stderr.decode()):
            api.request('POST', 'markdown', {'text': 'x'})
    assert (run.call_count, wait.call_count) == (attempts, attempts - 1)


def test_comment_write_failure_reported_by_run(api):
    target = 'repos/owner/repo/issues/99/comments'
    assert (gate := _gate_module()) is not None
    limit = gate._BODY_DETAIL_LIMIT
    data = {'message': 'Validation Failed',
            'errors': [{'resource': 'IssueComment', 'field': 'body', 'code': 'invalid'}]}
    refused = f'GitHub returned 422 for {target}: '

    class CommentApi(FakeApi):
        def request(self, method, endpoint, payload=None):
            if (method, endpoint) == ('POST', target):
                return api.request(method, endpoint, payload)
            return super().request(method, endpoint, payload)

    for result, attempts, detail in [
            (reply(422, {'message': 'y' * 500}), 1, refused + 'y' * (limit - 3) + '...'),
            (reply(422, data), 1, refused + 'Validation Failed; '
             '{"code":"invalid","field":"body","resource":"IssueComment"}'),
            *((reply(odd), 1, f'GitHub returned {odd} for {target}') for odd in (101, 307)),
            (reply(500), 3, f'GitHub returned 500 for {target}'),
            (reply('connection reset'), 3, 'could not read gh response: connection reset')]:
        with (mock.patch('subprocess.run', return_value=result) as run,
              mock.patch('time.sleep') as wait):
            code, writes, _, error = _execute(CommentApi(pull=_pull()), _valid_body())
        assert (code, writes, error) == (1, [], f'pr gate failed: {detail}\n')
        assert [c.args[0][4:6] for c in run.call_args_list] == [['POST', target]] * attempts
        assert wait.call_args_list == [mock.call(i) for i in range(1, attempts)]


@pytest.mark.parametrize('status, headers, message, wait', [
    (429, 'Retry-After: 7\n', None, 7), (403, 'Retry-After: 7\n', None, 7),
    (403, 'X-RateLimit-Remaining: 0\nX-RateLimit-Reset: 1030\n', None, 31),
    (429, 'X-RateLimit-Remaining: 0\nX-RateLimit-Reset: 900\n', None, 1),
    (429, 'Retry-After: 7\nX-RateLimit-Remaining: 0\nX-RateLimit-Reset: 1030\n', None, 7),
    (403, 'X-RateLimit-Remaining: 9\nX-RateLimit-Reset: 1030\n',
     'You have exceeded a secondary rate limit.', 60),
    (429, 'Retry-After: soon\n', None, 60), (429, '', None, 60),
    (429, 'Retry-After: 7\nContent-Type: text/plain\n', None, 7)])
def test_rate_limit_wait(api, status, headers, message, wait):
    replies = [reply(status, {'message': message}, headers), reply(200, [7])]
    with (mock.patch('subprocess.run', side_effect=replies), mock.patch('time.sleep') as sleep,
          mock.patch('time.time', return_value=1000.5)):
        assert api.paginate('comments').data == [7]
    sleep.assert_called_once_with(wait)


@pytest.mark.parametrize('headers, waits, detail', [
    ('Retry-After: 1500\n', [], 'API rate limit exceeded; GitHub asks for a wait of 1500 s'),
    ('', [60], 'API rate limit exceeded; GitHub gives no wait')])
def test_unaffordable_rate_limit(api, headers, waits, detail):
    limited = reply(403, {'message': 'API rate\nlimit exceeded'}, headers)
    clock = [1000.0]
    with (mock.patch('subprocess.run', return_value=limited) as run,
          mock.patch('time.monotonic', side_effect=lambda: clock[0]),
          mock.patch('time.sleep', side_effect=lambda wait: clock.append(
              clock.pop() + wait)) as sleep, pytest.raises(RuntimeError) as failure):
        api.request('GET', 'repos/o/r/pulls/7')
    assert str(failure.value) == f'GitHub returned 403 for repos/o/r/pulls/7: {detail}'
    assert run.call_count == len(waits) + 1
    assert sleep.call_args_list == [mock.call(wait) for wait in waits]


@pytest.mark.parametrize('seconds, fails', [(1, True), (10, True), (59, False), (90, True)])
def test_nested_retries_share_one_window(api, seconds, fails):
    assert (gate := _gate_module()) is not None
    clock, reads = [1000.0], []

    def run(arguments, timeout=1000, **_):
        clock[0] += min(seconds, timeout)
        if seconds > timeout:
            raise subprocess.TimeoutExpired(arguments, timeout)
        if arguments[4] != 'GET':
            return reply('connection reset')
        reads.append(arguments[5])
        if fails and len(reads) % 3:
            return reply(500)
        return reply(200, [] if arguments[5].endswith('comments') else {'state': 'open'})

    with (mock.patch('subprocess.run', side_effect=run), pytest.raises(RuntimeError),
          mock.patch('time.monotonic', side_effect=lambda: clock[0]),
          mock.patch('time.sleep', side_effect=lambda wait: clock.append(clock.pop() + wait))):
        gate._write_comment(api, 'o/r', '7', [], 'text')
    assert clock[0] - 1000 <= 130


def test_window_counts_only_retrying_and_covers_writes(api):
    assert (gate := _gate_module()) is not None
    clock, lost = [1000.0], reply('connection reset')
    replies = [lost, reply(200, 1), reply(500), reply(200, 2), lost, lost, reply(200, {
        'state': 'open'}), lost]

    def run(_arguments, **_):
        clock[0] += 22
        return replies.pop(0)

    with (mock.patch('subprocess.run', side_effect=run),
          mock.patch('time.monotonic', side_effect=lambda: clock[0]), mock.patch('time.sleep')):
        assert api.request('GET', 'x').data == 1
        clock[0] += 500
        assert api.request('GET', 'x').data == 2
        with pytest.raises(RuntimeError, match='reset'):
            api.request('GET', 'x')
        with pytest.raises(RuntimeError, match='reset'):
            gate._write_comment(api, 'o/r', '7', [], 'text')
    assert not replies


def test_calls_after_a_long_wait_get_time_to_finish(api):
    assert (gate := _gate_module()) is not None
    clock, limits, opened = [1000.0], [], reply(200, {'state': 'open'})
    replies = [opened, reply(429, None, 'Retry-After: 100\n'), reply(200, []), opened, reply(201)]

    def run(_arguments, timeout, **_):
        clock[0] += 5
        limits.append(timeout)
        return replies.pop(0)

    with (mock.patch('subprocess.run', side_effect=run),
          mock.patch('time.monotonic', side_effect=lambda: clock[0]),
          mock.patch('time.sleep', side_effect=lambda wait: clock.append(clock.pop() + wait))):
        gate._write_comment(api, 'o/r', '7', [], 'text')
    assert limits == [60, 60, 10, 10, 10]


def test_hung_call_is_retried(api):
    hung = subprocess.TimeoutExpired('gh', 60)
    with (mock.patch('subprocess.run', side_effect=[hung, reply(200, 7)]) as run,
          mock.patch('time.sleep') as sleep):
        assert api.request('GET', 'x').data == 7
    assert [call.kwargs['timeout'] for call in run.call_args_list] == [60, 60]
    sleep.assert_called_once_with(1)


@pytest.mark.parametrize('outcome', ['landed', 'unchanged', 'closed', 'changed'])
@pytest.mark.parametrize('existing', [True, False])
def test_lost_comment_reply(api, outcome, existing):
    assert (gate := _gate_module()) is not None
    comment = _gate_comment()
    old = dict(comment, body='old ' + comment['body'])
    initial = old if existing else None
    current = {'landed': comment, 'changed': dict(old, id=9)}.get(outcome, initial)
    saved = [dict(comment, id=8, user={'login': 'alice'})] + ([current] if current else [])
    closed = outcome == 'closed'
    replies = [reply(200, {'state': 'open'}), reply('connection reset by peer'), reply(200, saved),
               reply(200, {'state': 'closed' if closed else 'open'}), reply(201)]
    with mock.patch('subprocess.run', side_effect=replies) as run, mock.patch('time.sleep') as wait:
        args = api, 'o/r', '7', [initial] if initial else [], comment['body']
        if closed:
            pytest.raises(RuntimeError, gate._write_comment, *args).match('state changed')
        else:
            gate._write_comment(*args)
    calls = [call.args[0][4:6] for call in run.call_args_list]
    post = ['POST', 'repos/o/r/issues/7/comments']
    write = ['PATCH', 'repos/o/r/issues/comments/7'] if existing else post
    retry = ['PATCH', 'repos/o/r/issues/comments/9'] if outcome == 'changed' else write
    read = ['GET', 'repos/o/r/pulls/7']
    assert calls == [read, write, ['GET', 'repos/o/r/issues/7/comments']] + (
        [] if outcome == 'landed' else [read] if closed else [read, retry])
    wait.assert_called_once_with(1)


@pytest.mark.parametrize('answer, refused', [
    (subprocess.CompletedProcess([], 0, b'HTTP/2 204 No Content\nServer: x\n\n', b''), False),
    (reply(404, {'message': 'no'}), False), (reply(403, {'message': 'no'}), True)])
def test_lost_delete_reply(api, capsys, answer, refused):
    assert (gate := _gate_module()) is not None
    opened, gone = reply(200, {'state': 'open'}), reply('connection reset')
    replies = [opened, reply(200), opened, gone, opened, answer]
    comments = [_gate_comment(), dict(_gate_comment(), id=8)]
    with mock.patch('subprocess.run', side_effect=replies) as run, mock.patch('time.sleep'):
        gate._write_comment(api, 'o/r', '7', comments, 'text')
    assert capsys.readouterr().err == refused * (
        'pr gate: could not delete a duplicate gate comment: '
        'GitHub returned 403 for repos/o/r/issues/comments/8: no\n')
    assert run.call_args.args[0][4:6] == ['DELETE', 'repos/o/r/issues/comments/8']
    assert run.call_count == 6


def _request_in_c_locale(tmp, payload, checks):
    directory, command = _write_gh_stub(tmp)
    script = directory / 'gh.py' if os.name == 'nt' else command
    script.write_text('#!/usr/bin/env python3\nimport os\nos.write(1, '
                      + repr(payload) + ')\n', encoding='utf-8')
    probe = '''import json, locale, os, sys
from scripts.ci.pr_gate import GhApi
assert sys.flags.utf8_mode == 0
encoding = locale.getencoding()
if os.name != 'nt':
    assert encoding.lower().replace('-', '') not in ('utf8', 'cp65001'), encoding
api = GhApi()
api.gh = sys.argv[1]
''' + checks
    environment = {**os.environ, 'LC_ALL': 'C', 'PYTHONUTF8': '0',
                   'PYTHONCOERCECLOCALE': '0'}
    return subprocess.run([sys.executable, '-c', probe, str(command)], cwd=ROOT,
                          env=environment, capture_output=True, text=True,
                          encoding='utf-8', errors='strict', timeout=30)


def test_utf8_response_decodes_in_a_real_non_utf8_locale(tmp):
    payload = (b'HTTP/2 200 OK\ncontent-type: application/json; charset=utf-8\n\n'
               b'{"title":"caf\xc3\xa9"}\n')
    checks = r'''
response = api.request('GET', 'repos/owner/repo/issues/1')
assert response.status == 200
assert response.data == {'title': 'caf\u00e9'}, response.data
print(json.dumps({'encoding': encoding, 'title': response.data['title']}))
'''
    result = _request_in_c_locale(tmp, payload, checks)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout)['title'] == 'caf\u00e9'


def test_malformed_utf8_response_is_an_analysis_error(tmp):
    payload = (b'HTTP/2 200 OK\ncontent-type: application/json; charset=utf-8\n\n'
               b'{"title":"caf\xff"}\n')
    checks = '''
try:
    api.request('GET', 'repos/owner/repo/issues/1')
except RuntimeError as error:
    assert 'UTF-8' in str(error), str(error)
else:
    raise AssertionError('malformed UTF-8 protocol response was accepted')
'''
    result = _request_in_c_locale(tmp, payload, checks)
    assert result.returncode == 0, (result.stdout, result.stderr)


def test_protocol_is_collected_as_bytes_before_caller_decoding(tmp):
    payload = (b'HTTP/2 200 OK\ncontent-type: application/json; charset=utf-8\n\n'
               b'{"title":"caf\xc3\xa9"}\n')
    checks = r'''
import subprocess
actual_run = subprocess.run
observed = []
def observe_run(*args, **kwargs):
    result = actual_run(*args, **kwargs)
    assert isinstance(result.stdout, bytes), type(result.stdout).__name__
    assert isinstance(result.stderr, bytes), type(result.stderr).__name__
    observed.append(result)
    return result
subprocess.run = observe_run
response = api.request('GET', 'repos/owner/repo/issues/1')
assert len(observed) == 1
assert response.data == {'title': 'caf\u00e9'}, response.data
'''
    result = _request_in_c_locale(tmp, payload, checks)
    assert result.returncode == 0, (result.stdout, result.stderr)
