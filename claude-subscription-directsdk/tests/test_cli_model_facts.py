"""The installed Claude Code is the source of model facts.

After a Claude Code update, a model-list read and a Hermes restart a new model is usable by its full id: thinking-off
and adaptive-thinking support and effort levels of models the plugin does not pin come from the CLI's own ``initialize``
answer (recorded per binary by discovery, cli_facts), read ONCE per process. Unlike upstream, the short names stay on
the plugin's pinned models whatever the CLI resolves them to, and the Claude Code updater (cli_update) and its tests
are left out. Every test drives the plugin as Hermes loads it, through fake CLIs.
"""
import json
import os
import shutil
import sys

from conftest import PLUGIN_NAME, REPO_ROOT
from model_catalog import ALIASES
from test_directsdk import FAKE

PICKER = [
    {"value": "default", "resolvedModel": "claude-opus-4-7", "displayName": "Default (recommended)",
     "supportsThinkingOff": False, "supportsAdaptiveThinking": True},
    # The installed CLI's `opus` is another model than the plugin's pin: the pin wins.
    {"value": "opus", "resolvedModel": "claude-opus-4-7", "displayName": "Opus 4.7", "supportsThinkingOff": False,
     "supportsAdaptiveThinking": True},
    {"value": "fable", "resolvedModel": "claude-mythos-5-2", "displayName": "Mythos", "supportsThinkingOff": False},
    {"value": "lyric", "resolvedModel": "claude-lyric-1", "displayName": "Lyric 1", "supportsThinkingOff": True,
     "supportedEffortLevels": ["low", "medium", "high", "max"]},
    # A row contradicting the pinned table: Opus 5.5 400s on `disabled`, so the table wins.
    {"value": "claude-opus-5-5", "resolvedModel": "claude-opus-5-5", "displayName": "Opus 5.5",
     "supportsThinkingOff": True, "supportsAdaptiveThinking": True},
]
# One stand-in for the whole lifecycle: `auth status` and the picker handshake for discovery, a turn otherwise.
HEAD = r'''
import json, os, sys
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"})); sys.exit(0)
if "--max-turns" not in sys.argv and "--version" not in sys.argv:
    req = json.loads(sys.stdin.readline())
    print(json.dumps({"type": "control_response", "response": {"subtype": "success", "request_id": req["request_id"],
          "response": {"models": json.loads(os.environ["PICKER"]), "account": {}, "claude_code_version": "2.1.346"}}}))
    sys.exit(0)
'''


def _executable(folder, name, body):
    folder.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        script = folder / (name + "_impl.py")
        script.write_text(body)
        binary = folder / (name + ".cmd")
        binary.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        binary = folder / name
        binary.write_text(f"#!{sys.executable}\n" + body)
        binary.chmod(0o755)
    return binary


def _load_plugin(home, monkeypatch):
    """The plugin as a NEW Hermes process loads it (the conftest ``profile`` fixture, with the environment's CLI)."""
    import providers

    installed = home / "plugins" / PLUGIN_NAME
    if not installed.exists():
        shutil.copytree(REPO_ROOT, installed, ignore=shutil.ignore_patterns(".git", "tests", "evals", "__pycache__"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("plugins:\n  enabled: []\n", encoding="utf-8")
    for name in tuple(sys.modules):
        if name.startswith("_hermes_user_provider_"):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(providers, "_REGISTRY", {})
    monkeypatch.setattr(providers, "_ALIASES", {})
    monkeypatch.setattr(providers, "_PROVIDER_LIST_CACHE", None)
    monkeypatch.setattr(providers, "_discovered", False)
    monkeypatch.setattr(providers, "_HOME_LAYERS", {})  # core caches each Hermes home's plugins: a new process has none
    providers._discover_providers()
    return providers.get_provider_profile(PLUGIN_NAME)


def test_facts_serve_unpinned_models_only_and_stay_frozen_for_the_process(tmp_path, monkeypatch):
    capture = tmp_path / "turn.json"
    body = HEAD + FAKE.replace(
        "assert wire['tools']",
        "pathlib.Path(os.environ['CAPTURE']).write_text(json.dumps({'argv': sys.argv, 'wire': wire}))\nassert wire['tools']")
    native = _executable(tmp_path / "bin", "claude", body)  # the Claude Code the plugin finds when it loads
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", str(native))
    monkeypatch.setenv("PICKER", json.dumps(PICKER))
    monkeypatch.setenv("CAPTURE", str(capture))
    import directsdk_setup

    def route(client, model, reasoning=None):
        client.create(model=model, messages=[{"role": "user", "content": "fixture"}],
                      extra_body={"reasoning": reasoning or {"enabled": False}},
                      tools=[{"type": "function", "function": {"name": "probe", "description": "TAIL",
                                                               "parameters": {"type": "object", "properties": {}}}}])
        run = json.loads(capture.read_text())
        return run["argv"][run["argv"].index("--model") + 1], run["wire"]

    def names(profile):
        """What each short name means to core's /model, the context window and the capabilities."""
        return [(name, profile.model_aliases[name], profile.get_model_context_length(name),
                 profile.model_capabilities[name], profile.model_capabilities.get(name + "[1m]")) for name in ALIASES]

    pinned = names(_load_plugin(home, monkeypatch))
    # A process loaded after Claude Code answered: the short names still mean the pinned models.
    assert directsdk_setup.discover_models()
    profile = _load_plugin(home, monkeypatch)
    assert names(profile) == pinned
    client = profile.create_client()
    assert route(client, "opus")[0] == "claude-opus-5-6[1m]"
    assert route(client, "fable")[0] == "claude-fable-5-2[1m]"
    # The pinned table wins over the row: never `disabled` (this fork keeps a reasoning-off chat step on adaptive).
    assert route(client, "claude-opus-5-5")[1]["thinking"] == {"type": "adaptive", "display": "summarized"}

    def lyric(client):
        """An unpinned model: the CLI's flags decide."""
        off, on = (route(client, "claude-lyric-1", reasoning) for reasoning in (None, {"enabled": True, "effort": "xhigh"}))
        assert off[0] == on[0] == "claude-lyric-1"
        return off[1]["thinking"], on[1].get("thinking"), on[1]["output_config"]["effort"]

    first = ({"type": "disabled"}, None, "high")  # thinking off, no adaptive, no xhigh
    assert lyric(client) == first
    # Mid-process, a new answer, a replaced binary and a client on another binary change nothing.
    monkeypatch.setenv("PICKER", json.dumps([dict(PICKER[3], supportsAdaptiveThinking=True, supportedEffortLevels=["low"])]))
    # A new file for the same path. The .cmd stand-in stays one line: with a second line (even a silent `@rem`) its
    # turns failed on Windows CI (`error_max_turns`); the POSIX one takes a Python comment.
    if os.name == "nt":
        native.write_text(native.read_text().replace('" "', '"  "', 1))
    else:
        native.write_text(native.read_text() + "\n# replaced by an update\n")
    other = [sys.executable, str(tmp_path / "other-claude.py")]
    (tmp_path / "other-claude.py").write_text(body)
    for binary in (None, other):
        assert directsdk_setup.discover_models(command=binary)
    for current in (client, profile.create_client(command=other)):
        assert lyric(current) == first
    # The next process reads the new binary's answer. A record in upstream's shape, which names a model per short name,
    # changes no short name either, and a malformed one never breaks the load.
    facts = home / "plugin-data" / "claude-subscription-directsdk" / "claude-code-models.json"
    recorded = json.loads(facts.read_text())
    for entry in recorded["binaries"].values():
        entry["aliases"] = {"opus": "claude-opus-5-7", "sonnet": ["claude-sonnet-9"], "haiku": "claude-haiku-4-5"}
    facts.write_text(json.dumps(recorded))
    profile = _load_plugin(home, monkeypatch)
    adaptive = {"type": "adaptive", "display": "summarized"}
    assert lyric(profile.create_client()) == (adaptive, adaptive, "low")
    assert names(profile) == pinned
    assert route(profile.create_client(), "opus")[0] == "claude-opus-5-6[1m]"


NEW_MODELS = [
    # A newer Opus than the table's newest (5.6, a 1M pin): long-context by the family rule, no pin needed. Its rows
    # carry no thinking flags: the model is still listed, and still declared.
    {"value": "claude-opus-5-7[1m]", "resolvedModel": "claude-opus-5-7[1m]", "displayName": "Opus 5.7 (1M context)"},
    {"value": "claude-opus-5-7", "resolvedModel": "claude-opus-5-7", "displayName": "Opus 5.7"},
    # The installed CLI's `opus` is that model; the plugin's stays its pin.
    {"value": "opus", "resolvedModel": "claude-opus-5-7", "displayName": "Opus 5.7"},
    # Older unpinned models keep Claude Code's 200K default.
    {"value": "claude-opus-4-7", "resolvedModel": "claude-opus-4-7", "displayName": "Opus 4.7", "supportsThinkingOff": True,
     "supportsAdaptiveThinking": True},
    {"value": "claude-haiku-5-1", "resolvedModel": "claude-haiku-5-1", "displayName": "Haiku 5.1", "supportsThinkingOff": True},
]


def _family_rule_setup(tmp_path, monkeypatch):
    capture = tmp_path / "turn.json"
    # The Claude Code the plugin finds when it loads (so the next process's snapshot holds what discovery recorded).
    body = HEAD + FAKE.replace(
        "settings=json.loads(",
        "pathlib.Path(os.environ['CAPTURE']).write_text(json.dumps({'argv': sys.argv}))\nsettings=json.loads(")
    native = _executable(tmp_path / "bin", "claude", body)
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", str(native))
    monkeypatch.setenv("PICKER", json.dumps(NEW_MODELS))
    monkeypatch.setenv("CAPTURE", str(capture))

    def sent(client, model):
        client.create(model=model, messages=[{"role": "user", "content": "fixture"}],
                      tools=[{"type": "function", "function": {"name": "probe", "description": "TAIL",
                                                               "parameters": {"type": "object", "properties": {}}}}])
        argv = json.loads(capture.read_text())["argv"]
        return argv[argv.index("--model") + 1]
    return home, sent


def test_a_newer_model_of_a_long_context_family_gets_1m_without_a_pin(tmp_path, monkeypatch):
    home, sent = _family_rule_setup(tmp_path, monkeypatch)
    profile = _load_plugin(home, monkeypatch)
    rows = {row["id"] for row in profile.discover_models()}
    assert {"claude-opus-5-7[1m]", "claude-opus-4-7", "claude-haiku-5-1"} <= rows
    assert not {"claude-opus-4-7[1m]", "claude-haiku-5-1[1m]"} & rows
    client = profile.create_client()
    assert sent(client, "claude-opus-5-7[1m]") == "claude-opus-5-7[1m]"
    assert profile.get_model_context_length("claude-opus-5-7[1m]") == 1_000_000
    for older in ("claude-opus-4-7", "claude-haiku-5-1"):
        assert sent(client, older) == older
        assert profile.get_model_context_length(older) == 200_000


def test_an_inferred_model_is_offered_at_1m_and_at_200k_and_no_short_name_moves_to_it(tmp_path, monkeypatch):
    """No negative cache: both rows are offered, so a user whose account or model refuses the 1M window (seeing the
    API's own error) picks the plain 200K row; a pin fixes such an exception for everyone. Route, window and
    capabilities agree on each row."""
    home, sent = _family_rule_setup(tmp_path, monkeypatch)
    _load_plugin(home, monkeypatch).discover_models()  # records the CLI's answer for the next process
    profile = _load_plugin(home, monkeypatch)
    rows = {row["id"]: row for row in profile.discover_models()}
    assert "claude-opus-5-7[1m]" in rows and "200K" in rows["claude-opus-5-7"]["note"]
    assert rows["claude-opus-5-7"]["label"] == "Opus 5.7"  # never the 1M row's "(1M context)"
    client = profile.create_client()
    for selection, route, window in (("claude-opus-5-7[1m]", "claude-opus-5-7[1m]", 1_000_000),
                                     ("claude-opus-5-7", "claude-opus-5-7", 200_000),
                                     ("opus", "claude-opus-5-6[1m]", 1_000_000)):
        assert sent(client, selection) == route
        assert profile.get_model_context_length(selection) == window
        assert profile.model_capabilities[selection]["context_window"] == window
