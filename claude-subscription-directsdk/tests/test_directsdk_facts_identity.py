"""What the installed Claude Code says about its models never changes a pinned model's request, a short name's model or a
live chat.

A session keeps one native per conversation, keyed by the request body and system prompt; any changed byte rebuilds it
and rewrites the prompt cache. So a pinned model, by id or by short name, sends the same bytes with and without facts, and
a process reads one frozen snapshot, whatever the facts file says later.
"""
import json
import sys

import pytest

import cli_facts
import directsdk
import directsdk_setup
from model_catalog import ALIASES, CONTEXT_WINDOWS, MODEL_CAPABILITIES, native_model
from test_cli_model_facts import _load_plugin
from test_directsdk_session import TOOLS, as_history, rig  # noqa: F401 (fixture)

# An answer that contradicts the pinned table in every field a request reads, and in upstream's record shape names another
# model for each family.
CONTRARY = {
    'aliases': {'opus': 'claude-opus-5-7', 'sonnet': 'claude-sonnet-5-5', 'haiku': 'claude-haiku-4-5', 'fable': 'claude-fable-6'},
    'models': {model: {'thinking_off': not model.startswith('claude-haiku-4'), 'adaptive': model.startswith('claude-haiku-4'),
                       'efforts': ['medium']} for model in (*CONTEXT_WINDOWS, *ALIASES)},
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
    argv = directsdk.native_command(['claude'], model, root, body, 'system', {'mcpServers': {}}, env, session=session)
    return (body, manifest, names, argv, env, (root / 'settings.json').read_bytes(), (root / 'system.md').read_bytes(),
            [model, directsdk._ident_body(body), 'system'], directsdk._step_effort(body))


@pytest.mark.parametrize('canonical', CONTEXT_WINDOWS)
def test_a_pinned_model_sends_the_same_bytes_and_identity_with_and_without_facts(tmp_path, canonical):
    names = [name for name, target in ALIASES.items() if target == canonical]
    for model in dict.fromkeys((canonical, native_model(canonical), canonical.removeprefix('claude-'), 'anthropic/' + canonical, *names)):
        for reasoning in REASONING:
            for auxiliary, session in ((False, True), (False, False), (True, False)):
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
        # Every pinned id and short name, plain and [1m].
        return [(m, profile.get_model_context_length(m), profile.model_capabilities[m]) for m in MODEL_CAPABILITIES], profile.model_aliases

    before = answers(_load_plugin(home, monkeypatch))
    assert cli_facts.save([str(claude)], CONTRARY)
    profile = _load_plugin(home, monkeypatch)
    module = sys.modules[type(profile).__module__]
    assert module._facts_at_start['models'] == CONTRARY['models']  # the contrary answer is what this process runs on
    assert answers(profile) == before


@pytest.mark.parametrize('session', [True, False])
def test_a_new_answer_never_touches_a_live_chat_and_never_moves_a_short_name(rig, tmp_path, monkeypatch, session):  # noqa: F811
    """A new answer recorded mid-chat reuses the same native with the same bytes. After a restart it decides an unpinned
    model's effort, while `opus` stays the pinned model at the effort asked for, whatever the record says."""
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'hermes-home'))
    (tmp_path / 'hermes-home').mkdir()
    client = rig.client()
    if not session:
        client.env['CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE'] = '0'

    def record(opus, efforts):
        rows = {model: {'thinking_off': True, 'adaptive': True, 'efforts': efforts} for model in ('claude-opus-4-7', 'claude-opus-5-6', opus)}
        assert cli_facts.save(client.command, {'aliases': {'opus': opus}, 'models': rows, 'listed': list(rows)})

    def restart():
        monkeypatch.setattr(directsdk_setup, '_snapshot', directsdk_setup._UNSET)

    def step(model, messages):
        response = client.create(model=model, messages=messages, tools=TOOLS,
                                 extra_body={'reasoning': {'enabled': True, 'effort': 'xhigh'}})
        argv = rig.spawned()[-1]['argv']
        return response, (argv[argv.index('--model') + 1], argv[argv.index('--effort') + 1])

    record('claude-opus-4-7', ['low', 'high'])
    restart()
    opening = [{'role': 'user', 'content': 'hello'}]
    first, launched = step('claude-opus-4-7', opening)
    assert launched == ('claude-opus-4-7', 'high')
    assert step('opus', opening)[1] == ('claude-opus-5-6[1m]', 'xhigh')
    record('claude-opus-5-7', ['low', 'medium'])
    second, launched = step('claude-opus-4-7', opening + [as_history(first), {'role': 'user', 'content': 'again'}])
    if session:
        assert second.usage.model_dump()['native_admission']['session'] == 'reused' and len(rig.spawned()) == 2
    else:
        assert launched == ('claude-opus-4-7', 'high')
    restart()
    assert step('claude-opus-4-7', [{'role': 'user', 'content': 'a new chat'}])[1] == ('claude-opus-4-7', 'medium')
    assert step('opus', [{'role': 'user', 'content': 'a new chat'}])[1] == ('claude-opus-5-6[1m]', 'xhigh')
