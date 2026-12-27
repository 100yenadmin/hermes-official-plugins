"""Session mode: what upstream fixed for a process per call, on the native that lives as long as its chat."""
import json
import os
import subprocess
import sys
import textwrap
import threading
import time

import pytest

import directsdk
import test_directsdk_session as session_tests
from test_directsdk_session import alive, as_history, rig, sse, step  # noqa: F401  (rig is a fixture)

# Refreshes its login as Claude Code does, beside whatever it is doing: takes the lock, bumps it during the token round
# trip, renames the rotated login into place, lets the lock go.
REFRESH = r'''
import threading, time
def refresh():
    config = os.path.join(os.environ['HOME'], '.claude')
    os.makedirs(config, exist_ok=True)
    lock = os.path.join(config, '.oauth_refresh.lock')
    os.mkdir(lock)
    end = time.monotonic() + float(os.environ['FAKE_REFRESH_S'])
    while time.monotonic() < end:
        time.sleep(.05)
        os.utime(lock)
    with open(os.path.join(config, 'new'), 'w') as out:
        out.write('rotated')
    os.replace(os.path.join(config, 'new'), os.path.join(config, '.credentials.json'))
    os.rmdir(lock)
if os.environ.get('FAKE_REFRESH_S'):
    threading.Thread(target=refresh, daemon=True).start()
'''


def until(check, seconds, what):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, what
        time.sleep(.02)


ENDS = "        out({'type':'result','subtype':'success','is_error':False,'num_turns':1,'usage':message['usage']})\n"
# A native that dies, or hangs, between its answer and its result line.
NO_RESULT = r"""        if os.environ.get('FAKE_NO_RESULT') == 'exit':
            os._exit(3)
        if os.environ.get('FAKE_NO_RESULT') == 'hang':
            time.sleep(60)
"""
PARSE = "    if 'message_start' not in raw:"
# An answer that came back unstreamed: native passes it on as messages alone, then runs its tools as ever.
UNSTREAMED = r"""    if raw.startswith('{'):
        message = json.loads(raw)
        for block in message['content']:
            out({'type':'assistant','message':dict(message, content=[block])})
        history.append({'role':'assistant','content':message['content']})
        queue.extend(b for b in message['content'] if b['type'] == 'tool_use')
        if queue:
            call_next()
        else:
            out({'type':'result','subtype':'success','is_error':False,'num_turns':1,'usage':message['usage']})
        return
"""
LOST = 'API Error: Connection error.'


@pytest.fixture(autouse=True)
def native_that_fails(monkeypatch):
    """The fake Claude Code of the session tests, able to fail as the real one does (each failure is asked for by env)."""
    native = session_tests.NATIVE
    for old, new, count in (('history, queue, rpc', REFRESH + 'history, queue, rpc', 1), (ENDS, NO_RESULT + ENDS, 1),
                            (PARSE, UNSTREAMED + PARSE, 1), (LOST, LOST + ' Check ANTHROPIC_BASE_URL.', 2)):
        assert native.count(old) == count, old
        native = native.replace(old, new)
    monkeypatch.setattr(session_tests, 'NATIVE', native)


def mode(response):
    return response.usage.model_dump()['native_admission']['session']


@pytest.mark.parametrize('how', ['cancel', 'diverged', 'idle'])
def test_an_ended_session_first_saves_the_login_it_is_refreshing(rig, tmp_path, monkeypatch, how):
    login, lock = tmp_path / '.claude' / '.credentials.json', tmp_path / '.claude' / '.oauth_refresh.lock'
    client = rig.client()
    client.env['FAKE_REFRESH_S'] = '3'
    messages, errors = [{'role': 'user', 'content': 'hello'}], []
    if how == 'cancel':
        rig.upstream.hang.set()

        def turn():
            try:
                step(client, messages)
            except BaseException as error:
                errors.append(error)
        thread = threading.Thread(target=turn, daemon=True)
        thread.start()
        until(lambda: rig.upstream.bodies, 20, 'the request never reached upstream')
    else:
        first = step(client, messages)
    pid = rig.spawned()[0]['pid']
    assert lock.exists() and not login.exists()
    began = time.monotonic()
    if how == 'cancel':
        client.cancel()
        thread.join(10)
        assert [str(e) for e in errors] == ['Claude request cancelled']
    elif how == 'diverged':
        client.env['FAKE_REFRESH_S'] = ''
        messages = [{'role': 'user', 'content': 'hello'}, as_history(first), {'role': 'assistant', 'content': 'edited'}, {'role': 'user', 'content': 'next'}]
        assert step(client, messages).choices[0].message.content == 'echo next'
        assert len(rig.spawned()) == 2
    else:
        (session,) = directsdk._session_pool
        directsdk._session_discard(session, 'idle-reaper')
    assert time.monotonic() - began < 2, 'the caller waited for the refresh'
    assert not login.exists() and alive(pid)
    until(lambda: not alive(pid), 15, 'the ended native was left running')
    assert login.read_text() == 'rotated', 'the native was killed while it saved its login'
    until(lambda: not [t for t in threading.enumerate() if t.name == 'directsdk-refresh-settle'], 10, 'the settle thread never ended')


def test_a_session_refresh_that_never_ends_still_ends_the_native(rig, tmp_path, monkeypatch):
    import directsdk_setup
    monkeypatch.setattr(directsdk_setup, '_REFRESH_LOCK_STALE_S', 1)
    client = rig.client()
    client.env['FAKE_REFRESH_S'] = 'inf'
    step(client, [{'role': 'user', 'content': 'hello'}])
    pid = rig.spawned()[0]['pid']
    (root,) = {s.root for s in directsdk._session_pool}
    directsdk._session_shutdown()
    until(lambda: not alive(pid), 10, 'a refresh that never ends kept the native running')
    until(lambda: not root.exists(), 5, 'its private folder stayed')


def test_hermes_exiting_lets_an_idle_session_save_its_login(rig, tmp_path):
    client = rig.client()
    client.env['FAKE_REFRESH_S'] = '3'
    host = textwrap.dedent(f"""
        import directsdk
        client = directsdk.Client(command={client.command!r}, env={client.env!r}, timeout=20)
        client.create(model='sonnet', messages=[{{'role': 'user', 'content': 'hello'}}], tools={session_tests.TOOLS!r})
        assert len(directsdk._session_pool) == 1
    """)
    subprocess.run([sys.executable, '-c', host], timeout=60, check=True)
    assert (tmp_path / '.claude' / '.credentials.json').read_text() == 'rotated'
    assert not alive(rig.spawned()[0]['pid'])


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('end', ['exit', 'hang'])
def test_a_complete_answer_is_kept_when_the_native_ends_without_its_result_line(rig, monkeypatch, caplog, end, stream):
    monkeypatch.setattr(directsdk, 'RESULT_GRACE_S', 1)
    caplog.set_level('INFO')
    client = rig.client()
    client.env['FAKE_NO_RESULT'] = end
    messages = [{'role': 'user', 'content': 'hello'}]
    began = time.monotonic()
    first = step(client, messages, stream=stream)
    assert first.choices[0].message.content == 'echo hello' and first.choices[0].finish_reason == 'stop'
    assert time.monotonic() - began < 10 and len(rig.upstream.bodies) == 1, 'the answer was asked for again'
    lines = [r.getMessage() for r in caplog.records]
    assert any('without its result line; the answer is kept' in line for line in lines)
    assert any('session kill:' in line and 'why=no-result-line' in line for line in lines)
    until(lambda: not alive(rig.spawned()[0]['pid']), 10, 'the native that hung was left running')
    # The next message replays the chat, that answer included, on a new native.
    client.env['FAKE_NO_RESULT'] = ''
    messages += [as_history(first), {'role': 'user', 'content': 'next'}]
    second = step(client, messages)
    assert second.choices[0].message.content == 'echo next' and len(rig.spawned()) == 2
    assert [m['role'] for m in rig.upstream.bodies[-1]['messages']] == ['user', 'assistant', 'user']
    assert mode(step(client, messages + [as_history(second), {'role': 'user', 'content': 'and on'}])) == 'reused'


def test_a_native_that_dies_before_its_answer_is_whole_is_still_an_error(rig):
    """Guard: only a whole answer that native passed on is kept."""
    rig.upstream.reply = lambda n, body: sse('m1', [{'type': 'text', 'text': 'cut'}], 'end_turn').split(b'data: {"type": "message_delta"')[0]
    with pytest.raises(directsdk.ClaudeAPIError, match='Incomplete upstream response') as error:
        step(rig.client(), [{'role': 'user', 'content': 'hello'}])
    assert '[response ended prematurely]' in str(error.value)


def unstreamed(rig, monkeypatch, blocks, stop):
    handler, send = rig.upstream.server.RequestHandlerClass, rig.upstream.server.RequestHandlerClass.send_header
    first = lambda: len(rig.upstream.bodies) == 1
    monkeypatch.setattr(handler, 'send_header', lambda self, name, value: send(
        self, name, 'application/json' if name == 'Content-Type' and first() else value))
    message = {'id': 'm1', 'type': 'message', 'role': 'assistant', 'model': 'sonnet', 'content': blocks, 'stop_reason': stop,
               'usage': dict(session_tests.USAGE)}
    rig.upstream.reply = lambda n, body: json.dumps(message).encode() if n == 1 else sse(f'm{n}', [{'type': 'text', 'text': 'then this'}], 'end_turn')


@pytest.mark.parametrize('stream', [False, True])
def test_an_unstreamed_answer_is_kept_and_its_tools_run_on_the_same_native(rig, monkeypatch, stream):
    call = lambda key: {'type': 'tool_use', 'id': f'toolu_{key}', 'name': 'mcp__hermes__probe', 'input': {'key': key}}
    unstreamed(rig, monkeypatch, [{'type': 'text', 'text': 'Looking.'}, call('a'), call('b')], 'tool_use')
    client = rig.client()
    client.timeout = 6  # before, the step waited out its timeout: no message_stop, and no result while the calls are parked
    messages = [{'role': 'user', 'content': 'look'}]
    first = step(client, messages, stream=stream)
    assert first.choices[0].message.content == 'Looking.' and first.choices[0].finish_reason == 'tool_calls'
    assert [c.id for c in first.choices[0].message.tool_calls] == ['toolu_a', 'toolu_b']
    messages += [as_history(first), *({'role': 'tool', 'tool_call_id': f'toolu_{key}', 'content': key.upper()} for key in 'ab')]
    second = step(client, messages, stream=stream)
    assert second.choices[0].message.content == 'then this' and mode(second) == 'reused'
    messages += [as_history(second), {'role': 'user', 'content': 'thanks'}]
    assert mode(step(client, messages)) == 'reused' and len(rig.spawned()) == 1


def test_an_unstreamed_text_answer_keeps_the_session(rig, monkeypatch):
    unstreamed(rig, monkeypatch, [{'type': 'text', 'text': 'all at once'}], 'end_turn')
    messages = [{'role': 'user', 'content': 'hello'}]
    first = step(rig.client(), messages)
    assert first.choices[0].message.content == 'all at once'
    messages += [as_history(first), {'role': 'user', 'content': 'next'}]
    assert mode(step(rig.client(), messages)) == 'reused'


@pytest.mark.parametrize('kind, status', [('overloaded_error', 529), ('rate_limit_error', 429), ('api_error', 500)])
def test_an_error_inside_a_started_stream_keeps_its_status(rig, kind, status):
    fault = b'data: ' + json.dumps({'type': 'error', 'error': {'type': kind, 'message': 'try later'}}).encode() + b'\n\n'
    rig.upstream.reply = lambda n, body: fault
    messages = [{'role': 'user', 'content': 'hello'}]
    with pytest.raises(directsdk.ClaudeAPIError, match='upstream said: try later') as error:
        step(rig.client(), messages)
    assert error.value.status_code == status and len(rig.upstream.bodies) == 1
    rig.upstream.reply = None
    assert step(rig.client(), messages).choices[0].message.content == 'echo hello'


def test_an_upstream_that_cannot_be_reached_is_named_not_the_relay(rig, monkeypatch):
    import admission
    messages = [{'role': 'user', 'content': 'hello'}]
    client = rig.client()
    first = step(client, messages)
    messages += [as_history(first), {'role': 'user', 'content': 'next'}]
    with monkeypatch.context() as patched:
        def refused(self, *args):
            raise ConnectionRefusedError(61, 'refused')
        patched.setattr(admission.http.client.HTTPConnection, 'connect', refused)
        with pytest.raises(directsdk.ClaudeAPIError) as error:
            step(client, messages)
    text = str(error.value)
    assert 'Could not reach 127.0.0.1' in text and '[connection refused]' in text and 'ANTHROPIC_BASE_URL' not in text
    assert step(client, messages).choices[0].message.content == 'echo next'


def test_a_session_whose_upstream_never_finishes_connecting_gives_up_soon(rig, monkeypatch):
    """A session step may have half an hour; opening the connection may not."""
    import admission
    import socket
    monkeypatch.setattr(admission, 'CONNECT_SECONDS', 1)
    silent = socket.create_server(('127.0.0.1', 0))
    client = rig.client()
    client.env['ANTHROPIC_BASE_URL'] = f'https://127.0.0.1:{silent.getsockname()[1]}'
    began = time.monotonic()
    try:
        with pytest.raises(directsdk.ClaudeAPIError, match='Could not reach 127.0.0.1.*timed out'):
            step(client, [{'role': 'user', 'content': 'hello'}])
        assert time.monotonic() - began < 8
    finally:
        silent.close()
