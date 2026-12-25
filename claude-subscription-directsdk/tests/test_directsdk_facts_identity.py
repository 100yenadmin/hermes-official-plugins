"""What the installed Claude Code says about its models never changes a pinned model's request or a live chat.

A session keeps one native per conversation, keyed by the request body and system prompt; any changed byte rebuilds it
and rewrites the prompt cache. So a pinned model sends the same bytes with and without facts, and every consumer in a
process reads one frozen snapshot, whatever the facts file says later.
"""
import json
import sys

import pytest

import cli_facts
import directsdk
import directsdk_setup
from model_catalog import CONTEXT_WINDOWS, native_model
from test_cli_model_facts import _load_plugin
from test_directsdk_session import TOOLS, as_history, rig  # noqa: F401 (fixture)

# An answer that contradicts the pinned table in every field a request reads.
CONTRARY = {
    'aliases': {},
    'models': {model: {'thinking_off': not model.startswith('claude-haiku-4'), 'adaptive': model.startswith('claude-haiku-4'),
                       'efforts': ['medium']} for model in CONTEXT_WINDOWS},
    'listed': list(CONTEXT_WINDOWS),
}
REASONING = [None, {'enabled': False}, {'effort': 'none'}, {'enabled': True}] + [
    {'enabled': True, 'effort': effort} for effort in ('low', 'medium', 'high', 'xhigh', 'max')]


def _sent(root, model, reasoning, auxiliary, session, facts):
    """Everything a request and its session identity are made of: body, argv, private files, reuse identity."""
    kwargs = {'model': model, 'messages': [{'role': 'user', 'content': 'go'}], 'tools': TOOLS, 'max_tokens': 64,
              'extra_body': {} if reasoning is None else {'reasoning': reasoning}, 'hermes_auxiliary': auxiliary}
    body, manifest, names = directsdk.request_body(kwargs, facts)
    env = {}
    argv = directsdk.native_command(['claude'], model, root, body, 'system', {'mcpServers': {}}, env, session=session, facts=facts)
    return (body, manifest, names, argv, env, (root / 'settings.json').read_bytes(), (root / 'system.md').read_bytes(),
            [model, directsdk._ident_body(body), 'system'], directsdk._step_effort(body))


@pytest.mark.parametrize('canonical', CONTEXT_WINDOWS)
def test_a_pinned_model_sends_the_same_bytes_and_identity_with_and_without_facts(tmp_path, canonical):
    for model in dict.fromkeys((canonical, native_model(canonical), canonical.removeprefix('claude-'), 'anthropic/' + canonical)):
        for reasoning in REASONING:
            for auxiliary in (False, True):
                for session in (False, True):
                    case = (tmp_path, model, reasoning, auxiliary, session)
                    assert _sent(*case, CONTRARY) == _sent(*case, None), case[1:]
    # The same comparison sees a difference where the facts do decide: an unpinned model.
    facts = {'aliases': {}, 'models': {'claude-opus-4-7': CONTRARY['models']['claude-opus-5-6']}}
    case = (tmp_path, 'claude-opus-4-7', {'enabled': True, 'effort': 'high'}, False, True)
    assert _sent(*case, facts) != _sent(*case, None)


def test_a_pinned_model_keeps_its_window_and_capabilities_with_contrary_facts(tmp_path, monkeypatch):
    claude = tmp_path / 'claude'
    claude.write_text(f'#!{sys.executable}\nprint("2.1.355 (Claude Code)")\n')
    claude.chmod(0o755)
    home = tmp_path / 'hermes-home'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND', str(claude))

    def answers(profile):
        models = [m for canonical in CONTEXT_WINDOWS for m in dict.fromkeys((canonical, native_model(canonical)))]
        return [(m, profile.get_model_context_length(m), profile.model_capabilities[m]) for m in models], profile.model_aliases

    before = answers(_load_plugin(home, monkeypatch))
    assert cli_facts.save([str(claude)], CONTRARY)
    profile = _load_plugin(home, monkeypatch)
    module = sys.modules[type(profile).__module__]
    assert module._facts_at_start['models'] == CONTRARY['models']  # the contrary answer is what this process runs on
    assert answers(profile) == before


@pytest.mark.parametrize('session', [True, False])
def test_every_consumer_reads_the_snapshot_and_a_later_answer_never_touches_a_live_chat(rig, tmp_path, monkeypatch, session):  # noqa: F811
    """Session and per-call spawns both launch the model and effort of the process's first read. A new answer recorded
    mid-chat reuses the same native with the same bytes; it applies in the next process only."""
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'hermes-home'))
    (tmp_path / 'hermes-home').mkdir()
    client = rig.client()
    if not session:
        client.env['CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE'] = '0'

    def record(model, efforts):
        row = {'thinking_off': True, 'adaptive': True, 'efforts': efforts}
        assert cli_facts.save(client.command, {'aliases': {'opus': model}, 'models': {model: row}, 'listed': [model]})

    def step(messages):
        return client.create(model='opus', messages=messages, tools=TOOLS,
                             extra_body={'reasoning': {'enabled': True, 'effort': 'xhigh'}})

    def launched(spawn):
        argv = spawn['argv']
        return argv[argv.index('--model') + 1], argv[argv.index('--effort') + 1]

    record('claude-opus-4-7', ['low', 'high'])
    monkeypatch.setattr(directsdk_setup, '_snapshot', directsdk_setup._UNSET)  # a new process
    messages = [{'role': 'user', 'content': 'hello'}]
    first = step(messages)
    assert [launched(s) for s in rig.spawned()] == [('claude-opus-4-7', 'high')]
    record('claude-opus-5-7', ['low', 'medium'])
    second = step(messages + [as_history(first), {'role': 'user', 'content': 'again'}])
    if session:
        assert second.usage.model_dump()['native_admission']['session'] == 'reused' and len(rig.spawned()) == 1
    else:
        assert [launched(s) for s in rig.spawned()] == [('claude-opus-4-7', 'high')] * 2
    monkeypatch.setattr(directsdk_setup, '_snapshot', directsdk_setup._UNSET)  # the next process
    step([{'role': 'user', 'content': 'a new chat'}])
    assert launched(rig.spawned()[-1]) == ('claude-opus-5-7[1m]', 'medium')


def test_a_session_that_falls_back_per_call_keeps_the_snapshot(rig, tmp_path, monkeypatch):  # noqa: F811
    """Both per-call fallbacks of a session step (a full pool, a launch that dies before admission) launch the
    snapshot's model too."""
    from test_directsdk_session import no_session_client
    monkeypatch.setattr(directsdk_setup, '_snapshot', {'aliases': {'opus': 'claude-opus-4-7'}, 'models': {}, 'listed': []})

    def model_of(client):
        client.create(model='opus', messages=[{'role': 'user', 'content': 'hello'}], tools=TOOLS)
        argv = rig.spawned()[-1]['argv']
        assert '--max-turns' in argv  # per call
        return argv[argv.index('--model') + 1]

    assert model_of(no_session_client(rig, tmp_path)) == 'claude-opus-4-7'
    monkeypatch.setattr(directsdk, '_session_admit', lambda session: False)
    assert model_of(rig.client()) == 'claude-opus-4-7'
