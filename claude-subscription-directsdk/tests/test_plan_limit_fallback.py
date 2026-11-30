"""Claude plan-limit refusals only offer fallback to an all-flat-paid chain."""
import pytest

from conftest import PLUGIN_NAME


CODEX = {'provider': 'openai-codex', 'model': 'gpt-6.1-sol'}
ANTHROPIC = {'provider': 'anthropic', 'model': 'claude-opus-5-5'}
OPENROUTER_AUX_ROUTE = {'provider': 'openrouter'}
PLUGIN_MAIN_MODEL = {'provider': PLUGIN_NAME}
CODEX_FALLBACK_CONFIG = {'model': PLUGIN_MAIN_MODEL, 'fallback_providers': [CODEX]}


@pytest.fixture(params=['extra-usage-blocked', 'upstream-400'])
def plan_limit_error(request):
    from directsdk import ClaudeAPIError
    from extra_usage import ClaudeExtraUsageBlocked

    if request.param == 'extra-usage-blocked':
        return ClaudeExtraUsageBlocked('Claude extra usage is blocked')
    return ClaudeAPIError('Third-party apps now draw from your extra usage', 400)


@pytest.fixture
def config_module(monkeypatch):
    from hermes_cli import config

    monkeypatch.delenv('HERMES_DELEGATED_CHILD_CONTEXT', raising=False)
    return config


@pytest.mark.parametrize('config, should_fallback', [
    pytest.param({}, False, id='missing-chain'),
    pytest.param({'fallback_providers': []}, False, id='empty-chain'),
    pytest.param({'fallback_providers': [CODEX]}, True, id='codex-only'),
    pytest.param({'fallback_model': CODEX}, True, id='legacy-codex'),
    pytest.param({'fallback_providers': [CODEX, {
        'provider': ' OpenAI-Codex ', 'model': 'gpt-6.2-sol', 'base_url': ' ',
    }]}, True, id='all-codex'),
    pytest.param({'fallback_providers': [CODEX, ANTHROPIC]}, False, id='mixed-chain'),
    pytest.param({'fallback_providers': [CODEX], 'fallback_model': ANTHROPIC}, False, id='mixed-legacy-chain'),
    pytest.param({'fallback_providers': [{'provider': 'openrouter', 'model': 'openai/gpt-5'}]},
                 False, id='openrouter-only'),
    pytest.param({'fallback_providers': [{**CODEX, 'base_url': 'https://example.invalid/v1'}]},
                 False, id='custom-base-url'),
    pytest.param(None, False, id='non-mapping-config'),
])
def test_plan_limit_fallback_chain(profile, config_module, monkeypatch, plan_limit_error, config, should_fallback):
    if config is not None:
        config = {'model': PLUGIN_MAIN_MODEL, **config}
    monkeypatch.setattr(config_module, 'load_config_readonly', lambda: config)

    verdict = profile.classify_api_error(plan_limit_error)

    assert verdict['reason'] == 'billing'
    assert verdict['retryable'] is False
    assert verdict['should_fallback'] is should_fallback
    context = verdict['error_context']
    assert context['usage_window'] is True
    if plan_limit_error.status_code == 400:
        assert context['display_message'].endswith(f'Upstream said: {plan_limit_error}')
    else:
        assert context['display_message'] == str(plan_limit_error)


@pytest.mark.parametrize('model_config, should_fallback', [
    pytest.param({'model': {'provider': 'anthropic', 'default': 'claude-opus-5-5'}},
                 False, id='anthropic-main'),
    pytest.param({'model': PLUGIN_MAIN_MODEL}, True, id='plugin-main'),
    pytest.param({'model': {'provider': 'openai-codex'}}, True, id='codex-main'),
    pytest.param({'model': {'provider': ' OpenAI-Codex '}}, True, id='normalized-codex-main'),
    pytest.param({}, False, id='missing-model-block'),
    pytest.param({'model': 'openai-codex'}, False, id='model-name-only'),
    pytest.param({'model': {'provider': ' '}}, False, id='blank-main-provider'),
    pytest.param({'model': {'provider': ['openai-codex']}}, False, id='non-string-main-provider'),
])
def test_plan_limit_fallback_main_provider(profile, config_module, monkeypatch, plan_limit_error,
                                          model_config, should_fallback):
    config = {'fallback_providers': [CODEX], **model_config}
    monkeypatch.setattr(config_module, 'load_config_readonly', lambda: config)

    assert profile.classify_api_error(plan_limit_error)['should_fallback'] is should_fallback


@pytest.mark.parametrize('runtime_provider, model_config, should_fallback', [
    pytest.param('anthropic', PLUGIN_MAIN_MODEL, False, id='anthropic-runtime'),
    pytest.param(PLUGIN_NAME, PLUGIN_MAIN_MODEL, True, id='plugin-runtime'),
    pytest.param(' OpenAI-Codex ', PLUGIN_MAIN_MODEL, True, id='codex-runtime'),
    pytest.param(PLUGIN_NAME, ANTHROPIC, False, id='anthropic-config'),
])
def test_plan_limit_fallback_runtime_main_provider(profile, config_module, monkeypatch, plan_limit_error,
                                                  runtime_provider, model_config, should_fallback):
    from agent.auxiliary_client import scoped_runtime_main

    config = {**CODEX_FALLBACK_CONFIG, 'model': model_config}
    monkeypatch.setattr(config_module, 'load_config_readonly', lambda: config)

    with scoped_runtime_main({'provider': runtime_provider, 'model': 'sonnet'}):
        assert profile.classify_api_error(plan_limit_error)['should_fallback'] is should_fallback


@pytest.mark.parametrize('runtime_provider', [
    pytest.param('', id='blank'),
    pytest.param(['openai-codex'], id='non-string'),
])
def test_invalid_runtime_main_provider_vetoes_plan_limit_fallback(profile, config_module, monkeypatch,
                                                                 plan_limit_error, runtime_provider):
    from agent import auxiliary_client

    monkeypatch.setattr(config_module, 'load_config_readonly', lambda: CODEX_FALLBACK_CONFIG)
    monkeypatch.setattr(auxiliary_client, '_read_main_provider', lambda: runtime_provider)

    assert profile.classify_api_error(plan_limit_error)['should_fallback'] is False


def test_unreadable_runtime_main_provider_vetoes_plan_limit_fallback(profile, config_module, monkeypatch,
                                                                    plan_limit_error):
    from agent import auxiliary_client

    def unreadable():
        raise OSError('fixture runtime main provider could not be read')

    monkeypatch.setattr(config_module, 'load_config_readonly', lambda: CODEX_FALLBACK_CONFIG)
    monkeypatch.setattr(auxiliary_client, '_read_main_provider', unreadable)

    assert profile.classify_api_error(plan_limit_error)['should_fallback'] is False


def test_plan_limit_fallback_reaches_core_classifier(profile, config_module, monkeypatch, plan_limit_error):
    from agent.error_classifier import FailoverReason, classify_api_error

    monkeypatch.setattr(config_module, 'load_config_readonly', lambda: CODEX_FALLBACK_CONFIG)

    verdict = classify_api_error(plan_limit_error, provider=PLUGIN_NAME, model='sonnet')

    assert verdict.reason == FailoverReason.billing
    assert verdict.retryable is False
    assert verdict.should_fallback is True
    assert verdict.error_context['usage_window'] is True


@pytest.mark.parametrize('task, chain, should_fallback', [
    pytest.param('compression', [OPENROUTER_AUX_ROUTE], False, id='openrouter'),
    pytest.param('compression', [{'provider': 'openai-codex'}], True, id='codex'),
    pytest.param('compression', [{'provider': 'openai-codex', 'base_url': 'https://example.invalid/v1'}],
                 False, id='custom-base-url'),
    pytest.param('title_generation', 'bad', False, id='non-list'),
    pytest.param('compression', ['bad'], False, id='non-dict-entry'),
    pytest.param('compression', [], True, id='empty-list'),
])
def test_plan_limit_fallback_auxiliary_chain(profile, config_module, monkeypatch, plan_limit_error,
                                             task, chain, should_fallback):
    config = {**CODEX_FALLBACK_CONFIG, 'auxiliary': {task: {'fallback_chain': chain}}}
    monkeypatch.setattr(config_module, 'load_config_readonly', lambda: config)

    assert profile.classify_api_error(plan_limit_error)['should_fallback'] is should_fallback


def test_plugin_auxiliary_default_vetoes_plan_limit_fallback(profile, config_module, monkeypatch, plan_limit_error):
    from hermes_cli import plugins

    monkeypatch.setattr(config_module, 'load_config_readonly', lambda: CODEX_FALLBACK_CONFIG)
    monkeypatch.setattr(plugins, 'get_plugin_auxiliary_tasks', lambda: [
        {'key': 'x', 'defaults': {'fallback_chain': [OPENROUTER_AUX_ROUTE]}},
    ])

    assert profile.classify_api_error(plan_limit_error)['should_fallback'] is False


def test_session_auxiliary_scope_vetoes_plan_limit_fallback(profile, config_module, monkeypatch, plan_limit_error):
    from agent.auxiliary_task_config import session_auxiliary_scope

    monkeypatch.setattr(config_module, 'load_config_readonly', lambda: CODEX_FALLBACK_CONFIG)

    with session_auxiliary_scope({'session_only': {'fallback_chain': [OPENROUTER_AUX_ROUTE]}}):
        assert profile.classify_api_error(plan_limit_error)['should_fallback'] is False


def test_auxiliary_chain_veto_reaches_core_classifier(profile, config_module, monkeypatch, plan_limit_error):
    from agent.error_classifier import classify_api_error

    config = {
        **CODEX_FALLBACK_CONFIG,
        'auxiliary': {'compression': {'fallback_chain': [OPENROUTER_AUX_ROUTE]}},
    }
    monkeypatch.setattr(config_module, 'load_config_readonly', lambda: config)

    verdict = classify_api_error(plan_limit_error, provider=PLUGIN_NAME, model='sonnet')

    assert verdict.should_fallback is False
    assert verdict.error_context['hook_declines_fallback'] is True


def test_unreadable_config_vetoes_plan_limit_fallback(profile, config_module, monkeypatch, plan_limit_error):
    def unreadable():
        raise OSError('fixture config could not be read')

    monkeypatch.setattr(config_module, 'load_config_readonly', unreadable)

    assert profile.classify_api_error(plan_limit_error)['should_fallback'] is False


def test_delegated_context_vetoes_plan_limit_fallback(profile, config_module, monkeypatch, plan_limit_error):
    from agent.delegation_context import delegated_child_context

    monkeypatch.setattr(config_module, 'load_config_readonly', lambda: CODEX_FALLBACK_CONFIG)

    with delegated_child_context():
        assert profile.classify_api_error(plan_limit_error)['should_fallback'] is False


def test_delegated_environment_vetoes_plan_limit_fallback(profile, config_module, monkeypatch, plan_limit_error):
    monkeypatch.setattr(config_module, 'load_config_readonly', lambda: CODEX_FALLBACK_CONFIG)
    monkeypatch.setenv('HERMES_DELEGATED_CHILD_CONTEXT', '1')

    assert profile.classify_api_error(plan_limit_error)['should_fallback'] is False


def test_other_refusal_verdicts_are_unchanged(profile, config_module, monkeypatch):
    from directsdk import RequestRejected
    from directsdk_setup import ClaudeUpstreamConfigError

    def unexpected_config_read():
        pytest.fail('only plan-limit refusals should read the fallback chain')

    monkeypatch.setattr(config_module, 'load_config_readonly', unexpected_config_read)

    assert profile.classify_api_error(RequestRejected('unsupported request')) == {
        'reason': 'format_error', 'retryable': False, 'should_fallback': True,
    }
    assert profile.classify_api_error(ClaudeUpstreamConfigError('invalid upstream')) == {
        'reason': 'format_error', 'retryable': False, 'should_fallback': False,
    }
