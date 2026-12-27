"""A cancelled request must not kill Claude Code while it is saving a refreshed login (the probes already wait, #864)."""
import json
import os
import subprocess
import sys
import textwrap
import threading
import time

import psutil
import pytest

import concurrency
import directsdk

# Refreshes its login the way Claude Code does on a turn: takes the lock, bumps it during the token round trip,
# renames the rotated login into place, lets the lock go. Then it reads its turn and never answers.
REFRESHING_TURN = textwrap.dedent("""
    import json, os, sys, time
    config = os.environ["CLAUDE_CONFIG_DIR"]
    lock = os.path.join(config, ".oauth_refresh.lock")
    os.mkdir(lock)
    open(os.environ["TURN_LOG"], "w").write(str(os.getpid()))
    end = time.monotonic() + float(os.environ["REFRESH_S"])
    while time.monotonic() < end:
        time.sleep(0.1)
        os.utime(lock)
    tmp = os.path.join(config, ".credentials.json.tmp.1")
    with open(tmp, "w") as out:
        json.dump({"claudeAiOauth": {"refreshToken": "rotated"}}, out)
    os.replace(tmp, os.path.join(config, ".credentials.json"))
    os.rmdir(lock)
    time.sleep(120)
""")


def _until(check, seconds, what):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, what
        time.sleep(0.02)


def _start(tmp_path, refresh_s):
    config = tmp_path / "login"
    config.mkdir()
    (config / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"refreshToken": "spent"}}), encoding="utf-8")
    script, log = tmp_path / "claude.py", tmp_path / "pid"
    script.write_text(REFRESHING_TURN, encoding="utf-8")
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "CLAUDE_CONFIG_DIR": str(config),
           "ANTHROPIC_BASE_URL": "http://127.0.0.1:9", "TURN_LOG": str(log), "REFRESH_S": str(refresh_s)}
    client = directsdk.Client(command=[sys.executable, str(script)], env=env)
    errors = []

    def turn():
        try:
            client.create(model="sonnet", messages=[{"role": "user", "content": "hi"}])
        except BaseException as error:
            errors.append(error)
    thread = threading.Thread(target=turn, daemon=True)
    thread.start()
    _until(lambda: log.exists() and log.read_text(), 20, "the fake claude never started")
    return config, client, thread, errors, int(log.read_text())


def test_cancel_lets_claude_code_save_the_refreshed_login(tmp_path):
    held = concurrency._pool.held
    config, client, thread, errors, pid = _start(tmp_path, 3)
    began = time.monotonic()
    client.cancel()
    thread.join(10)
    try:
        assert not thread.is_alive() and str(errors[0]) == "Claude request cancelled"
        assert time.monotonic() - began < 2.5, "the cancel waited for the refresh instead of leaving it to finish"
        _until(lambda: not psutil.pid_exists(pid), 20, "the cancelled claude was left running")
        login = json.loads((config / ".credentials.json").read_text(encoding="utf-8"))
        assert login["claudeAiOauth"]["refreshToken"] == "rotated", "cancel killed Claude Code mid-refresh"
        assert not (config / ".oauth_refresh.lock").exists()
        _until(lambda: concurrency._pool.held == held, 5, "the slot was never given back")
        assert not client._requests
    finally:
        if psutil.pid_exists(pid):
            psutil.Process(pid).kill()


def test_a_claude_code_that_answered_and_lingers_saves_its_refreshed_login_before_it_is_ended(tmp_path, monkeypatch):
    """The drain after a returned answer ends a native that has not exited within its grace."""
    from types import SimpleNamespace
    monkeypatch.setattr(directsdk, "DRAIN_GRACE_S", 0.3)
    config, script, log = tmp_path / "login", tmp_path / "claude.py", tmp_path / "pid"
    config.mkdir()
    script.write_text(REFRESHING_TURN, encoding="utf-8")
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(config), "TURN_LOG": str(log), "REFRESH_S": "2"}
    process = subprocess.Popen([sys.executable, str(script)], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, **directsdk.own_process_group())
    _until(lambda: log.exists() and log.read_text(), 20, "the fake claude never started")
    done, over = threading.Event(), threading.Thread(target=lambda: None)
    over.start()
    directsdk._hand_off(process, SimpleNamespace(close=lambda: None), over, over, SimpleNamespace(release=done.set), str(tmp_path / "gone"), env=env)
    assert done.wait(20) and process.poll() is not None
    assert json.loads((config / ".credentials.json").read_text())["claudeAiOauth"]["refreshToken"] == "rotated"


def test_a_cancel_that_cannot_start_a_thread_still_saves_the_login_and_ends_claude(tmp_path, monkeypatch):
    config, client, thread, errors, pid = _start(tmp_path, 1)
    start = threading.Thread.start

    def refused(self):
        if self.name == "directsdk-refresh-settle":
            raise RuntimeError("can't create new thread at interpreter shutdown")
        start(self)
    monkeypatch.setattr(threading.Thread, "start", refused)
    client.cancel()
    _until(lambda: not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE, 10, "claude outlived the cancel")
    assert json.loads((config / ".credentials.json").read_text())["claudeAiOauth"]["refreshToken"] == "rotated"
    thread.join(20)


def test_a_refresh_that_never_ends_still_ends_the_cancelled_claude(tmp_path, monkeypatch):
    import directsdk_setup
    monkeypatch.setattr(directsdk_setup, "_REFRESH_LOCK_STALE_S", 1)
    held = concurrency._pool.held
    _, client, thread, errors, pid = _start(tmp_path, "inf")
    client.cancel()
    thread.join(10)
    try:
        assert str(errors[0]) == "Claude request cancelled"
        _until(lambda: not psutil.pid_exists(pid), 15, "a refresh that never ends kept claude running")
        _until(lambda: concurrency._pool.held == held, 5, "the slot was never given back")
    finally:
        if psutil.pid_exists(pid):
            psutil.Process(pid).kill()


@pytest.mark.parametrize("lock", [False, True])
def test_cancel_without_a_live_refresh_kills_at_once(tmp_path, lock):
    """Guard: no lock, or one nothing has bumped for a while, is no refresh in flight."""
    config, client, thread, errors, pid = _start(tmp_path, 0)
    _until(lambda: not (config / ".oauth_refresh.lock").exists(), 10, "the fake refresh did not finish")
    if lock:
        (config / ".oauth_refresh.lock").mkdir()
        old = time.time() - 30
        os.utime(config / ".oauth_refresh.lock", (old, old))
    client.cancel()
    thread.join(10)
    assert str(errors[0]) == "Claude request cancelled"
    assert not psutil.pid_exists(pid)


@pytest.mark.parametrize("what", ["probe", "cancelled turn"])
def test_a_process_that_exits_lets_claude_code_save_the_refreshed_login(tmp_path, what):
    """`hermes status` exits while its model check is still running; a chat is stopped and closed at once."""
    config = tmp_path / "login"
    config.mkdir()
    (config / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"refreshToken": "spent"}}), encoding="utf-8")
    fake, log = tmp_path / "claude.py", tmp_path / "pid"
    fake.write_text(REFRESHING_TURN, encoding="utf-8")
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "CLAUDE_CONFIG_DIR": str(config),
           "ANTHROPIC_BASE_URL": "http://127.0.0.1:9", "TURN_LOG": str(log), "REFRESH_S": "3"}
    if os.name == "nt":
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    host = textwrap.dedent(f"""
        import os, sys, threading, time
        import directsdk, directsdk_setup
        argv, env = [sys.executable, {str(fake)!r}], {env!r}
        if {what!r} == "probe":
            run = lambda: directsdk_setup._probe(argv, input="", env=env, timeout=60, prefix="test-")
        else:
            client = directsdk.Client(command=argv, env=env)
            run = lambda: client.create(model="sonnet", messages=[{{"role": "user", "content": "hi"}}])
        def quiet():
            try: run()
            except BaseException: pass
        threading.Thread(target=quiet, daemon=True).start()
        while not (os.path.exists({str(log)!r}) and open({str(log)!r}).read()): time.sleep(.02)
        if {what!r} != "probe": client.cancel()
    """)
    began = time.monotonic()
    subprocess.run([sys.executable, "-c", host], timeout=60, check=True)
    pid = int(log.read_text())
    try:
        assert not psutil.pid_exists(pid), "claude was left running"
        login = json.loads((config / ".credentials.json").read_text(encoding="utf-8"))
        assert login["claudeAiOauth"]["refreshToken"] == "rotated", "the exit killed Claude Code mid-refresh"
        assert time.monotonic() - began < 30
    finally:
        if psutil.pid_exists(pid):
            psutil.Process(pid).kill()
