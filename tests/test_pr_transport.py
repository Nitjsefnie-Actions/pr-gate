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


def reply(status, data=None):
    if isinstance(status, str):
        return subprocess.CompletedProcess([], 1, b'', status.encode())
    raw = f'HTTP/2 {status}\nContent-Type: application/json\n\n{json.dumps(data)}'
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
    'dial tcp: i/o timeout', 'read: connection reset by peer', 429, 500, 503, 599,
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
            (reply(500), 3, f'GitHub returned 500 for {target}'),
            (reply('connection reset'), 3, 'could not read gh response: connection reset')]:
        with (mock.patch('subprocess.run', return_value=result) as run,
              mock.patch('time.sleep') as wait):
            code, writes, _, error = _execute(CommentApi(pull=_pull()), _valid_body())
        assert (code, writes, error) == (1, [], f'pr gate failed: {detail}\n')
        assert [c.args[0][4:6] for c in run.call_args_list] == [['POST', target]] * attempts
        assert wait.call_args_list == [mock.call(i) for i in range(1, attempts)]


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
        args = api, 'o/r', '7', initial, comment['body']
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
