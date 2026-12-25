"""#514: the credential names a Hermes subprocess never carries never reach a Claude Code child.

Hermes loads the launch profile's ``.env`` into its process, and a multiplexed gateway serves every
profile from it: any other credential in that environment - a custom endpoint's ``key_env``,
``HERMES_CUSTOM_*`` keys, ``GATEWAY_RELAY_*`` auth, Tier-1 infrastructure tokens, other providers'
keys - would reach every child this plugin spawns. The turn and setup spawn paths scrub with core's
subprocess rules (``terminal_backends/local_env_policy.py``); only an explicit ``Client(env=...)``
fixture keeps its values. The tests inspect the fake CLI environment or the pre-spawn guards.
"""
import logging
import subprocess
import sys

import pytest

from test_directsdk import FAKE
from test_directsdk_telemetry import CAPTURE, _captured, _discovery_envs, _turn_env

SECRETS = dict(
    HERMES_CUSTOM_RELAY_API_KEY="hk1",
    HERMES_PROVIDER_ACME_API_KEY="hk2",
    HERMES_MODEL_API_KEY="hk3",
    HERMES_DELEGATION_API_KEY="hk4",
    AUXILIARY_RESEARCH_API_KEY="hk5",
    AUXILIARY_RESEARCH_BASE_URL="https://aux.example",
    GATEWAY_RELAY_EDGE_SECRET="gs1",
    GATEWAY_RELAY_EDGE_DELIVERY_KEY="gs2",
    GITHUB_TOKEN="ght",
    TELEGRAM_BOT_TOKEN="tbt",
    HERMES_DASHBOARD_BASIC_AUTH_PASSWORD="dpw",
    OPENAI_API_KEY="oak",
)
KEPT = dict(HTTP_PROXY="http://127.0.0.1:9", MY_UNRELATED_VALUE="stay")


def _merged():
    out = dict(SECRETS)
    out.update(KEPT)
    return out


def _picked(env, names):
    return dict((k, env.get(k)) for k in names)


def _probe_tool():
    return [dict(type="function", function=dict(name="probe", description="TAIL",
                                                parameters=dict(type="object", properties=dict())))]


def _inherited_turn_env(profile, tmp_path, monkeypatch):
    """A turn as the gateway runs it: no explicit env, so the child inherits Hermes' own process env."""
    for key, value in _merged().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("ENV_CAPTURE", str(tmp_path / "env.jsonl"))
    script = tmp_path / "native.py"
    script.write_text(FAKE.replace("rows=[]", CAPTURE + "rows=[]"))
    client = profile.create_client(command=[sys.executable, str(script)])
    try:
        client.create(model="sonnet", messages=[dict(role="user", content="go")], tools=_probe_tool())
    finally:
        client.close()
    (env,) = _captured(tmp_path)
    return env


@pytest.mark.parametrize("child", ["discovery", "turn"])
def test_hermes_internal_secrets_never_reach_the_child(profile, tmp_path, monkeypatch, child):
    envs = (_discovery_envs(profile, tmp_path, **_merged()) if child == "discovery"
            else [_inherited_turn_env(profile, tmp_path, monkeypatch)])
    for env in envs:
        leaked = sorted(k for k in SECRETS if k in env)
        assert leaked == [], "Hermes-internal credential reached the child: " + repr(leaked)
        assert _picked(env, KEPT) == KEPT  # proxy settings and unrelated values still pass


def test_an_explicit_env_keeps_its_values(profile, tmp_path):
    """Client(env=...) is a controlled fixture (the offline evals log native in with a fixture key)."""
    env = _turn_env(profile, tmp_path, **_merged())
    assert _picked(env, _merged()) == _merged()


def _declare_provider_key(name):
    from hermes_cli.config import get_config_path

    get_config_path().write_text(f"custom_providers:\n  - name: test\n    key_env: {name}\n", encoding="utf-8")


def test_distinct_inherited_oauth_choices_do_not_share_a_launch_fingerprint(profile, monkeypatch):
    token_name = "CLAUDE_CODE_OAUTH_TOKEN"
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE", "1")
    client = profile.create_client(command=[sys.executable])
    transport = client._native_env.__func__.__globals__
    fingerprints = []

    class ReachedCheckout(Exception):
        pass

    def capture_checkout(ident, keys, messages, first, login, effort):
        fingerprints.append((ident, login))
        raise ReachedCheckout

    monkeypatch.setitem(transport, "_session_checkout", capture_checkout)
    call = dict(model="sonnet", messages=[dict(role="user", content="go")], tools=_probe_tool())
    choices = ("fixture-oauth-one", "fixture-oauth-two")
    try:
        for choice in choices:
            monkeypatch.setenv(token_name, choice)
            with pytest.raises(ReachedCheckout):
                client.create(**call)
        (first_ident, first_login), (second_ident, second_login) = fingerprints
        assert first_ident != second_ident
        assert first_login != second_login

        _declare_provider_key(token_name)
        for choice in choices:
            monkeypatch.setenv(token_name, choice)
            with pytest.raises(transport["ClaudeCodeLoggedOut"], match=token_name) as error:
                client.create(**call)
            assert choice not in str(error.value)
        assert len(fingerprints) == 2
    finally:
        client.close()


@pytest.mark.parametrize("name", ["CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR",
                                   "CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR"])
def test_provider_key_overlap_refuses_setup_and_per_call_turn(profile, monkeypatch, name):
    _declare_provider_key(name)
    monkeypatch.setenv(name, "synthetic-overlap")
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE", "0")
    client = profile.create_client(command=[sys.executable])
    logged_out = client._native_env.__func__.__globals__["ClaudeCodeLoggedOut"]

    def unexpected_spawn(*args, **kwargs):
        pytest.fail("an ambiguous login reached process spawn")

    monkeypatch.setattr(subprocess, "Popen", unexpected_spawn)
    try:
        status = profile.setup_status(command=[sys.executable])
        assert not status["logged_in"] and name in status["detail"]
        assert "synthetic-overlap" not in status["detail"]
        with pytest.raises(logged_out, match=name) as error:
            client.create(model="sonnet", messages=[dict(role="user", content="go")], tools=_probe_tool())
        assert "synthetic-overlap" not in str(error.value)
    finally:
        client.close()


POLICY = dict(_ALWAYS_STRIP_FOLDED=frozenset({"ALWAYS"}), _HERMES_PROVIDER_ENV_FORCE_PREFIX="_FORCE_", _home_declared_key_env=frozenset,
              _registry_adapter_secret_env=frozenset, _is_hermes_internal_secret=lambda key: key == "INTERNAL",
              _is_provider_env_blocklisted=lambda key, registered: key == "OTHER_KEY")


def _without(monkeypatch, *names):
    for name in names:
        package, _, module = name.rpartition(".")
        monkeypatch.setitem(sys.modules, name, None)
        if package in sys.modules:
            monkeypatch.delattr(sys.modules[package], module, raising=False)


@pytest.mark.parametrize("home, gone, leftover", [
    ("terminal_backends", "tools.environments", False), ("tools.environments", "terminal_backends", False),
    # A downgraded checkout can keep an empty `terminal_backends/` folder, which imports as a package without the module.
    ("tools.environments", "terminal_backends", True)])
def test_the_scrub_works_with_the_policy_in_its_new_and_in_its_old_place(monkeypatch, home, gone, leftover):
    """Hermes moved the module to ``terminal_backends``; the old name is a redirect that will go."""
    import types
    import directsdk_setup

    package, policy = types.ModuleType(home), types.ModuleType(home + ".local_env_policy")
    vars(policy).update(POLICY)
    package.local_env_policy, package.__path__ = policy, []
    monkeypatch.setitem(sys.modules, home, package)
    monkeypatch.setitem(sys.modules, home + ".local_env_policy", policy)
    empty = types.ModuleType(gone)
    empty.__path__ = []
    monkeypatch.setitem(sys.modules, gone, empty if leftover else None)
    if leftover:
        class Missing:  # an editable install finds the real submodule whatever `__path__` says
            @staticmethod
            def find_spec(name, path=None, target=None):
                if name == gone + ".local_env_policy":
                    raise ModuleNotFoundError(f"No module named {name!r}", name=name)

        monkeypatch.delitem(sys.modules, gone + ".local_env_policy", raising=False)
        monkeypatch.setattr(sys, "meta_path", [Missing, *sys.meta_path])
    else:
        monkeypatch.setitem(sys.modules, gone + ".local_env_policy", None)
    env = dict(ALWAYS="a", _FORCE_X="b", INTERNAL="c", OTHER_KEY="d", KEEP="1")
    assert directsdk_setup.scrub_hermes_internal_env(env) == {"KEEP": "1"}


def test_without_the_core_policy_module_the_env_passes_through(monkeypatch, caplog):
    """A core without the spawn-policy module keeps today's behavior instead of failing the spawn."""
    import directsdk_setup

    _without(monkeypatch, "terminal_backends.local_env_policy", "tools.environments.local_env_policy")
    monkeypatch.setattr(directsdk_setup, "_scrub_unavailable_logged", False)
    env = dict(HERMES_CUSTOM_X_API_KEY="hx", OPENAI_API_KEY="oak", KEEP="1")
    with caplog.at_level(logging.WARNING):
        assert directsdk_setup.scrub_hermes_internal_env(env) == env
        assert directsdk_setup.scrub_hermes_internal_env(dict(env)) == env
    # Fail-open, but said once: a core rename must not silently turn the scrub off.
    assert sum("child-env policy is unavailable" in r.getMessage() for r in caplog.records) == 1
