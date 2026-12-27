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
from test_directsdk_session import alive, as_history, rig, step  # noqa: F401  (rig is a fixture)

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


def patch_native(monkeypatch, *pairs):
    native = session_tests.NATIVE
    for old, new in pairs:
        assert native.count(old) == 1, old
        native = native.replace(old, new)
    monkeypatch.setattr(session_tests, 'NATIVE', native)


def until(check, seconds, what):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, what
        time.sleep(.02)


@pytest.fixture
def refreshing(monkeypatch):
    patch_native(monkeypatch, ('history, queue, rpc', REFRESH + 'history, queue, rpc'))


@pytest.mark.usefixtures('refreshing')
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


@pytest.mark.usefixtures('refreshing')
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


@pytest.mark.usefixtures('refreshing')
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
