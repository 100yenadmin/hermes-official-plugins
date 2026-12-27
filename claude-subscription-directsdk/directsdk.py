"""Request-scoped Claude Code transport with host-owned HTTP admission."""
from __future__ import annotations

import asyncio
import atexit
import base64
import copy
from collections import OrderedDict, deque
from contextlib import suppress
import hashlib
import hmac
import inspect
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import weakref
from types import SimpleNamespace

try:
    from . import concurrency
    from .admission import Admission, DateMemory
    from .cli_facts import npm_modules, update_hint
    from .model_catalog import accepts_thinking_disable, names_foreign_model, native_model, supported_effort, supports_adaptive_thinking
    from .process_tree import kill_process_tree, own_process_group, unreaped
    from .directsdk_setup import (
        CONSOLE_KEY_HINT, ClaudeCodeLoggedOut, INSTALL_HINT, installed_facts, logged_out_message, missing_hint, PLUGIN_ID, _resolve as resolve_claude,
        apply_config_dir, apply_pool_login, apply_profile_credential, pool_login,
        is_console_api_key,
        apply_traffic_policy, check_extra_usage, drop_api_credentials, egress_env, login_confirmed_signed_in, max_concurrent, observe_rate_limit,
        pool_has_another_login, reap_orphaned_refresh_lock, refresh_in_flight, relay, resolve_upstream, scrub_hermes_internal_env, Upstream,
        wait_out_refresh)
    from .directsdk_setup import session_mode_enabled, session_pool, claude_guidance_enabled, settle_answers_enabled, early_opener_enabled, drop_open_turn_thinking_enabled, rebuild_boundary_mark_enabled, QUIET_TRAFFIC
except ImportError:
    import concurrency
    from admission import Admission, DateMemory
    from cli_facts import npm_modules, update_hint
    from model_catalog import accepts_thinking_disable, names_foreign_model, native_model, supported_effort, supports_adaptive_thinking
    from process_tree import kill_process_tree, own_process_group, unreaped
    from directsdk_setup import (
        CONSOLE_KEY_HINT, ClaudeCodeLoggedOut, INSTALL_HINT, installed_facts, logged_out_message, missing_hint, PLUGIN_ID, _resolve as resolve_claude,
        apply_config_dir, apply_pool_login, apply_profile_credential, pool_login,
        is_console_api_key,
        apply_traffic_policy, check_extra_usage, drop_api_credentials, egress_env, login_confirmed_signed_in, max_concurrent, observe_rate_limit,
        pool_has_another_login, reap_orphaned_refresh_lock, refresh_in_flight, relay, resolve_upstream, scrub_hermes_internal_env, Upstream,
        wait_out_refresh)
    from directsdk_setup import session_mode_enabled, session_pool, claude_guidance_enabled, settle_answers_enabled, early_opener_enabled, drop_open_turn_thinking_enabled, rebuild_boundary_mark_enabled, QUIET_TRAFFIC

# Read at import and written next to each request's tools.json: Hermes imports this module from a frozen copy in
# the temp directory, and a temp cleaner can remove that copy while the process runs (hermes-agent#156493).
INERT_MCP = Path(__file__).with_name('inert_mcp.py').read_text(encoding='utf-8')


logger = logging.getLogger(__name__)


# Hermes picks retry vs fallback from an error's status_code (main loop and auxiliary ladder alike).
class ClaudeCodeMissing(RuntimeError):
    """The official Claude Code CLI this transport drives is not installed (or not on PATH)."""
    status_code = 503


def _request_id(value):
    """Only a bounded opaque ID may enter diagnostics, never arbitrary header contents."""
    return value if isinstance(value, str) and re.fullmatch(r'req_[A-Za-z0-9_-]{1,124}', value) else None


CACHE_WRITE_TIERS = ('ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens')


def cache_write_tiers(usage):
    """The API's split of a request's cache writes by tier (``usage.cache_creation``), its two counts only.

    A counter native did not report, or reported as anything but a count, stays absent: unknown, never 0.
    """
    creation = usage.get('cache_creation')
    if not isinstance(creation, dict):
        return {}
    return {key: n for key in CACHE_WRITE_TIERS if type(n := creation.get(key)) is int and n >= 0}


# Anthropic's 400 when a model needs a newer Claude Code than the one that sent the request.
CLI_TOO_OLD = re.compile(r'version\s+\S+\s+or\s+(?:newer|later|higher)\s+is\s+required'
                         r'|claude code\b.{0,80}\bdoes not support this model', re.IGNORECASE)
CLI_TOO_OLD_HINT = 'This model needs a newer Claude Code: run `%s`, then send your message again.'


class ClaudeAPIError(RuntimeError):
    """A failed upstream or native-answered request; status_code is None when there is no HTTP equivalent."""

    def __init__(self, message, status_code=None, *, request_id=None, resets_at=None, plan_window=None, cli=None):
        self.cli_too_old = status_code == 400 and bool(CLI_TOO_OLD.search(message))
        if self.cli_too_old:
            message = CLI_TOO_OLD_HINT % update_hint(cli) + ' ' + message
        request_id = _request_id(request_id)
        if request_id:
            message += f' (request_id={request_id})'
        super().__init__(message)
        self.status_code = status_code
        self.request_id = request_id
        # Core reads a limit's reopening (epoch seconds) from body['resets_at']; native's own text names a
        # clock time (`resets 3:45pm`) that core cannot parse.
        self.body = {'resets_at': resets_at} if resets_at else None
        # The rejected window's own headers, where Hermes reads every provider's: a spent plan window moves a pooled
        # login on this first 429 (retrying the used-up login only repeats the answer). No other header rides along.
        if plan_window:
            self.response = SimpleNamespace(status_code=status_code, headers=dict(plan_window), text='',
                                            json=lambda: {})


# The relay records a transport failure as an exception class name (``UpstreamIdle``,
# ``ConnectionResetError``). Core's classifier reads the message, not this plugin's types, so a
# status-less wrapper used to reach it as an unclassifiable error: no same-provider retry, no
# fallback, and no compression network-failure guard (#396). Name the failure with wording core
# already matches, keeping the original label for reports. Mid-stream failures use core's
# premature-close wording, never its server-disconnect wording: on a large session with a
# non-reasoning model core reads a disconnect as a probable context overflow and compresses.
_TRANSPORT_PHRASES = {
    "UpstreamIdle": "response ended prematurely",
    "ConnectionResetError": "connection reset",
    "ConnectionAbortedError": "connection reset",
    "RemoteDisconnected": "connection reset",  # hung up without answering
    "BrokenPipeError": "connection reset",
    "RemoteProtocolError": "response ended prematurely",
    "LocalProtocolError": "response ended prematurely",
    "IncompleteRead": "response ended prematurely",
    "ConnectionRefusedError": "connection refused",
    # A plain OSError carries its network errno in the label (admission.failure_label), and a failed name
    # lookup is socket.gaierror: connect failures, never a disconnect (#549).
    "ENETUNREACH": "network is unreachable",
    "ENETDOWN": "network is unreachable",
    "EHOSTUNREACH": "no route to host",
    "EHOSTDOWN": "no route to host",
    "ENETRESET": "connection reset",
    "gaierror": "getaddrinfo failed",
    "SSLError": "connection reset",
    "SSLEOFError": "connection reset",
    "SSLZeroReturnError": "connection reset",
    "TimeoutError": "timed out",
    "socket.timeout": "timed out",
}


def transport_phrase(failure):
    """Canonical transport wording for a relay failure label, or "" when it names no transport."""
    if not isinstance(failure, str) or not failure:
        return ""
    return _TRANSPORT_PHRASES.get(failure.rsplit(".", 1)[-1], "")


class RequestRejected(ValueError):
    """A request this transport cannot serve, refused before Claude Code starts: the same input fails every time."""


class ClaudeModelNotFound(RequestRejected):
    """Another vendor's model id (`gpt-5.1`, `gemini-3-pro`), refused before Claude Code starts.

    Native has no route for it: it would spawn and send the turn upstream only for Anthropic's 404, which core
    reads as an unknown, retryable error. The profile classifies this type as `model_not_found`.
    """
    status_code = 404

    def __init__(self, model):
        super().__init__(f'Model not found for provider claude-subscription-directsdk-experimental: {model!r} '
                         'is not a Claude model')


# Native's own error codes for errors it answers without a relayed upstream status.
NATIVE_ERROR_STATUS = {
    'rate_limit': 429,  # plan/session limit ("You've hit your session limit")
    'billing_error': 402,
    'authentication_failed': 401,
    'overloaded': 529,
    'server_error': 503,  # native's code for capacity, 5xx and OAuth-refresh races: transient
}

# An error Anthropic sends inside a 200 stream, by the status it gives the same error before the headers.
STREAM_ERROR_STATUS = {'rate_limit_error': 429, 'overloaded_error': 529, 'api_error': 500, 'timeout_error': 504}


def _upstream_error(admission, native_error, cli, exited=None):
    """The error for a request that brought back no whole answer, per call and in a session alike. ``exited`` says how
    native ended when it did so without a word of its own."""
    # Native's last error is the admission denial; name the first attempt's outcome so reports are diagnosable.
    failure = ''
    if admission.failure:
        failure = f', relay failure {admission.failure}'
        if admission.failure_source:
            failure += f' during {admission.failure_source}'
    first = ('first' if admission.used else 'no') + f' upstream attempt: status {admission.status}, capture ' + ('complete' if admission.capture.complete else 'incomplete') + failure + f', native retries denied: {admission.denied}'
    if admission.error_text():
        first += ', upstream said: ' + admission.error_text()[:500]
    # The first attempt's real HTTP status; a 200 cut short or a relay failure has none.
    status = admission.status if isinstance(admission.status, int) and admission.status >= 400 else \
        STREAM_ERROR_STATUS.get(str(admission.capture.error.get('type')))
    said, failed = native_error, admission.failure
    if failed and said and 'ANTHROPIC_BASE_URL' in said:
        # Native saw only this relay hang up and blames "the gateway", which is this relay.
        said = ('Could not reach ' if admission.failure_source == 'upstream_connect' else 'Lost the connection to ') + str(admission.upstream.hostname)
    elif not failed and not said and status is None and exited:
        said = exited
    elif not failed and admission.status == 200 and not admission.capture.error:
        failed = 'IncompleteRead'  # the stream just stopped, with no fault to name
    message = f'Incomplete upstream response ({first})' + (': ' + said if said else '')
    phrase = transport_phrase(failed)
    if phrase and phrase not in message.lower():
        # Keep the transport class visible to core's message-based classifier.
        message += f' [{phrase}]'
    return ClaudeAPIError(message, status, request_id=admission.request_id, resets_at=admission.reset_at,
                          plan_window=admission.plan_window, cli=cli)


CARRIER = 'claude-subscription-directsdk-experimental.native_assistant'
PREFIX = 'mcp__hermes__'
# Claude-only notes for agent steps (requests with tools), at the end of the joined system text: the session id and
# system.md are both made from that text, so a session never runs with a system file that differs from its identity.
GUIDANCE = (
    'Notes from the Claude harness:\n'
    '- Whenever you are about to use tools, first write one short plain sentence saying what you are about to do, '
    'then make the tool call. Tools can be slow, so this tells the user you are on it. On longer work, add a '
    'one-line update when you find something, change course or get blocked. Skip it only for plain conversation '
    'with no tools, or when the user asks for quiet. This is not narration of every tool call.\n'
    '- Text inside <system-reminder> tags in the conversation is added by the harness, not written by the user.\n'
    '- Updates may be shown only briefly, so put everything the user needs in your final message.')
SETTLE = ('\n- Treat answers you have already given as settled. On later turns, think about what the user is asking '
          'now, and revisit an earlier answer only if the user asks about it or points out a problem with it.')


def with_guidance(system):
    """An agent step's system text with the Claude harness notes at its end."""
    block = GUIDANCE + (SETTLE if settle_answers_enabled() else '')
    return system + '\n\n' + block if system else block


def _hermes_interim_agent():
    """The nearest request agent on this thread, without retaining its caller frames."""
    frame = None
    try:
        frame = sys._getframe(1)
        for _ in range(64):
            if frame is None:
                break
            agent = frame.f_locals.get('agent')
            if (callable(getattr(agent, '_emit_interim_assistant_message', None))
                    and callable(getattr(agent, '_record_delivered_interim_text', None))
                    and callable(getattr(agent, '_interim_text_was_delivered', None))):
                return agent if getattr(agent, 'interim_assistant_callback', None) is not None else None
            frame = frame.f_back
    except Exception:
        return None
    finally:
        del frame
    return None


def _hermes_interim_text(interim_agent, text):
    """``text`` as Hermes shows a tool step's text at step end (bare-marker drop, then the storage boundary's
    think-strip and secret redaction), or None when Hermes' helpers are unavailable."""
    try:
        from agent.chat_completion_helpers import _assistant_content_for_storage
        from agent.conversation_loop import _STALE_MARKER_RE
        if _STALE_MARKER_RE.fullmatch(text.strip()):
            return ''
        visible = _assistant_content_for_storage(interim_agent, SimpleNamespace(content=text))
        return visible if isinstance(visible, str) else None
    except Exception:
        return None


def _finished_sentence(text):
    """Whether ``text`` ends a sentence, so no token, key block or tag runs on into the step's later text."""
    return text.rstrip().rstrip('"\'\u201d\u2019)]*_`').endswith(('.', '!', '?', ':', '\u2026', '\u3002', '\uff01', '\uff1f'))


class Object(SimpleNamespace):
    def model_dump(self, **_):
        def unpack(v):
            if isinstance(v, Object):
                return {k: unpack(x) for k, x in vars(v).items()}
            if isinstance(v, list):
                return [unpack(x) for x in v]
            return copy.deepcopy(v)
        return unpack(self)


def obj(value):
    if isinstance(value, dict):
        return Object(**{k: copy.deepcopy(v) if k in ('reasoning_details', 'native_usage') else obj(v) for k, v in value.items()})
    if isinstance(value, list):
        return [obj(v) for v in value]
    return value


_UNPARSED_ARGUMENTS_CAP = 2000


def _finite_argument_number(text):
    number = float(text)
    if not math.isfinite(number):
        raise ValueError('non-finite number')
    return number


def _parse_tool_arguments(args):
    """Return the wire input and, for a fallback, its reason and exact source text."""
    if not isinstance(args, str):
        return args, None
    try:
        parsed = json.loads(args, parse_float=_finite_argument_number, parse_constant=_finite_argument_number)
    except ValueError as err:
        logger.warning('Malformed JSON in assistant tool_calls arguments (%s); preserving bounded raw text', err)
        return {'_unparsed_arguments': args[:_UNPARSED_ARGUMENTS_CAP]}, ('unparsed', args)
    if not isinstance(parsed, dict):
        # A tool_use input must be an object: a list or scalar would 400 every retry of the same history.
        logger.warning('Assistant tool_calls arguments are JSON %s, not an object; preserving bounded raw text',
                       type(parsed).__name__)
        return {'_unparsed_arguments': args[:_UNPARSED_ARGUMENTS_CAP]}, ('non-object', args)
    return parsed, None


def projection(message, *, for_comparison=False):
    calls = []
    for tc in message.get('tool_calls') or []:
        f = tc['function']
        wire_input, fallback = _parse_tool_arguments(f['arguments'])
        call = {'id': tc['id'], 'name': f['name'], 'input': wire_input}
        if for_comparison and fallback is not None:
            # Keep provenance outside input, where a valid object could imitate it.
            call['argument_fallback'] = fallback
        calls.append(call)
    return {'content': (message.get('content') or '').strip(), 'tool_calls': calls}


_ANTHROPIC_IMAGE_MEDIA_TYPES = frozenset({'image/jpeg', 'image/png', 'image/gif', 'image/webp'})
_DATA_BASE64_URL_RE = re.compile(r'^data:([^,]*?);base64,(.*)$', re.IGNORECASE | re.DOTALL)
_IMAGE_MAGIC = (
    (((0, b'\x89PNG\r\n\x1a\n'),), 'image/png'),
    (((0, b'\xff\xd8\xff'),), 'image/jpeg'),
    (((0, b'GIF87a'),), 'image/gif'),
    (((0, b'GIF89a'),), 'image/gif'),
    (((0, b'RIFF'), (8, b'WEBP')), 'image/webp'),
    (((0, b'BM'),), 'image/bmp'),
    (((0, b'II*\x00'),), 'image/tiff'),
    (((0, b'MM\x00*'),), 'image/tiff'),
    (((0, b'\x00\x00\x01\x00'),), 'image/x-icon'),
)
_AVIF_BRANDS = frozenset({b'avif', b'avis', b'av01'})
_HEIC_BRANDS = frozenset({b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1', b'heim', b'heis'})


_IMAGE_ENCODINGS = OrderedDict()
_IMAGE_ENCODINGS_LOCK = threading.Lock()


def _validated_image_media(data):
    """Cache validity and magic bytes' MIME by digest, keeping no image data in memory."""
    if not isinstance(data, str):
        return None
    key = hashlib.sha256(data.encode('utf-8', 'surrogatepass')).digest()
    with _IMAGE_ENCODINGS_LOCK:
        if key not in _IMAGE_ENCODINGS:
            try:
                raw = ''.join(data.split())
                raw = base64.b64decode(raw + '=' * (-len(raw) % 4), validate=True)
                _IMAGE_ENCODINGS[key] = (_sniff_image_media_type(raw) or '') if raw else None
            except ValueError:
                _IMAGE_ENCODINGS[key] = None
        _IMAGE_ENCODINGS.move_to_end(key)
        if len(_IMAGE_ENCODINGS) > 256:
            _IMAGE_ENCODINGS.popitem(last=False)
        return _IMAGE_ENCODINGS[key]


def _sniff_image_media_type(raw):
    """Detect image MIME from magic bytes; None when unrecognised."""
    if not raw:
        return None
    for conditions, mime in _IMAGE_MAGIC:
        if all(raw[off:off + len(sig)] == sig for off, sig in conditions):
            return mime
    if len(raw) >= 12 and raw[4:8] == b'ftyp':
        box_size = int.from_bytes(raw[:4], 'big')
        limit = 16 if box_size < 16 else min(box_size, len(raw))
        brands = {raw[8:12]} | {raw[i:i + 4] for i in range(16, limit - 3, 4)}
        if brands & _AVIF_BRANDS:
            return 'image/avif'
        if brands & _HEIC_BRANDS:
            return 'image/heic'
    head = raw[:512].lstrip(b'\xef\xbb\xbf \t\r\n').lower()
    if head.startswith((b'<?xml', b'<svg')) and b'<svg' in head:
        return 'image/svg+xml'
    return None


def _normalize_declared_media_type(media):
    if not isinstance(media, str):
        return ''
    cleaned = media.split(';', 1)[0].strip().lower()
    return 'image/jpeg' if cleaned == 'image/jpg' else cleaned


def _normalize_base64_image(media, data, *, template=None):
    """Match base64 image media_type to actual bytes, or degrade unsendable images to a text hint
    so one mislabeled/unsupported image in history does not hard-400 every later turn."""
    declared = _normalize_declared_media_type(media)
    sniffed = _validated_image_media(data)
    if sniffed is None:
        hint = {'type': 'text', 'text': '[Image not attached: invalid base64 image data.]'}
        if template and 'cache_control' in template:
            hint['cache_control'] = copy.deepcopy(template['cache_control'])
        return hint
    effective = sniffed or declared
    if effective not in _ANTHROPIC_IMAGE_MEDIA_TYPES:
        hint = {'type': 'text', 'text': f'[Image not attached: unsupported image format ({effective or "unknown"}).]'}
        if template and 'cache_control' in template:
            hint['cache_control'] = copy.deepcopy(template['cache_control'])
        return hint
    if template is not None:
        out = copy.deepcopy(template)
        out['source']['media_type'] = effective
        return out
    return {'type': 'image', 'source': {'type': 'base64', 'media_type': effective, 'data': data}}


def content_blocks(content):
    if content is None:
        return []
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}] if content else []
    result = []
    for block in content:
        kind = block.get('type')
        if kind == 'text':
            result.append(copy.deepcopy(block))
        elif kind == 'image_url':
            url = block['image_url']['url']
            if not isinstance(url, str):
                # A malformed value must take the plugin's rejection path, not raise a raw
                # TypeError/AttributeError/KeyError out of the URL prefix check below.
                raise RequestRejected('Only base64 data image_url inputs are supported')
            if url[:8].lower().startswith(('http://', 'https://')):
                # Native routing passes remote URLs through; the transport never fetches. A hint
                # keeps the turn alive where an error would fail every retry of the same history.
                result.append({'type': 'text', 'text': f'[Image not attached: remote URL {url}. '
                               'Call vision_analyze with this URL to see it.]'})
                continue
            match = _DATA_BASE64_URL_RE.match(url)
            if not match:
                raise RequestRejected('Only base64 data image_url inputs are supported')
            result.append(_normalize_base64_image(match.group(1), match.group(2)))
        elif kind == 'image':
            source = block.get('source')
            if isinstance(source, dict) and source.get('type') == 'base64':
                result.append(_normalize_base64_image(source.get('media_type'), source.get('data'), template=block))
            else:
                result.append(copy.deepcopy(block))
        elif kind == 'tool_result':
            copied = copy.deepcopy(block)
            if isinstance(copied.get('content'), list):
                # Native tool results also allow search_result and tool_reference, which
                # aren't top-level inputs. Only apply the image conversion to images.
                for i, part in enumerate(copied['content']):
                    if isinstance(part, dict) and part.get('type') in ('image', 'image_url'):
                        copied['content'][i] = content_blocks([part])[0]
            result.append(copied)
        elif kind == 'document':
            result.append(copy.deepcopy(block))
        else:
            raise RequestRejected(f'Unsupported content block: {kind}')
    return result


def conversation_session_id(system, frames):
    """A native session id that stays the same for every request of one conversation.

    Derived from what the conversation starts with (the system prompt and the first frame), which every
    request replays unchanged until compaction rewrites the history (a cache boundary anyway)."""
    first = frames[0]['message'] if frames else None
    digest = hashlib.sha256(json.dumps([system, first], sort_keys=True, ensure_ascii=False).encode('utf-8')).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


def _normalize_history_tool_ids(frames):
    """Map foreign IDs only on the outgoing wire; keep calls/results paired.

    Anthropic rejects IDs containing e.g. ':' from another provider's history.
    Preserve valid native IDs (and signed replay blocks), reserve them before
    assigning deterministic foreign IDs, and avoid collisions in this request.
    Never rewrite the source history, tool arguments, or result bodies.
    """
    references = []
    for frame in frames:
        for block in frame['message']['content']:
            field = {'tool_use': 'id', 'tool_result': 'tool_use_id'}.get(block.get('type'))
            if field is None:
                continue
            tool_id = block.get(field)
            if not isinstance(tool_id, str) or not tool_id:
                raise RequestRejected('Tool call/result IDs must be nonempty strings')
            references.append((block, field, tool_id))
    original_ids = {tool_id for _, _, tool_id in references}
    used = {tool_id for tool_id in original_ids if re.fullmatch(r'[a-zA-Z0-9_-]+', tool_id)}
    mapping = {}
    for tool_id in sorted(original_ids - used):
        base = 'toolu_hermes_' + hashlib.sha256(tool_id.encode('utf-8')).hexdigest()[:32]
        candidate, suffix = base, 0
        while candidate in used:
            suffix += 1
            candidate = f'{base}_{suffix}'
        mapping[tool_id] = candidate
        used.add(candidate)
    for block, field, tool_id in references:
        if tool_id in mapping:
            block[field] = mapping[tool_id]


def prepare_history(messages, names=None, *, fallbacks_by_frame=None):
    system, frames = [], []
    for message in messages:
        role = message.get('role')
        if role in ('system', 'developer'):
            if frames:
                raise RequestRejected('System/developer messages must precede conversation history')
            if not isinstance(message.get('content'), str):
                raise RequestRejected('System content must be text')
            system.append(message['content'])
            continue
        if role == 'assistant':
            projected = projection(message, for_comparison=True)
            calls = projected['tool_calls']
            fallbacks = [(i, call['argument_fallback']) for i, call in enumerate(calls)
                         if 'argument_fallback' in call]
            details = message.get('reasoning_details') or []
            carriers = [d for d in details if isinstance(d, dict) and d.get('type') == CARRIER]
            if carriers:
                if len(carriers) != 1 or carriers[0].get('version') != 1:
                    raise RequestRejected('Unsupported native assistant carrier version')
                carrier = carriers[0]
                expected = {**carrier['projection'], 'content': carrier['projection']['content'].strip()}
                if not fallbacks and projected == expected:
                    for native in carrier['messages']:
                        native = copy.deepcopy(native)
                        # Native sizes its local "Prompt is too long" gate from the newest assistant
                        # message's `usage`. A replayed frame keeps the usage of the request that made it,
                        # so after Hermes compresses the history it still reports the old size and native
                        # refuses locally without sending (#92). `usage` is local metadata, never on the wire.
                        native.pop('usage', None)
                        frames.append({'type': 'assistant', 'message': native})
                    continue
                # Host compaction/hooks own visible history. Never restore stale
                # pre-edit blocks or attach their signatures to rewritten content.
            blocks = content_blocks(message.get('content'))
            if fallbacks_by_frame is not None and fallbacks:
                fallbacks_by_frame[len(frames)] = fallbacks
            for call in calls:
                # Inverse of the result mapping: a call outside the inventory (#39) replays as the model named it.
                name = call['name']
                if names is None or name in names:
                    name = PREFIX + (names.get(name, name) if isinstance(names, dict) else name)
                blocks.append({'type': 'tool_use', 'id': call['id'], 'name': name, 'input': call['input']})
        elif role == 'tool':
            role = 'user'
            blocks = [{'type': 'tool_result', 'tool_use_id': message['tool_call_id'],
                       'content': message.get('content') if isinstance(message.get('content'), str) else content_blocks(message.get('content'))}]
            if message.get('is_error') is not None:
                blocks[0]['is_error'] = bool(message['is_error'])
        elif role == 'user':
            blocks = content_blocks(message.get('content'))
        else:
            raise RequestRejected(f'Unsupported message role: {role}')
        if frames and frames[-1]['type'] == role and role == 'user':
            frames[-1]['message']['content'].extend(blocks)
        else:
            frames.append({'type': role, 'message': {'role': role, 'content': blocks}})
    if not frames or frames[-1]['type'] != 'user' or not frames[-1]['message']['content']:
        raise RequestRejected('History must end in a nonempty user/tool-result message; assistant prefill is unsupported')
    _normalize_history_tool_ids(frames)
    return '\n\n'.join(system), frames


_BANNED_TOP_LEVEL = ('oneOf', 'allOf', 'anyOf')


def normalize_input_schema(schema):
    """Anthropic's validator hard-400s on top-level oneOf/allOf/anyOf and on the null branch of
    nullable unions. The host normalizes both in ``agent.anthropic_message_convert``, but only for
    ``api_mode='messages'``; this transport is ``chat_completions``, so mirror it here. The
    combinators are advisory (handlers re-validate their arguments); nested unions stay untouched."""
    from tools.schema_sanitizer import strip_nullable_unions
    normalized = strip_nullable_unions(schema, keep_nullable_hint=False)
    if any(key in normalized for key in _BANNED_TOP_LEVEL):
        normalized = {k: v for k, v in normalized.items() if k not in _BANNED_TOP_LEVEL}
        normalized.setdefault('type', 'object')
    if normalized.get('type') == 'object' and not isinstance(normalized.get('properties'), dict):
        normalized = {**normalized, 'properties': {}}
    return normalized


# Native structured output (`output_config.format`) 400s on these keywords (live-probed): numeric
# bounds on integer/number, size bounds on object, array bounds other than `minItems` 0/1, and an
# `enum` beside a `type` list (a nullable enum, whose members are checked against the whole list).
# The reply is validated against the caller's full schema by Hermes (agent/plugin_llm.py), so
# dropping them from the wire keeps them enforced, and the enum or the remaining keywords still
# steer the model. Without this, core retries the request without a schema and every structured
# call is paid twice.
_NUMERIC_BOUNDS = ('minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum', 'multipleOf')
_UNSUPPORTED_FORMAT_KEYS = {
    'integer': _NUMERIC_BOUNDS,
    'number': _NUMERIC_BOUNDS,
    'array': ('maxItems', 'uniqueItems'),
    'object': ('minProperties', 'maxProperties'),
}


def native_format_schema(node):
    """A copy of a JSON Schema without the keywords native structured output rejects."""
    if isinstance(node, list):
        return [native_format_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    declared = node.get('type')
    kinds = declared if isinstance(declared, list) else [declared]
    dropped = {key for kind in kinds if isinstance(kind, str) for key in _UNSUPPORTED_FORMAT_KEYS.get(kind, ())}
    if isinstance(declared, list) and 'enum' in node:
        dropped.add('type')
    out = {key: native_format_schema(value) for key, value in node.items() if key not in dropped}
    # Native takes `minItems` 0 or 1 only; 1 is the nearest constraint it accepts (validation keeps the real one).
    if 'array' in kinds and isinstance(out.get('minItems'), int) and out['minItems'] > 1:
        out['minItems'] = 1
    return out


def request_body(kwargs, facts=None):
    """``facts``: the installed Claude Code's model facts (cli_facts), which decide the thinking policy and effort
    levels of models the plugin does not pin."""
    allowed = {'model', 'messages', 'tools', 'stream', 'stream_options', 'max_tokens', 'max_completion_tokens',
               'temperature', 'top_p', 'stop', 'extra_body', 'extra_headers', 'timeout', 'tool_choice', 'parallel_tool_calls', 'n', 'response_format',
               'hermes_auxiliary', 'hermes_cache_ttl'}
    unknown = set(kwargs) - allowed
    if unknown:
        raise RequestRejected('Unsupported request parameters: ' + ', '.join(sorted(unknown)))
    # Hermes Relay attaches host tracing to chat-completions clients. Keep it host-local:
    # never project it into generation fields or override the official CLI's identity.
    headers = kwargs.get('extra_headers')
    if headers is not None and (not isinstance(headers, dict) or any(
            not isinstance(key, str) or key.lower() != 'traceparent' or not isinstance(value, str)
            for key, value in headers.items())):
        raise RequestRejected('extra_headers supports host traceparent metadata only')
    if kwargs.get('n', 1) != 1 or kwargs.get('tool_choice', 'auto') not in ('auto', None):
        raise RequestRejected('Only n=1 and tool_choice=auto are supported')
    if kwargs.get('parallel_tool_calls') is False:
        raise RequestRejected('parallel_tool_calls=False is unsupported')
    if kwargs.get('stream_options') not in (None, {}, {'include_usage': True}, {'include_usage': False}):
        raise RequestRejected('Unsupported stream_options')
    extra = kwargs.get('extra_body')
    if extra is None:
        extra = {}
    if not isinstance(extra, dict):
        raise RequestRejected('extra_body must be an object')
    unknown_extra = set(extra) - {'max_tokens', 'temperature', 'top_p', 'stop_sequences', 'reasoning', 'response_format'}
    if unknown_extra:
        raise RequestRejected('Unsupported extra_body fields: ' + ', '.join(sorted(unknown_extra)))
    body = copy.deepcopy(extra)
    reasoning = body.pop('reasoning', None)
    if reasoning is not None:
        if not isinstance(reasoning, dict) or set(reasoning) - {'enabled', 'effort'}:
            raise RequestRejected('reasoning supports enabled and effort only')
        if 'enabled' in reasoning and type(reasoning['enabled']) is not bool:
            raise RequestRejected('reasoning.enabled must be boolean')
        from agent.reasoning_effort import clamp_effort
        effort = clamp_effort(reasoning.get('effort'), ('none', 'low', 'medium', 'high', 'xhigh', 'max'))
        if effort not in (None, 'none', 'low', 'medium', 'high', 'xhigh', 'max'):
            raise RequestRejected('Unsupported native reasoning effort')
        if reasoning.get('enabled') is False or effort == 'none':
            if supports_adaptive_thinking(kwargs.get('model'), facts) and kwargs.get('hermes_auxiliary') is not True:
                # A conversation step keeps thinking on at the lowest effort: Hermes turns reasoning off for single
                # turns (its voice-turn route, a thinking-only truncation's continuation), and toggling the thinking
                # parameters drops the conversation's message cache, a full history rewrite each way. Effort alone
                # keeps it (owner decision 2026-11-23: it adds thinking, never removes any). Auxiliary one-shots
                # share no conversation cache and keep the off below.
                body['thinking'] = {'type': 'adaptive', 'display': 'summarized'}
                body['output_config'] = {'effort': supported_effort(kwargs.get('model'), 'low', facts)}
            elif accepts_thinking_disable(kwargs.get('model'), facts):
                body['thinking'] = {'type': 'disabled'}
                # Native clear-thinking context edits are invalid when thinking is disabled.
                body['context_management'] = {'edits': []}
            else:
                # The disable is impossible here, and with no effort native thinks at its default
                # (hundreds to ~1k reasoning tokens on a short structured answer, 2x the latency).
                # The lowest effort is the nearest "off": it reaches --effort below.
                body['output_config'] = {'effort': supported_effort(kwargs.get('model'), 'low', facts)}
        else:
            # Routes without adaptive thinking (Haiku 4.5) 400 on the block; their own
            # default thinking plus the effort signal below stand in for it.
            if reasoning.get('enabled') is True and supports_adaptive_thinking(kwargs.get('model'), facts):
                # 4.7+ defaults thinking.display to "omitted" (empty thinking + signature only),
                # which leaves Hermes' reasoning panel blank. Mirror core's anthropic_adapter.
                body['thinking'] = {'type': 'adaptive', 'display': 'summarized'}
            if effort:
                body['output_config'] = {'effort': supported_effort(kwargs.get('model'), effort, facts)}
    # Pop the extra_body contract first, then prefer an explicit non-None response_format.
    # kwargs.get('response_format', body.pop(...)) evaluated the default eagerly and dropped
    # the schema when a caller passed response_format=None (a common SDK default).
    extra_response_format = body.pop('response_format', None)
    response_format = kwargs.get('response_format') or extra_response_format
    if response_format and response_format.get('type') != 'text':
        if response_format.get('type') != 'json_schema':
            raise RequestRejected('Only json_schema structured output is supported')
        schema = response_format.get('json_schema', {}).get('schema')
        if not isinstance(schema, dict):
            raise RequestRejected('response_format requires a JSON Schema object')
        body.setdefault('output_config', {})['format'] = {'type': 'json_schema', 'schema': native_format_schema(schema)}
    for key in ('max_tokens', 'temperature', 'top_p'):
        if kwargs.get(key) is not None:
            body[key] = kwargs[key]
    if kwargs.get('max_completion_tokens') is not None:
        if 'max_tokens' in body:
            raise RequestRejected('Specify only one output-token limit')
        body['max_tokens'] = kwargs['max_completion_tokens']
    if kwargs.get('stop') is not None:
        stop = kwargs['stop']
        body['stop_sequences'] = [stop] if isinstance(stop, str) else stop
    for key in ('temperature', 'top_p'):
        if key in body and (isinstance(body[key], bool) or not isinstance(body[key], (int, float)) or not math.isfinite(body[key]) or not 0 <= body[key] <= 1):
            raise RequestRejected(f'{key} must be finite and between zero and one')
        # Subscription models reject sampling controls, including Hermes' title
        # generator default. Match the host's sampling-forbidden model behavior.
        body.pop(key, None)
    if 'max_tokens' in body and (type(body['max_tokens']) is not int or body['max_tokens'] < 1):
        raise RequestRejected('max_tokens must be a positive integer')
    if 'stop_sequences' in body and (not isinstance(body['stop_sequences'], list) or not all(isinstance(x, str) and x for x in body['stop_sequences'])):
        raise RequestRejected('stop_sequences must be a list of nonempty strings')
    manifest, tools, names = [], [], {}
    native_names = {}
    for tool in kwargs.get('tools') or []:
        if tool.get('type') != 'function':
            raise RequestRejected('Only function tools are supported')
        f = tool['function']
        name = f['name']
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name) or name in names:
            raise RequestRejected('Tool names must be unique ASCII identifiers of at most 64 characters')
        if f.get('strict'):
            raise RequestRejected('Strict function schemas are unsupported')
        native_name = name if len(name) <= 50 else name[:41] + '_' + hashlib.sha256(name.encode()).hexdigest()[:8]
        if native_name in native_names:
            raise RequestRejected(f'Tool name collision: {name!r} and {native_names[native_name]!r} map to {native_name!r}')
        names[name] = native_name
        native_names[native_name] = name
        schema, description = f.get('parameters', {'type': 'object'}), f.get('description', '')
        if not isinstance(schema, dict) or not isinstance(description, str):
            raise RequestRejected('Tool schema must be an object and description a string')
        # The manifest (inert MCP server) and the request body must advertise the same shape.
        schema = normalize_input_schema(schema)
        manifest.append({'name': native_name, 'description': description, 'inputSchema': schema})
        tools.append({'name': PREFIX + native_name, 'description': description, 'input_schema': schema})
    body['tools'] = tools
    encoded = json.dumps(body, separators=(',', ':'), allow_nan=False)
    return encoded, manifest, names


def native_command(resolved, model, root, body, system, mcp, env, session=False):
    """The native argv for one launch, per call or for a session; writes its private settings and system files."""
    # Native settings apply env inside the process, avoiding execve's
    # per-argument/environment-string limit for full Hermes schemas.
    # Every native registers as a peer session that any Claude Code session on the machine can message, and
    # --setting-sources '' leaves it accepting: an idle native runs a turn on a message, and one sent while a tool
    # runs joins that turn's next request. Hermes owns the conversation, so native refuses them.
    settings = {'crossSessionInbound': 'refuse', 'env': {'CLAUDE_CODE_EXTRA_BODY': body}}
    (root / 'settings.json').write_text(json.dumps(settings), encoding='utf-8')
    (root / 'system.md').write_text(system, encoding='utf-8')
    parsed = json.loads(body)
    if 'max_tokens' in parsed:
        env['CLAUDE_CODE_MAX_OUTPUT_TOKENS'] = str(parsed['max_tokens'])
    # Per call native answers one turn; a session runs on, allowed to call the hermes MCP tools only.
    turns = ['--permission-mode', 'dontAsk', '--allowedTools', 'mcp__hermes'] if session else ['--max-turns', '1', '--permission-mode', 'dontAsk']
    # The resolved path matters on Windows: CreateProcess finds claude.exe on PATH but not the npm claude.cmd shim.
    command = resolved + ['-p', '--model', native_model(model), '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose', '--include-partial-messages', '--tools', '', '--system-prompt-file', str(root / 'system.md'), '--settings', str(root / 'settings.json'), '--setting-sources', '', '--strict-mcp-config', '--disable-slash-commands', *turns, '--no-session-persistence', '--mcp-config', json.dumps(mcp)]
    # Native appends a per-turn effort message at its own level (the CLI default unless
    # --effort is given), which overrides the top-level output_config.effort from the extra body.
    effort = parsed.get('output_config', {}).get('effort')
    if effort:
        command += ['--effort', effort]
    return command


def replay_history(frames, send, receive, names=None, session=False, exited=None, tail=lambda: ''):
    """Send Hermes' history: earlier user frames with shouldQuery false, each acknowledged by a zero-turn result."""
    for index, frame in enumerate(frames):
        frame = copy.deepcopy(frame)
        if frame['type'] == 'user':
            # Every user frame is Hermes' text. Native must not interpret a replayed command or @mention.
            frame['text_not_typed'] = True
            if index < len(frames) - 1:
                frame['shouldQuery'] = False
        send(frame)
        if frame.get('shouldQuery') is False:
            while True:
                ack = receive()
                if ack is None:
                    if exited is not None:
                        exited()
                    raise RuntimeError('Native exited before replay acknowledgment')
                if ack.get('type') == 'result':
                    if ack.get('num_turns') != 0 or ack.get('is_error'):
                        raise RuntimeError('Native history replay not supported: expected zero-turn acknowledgment' + tail())
                    break


def drop_open_turn_thinking(frames, turn=None, *, fallbacks_by_frame=None):
    """Frames whose last turn is still open (they end in tool results after the turn's newest user message), with
    the thinking blocks of that open turn's assistant frames removed; an assistant frame left empty is dropped.
    Earlier, closed turns are untouched. With ``turn`` (the record an earlier drop returned), the same frames are
    stripped again on a rebuild whose replay still starts with exactly the frames that drop saw, so the rebuilt
    native's rows match the retired native's; later frames stay as they are. Returns the frames, how many blocks
    were removed, and the record (start row, end row, digest of the unstripped frames) when any were.

    Probable cause this answers (reproduced once at ~349k; both same-native cases in eva's logs; API mechanism
    unproven): a native spawned mid-turn whose open turn carries thinking, and whose first answer has none, misses
    the cache on the next user turn and rewrites the whole history a second time."""
    def opens_turn(frame):
        return frame['type'] == 'user' and any(
            not (isinstance(b, dict) and b.get('type') == 'tool_result') for b in frame['message']['content'])

    def digest(rows):
        fallbacks = {i: calls for i, calls in (fallbacks_by_frame or {}).items() if i < len(rows)}
        payload = {'frames': rows, 'argument_fallbacks': fallbacks} if fallbacks else rows
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode('utf-8', 'surrogatepass')).hexdigest()
    if turn is None:
        start = next((i for i in range(len(frames) - 1, -1, -1) if opens_turn(frames[i])), None)
        if start is None or start == len(frames) - 1:
            return frames, 0, None
        end = len(frames)
    else:
        start, end, seen = turn
        if len(frames) < end or digest(frames[:end]) != seen:
            return frames, 0, None
    kept, dropped = frames[:start + 1], 0
    for frame in frames[start + 1:end]:
        if frame['type'] == 'assistant':
            content = frame['message']['content']
            rest = [b for b in content if not (isinstance(b, dict) and b.get('type') in ('thinking', 'redacted_thinking'))]
            dropped += len(content) - len(rest)
            if not rest:
                continue
            frame = {**frame, 'message': {**frame['message'], 'content': rest}}
        kept.append(frame)
    if not dropped:
        return frames, 0, None
    return kept + frames[end:], dropped, (start, end, digest(frames[:end]))


def tool_calls(blocks, hermes_names):
    """Hermes' tool calls for native's tool_use blocks (session mode), and whether every one named an offered tool
    as offered. Names map as on the per-call path (``offered_tool_name``: #62, the dropped server segment, #39)."""
    calls, offered = [], True
    for block in blocks:
        if block.get('type') == 'tool_use':
            native = block['name']
            block['name'], name = offered_tool_name(native, hermes_names)
            if block['name'] != native or not native.startswith(PREFIX) or native[len(PREFIX):] not in hermes_names:
                offered = False
            calls.append({'id': block['id'], 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(block['input'], separators=(',', ':'), allow_nan=False)}})
    return calls, offered


class Request:
    def __init__(self, client):
        self.client, self.process = client, None
        self.stream = None
        self.cancelled = threading.Event()
        self.admission = None
        self.lock = threading.Lock()
        self.env = None
        self.settling = None

    def cancel(self):
        self.cancelled.set()
        with self.lock:
            admission = self.admission
        if admission is not None:
            admission.abort()
        with self.lock:
            if self.process is None or self.settling is not None:
                return
            if refresh_in_flight(self.env) and unreaped(self.process):
                # Killed between the server rotating its refresh token and the new login reaching disk, Claude Code
                # loses the login (#864). The relay is already closed, so let it save, then kill it off this thread.
                self.settling = threading.Thread(target=self._kill_after_refresh, args=(self.process,), daemon=True,
                                                 name='directsdk-refresh-settle')
                try:
                    self.settling.start()
                    return
                except RuntimeError:  # the interpreter is exiting and starts no more threads: wait here
                    self.settling = None
                    wait_out_refresh(self.env, lambda: unreaped(self.process))
            kill_process_tree(self.process)

    def _kill_after_refresh(self, process):
        wait_out_refresh(self.env, lambda: unreaped(process))
        kill_process_tree(process)

    def spawn(self, command, *, stdin=subprocess.DEVNULL, **kwargs):
        with self.lock:
            if self.cancelled.is_set():
                raise RuntimeError('Claude request cancelled')
            self.env = kwargs.get('env')
            self.process = subprocess.Popen(command, stdin=stdin, **kwargs, **own_process_group())
        return self.process


def send_native(process, data, timeout, cancel, cancelled, watch=None):
    """Bound every native stdin write/close, including session control replies. ``watch`` is a per-call request's
    one ``_StdinWatch`` (its replay writes many frames); without one, a Timer bounds this single write."""
    if watch is not None:
        stalled, timer = watch.stalled, None
        watch.__enter__()
    else:
        stalled = threading.Event()
        timer = threading.Timer(timeout, lambda: (stalled.set(), cancel()))
        timer.start()
    try:
        if data is None:
            process.stdin.close()
        else:
            process.stdin.write(data)
            process.stdin.flush()
    except OSError:
        if not cancelled():
            raise
    finally:
        if timer is not None:
            timer.cancel()
        else:
            watch.__exit__(None, None, None)
    if stalled.is_set():
        raise TimeoutError('Claude request timed out')
    if cancelled():
        raise RuntimeError('Claude request cancelled')


DRAIN_GRACE_S = 10.0
# How long a finished answer waits for native's own result line, which normally follows within milliseconds.
RESULT_GRACE_S = 15.0
_draining = set()


def _kill_draining():
    for thread in threading.enumerate():
        if thread.name == 'directsdk-refresh-settle':
            # A cancelled native still saving its refreshed login; the wait has its own limit (_kill_after_refresh).
            logger.warning('Waiting for Claude Code to finish refreshing its login before Hermes exits')
            thread.join()
    for process in list(_draining):
        kill_process_tree(process)


atexit.register(_kill_draining)


def _answered(admission, stopped, native_error):
    """The relay holds the whole answer and native has passed all of it on. If native now hangs or dies without its
    result line, the answer still stands: failing it would make Hermes pay for, and show, the same reply twice."""
    return bool(stopped and native_error is None and admission.used and admission.status == 200
                and admission.capture.complete and admission.denied == 0)


def _fast_eligible(result, admission, stopped, native_error):
    """A clean admitted answer returns at native's result event. Its exit code, any later stdout and a hang past
    the timeout are then never read: the answer is already complete, and the drain kills a native that will not exit."""
    return (admission.used and admission.status == 200 and admission.capture.complete
            and stopped and native_error is None and admission.denied == 0
            and admission.capture.message.get('stop_reason') != 'refusal'
            and ((result.get('subtype') == 'success' and not result.get('is_error'))
                 or (result.get('subtype') == 'error_max_turns' and any(
                     b.get('type') == 'tool_use' for b in admission.capture.message['content'])
                     or bool(admission.capture.unparsed))))


# Conversations whose streamed tool input came back invalid: their next requests ask the API to buffer and validate
# arguments (no eager_input_streaming), as core's Anthropic transport does on the same failure. Bounded; compaction
# starts a new conversation id, and with it streaming again.
_BUFFER_TOOL_INPUT = OrderedDict()


_DATE_MEMORIES = OrderedDict()
_DATE_MEMORIES_LOCK = threading.Lock()


def _date_memory(*key):
    """The dates one conversation has sent (native session id, model, cache tier), for this process's lifetime. Chats
    that open alike share it; each remembered date applies only where its own row is found."""
    with _DATE_MEMORIES_LOCK:
        if key not in _DATE_MEMORIES:
            _DATE_MEMORIES[key] = DateMemory()
        _DATE_MEMORIES.move_to_end(key)
        if len(_DATE_MEMORIES) > 256:
            _DATE_MEMORIES.popitem(last=False)
        return _DATE_MEMORIES[key]


# Log only: the row profile of the last request each conversation sent in this process, so a cold native's first
# request can name the first row it no longer repeats (``cold_prev=`` parity note). Bounded; never adds a mark.
_LAST_PROFILE = OrderedDict()
_LAST_PROFILE_LOCK = threading.Lock()


def _remember_profile(conversation, pid, profile):
    if conversation is None or not profile:
        return
    with _LAST_PROFILE_LOCK:
        _LAST_PROFILE[conversation] = (pid, profile)
        _LAST_PROFILE.move_to_end(conversation)
        while len(_LAST_PROFILE) > 32:
            _LAST_PROFILE.popitem(last=False)


def _last_profile(conversation):
    with _LAST_PROFILE_LOCK:
        return _LAST_PROFILE.get(conversation)


def _buffer_tool_input(session_id):
    _BUFFER_TOOL_INPUT[session_id] = True
    _BUFFER_TOOL_INPUT.move_to_end(session_id)
    while len(_BUFFER_TOOL_INPUT) > 256:
        _BUFFER_TOOL_INPUT.popitem(last=False)


def offered_tool_name(name, hermes_names):
    """``(name to carry in native's history, name Hermes runs)`` for a tool_use native streamed."""
    if name in hermes_names:
        # Native sometimes drops the prefix on a tool it was offered (#62); carry the offered name so replayed
        # history does not teach the slip back to the model.
        name = PREFIX + name
    elif name.startswith('mcp__') and not name.startswith(PREFIX) and name[5:] in hermes_names:
        # Or only the server segment (`mcp__tool_call`); restore it so core does not log an auto-repair per call.
        name = PREFIX + name[5:]
    # Any other name is the model's (a Tool Search-deferred tool called directly, #39); Hermes answers it.
    bare = name.removeprefix(PREFIX)
    return name, hermes_names.get(bare, bare)


def _json_suffix(prefix):
    """A suffix that makes a cut-off JSON text parse, or None. Used only for a refused call's streamed arguments:
    Hermes cannot take back a streamed fragment, and one it cannot repair turns the refusal into a truncation
    that it retries. The call is never run."""
    stack, in_string, escaped, unicode = [], False, False, 0
    for ch in prefix:
        if unicode:
            unicode = unicode - 1 if ch in '0123456789abcdefABCDEF' else 0
        elif in_string:
            escaped, in_string, unicode = (False, True, 4 if ch == 'u' else 0) if escaped else (ch == '\\', ch != '"', 0)
        elif ch == '"':
            in_string = True
        elif ch in '{[':
            stack.append('}' if ch == '{' else ']')
        elif ch in '}]' and stack:
            stack.pop()
    head = '0' * unicode + ('\\' if escaped else '') + ('"' if in_string else '')
    closers = ''.join(reversed(stack))
    for filler in ('', 'null', ':null', '"":null', '0', 'e', 'ue', 'rue', 'l', 'll', 'ull', 'se', 'lse', 'alse'):
        try:
            json.loads(prefix + head + filler + closers)
        except ValueError:
            continue
        return head + filler + closers
    return None


class _ToolStream:
    """Stream each tool call to Hermes as native streams it: the header (id and name) at ``content_block_start``,
    so Hermes shows the tool being prepared at once (#326), then each argument fragment."""

    def __init__(self, hermes_names):
        self.hermes_names, self.slots, self.raw = hermes_names, {}, {}

    def deltas(self, native):
        """The ``tool_calls`` deltas for one native stream event, or None when it is not a tool event."""
        index, block = native.get('index'), native.get('content_block') or {}
        if native['type'] == 'content_block_start' and block.get('type') == 'tool_use':
            self.slots[index], self.raw[index] = (len(self.slots), block.get('id')), ''
            name = offered_tool_name(block.get('name', ''), self.hermes_names)[1]
            return [{'index': self.slots[index][0], 'id': block.get('id'), 'type': 'function', 'function': {'name': name, 'arguments': ''}}]
        if index not in self.slots:
            return None
        if native.get('delta', {}).get('type') == 'input_json_delta':
            fragment = native['delta'].get('partial_json', '')
            self.raw[index] += fragment
            return [{'index': self.slots[index][0], 'function': {'arguments': fragment}}] if fragment else []
        if native['type'] == 'content_block_stop' and not self.raw[index].strip():
            self.raw[index] = '{}'  # A no-argument call streams nothing; Hermes runs '{}'.
            return [{'index': self.slots[index][0], 'function': {'arguments': '{}'}}]
        return None

    def streamed(self, call_id):
        return any(slot[1] == call_id for slot in self.slots.values())

    def close_refused(self):
        """Deltas that make every refused call's streamed arguments parse, so Hermes still sees one refusal."""
        out = []
        for index, (slot, _) in self.slots.items():
            raw = self.raw[index]
            try:
                json.loads(raw)
            except ValueError:
                suffix = _json_suffix(raw) if raw.strip() else '{}'
                if suffix:
                    out.append({'index': slot, 'function': {'arguments': suffix}})
        return out


def _close_pipes(process, reader, *names):
    for name in names:
        pipe = getattr(process, name)
        if not pipe or pipe.closed or (name == 'stdout' and reader is not None and reader.is_alive()):
            continue  # A helper that outlived native holds stdout open: close() would wait for the reader's lock.
        # Closing stdin re-flushes bytes a dead child never read; that BrokenPipe must not replace the cancellation
        # or timeout already raised.
        with suppress(OSError):
            pipe.close()


def _hand_off(process, admission, reader, err_drain, slot, tmp, settling=None, env=None):
    _draining.add(process)

    def drain():
        try:
            if settling is not None:
                settling.join()  # a cancelled native still saving its refreshed login (Request.cancel)
            try:
                # Kanban may reap native first; its exit code is irrelevant after result.
                process.wait(timeout=DRAIN_GRACE_S)
            except subprocess.TimeoutExpired:
                wait_out_refresh(env, lambda: unreaped(process))  # as a cancel: it may be saving a refreshed login
                kill_process_tree(process)
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)
        finally:
            # The answer returned long ago; the slot frees only now that this native has exited.
            slot.release()
            try:
                # Keep late native requests behind the consumed admission until it exits.
                admission.close()
            finally:
                _draining.discard(process)
                shutil.rmtree(tmp, ignore_errors=True)  # what Windows would not delete while native had it open
                reader.join(timeout=5)
                err_drain.join(timeout=5)
                _close_pipes(process, reader, 'stdin', 'stdout')

    threading.Thread(target=drain, daemon=True, name='directsdk-drain').start()


# Node, cmd.exe and Claude Code's own config lookup need these even when the caller hands us a
# deliberately minimal environment; without SystemRoot a Windows child cannot even open a socket.
_WINDOWS_ESSENTIALS = ('SYSTEMROOT', 'SYSTEMDRIVE', 'COMSPEC', 'PATHEXT', 'TEMP', 'TMP', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'PROGRAMDATA')


def _with_windows_essentials(env):
    if os.name != 'nt':
        return env
    present = {key.upper() for key in env}
    for key, value in os.environ.items():
        if key.upper() in _WINDOWS_ESSENTIALS and key.upper() not in present:
            env[key] = value
    return env


def _with_login_identity(env):
    """Carry the login identity Claude Code's local check reads into the child env.

    Without ``USER`` a perfectly logged-in CLI reports ``loggedIn: false`` - instantly, with
    empty stderr and no upstream request (#44; confirmed with ``claude auth status`` in the
    issue thread). A supervised gateway (launchd background, containers, cron) or a filtered
    env dict can omit it even when the process itself has one, so derive it before spawn:
    from the parent environment, else from the running uid on POSIX.
    """
    if os.name == 'nt':
        name = env.get('USERNAME') or env.get('USER') or os.environ.get('USERNAME') or ''
        if name:
            env.setdefault('USERNAME', name)
            env.setdefault('USER', name)
        return env
    name = env.get('USER') or os.environ.get('USER') or ''
    if not name:
        try:
            import pwd
            name = pwd.getpwuid(os.getuid()).pw_name
        except (ImportError, KeyError):
            name = ''
    if name:
        env.setdefault('USER', name)
        env.setdefault('LOGNAME', name)
    return env


def _rate_limit_summary(event) -> "dict | None":
    """Secret-free summary of native's ``rate_limit_event`` (#43).

    ``overageStatus: "allowed"`` only means overage is permitted, not in use;
    paid use is ``isUsingOverage`` true or the ``overage`` window type.
    Subscription windows (``five_hour``, ``seven_day``, ``seven_day_opus``,
    ``seven_day_sonnet``, ``seven_day_overage_included``) are not paid use."""
    info = event.get('rate_limit_info') if isinstance(event, dict) else None
    if not isinstance(info, dict):
        return None
    window = str(info.get('rateLimitType') or '')
    summary = {'window': window, 'overage_status': str(info.get('overageStatus') or ''),
               'using_overage': bool(info.get('isUsingOverage')) or window == 'overage'}
    if isinstance(info.get('status'), str):
        summary['status'] = info['status']
    # The event's own window (the fork's `rate limit:` log line prints it, as before).
    for native, key, convert in (('utilization', 'window_utilization', float),
                                 ('surpassedThreshold', 'surpassed_threshold', float),
                                 # Epoch seconds: when the plan window frees up, and when the extra-usage allowance does.
                                 ('resetsAt', 'resets_at', int),
                                 ('overageResetsAt', 'overage_resets_at', int)):
        value = info.get(native)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            summary[key] = convert(value)
    # The fuller account-wide plan window (0..1 fractions in unifiedWindows), for an extra_usage reserve (#398).
    windows = info.get('unifiedWindows') if isinstance(info.get('unifiedWindows'), dict) else {}
    used = [w.get('utilization') for name, w in windows.items() if name in ('five_hour', 'seven_day') and isinstance(w, dict)]
    used = [u for u in used if isinstance(u, (int, float)) and not isinstance(u, bool) and math.isfinite(u)]
    if used:
        summary['utilization'] = max(used)
    # Each window on its own, for a /usage that get_usage cannot answer (a token login, #1096).
    kept = {name: {'utilization': w.get('utilization'), 'resets_at': w.get('resetsAt')}
            for name, w in windows.items() if isinstance(w, dict)}
    if kept:
        summary['windows'] = kept
    return summary


def _log_rate_limit(summary):
    summary = summary or {}
    _session_log.info('rate limit: window=%s status=%s utilization=%s surpassed=%s resets_at=%s overage=%s using_overage=%d',
                      summary.get('window') or '-', summary.get('status') or '-',
                      '%.3f' % summary['window_utilization'] if 'window_utilization' in summary else '-',
                      '%.2f' % summary['surpassed_threshold'] if 'surpassed_threshold' in summary else '-',
                      str(summary['resets_at']) if 'resets_at' in summary else '-',
                      summary.get('overage_status') or '-', bool(summary.get('using_overage')))


def _rejected_rate_limit(event):
    """Epoch reset and rejected plan-window headers from a rejected ``rate_limit_event``, else ``(None, None)``."""
    info = event.get('rate_limit_info') if isinstance(event, dict) else None
    if not isinstance(info, dict) or str(info.get('status') or '').strip().lower() != 'rejected':
        return None, None
    raw = info.get('resetsAt')
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw <= 0:
        return None, None
    reset = round(raw / 1000 if raw > 1e11 else raw)
    headers = {'anthropic-ratelimit-unified-status': 'rejected', 'anthropic-ratelimit-unified-reset': str(reset)}
    claim = str(info.get('rateLimitType') or '').strip()
    if claim:
        headers['anthropic-ratelimit-unified-representative-claim'] = claim
    return reset, headers


def _stderr_tail(native_stderr):
    """The first native stderr lines, for the raised error - a gateway-only failure with
    stderr sent to DEVNULL is undiagnosable (#44): the reporter had to patch the plugin to
    learn the stream was empty."""
    text = ' '.join(line.strip() for line in native_stderr if line.strip())
    return f' (native stderr: {text[:400]})' if text else ''


class _StdinWatch:
    """One watchdog thread for every stdin write of a request.

    A child that stops reading stdin blocks a plain write past the timeout; ``on_stall`` kills it then. A
    ``threading.Timer`` per write was one thread started per replayed frame (602 for a 300-round history).
    Here a write only records when it began. The thread never sleeps past ``timeout``, so it always wakes before
    the deadline of a write that began while it slept, and then sleeps until exactly that deadline.
    """

    def __init__(self, timeout, on_stall):
        self.timeout, self.on_stall = timeout, on_stall
        self.stalled = threading.Event()
        self._began = None
        self._done = threading.Event()
        self._thread = None

    def __enter__(self):
        self._began = time.monotonic()
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True, name='claude-directsdk-stdin-watch')
            self._thread.start()
        return self

    def __exit__(self, *_):
        self._began = None

    def _run(self):
        wait = self.timeout
        while not self._done.wait(wait):
            began = self._began
            wait = self.timeout if began is None else began + self.timeout - time.monotonic()
            if wait <= 0:
                self.stalled.set()
                self.on_stall()
                return

    def stop(self):
        self._done.set()


class Stream:
    def __init__(self, iterator, request):
        self.iterator, self.request = iterator, request
        self._advancing = threading.Lock()
        request.stream = weakref.ref(self)
    def __iter__(self):
        return self
    def __next__(self):
        with self._advancing:
            return next(self.iterator)
    def close(self):
        self.request.cancel()
        # An active consumer unwinds itself after cancellation. A paused/unstarted
        # generator has no active owner and can be finalized here.
        if self._advancing.acquire(blocking=False):
            try:
                self.iterator.close()
                with self.request.client._lock:
                    self.request.client._requests.discard(self.request)
            finally:
                self._advancing.release()
    def __enter__(self):
        return self
    def __exit__(self, *_):
        self.close()


class AsyncStream:
    def __init__(self, stream):
        self.stream = stream
    def __aiter__(self):
        return self
    async def __anext__(self):
        def advance():
            try:
                return True, next(self.stream)
            except StopIteration:
                return False, None
        try:
            present, item = await asyncio.to_thread(advance)
        except asyncio.CancelledError:
            self.stream.close()
            raise
        if not present:
            raise StopAsyncIteration
        return item
    async def aclose(self):
        self.stream.close()
    async def __aenter__(self):
        return self
    async def __aexit__(self, *_):
        await self.aclose()


def _private_dir(path):
    """Our own real directory, closed to others; hosts without a uid only get the type check."""
    info = os.lstat(path)
    return stat.S_ISDIR(info.st_mode) and (not hasattr(os, 'getuid') or (info.st_uid == os.getuid() and not info.st_mode & 0o077))


def _tighten(path):
    """Close a directory this process just created. Some filesystems hand back a fresh 0700 mkdir as
    0770, and _private_dir would then refuse our own directory on the next request, moving the cwd
    every time. One found open is never tightened or adopted. The mode changes through a descriptor
    opened without following links: a parent others can write lets them swap a symlink in after the
    mkdir, and chmod by name would then change whatever file of ours it points at. Best effort; the
    _private_dir check that follows decides."""
    if hasattr(os, 'getuid'):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return path
        try:
            os.fchmod(fd, 0o700)
        except OSError:
            pass
        finally:
            os.close(fd)
    return path


def _create_private(path):
    """Create path closed to others; False when something already sits there."""
    try:
        os.makedirs(path, mode=0o700)
    except FileExistsError:
        return False
    _tighten(path)
    return True


def _under_git(path):
    """True when path or a parent holds a `.git` entry, which is how Claude Code decides its "Is a git
    repository" line: it ignores GIT_CEILING_DIRECTORIES and counts any `.git`, even a broken one.
    Resolved first, as native's getcwd() sees it."""
    real = Path(os.path.realpath(path))
    return any(os.path.lexists(p / '.git') for p in (real, *real.parents))


def profile_workdir():
    """Native's cwd in this profile's Hermes home, or None when it would sit inside a git repo.

    Native names its cwd and whether it is a git repo in the environment block of every request
    (#385). A folder of our own outside any repo leaves those lines nothing wrong to say, unlike a
    tempdir under a repo, and Hermes' scratch prune never reaches it. Created one level at a time
    so a deleted profile's home is never brought back."""
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        return None
    path = get_hermes_home() / 'plugin-data' / 'claude-subscription-directsdk' / 'workdir'
    try:
        if _under_git(path):
            return None
        for level in (path.parent.parent, path.parent):
            with suppress(FileExistsError):
                os.mkdir(level)
        _create_private(path)
        if not _private_dir(path):
            return None
    except OSError:
        return None
    return str(path)


def shared_workdir():
    """One native cwd for every client of this OS user, or None to fall back to a private one.

    Native writes its cwd into the environment block of every request (message 1 on Opus 5.5), so a
    per-client directory moved the prompt-cache prefix whenever Hermes built a new client (#14, #43).
    The path sits in a tempdir others may share: it must be our own real directory, closed to others,
    in a parent nobody else can rename it out of. The utime keeps Hermes' 24h scratch prune off it.
    """
    if not hasattr(os, 'getuid'):
        return None
    path = Path(tempfile.gettempdir()) / f'claude-directsdk-cwd-{os.getuid()}'
    try:
        parent = path.parent.stat().st_mode
        if parent & 0o022 and not parent & stat.S_ISVTX:
            return None
        _create_private(path)
        if not _private_dir(path):
            return None
        os.utime(path)
    except OSError:
        return None
    return str(path)


_REQUEST_FILES = {'system.md', 'settings.json', 'tools.json', 'inert_mcp.py'}
_swept = False


def _sweep_dead_requests():
    """Once per process: delete request folders (they hold the system prompt) that a killed Hermes process left more
    than a day ago. Only a folder with our name and nothing but our own files in it goes. A session's folder lives as long
    as its chat: each step touches it (``_session_release``), and the week spares one an older plugin version serves,
    which does not."""
    with suppress(OSError):
        for entry in os.scandir(tempfile.gettempdir()):
            ours = re.fullmatch(r'claude-directsdk-(session-)?[a-z0-9_]{8}', entry.name)
            if not ours:
                continue
            with suppress(OSError):
                if time.time() - entry.stat(follow_symlinks=False).st_mtime > (7 if ours[1] else 1) * 86400 and entry.is_dir(follow_symlinks=False) \
                        and set(os.listdir(entry.path)) <= _REQUEST_FILES:
                    shutil.rmtree(entry.path, ignore_errors=True)


def _sweep_once():
    global _swept
    if not _swept:
        _swept = True
        threading.Thread(target=_sweep_dead_requests, daemon=True, name='directsdk-sweep').start()


_process_cwd = None
_process_cwd_lock = threading.Lock()


def process_workdir():
    """One private cwd for every client in this process when the shared one is refused.

    Hermes builds new clients for new chats, auxiliary calls and background review; a cwd per client
    moved message 1 for each of them, so none could reuse the conversation's cached prefix. The
    directory is as private as a per-client one (our mkdtemp, checked on every use); it only lives as
    long as the process. Recreated at the same path after a prune, never adopted when someone else
    recreated it.
    """
    global _process_cwd
    with _process_cwd_lock:
        if _process_cwd is not None:
            # A predictable path in a shared tempdir: never adopt one someone else recreated.
            try:
                _create_private(_process_cwd)
                ours = _private_dir(_process_cwd)
            except OSError:
                ours = False
            if ours:
                os.utime(_process_cwd)
                return _process_cwd
        _process_cwd = _tighten(tempfile.mkdtemp(prefix='claude-directsdk-cwd-'))
        atexit.register(shutil.rmtree, _process_cwd, ignore_errors=True)
        return _process_cwd


# An update takes the Claude Code binary away and puts a new one in its place within seconds. A process that has already
# run this binary waits for it, counted once per disappearance; one it never saw is missing at once. Kept short: when
# the update itself failed, the chat this turn falls back to may be what repairs it.
UPDATE_GAP_S = 60
_seen_cli, _gone_since = set(), {}


def _resolve_program(command, env):
    """``resolve_claude``, but None for the ~1 KB placeholder npm unpacks before its install script fetches the program."""
    resolved = resolve_claude(command, env)
    with suppress(OSError):
        if resolved and npm_modules(resolved[0]) and os.path.getsize(resolved[0]) < 100_000:
            return None
    return resolved


def _resolve_through_update(command, env, cancelled, timeout, beat):
    """A generator returning ``resolve_claude(command, env)``; while it waits it yields ``beat()`` about once a second,
    as ``concurrency.acquire`` does, so Hermes' stale timer sees a live call."""
    key = (*(command or ()), env.get('CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND'))
    pin = '' if command else (key[-1] or '').strip()

    def find():
        # A pin that has run here is waited for before another installed `claude` takes its place: that one would end
        # every live session (the binary is part of its identity), and the pin's return would end them again.
        found = _resolve_program(command, env)
        return None if found and pin in _seen_cli and found[0] != pin else found
    resolved = find()
    if resolved is None and key in _seen_cli:
        now = time.monotonic()
        end = min(_gone_since.setdefault(key, now) + UPDATE_GAP_S, now + timeout)
        if now < end:
            logger.warning('Claude Code at %s is gone, probably being updated; waiting up to %.0f s for it',
                           (command or [key[-1] or 'claude'])[0], end - now)
        next_beat = now + 1
        while resolved is None and time.monotonic() < end:
            if cancelled.wait(.2):
                raise RuntimeError('Claude request cancelled')
            if time.monotonic() >= next_beat:
                next_beat = time.monotonic() + 1
                yield beat()
            resolved = find()
    if resolved is not None:
        _seen_cli.add(key)
        if resolved[0] == pin:
            _seen_cli.add(pin)
        _gone_since.pop(key, None)
    return resolved or resolve_claude(command, env)


class Client:
    HERMES_SKIP_TRANSPORT_WRAP = True
    HERMES_SKIP_ASYNC_WRAP = True

    def __init__(self, command=None, args=None, env=None, timeout=180, api_key=None, **_):
        # The pooled Claude login core selected (`hermes auth add`), or None for the profile's single login. Core
        # rebuilds this client with the next row after a usage limit, so one client keeps one login.
        self._login = pool_login(api_key)
        self._rejected_console_key = is_console_api_key(api_key)
        # Hermes snapshots routing metadata from client-shaped objects; this is not a credential.
        self.api_key = 'external-process'
        self.base_url = 'process://claude-subscription-directsdk-experimental'
        self.env = dict(env) if env is not None else None
        source_env = self.env if self.env is not None else os.environ
        self._explicit_command = ([command] if isinstance(command, str) else list(command)) if command else None
        self._args = list(args or [])
        resolved_cmd = command or (source_env.get('CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND') or '').strip() or 'claude'
        self.command = ([resolved_cmd] if isinstance(resolved_cmd, str) else list(resolved_cmd)) + list(self._args)
        self._initial_command = list(self.command)
        self.timeout = timeout if isinstance(timeout, (int, float)) else 180
        self._lock, self._requests = threading.Lock(), set()
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def effective_output_cap(self, **kwargs):
        """The output cap ``create(**kwargs)`` will send, for Hermes' prompt-cache warmer.

        The warmer replays only when this is at most the cap it asked for. We report the
        ``max_tokens`` copied into the request body and ``CLAUDE_CODE_MAX_OUTPUT_TOKENS``.
        A call with no cap, a non-positive cap, or both limit fields (which ``create``
        rejects) reports a value above any replay cap, so warming is skipped instead of
        paying for an unbounded reply. Adaptive thinking is not given extra headroom here:
        the cap we write is the cap we report.
        """
        cap = kwargs.get("max_tokens")
        completion = kwargs.get("max_completion_tokens")
        extra = kwargs.get("extra_body") if isinstance(kwargs.get("extra_body"), dict) else {}
        if cap is not None and completion is not None:
            return 2**31
        if completion is not None:
            cap = completion
        elif cap is None and type(extra.get("max_tokens")) is int:
            cap = extra["max_tokens"]
        if type(cap) is not int or cap < 1:
            return 2**31
        return cap

    def cancel(self):
        """Fast cross-thread cancellation: signal owned groups; never close caller-thread FDs."""
        with self._lock:
            requests = tuple(self._requests)
        for request in requests:
            request.cancel()
        # A conversation parked on tool calls this client returned is cancelled too, never reused.
        _session_cancel_owned(self)

    def close(self):
        # No-op by design (#378): Hermes' auxiliary cache closes a client bound to a different
        # live event loop, and cancelling its requests here kills parallel tool calls that are
        # still running on that loop. Each request owns and reaps its own native process, so
        # nothing shared is leaked by leaving them alone; Stream.close()/cancel() remain the
        # explicit per-request stop path.
        return None

    def _workdir(self):
        """The profile's own cwd, else the shared tempdir one, else the one private cwd of this process.
        Native runs no tools of its own (`--tools ''`): Hermes runs every tool in its own cwd."""
        return profile_workdir() or shared_workdir() or process_workdir()

    def create(self, **kwargs):
        # Hermes' auxiliary seam returns this same object and awaits create. A running loop alone
        # does not mean the caller awaits: Hermes' NeMo Relay managed execution runs the agent's
        # *sync* provider callback inside asyncio.run, and a coroutine handed back there is never
        # awaited (TypeError in relay_llm._jsonable). Go async only for a coroutine caller.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            caller = sys._getframe(1).f_code.co_flags
            if caller & (inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR | inspect.CO_ITERABLE_COROUTINE):
                return self._acreate(**kwargs)
        return self._create(**kwargs)

    async def _acreate(self, **kwargs):
        request = self._register()
        try:
            result = await asyncio.to_thread(self._create, request, **kwargs)
            return AsyncStream(result) if kwargs.get('stream') else result
        except asyncio.CancelledError:
            # Only this call: a sibling request on the shared client keeps running.
            request.cancel()
            with self._lock:
                self._requests.discard(request)
            raise

    def _register(self):
        request = Request(self)
        with self._lock:
            self._requests.add(request)
        return request

    def _create(self, request=None, **kwargs):
        # Register before preparing, so a cancel during a slow history build reaches this call.
        request = request or self._register()
        fallbacks_by_frame = {}
        try:
            # What the installed Claude Code says about models the plugin does not pin: this process's one frozen
            # snapshot, so a chat's body never changes while the process lives. A stat-only read, never a spawn.
            facts = installed_facts(self.command, self.env)
            body, manifest, names = request_body(kwargs, facts)
            system, frames = prepare_history(kwargs.get('messages', []), names, fallbacks_by_frame=fallbacks_by_frame)
            if kwargs.get('tools') and claude_guidance_enabled():
                system = with_guidance(system)
            if not isinstance(kwargs.get('model'), str) or not kwargs['model']:
                raise RequestRejected('model is required')
            if names_foreign_model(kwargs['model']):
                raise ClaudeModelNotFound(kwargs['model'])
        except BaseException:
            with self._lock:
                self._requests.discard(request)
            raise
        # Session mode serves tool-bearing agent steps only; auxiliary one-shots (titles, summaries) stay per-call.
        session = kwargs.get('tools') and not kwargs.get('hermes_auxiliary') and _session_enabled(self.env if self.env is not None else os.environ)
        if session:
            interim_agent = _hermes_interim_agent() if early_opener_enabled() else None
            if interim_agent is not None and kwargs.get('stream') and (
                    getattr(interim_agent, 'stream_delta_callback', None) is not None or getattr(interim_agent, '_stream_callback', None) is not None):
                # Its deltas already reach a display; a second, direct copy of the same text races them through
                # Hermes' relay and posts prefix, whole and tail as separate messages.
                interim_agent = None
            run = self._run_session(request, kwargs, body, manifest, names, system, frames, interim_agent,
                                    fallbacks_by_frame=fallbacks_by_frame)
        else:
            run = self._run(request, kwargs, body, manifest, names, system, frames)
        stream = Stream(run, request)
        if kwargs.get('stream'):
            return stream
        try:
            for chunk in stream:
                if hasattr(chunk, '_response'):
                    return chunk._response
            raise RuntimeError('Native response missing')
        finally:
            stream.close()

    def _native_env(self, request, kwargs, timeout, *, pooled_login=None):
        """The child env for one native spawn (per-call request or session step), with main's per-request steps.
        A generator (it yields liveness chunks while an update replaces Claude Code) returning
        ``(env, resolved, upstream, billed)``: ``billed`` is the env with its login applied and before the
        quiet-traffic flags, which ``check_extra_usage`` asks about."""
        env = _with_login_identity(_with_windows_essentials(dict(self.env if self.env is not None else os.environ)))
        if self.env is None:
            # Explicit env= is a controlled fixture and keeps its login; only Hermes' own env is filtered.
            drop_api_credentials(env)
            conflicts = [key for key in ('ANTHROPIC_BASE_URL',) if env.get(key)]
            conflicts += [key for key in ('CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY') if env.get(key, '').lower() not in ('', '0', 'false', 'no', 'off')]
            if conflicts:
                raise RequestRejected('OAuth provider refuses conflicting native auth/backend overrides: ' + ', '.join(conflicts))
            scrub_hermes_internal_env(env)
        # Fail with the install hint, not a Popen FileNotFoundError, when Claude Code is absent.
        # Keep inherited CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND on the same stale-pin recovery path as setup_status.
        explicit_cmd = self.command if (self._explicit_command is not None or self.command != self._initial_command) else None
        resolved = yield from _resolve_through_update(explicit_cmd, env, request.cancelled, timeout,
                                                      lambda: self._chunk(kwargs['model'], {}))
        if resolved is None:
            raise ClaudeCodeMissing(missing_hint(explicit_cmd, env))
        if explicit_cmd is None and self._args:
            resolved = resolved + self._args
        if self._rejected_console_key:
            raise ClaudeCodeLoggedOut(CONSOLE_KEY_HINT)
        apply_config_dir(env)
        if pooled_login is not None:
            apply_pool_login(env, pooled_login)
        elif self.env is None:
            # The serving profile's own token, or none when its claude_config_dir picks the login.
            apply_profile_credential(env)
        # A refresh lock an earlier native left mid-refresh would fail this request (claude-code#95236).
        reap_orphaned_refresh_lock(env)
        # Anthropic or the profile's opted-in gateway; an explicit Client(env=...) fixture may name its own.
        upstream = (Upstream(env['ANTHROPIC_BASE_URL'], None, None, False) if env.get('ANTHROPIC_BASE_URL')
                    else resolve_upstream())
        billed = dict(env)
        # An inherited effort level would override the --effort Hermes passes below. An inherited entrypoint (Hermes
        # started from a Claude Code or desktop session) would make native act as that host: the desktop one sends a
        # summary request after each final answer, which the relay denies, and a denial ends a session.
        # apply_traffic_policy names every child hermes-agent instead, in both modes (anthropics/claude-code#97074).
        for key in ('CLAUDE_CODE_EXTRA_BODY', 'CLAUDE_CODE_EFFORT_LEVEL'):
            env.pop(key, None)
        env.update(ENABLE_TOOL_SEARCH='false', CLAUDE_CODE_MAX_RETRIES='0', DISABLE_AUTO_COMPACT='1', DISABLE_COMPACT='1')
        # Telemetry and feature flags follow the user's claude_code_telemetry setting, read per spawn.
        apply_traffic_policy(env)
        # Hermes asked for a 5m cache on this request (a delegated child). A `-p` turn is native's main
        # conversation bucket, so its own variable is the one that applies; a tier the user exported wins.
        if kwargs.get('hermes_cache_ttl') == '5m':
            env.setdefault('CLAUDE_CODE_PROMPT_CACHE_TTL', '5m')
        egress_env(env, upstream)
        # Hermes owns budgets; native's replayed reminder invalidates cached history.
        env['CLAUDE_CODE_TOTAL_TOKENS_REMINDER'] = 'off'
        # Hermes owns memory and instructions. --setting-sources '' leaves auto memory and the managed
        # CLAUDE.md loading, and native would put them in the conversation as a reminder on the user's
        # turn, where Claude reads Claude Code's notes as text smuggled into the user's message (#195).
        # Disable native @path expansion, which can inject a synthetic Read without a Hermes tool call (#467).
        env.update(CLAUDE_CODE_DISABLE_AUTO_MEMORY='1', CLAUDE_CODE_DISABLE_CLAUDE_MDS='1',
                   CLAUDE_CODE_DISABLE_FILE_MENTIONS='1')
        return env, resolved, upstream, billed

    def _run(self, request, kwargs, body, manifest, names, system, frames):
        hermes_names = {native: hermes for hermes, native in names.items()}
        p = None
        reader = None
        err_drain = None
        slot = None
        watch = None
        tmp = None
        native_stderr = deque(maxlen=40)
        try:
            timeout = kwargs.get('timeout', self.timeout)
            timeout = getattr(timeout, 'read', timeout)
            if not isinstance(timeout, (int, float)) or timeout <= 0:
                raise RequestRejected('timeout must be positive seconds')
            _sweep_once()
            # Per-request files only; native runs in the stable cwd from _workdir. Windows stragglers
            # can still hold these open for a moment, and cleanup must not fail the request.
            with tempfile.TemporaryDirectory(prefix='claude-directsdk-', ignore_cleanup_errors=True) as tmp:
                root = Path(tmp)
                # No tools means no inert MCP helper: skipping it drops its interpreter start (~0.6 s)
                # and one server handshake from every tool-less call, e.g. titles and summaries (#42).
                mcp = {'mcpServers': {}}
                if manifest:
                    (root / 'tools.json').write_text(json.dumps(manifest), encoding='utf-8')
                    (root / 'inert_mcp.py').write_text(INERT_MCP, encoding='utf-8')
                    mcp = {'mcpServers': {'hermes': {'command': sys.executable, 'args': [str(root / 'inert_mcp.py'), str(root / 'tools.json')]}}}
                env, resolved, upstream, billed = yield from self._native_env(request, kwargs, timeout, pooled_login=self._login)
                # Wait for a free slot (#329), then check extra usage: calls that ran meanwhile may have crossed the limit.
                slot = yield from concurrency.acquire(max_concurrent, request.cancelled, timeout,
                                                      lambda: self._chunk(kwargs['model'], {}))
                # The extra_usage setting refuses here, before anything is billed (#43).
                check_extra_usage(resolved, billed, upstream)
                # The queried frame lets the relay keep the cache breakpoint off native's per-request context.
                request.admission = relay(upstream, timeout, queried=frames[-1]['message']['content'])
                # A Hermes auxiliary one-shot (summary, title: marked by the profile hook, one turn, no tools) is
                # never replayed, so the relay drops its message cache marks instead of moving them.
                request.admission.one_shot = kwargs.get('hermes_auxiliary') is True and not manifest and len(frames) == 1
                env['ANTHROPIC_BASE_URL'] = request.admission.url
                command = native_command(resolved, kwargs['model'], root, body, system, mcp, env)
                session_id = conversation_session_id(system, frames)
                if not request.admission.one_shot:
                    request.admission.date_memory = _date_memory(session_id, kwargs['model'], env.get('CLAUDE_CODE_PROMPT_CACHE_TTL'))
                # Streamed tool arguments stay on unless this conversation's came back invalid (#164 #221 #326).
                request.admission.eager = session_id not in _BUFFER_TOOL_INPUT
                command += ['--session-id', session_id]
                p = request.spawn(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', cwd=self._workdir(), env=env)
                # Native's stderr is diagnosis, not noise: a gateway-only failure (issue #44)
                # previously vanished into DEVNULL, and the reporter had to patch the plugin to
                # learn the stream was empty. Drain on a thread so the child never blocks.
                native_stderr = deque(maxlen=40)

                def drain_err(process=p):
                    try:
                        for line in process.stderr:
                            native_stderr.append(line)
                    except Exception:
                        pass
                    finally:
                        try:
                            process.stderr.close()
                        except Exception:
                            pass
                err_drain = threading.Thread(target=drain_err, daemon=True)
                err_drain.start()
                events = queue.Queue()
                def read(process=p):
                    try:
                        for line in process.stdout:
                            events.put(json.loads(line))
                    except Exception as error:
                        events.put(error)
                    finally:
                        # The consumer may close while paused at a yielded chunk.
                        # Reaping belongs to this owner thread, never cancel(). Clear the group
                        # first: a launcher that exits leaves children the reap would orphan.
                        if os.name != 'nt' and hasattr(os, 'waitid') and unreaped(process, block=True):
                            kill_process_tree(process)
                        process.wait()
                        events.put(None)
                reader = threading.Thread(target=read, daemon=True)
                reader.start()
                deadline = time.monotonic() + timeout
                def receive():
                    nonlocal deadline
                    while True:
                        if request.cancelled.is_set():
                            raise RuntimeError('Claude request cancelled')
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError('Claude request timed out')
                        try:
                            event = events.get(timeout=min(remaining, .2))
                        except queue.Empty:
                            continue
                        if isinstance(event, Exception):
                            # The offending stdout line is the whole diagnosis (a shim banner, a stray print); keep it.
                            raise RuntimeError('Invalid native stream-json output: ' + repr((getattr(event, 'doc', None) or str(event))[:300]) + _stderr_tail(native_stderr)) from event
                        deadline = time.monotonic() + timeout
                        return event
                # A child that stops reading stdin blocks a plain write past the timeout: kill it then. One watchdog
                # thread for the whole request, not a Timer thread per replayed frame (main dfb81eb).
                watch = _StdinWatch(timeout, request.cancel)

                def send(row):
                    send_native(p, None if row is None else json.dumps(row, allow_nan=False) + '\n',
                                timeout, request.cancel, request.cancelled.is_set, watch=watch)

                def replay_exited():
                    # cancel() kills native, so the reader's None can win the race with receive()'s check.
                    if request.cancelled.is_set():
                        raise RuntimeError('Claude request cancelled')
                    # The reader waited on the process before pushing None, so returncode is set; let stderr finish draining.
                    err_drain.join(timeout=1)
                    raise RuntimeError(f'Native exited before replay acknowledgment (exit={p.returncode}){_stderr_tail(native_stderr)}')
                replay_history(frames, send, receive, names, exited=replay_exited, tail=lambda: _stderr_tail(native_stderr))
                send(None)
                watch.stop()
                assistants, results, stopped, emitted = [], [], False, ''
                rate_limit = rejected_reset = rejected_window = None
                tool_stream = _ToolStream(hermes_names)
                native_error = native_error_code = None
                fast = unfinished = False
                while True:
                    if not results and _answered(request.admission, stopped, native_error):
                        deadline = min(deadline, time.monotonic() + RESULT_GRACE_S)
                    try:
                        event = receive()
                    except (RuntimeError, TimeoutError):
                        if request.cancelled.is_set() or results or not _answered(request.admission, stopped, native_error):
                            raise
                        fast = unfinished = True  # the drain ends a native that hangs
                        break
                    if event is None:
                        unfinished = not results and _answered(request.admission, stopped, native_error)
                        break
                    kind = event.get('type')
                    if kind == 'assistant':
                        if event.get('error') or event.get('message', {}).get('error'):
                            detail = '\n'.join(b.get('text', '') for b in event.get('message', {}).get('content', []) if b.get('type') == 'text')
                            native_error, native_error_code = detail, event.get('error')
                        else:
                            assistants.append(event['message'])
                            # No message_stop follows an answer that came back unstreamed (as in the session step).
                            stopped = stopped or request.admission.capture.unstreamed
                    elif kind == 'result':
                        results.append(event)
                        if _fast_eligible(event, request.admission, stopped, native_error):
                            fast = True
                            break
                    elif kind == 'rate_limit_event':
                        # Native reports the subscription window state in-stream; dropping it leaves quota policy (#43)
                        # with no signal.
                        summary = _rate_limit_summary(event)
                        _log_rate_limit(summary)
                        if summary:
                            rate_limit = summary
                            observe_rate_limit(env, summary)
                        reset, window_headers = _rejected_rate_limit(event)
                        if reset is not None:
                            rejected_reset, rejected_window = reset, window_headers
                    elif kind == 'stream_event':
                        native = event['event']
                        if native['type'] == 'message_stop':
                            stopped = True
                        delta = native.get('delta', {})
                        tool_deltas = tool_stream.deltas(native)
                        if tool_deltas:
                            yield self._chunk(kwargs['model'], {'tool_calls': tool_deltas})
                        elif delta.get('type') == 'text_delta':
                            emitted += delta['text']
                            yield self._chunk(kwargs['model'], {'content': delta['text']})
                        elif delta.get('type') == 'thinking_delta':
                            yield self._chunk(kwargs['model'], {'reasoning_content': delta['thinking']})
                        elif native['type'] not in ('message_stop', 'ping'):
                            # The model is working but has nothing to show: tool-call arguments (input_json_delta),
                            # thinking signatures, block boundaries. Hermes' stale detector only sees chunks, so
                            # without this a long tool call looks like a stall and the host kills a healthy request.
                            # A ping stays silent: it proves the connection is open, not that the model is working.
                            yield self._chunk(kwargs['model'], {})
                if fast:
                    with request.lock:
                        admission = request.admission
                        request.process = None
                        request.admission = None
                    _hand_off(p, admission, reader, err_drain, slot, tmp, env=request.env)
                    p = slot = None
                else:
                    p.wait(timeout=max(.1, deadline-time.monotonic()))
                    reader.join(timeout=1)
                    if err_drain is not None:
                        err_drain.join(timeout=1)
                    proc_returncode, admission = p.returncode, request.admission
                if request.cancelled.is_set():
                    raise RuntimeError('Claude request cancelled')
                if admission.used:
                    if admission.status != 200 or not admission.capture.complete:
                        raise _upstream_error(admission, native_error, resolved[0],
                                              f'Claude Code exited ({proc_returncode}) before the answer was complete{_stderr_tail(native_stderr)}')
                    assistants = [admission.capture.message]
                    stopped = True
                native_failure_handled = admission.denied or (admission.used and assistants[0].get('stop_reason') == 'refusal')
                if native_error and not native_failure_handled:
                    if native_error_code == 'authentication_failed' and not admission.used:
                        # No usable login where Hermes runs native: it refuses before any upstream request; only its /api/hello pre-flight reaches the relay.
                        # Name what was tried: bot surfaces resolve a different environment than the user's shell (#47).
                        # The child's own HOME, not Hermes': that is where native looked for ~/.claude.
                        home = env.get('HOME') or env.get('USERPROFILE')
                        login = env.get('CLAUDE_CONFIG_DIR') or str((Path(home) if home else Path.home()) / '.claude')
                        # Only a pooled row with another login to rotate to: one bad refresh must not kill the row. A single
                        # login, pooled or not, keeps the sign-in hint (benched, core reports it as a rate limit).
                        if (self._login and pool_has_another_login(self._login)
                                and login_confirmed_signed_in(resolved, env)):
                            raise ClaudeAPIError(
                                f'Native authentication error (login verified signed in; native: {native_error}; '
                                f'cli: {resolved[0]}; login: {login}){_stderr_tail(native_stderr)}', 401)
                        hint = logged_out_message(resolved[0], env.get('CLAUDE_CONFIG_DIR'), pooled=bool(self._login))
                        raise ClaudeCodeLoggedOut(f'{hint} (native: {native_error}; cli: {resolved[0]}; login: {login}){_stderr_tail(native_stderr)}', hint)
                    native_status = NATIVE_ERROR_STATUS.get(str(native_error_code))
                    if native_error_code == 'rate_limit' and rejected_reset is not None:
                        raise ClaudeAPIError('Native API error: ' + native_error, native_status,
                                             resets_at=rejected_reset, plan_window=rejected_window)
                    raise ClaudeAPIError('Native API error: ' + native_error, native_status, cli=resolved[0])
                if unfinished:
                    logger.warning('Claude Code %s after a complete answer, without its result line; the answer is kept%s',
                                   'hung' if fast else f'exited ({proc_returncode})', _stderr_tail(native_stderr))
                    results = [{'subtype': 'success'}]
                if len(results) != 1 or not assistants or not stopped:
                    raise RuntimeError('Incomplete native response: assistant, message_stop and one result required')
                final = results[0]
                blocks = [b for a in assistants for b in a['content']]
                calls = []
                for block in blocks:
                    if block.get('type') == 'tool_use':
                        block['name'], name = offered_tool_name(block['name'], hermes_names)
                        calls.append({'id': block['id'], 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(block['input'], separators=(',', ':'), allow_nan=False)}})
                refused = any(a.get('stop_reason') == 'refusal' for a in assistants)
                parsed_calls = list(calls)
                # A call whose arguments did not parse (cut at max_tokens, or invalid streamed JSON) reaches Hermes with
                # its raw arguments and finish length: Hermes never runs a call from a length reply, it re-sends the
                # request with a larger output cap (#164, #221). A refused call stays out (below).
                unparsed = [] if refused or not admission.used else admission.capture.unparsed_calls
                for call_id, native_name, raw in unparsed:
                    calls.append({'id': call_id, 'type': 'function', 'function': {'name': offered_tool_name(native_name or '', hermes_names)[1], 'arguments': raw}})
                if unparsed and not any(a.get('stop_reason') == 'max_tokens' for a in assistants):
                    # Not a cut: the API streamed invalid JSON. This conversation's next requests buffer and validate.
                    _buffer_tool_input(session_id)
                # Native answers a call it cannot parse locally, which sets a follow-up turn --max-turns 1 stops
                # (error_max_turns, exit 1): the same boundary as a kept call.
                turn_with_calls = bool(calls) or bool(admission.capture.unparsed)
                boundary = turn_with_calls and final.get('subtype') == 'error_max_turns' and (fast or proc_returncode == 1)
                if not boundary and not unfinished and not native_failure_handled and ((not fast and proc_returncode != 0) or final.get('is_error') or final.get('subtype') != 'success'):
                    raise RuntimeError('Native request failed: ' + str(final.get('subtype')) + _stderr_tail(native_stderr))
                usage = assistants[0]['usage'] if admission.used else final.get('usage')
                if not isinstance(usage, dict) or not all(isinstance(usage.get(k), (int, float)) for k in ('input_tokens', 'output_tokens')):
                    raise RuntimeError('Native result missing complete token usage')
                tail, _, chunk = self._response(kwargs['model'], assistants, calls, emitted, usage, admission,
                                                {'total_cost_usd': final.get('total_cost_usd'), 'modelUsage': final.get('modelUsage')},
                                                {'rate_limit': rate_limit} if rate_limit else None,
                                                parsed_calls=parsed_calls, unparsed=bool(unparsed), tool_stream=tool_stream)
                if tail is not None:
                    yield tail
                yield chunk
        finally:
            try:
                if watch is not None:
                    watch.stop()
                request.cancel()
                if p is not None and request.settling is not None and unreaped(p):
                    # The caller has its cancel error now; the slot frees when this native has exited.
                    _hand_off(p, request.admission, reader, err_drain, slot, tmp, request.settling, request.env)
                    p = slot = request.admission = None
                if request.admission is not None:
                    request.admission.close()
                if p is not None:
                    try:
                        p.wait(timeout=5)
                    except subprocess.TimeoutExpired:  # must not replace the error already raised
                        logger.warning('Claude Code (pid %s) is still running after it was stopped', p.pid)
                    shutil.rmtree(tmp, ignore_errors=True)  # what Windows would not delete while native had it open
                    if reader is not None:
                        reader.join(timeout=5)
                    _close_pipes(p, reader, 'stdin', 'stdout')
            finally:
                if slot is not None:
                    slot.release()
                with self._lock:
                    self._requests.discard(request)

    def _run_session(self, request, kwargs, body, manifest, names, system, frames, interim_agent=None, *, fallbacks_by_frame=None):
        """One Hermes step on a live native session; any mismatch rebuilds it from the full history."""
        hermes_names = {native: hermes for hermes, native in names.items()}
        started = time.monotonic()
        timeout = kwargs.get('timeout', self.timeout)
        timeout = getattr(timeout, 'read', timeout)
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError('timeout must be positive seconds')
        messages = [m for m in kwargs['messages'] if m.get('role') not in ('system', 'developer')]
        keys = [_message_key(m) for m in messages]
        identity = [kwargs['model'], _ident_body(body), system]
        cache_ttl = kwargs.get('hermes_cache_ttl')
        pooled_login = self._login
        pool_scope = None
        # Every step re-runs baseline's launch guards; the launch configuration is part of reuse identity.
        try:
            if pooled_login is not None:
                from hermes_constants import get_hermes_home
                home = os.path.normcase(os.path.realpath(get_hermes_home()))
                # Keep profile and request shape separate from the proposed login when finding a live native.
                pool_scope = hashlib.sha256(json.dumps([home, identity, cache_ttl]).encode('utf-8')).digest()
                strategy = _credential_pool_strategy()
                if strategy != 'fill_first':
                    _session_note(logging.WARNING,
                                  f'session mode keeps the native launch login with credential pool strategy {strategy}; '
                                  'session mode needs fill_first to switch pooled logins', key='credential-pool-strategy')
                    pooled_login = _live_session_login(pool_scope, keys, messages, pooled_login)
            env, resolved, upstream, billed = yield from self._native_env(request, kwargs, timeout, pooled_login=pooled_login)
            # The extra_usage setting refuses each step before anything is billed, as main does per call (#43).
            check_extra_usage(resolved, billed, upstream)
        except BaseException:
            # A refused step never reaches the try below, whose finally forgets the request.
            with self._lock:
                self._requests.discard(request)
            raise
        # Only what decides native auth/config; per-process values (CLAUDE_PID, session ids) must not force rebuilds.
        # The upstream (Anthropic or the profile's gateway) is part of it: a session never moves between hosts.
        # The CA bundle counts by content too: the relay and native load it once, at spawn. Whether the relay has a
        # configured CA counts on its own: an inherited NODE_EXTRA_CA_CERTS can name the same file as upstream_ca_file.
        launch = [resolved, sorted((k, v) for k, v in env.items() if k in _SESSION_LAUNCH_KEYS or k.startswith(_SESSION_LAUNCH_PREFIXES)),
                  [upstream.url, repr(upstream.proxy), bool(upstream.opted_in), upstream.context is not None,
                   _file_digest(env.get('NODE_EXTRA_CA_CERTS'))]]
        # The cache tier native reads at spawn (a delegated child's 5m) is part of reuse identity, so a 5m native never
        # answers a 1h request; it stays out of ``login``, so a child sharing the chat's history forks off it instead
        # of retiring the chat's native as a changed launch.
        ident = hashlib.sha256(json.dumps([*identity, launch, env.get('CLAUDE_CODE_PROMPT_CACHE_TTL')]).encode('utf-8')).hexdigest()
        login = hashlib.sha256(json.dumps(launch).encode('utf-8')).hexdigest()
        first = next((k for k, m in zip(keys, messages) if m.get('role') == 'assistant'), None)
        effort = _step_effort(body)
        session, how = _session_checkout(ident, keys, messages, first, login, effort)
        handed, _parity_handover.prev = getattr(_parity_handover, 'prev', None), None  # never outlives this step
        drop_handed, _parity_handover.drop = getattr(_parity_handover, 'drop', None), None
        if session is None:
            session = NativeSession(ident, first, login)
            session.pool_scope, session.pooled_login = pool_scope, pooled_login
            session.effort = effort
            session.parity_prev = handed
            session.spawn_how, session.drop_handed = how, drop_handed
            if not _session_admit(session):
                # Every session slot is busy: this step takes the per-call path instead of exceeding the cap.
                yield from self._run(request, kwargs, body, manifest, names, system, frames)
                return
            spawn = True
        else:
            spawn = False
        done = yielded = lossy = launched = False
        why = None  # the kill line's sub-reason for a failed or poisoned step (log only)
        results, replayed, rewritten = {}, {}, {}
        try:
            if not spawn:
                n = len(session.consumed)
                session.attach(request)
                if session.expect == 'user':
                    frame = copy.deepcopy(frames[-1])
                    frame['text_not_typed'] = True
                    # Anchor on the whole frame as sent.
                    session.admission.rearm(timeout, frame['message']['content'])
                    session.send(frame)
                else:
                    results = {m['tool_call_id']: (_mcp_content(m), bool(m.get('is_error'))) for m in messages[n:]}
                    replayed = {m['tool_call_id']: [{'type': 'text', 'text': m['content']}] if isinstance(m['content'], str) else content_blocks(m['content'])
                                for m in messages[n:]}
                    # Native replays the MCP results it holds, in its own call order, not Hermes' tool messages: anchor on that.
                    called = [c.get('id') for c in messages[n - 1].get('tool_calls') or []]
                    order = [i for i in called if i in results] + [i for i in results if i not in called]
                    session.admission.rearm(timeout, [{'type': 'tool_result', 'tool_use_id': tool_id, 'content': replayed[tool_id], **({'is_error': True} if results[tool_id][1] else {})}
                                                      for tool_id in order])
                    session.deliver(results)
            else:
                self._session_spawn(session, request, kwargs, body, manifest, names, system, frames, timeout, env, resolved,
                                    upstream, fallbacks_by_frame=fallbacks_by_frame)
            emitted, native_error, native_error_code, final = '', None, None, None
            rate_limit = rejected_reset = rejected_window = None
            handed, opener_attempted, stopped = None, False, False
            unfinished = exited = None
            # Tool calls reach Hermes as native writes them, as on the per-call path (#164 #221 #326).
            tool_stream = _ToolStream(hermes_names)
            while True:
                # As per call: a whole answer native has passed on stands, also when native then hangs or dies without
                # its result line. Tool rounds end at message_stop below and never wait for one.
                answered = _answered(session.admission, stopped, native_error)
                try:
                    event = session.receive(request, min(timeout, RESULT_GRACE_S) if answered else timeout)
                except (RuntimeError, TimeoutError):
                    if request.cancelled.is_set() or not answered:
                        raise
                    unfinished = 'hung'
                    break
                if event is None:
                    exited = f'Claude Code exited ({session.process.returncode}) before the answer was complete'
                    if answered:
                        unfinished = f'exited ({session.process.returncode})'
                    elif not session.admission.used or session.admission.capture.complete:
                        raise RuntimeError('Native exited during a session step')
                    break
                if spawn and not launched and session.admission.used:
                    # The launch reached admission: count it now, before any streaming, so another chat's failed launch
                    # meanwhile cannot switch session mode off on a stale streak.
                    launched = True
                    _session_launched()
                kind = event.get('type')
                if kind == 'assistant' and (event.get('error') or event.get('message', {}).get('error')):
                    native_error = '\n'.join(b.get('text', '') for b in event.get('message', {}).get('content', []) if b.get('type') == 'text')
                    native_error_code = event.get('error')
                elif kind == 'result':
                    final = event
                    break
                elif kind == 'assistant' and session.admission.capture.unstreamed:
                    # No message_stop follows an answer that came back unstreamed: native passes it on as this message,
                    # then parks its tool calls as after a streamed one.
                    stopped = True
                    if _ends_step(session.admission.capture.message):
                        break
                elif kind == 'user' and results:
                    # Native echoes each MCP result as it entered its own history.
                    for block in event.get('message', {}).get('content') or []:
                        if isinstance(block, dict) and block.get('type') == 'tool_result' and block.get('tool_use_id') in results:
                            rewritten[block['tool_use_id']] = block.get('content')
                elif kind == 'rate_limit_event':
                    summary = _rate_limit_summary(event)
                    _log_rate_limit(summary)
                    if summary:
                        rate_limit = summary
                        observe_rate_limit(env, summary)
                    reset, window_headers = _rejected_rate_limit(event)
                    if reset is not None:
                        rejected_reset, rejected_window = reset, window_headers
                elif kind == 'stream_event':
                    native = event['event']
                    delta = native.get('delta', {})
                    tool_deltas = tool_stream.deltas(native)
                    if tool_deltas:
                        # Hermes has these calls now: from here this step must not fall back per-call.
                        yielded = True
                    if delta.get('type') == 'text_delta':
                        emitted += delta['text']
                        yielded = True
                        yield self._chunk(kwargs['model'], {'content': delta['text']})
                    elif delta.get('type') == 'thinking_delta':
                        yielded = True
                        yield self._chunk(kwargs['model'], {'reasoning_content': delta['thinking']})
                    elif (native['type'] == 'content_block_start'
                          and native.get('content_block', {}).get('type') == 'tool_use'
                          and interim_agent is not None and not opener_attempted and not stopped
                          and not request.cancelled.is_set() and emitted.strip()):
                        opener_attempted = True
                        try:
                            # Only a finished sentence Hermes would show unchanged: redacting a text cut by the tool call
                            # can differ once the step's later text joins it. Text this turn already showed stays
                            # Hermes' to place, and the opener counts once Hermes records it as shown.
                            opener = _hermes_interim_text(interim_agent, emitted)
                            if (opener and opener == emitted.strip() and _finished_sentence(opener)
                                    and not interim_agent._interim_text_was_delivered(opener)):
                                interim_agent._emit_interim_assistant_message({'role': 'assistant', 'content': opener})
                                if interim_agent._interim_text_was_delivered(opener):
                                    handed = (emitted, opener)
                                    _session_log.info('session opener: handed chars=%d after=%.2fs', len(opener), time.monotonic() - started)
                        except Exception:
                            _session_log.debug('session opener: handoff failed')
                        # The call's first delta, or liveness for Hermes' stale detector, as below (no content shown).
                        yield self._chunk(kwargs['model'], {'tool_calls': tool_deltas} if tool_deltas else {})
                    elif tool_deltas:
                        yield self._chunk(kwargs['model'], {'tool_calls': tool_deltas})
                    elif native['type'] == 'message_stop':
                        stopped = True
                        capture = session.admission.capture
                        # Native now calls the hermes MCP tools; they park until the next step brings results.
                        # It runs the complete calls of a turn cut off at max_tokens too, so that turn ends the step.
                        # A refusal ends the step too: its session is never reused (below).
                        if capture.complete and _ends_step(capture.message):
                            break
                    elif native['type'] != 'ping':
                        # The model is working but has nothing to show (tool-call arguments, signatures, block
                        # boundaries). Hermes' stale detector only sees chunks, so yield an empty one, as per-call
                        # does (main's 019a7cc); a ping proves only an open connection. Not `yielded` content: a
                        # step that showed nothing may still fall back per-call before admission.
                        yield self._chunk(kwargs['model'], {})
            admission = session.admission
            if unfinished:
                logger.warning('Claude Code %s after a complete answer, without its result line; the answer is kept', unfinished)
            if native_error_code == 'authentication_failed' and not admission.used:
                # Name what was tried, as per-call does (#47): native looked for ~/.claude under the child's own HOME.
                home = env.get('HOME') or env.get('USERPROFILE')
                login = env.get('CLAUDE_CONFIG_DIR') or str((Path(home) if home else Path.home()) / '.claude')
                if (pooled_login and pool_has_another_login(pooled_login)
                        and login_confirmed_signed_in(resolved, env)):
                    raise ClaudeAPIError(
                        f'Native authentication error (login verified signed in; native: {native_error}; '
                        f'cli: {resolved[0]}; login: {login})', 401)
                hint = logged_out_message(resolved[0], env.get("CLAUDE_CONFIG_DIR"), pooled=bool(pooled_login))
                raise ClaudeCodeLoggedOut(f'{hint} (native: {native_error}; cli: {resolved[0]}; login: {login})', hint)
            # Failures carry the status Hermes routes retry/fallback on, as per-call does.
            if native_error and not admission.used:
                native_status = NATIVE_ERROR_STATUS.get(str(native_error_code))
                if native_error_code == 'rate_limit' and rejected_reset is not None:
                    raise ClaudeAPIError('Native API error: ' + native_error, native_status,
                                         resets_at=rejected_reset, plan_window=rejected_window)
                raise ClaudeAPIError('Native API error: ' + native_error, native_status, cli=resolved[0])
            if not admission.used or admission.status != 200 or not admission.capture.complete:
                raise _upstream_error(admission, native_error, resolved[0], exited)
            assistant = admission.capture.message
            refused = assistant.get('stop_reason') == 'refusal'
            # A denied native retry, a native error or a refusal leaves native's own state unknown: answer, then rebuild next step.
            poisoned = refused or bool(admission.denied or native_error or unfinished) or (final is not None and (final.get('is_error') or final.get('subtype') != 'success'))
            if poisoned and not refused and not admission.denied and not unfinished:
                why = 'native-error'
                raise ClaudeAPIError('Native API error: ' + (native_error or str(final.get('subtype'))), NATIVE_ERROR_STATUS.get(str(native_error_code)), cli=resolved[0])
            # Native persisted or truncated a result it got over MCP: its history keeps that rewrite, so answer, then replay
            # next step. Intact results in another order are unrestored too, and keep the session.
            # A round with images is compared whatever the relay restored: it repairs only the newest row, and native
            # would send its own copy from the next request on. One the relay could not match is replayed too.
            pictures = [i for i, sent in replayed.items() if _images(sent)]
            changed = any(not _kept_as_sent(rewritten.get(i), replayed[i]) for i in pictures)
            if changed:
                global _native_changes_images
                _native_changes_images = True
            lossy = (bool(pictures) and bool(admission.unrestored) or changed
                     or bool(admission.unrestored) and any(not _native_text(kept).startswith(_native_text(replayed[i])) for i, kept in rewritten.items()))
            poisoned = poisoned or lossy
            # The relay dropped a call cut off mid-argument (finish length), but native's transcript keeps it, where it
            # would reach the API with no tool_result: answer, then replay Hermes' history next step.
            poisoned = poisoned or bool(admission.capture.unparsed)
            lenient = admission.capture.lenient_tool_input
            poisoned = poisoned or lenient
            # A name outside the inventory or a bare offered name (#39, #62) is not parked on the hermes MCP server,
            # so the session cannot continue.
            calls, offered = tool_calls(assistant['content'], hermes_names)
            poisoned = poisoned or not offered
            parsed_calls = list(calls)
            # A call whose arguments did not parse reaches Hermes with its raw arguments and finish length, which Hermes
            # never runs (main's #164 #221); the session is rebuilt next step (above). Not a cut: the API streamed
            # invalid JSON, so this conversation's next native buffers and validates tool input.
            unparsed = [] if refused else admission.capture.unparsed_calls
            for call_id, native_name, raw in unparsed:
                calls.append({'id': call_id, 'type': 'function', 'function': {'name': offered_tool_name(native_name or '', hermes_names)[1], 'arguments': raw}})
            # Keep the session's buffered retry for input that failed strict parsing.
            if (unparsed or (lenient and not refused)) and assistant.get('stop_reason') != 'max_tokens':
                _buffer_tool_input(conversation_session_id(system, frames))
            # Calls from a turn that stopped for another reason (max_tokens): native's handling of a cut turn is its
            # own, so answer, then replay next step.
            poisoned = poisoned or (bool(calls) and assistant.get('stop_reason') != 'tool_use')
            # Which of the conditions above fired, for the kill line only (lossy has its own kill reason).
            why = '+'.join(word for word, hit in (
                ('refusal', refused), ('denied', admission.denied), ('no-result-line', unfinished),
                ('native-error', native_error or (final is not None and (final.get('is_error') or final.get('subtype') != 'success'))),
                ('unparsed', admission.capture.unparsed), ('lenient-tool-input', lenient), ('not-offered', not offered),
                ('stop-mismatch', calls and assistant.get('stop_reason') != 'tool_use')) if hit)
            usage = assistant['usage']
            # Native reports cost only per whole native turn; a step has no list-price figure of its own.
            tail, message, chunk = self._response(kwargs['model'], [assistant], calls, emitted, usage, admission,
                                                  {'total_cost_usd': None, 'modelUsage': None},
                                                  {'session': how, **({'rate_limit': rate_limit} if rate_limit else {})},
                                                  parsed_calls=parsed_calls, unparsed=bool(unparsed), tool_stream=tool_stream)
            if tail is not None:
                yield tail
            calls = message['tool_calls'] or []
            if handed is not None:
                try:
                    raw, shown = handed
                    text = message['content'] or ''
                    if calls and text != raw and text.startswith(raw):
                        # Hermes skips its step-end copy only when it equals a recorded text: record the whole once
                        # the opener and the tail are both shown. Otherwise Hermes posts the whole: nothing is lost.
                        whole = _hermes_interim_text(interim_agent, text)
                        if whole and whole != shown and whole.startswith(shown):
                            opener_tail = whole[len(shown):]
                            interim_agent._emit_interim_assistant_message({'role': 'assistant', 'content': opener_tail})
                            if interim_agent._interim_text_was_delivered(opener_tail):
                                interim_agent._record_delivered_interim_text(whole)
                            _session_log.info('session opener: tail chars=%d', len(opener_tail))
                    elif not calls and text == raw:
                        _session_log.info('session opener: final equals opener')
                except Exception:
                    _session_log.debug('session opener: step-end handoff failed')
            thinking = usage.get('output_tokens_details', {}).get('thinking_tokens', 0)
            # Keyed digests of the ident's parts (the tool list is also inside body): which part re-keyed a conversation.
            # The step is already admitted: a diagnostic failure logs dashes and never raises.
            try:
                parts = ' '.join(f'{name}={_short_hash(value)[:8]}' for name, value in (
                    ('tools', json.dumps(json.loads(body).get('tools'))), ('sys', json.dumps(system)), ('launch', json.dumps(launch)), ('body', body), ('model', kwargs['model'])))
                try:  # which generation setting changed when `body=` changes (log only; settings, never content)
                    parts += ' ' + _gen_fields(body)
                except Exception:
                    parts += ' gen=-'
                # The relay forwarded the remembered spawn row uncleaned: index:chars now/at spawn:why (log only).
                kept_row = admission.first_turn.get('spawn_row') if isinstance(admission.first_turn, dict) else None
                if kept_row and kept_row.get('missed'):
                    parts += f" spawn_row_kept={kept_row['missed']}"
            except Exception:
                parts = 'tools=- sys=- launch=- body=- model=-'
            _session_log.info('session step: session=%s mode=%s upstream=%d denied=%d unrestored=%d wall=%.2fs in=%d cache_read=%d cache_write=%d out=%d thinking=%d calls=%d stop=%s id=%s %s',
                           session.ident[:8] + ':' + str(session.pid), how, int(admission.used), admission.denied, bool(admission.unrestored), time.monotonic() - started,
                           usage['input_tokens'], usage.get('cache_read_input_tokens', 0), usage.get('cache_creation_input_tokens', 0), usage['output_tokens'], thinking, len(calls), assistant.get('stop_reason'), assistant.get('id'), parts)
            try:  # the relay's queued parity notes, logged here, never from its request path
                notes, admission.parity_notes = admission.parity_notes, []
                for text in notes:
                    _session_log.info('session parity: session=%s %s', session.ident[:8] + ':' + str(session.pid), text)
            except Exception:
                pass
            try:  # the relay's queued cold notes (cache marks, system digests, thinking per turn), log only
                notes, admission.cold_notes = getattr(admission, 'cold_notes', []), []
                for text in notes:
                    _session_log.info('session cold: session=%s mode=%s dropped=%s %s', session.ident[:8] + ':' + str(session.pid), how,
                                      getattr(session, 'open_turn_drop', '-'), text)
            except Exception:
                pass
            if spawn and not launched:
                launched = True
                _session_launched()
            # Settle before the final yield: a caller closing the stream after it must not kill a healthy session.
            session.detach(request)
            if not poisoned:
                session.consumed = keys + [_message_key(message)]
                session.first = session.first or session.consumed[len(messages)]
                session.owner = weakref.ref(self)
                session.expect = frozenset(c['id'] for c in calls) if calls else 'user'
                session.calls = [b for b in assistant['content'] if b.get('type') == 'tool_use']
                # False when cancel() landed during this handoff: the session was killed, never published.
                done = _session_release(session, request)
            yield chunk
        except Exception as error:
            # A session launch or session that fails before admission (a CLI without the session protocol, a native that
            # died while parked) serves this step per-call. Admitted, streamed, cancelled or refused steps stay errors.
            session.detach(request)
            _session_discard(session, why=why or 'raised-' + type(error).__name__)
            done = True
            admission = session.admission
            if admission is not None:
                admission.abort()  # nothing is admitted after this, so `used` is final
            refused = isinstance(error, (ValueError, ClaudeCodeMissing, ClaudeCodeLoggedOut)) or (isinstance(error, ClaudeAPIError) and error.status_code is not None)
            if yielded or refused or request.cancelled.is_set() or (admission is not None and admission.used):
                raise
            _session_log.info('session fallback: session=%s per-call after %s', session.ident[:8] + ':' + str(session.pid), type(error).__name__)
            if spawn and session.process is not None:
                _session_launched(error)
            yield from self._run(request, kwargs, body, manifest, names, system, frames)
        finally:
            if spawn and not launched and session.admission is not None and session.admission.used:
                # The launch reached admission: a step that then failed upstream, or a stream the caller closed early
                # (GeneratorExit skips the except above), failed after the launch, not in it.
                _session_launched()
            if session is not None and not done:
                session.detach(request)
                _session_discard(session, 'native-rewrote-tool-result' if lossy else 'step-failed-or-poisoned', None if lossy else why or 'closed')
            with self._lock:
                self._requests.discard(request)

    def _session_spawn(self, session, request, kwargs, body, manifest, names, system, frames, timeout, env, resolved, upstream,
                       *, fallbacks_by_frame=None):
        # MCP replies enter a kept-alive native as text-block lists. Replaying
        # Hermes' scalar tool results must use that same cache-prefix shape.
        session_id = conversation_session_id(system, frames)
        frames = copy.deepcopy(frames)
        for frame in frames:
            for block in frame['message']['content']:
                if block.get('type') == 'tool_result' and isinstance(block.get('content'), str):
                    block['content'] = [{'type': 'text', 'text': block['content']}]
        # Cold spawns only (a compaction commit lands as one): a rebuild replays rows the retired native cached, so it
        # drops only what that native dropped (handed over by the checkout), keeping its rows and the cache read.
        dropped, session.drop_turn, session.open_turn_drop = 0, None, 'off'
        if drop_open_turn_thinking_enabled():
            handed = getattr(session, 'drop_handed', None)
            if getattr(session, 'spawn_how', None) == 'cold':
                frames, dropped, session.drop_turn = drop_open_turn_thinking(frames, fallbacks_by_frame=fallbacks_by_frame)
                session.open_turn_drop = str(dropped)
            elif handed is not None:
                frames, dropped, session.drop_turn = drop_open_turn_thinking(frames, handed, fallbacks_by_frame=fallbacks_by_frame)
                session.open_turn_drop = f'again:{dropped}'
        _sweep_once()
        root = Path(tempfile.mkdtemp(prefix='claude-directsdk-session-'))
        session.root, session.manifest = root, manifest
        # A parked hermes tool call lasts as long as Hermes runs the tool; Hermes already bounds its output.
        env.update(MCP_TOOL_TIMEOUT='86400000', MAX_MCP_OUTPUT_TOKENS='100000000')
        # The queried frame lets the relay keep the cache breakpoint off native's per-request context, so the relay
        # drops only native's account context ahead of the whole sent frame. On restarts this anchor is the newest
        # frame, including tool-result frames (#5).
        queried = frames[-1]['message']['content']
        session.admission = relay(upstream, timeout, queried=queried, first_turn={})
        key = (session_id, kwargs['model'], env.get('CLAUDE_CODE_PROMPT_CACHE_TTL'))
        session.admission.date_memory = _date_memory(*key)
        # The native this rebuild retired in the checkout just before: its last row profile (log only).
        session.admission.parity_prev, session.parity_prev = getattr(session, 'parity_prev', None), None
        try:  # session.21, off by default: the rebuild mark goes at the last row equal to the retired native's request
            session.admission.boundary_mark = rebuild_boundary_mark_enabled()
        except Exception:
            pass
        try:  # log only: the relay records each forwarded request's profile, and a cold spawn gets its conversation's last
            # (keyed by model and cache tier too, so a delegated 5m child sharing the history never takes the chat's slot)
            session.admission.remember = lambda profile: _remember_profile(key, session.pid, profile)
            if getattr(session, 'spawn_how', None) == 'cold':
                session.admission.cold_prev = _last_profile(key)
        except Exception:
            pass
        # Streamed tool arguments stay on unless this conversation's came back invalid (#164 #221 #326); a session keeps
        # its setting for life, so its request bytes never change between steps.
        session.admission.eager = session_id not in _BUFFER_TOOL_INPUT
        env['ANTHROPIC_BASE_URL'] = session.admission.url
        command = native_command(resolved, kwargs['model'], root, body, system, {'mcpServers': {'hermes': {'type': 'sdk', 'name': 'hermes'}}}, env, session=True)
        command += ['--session-id', session_id]
        with request.lock:
            if request.cancelled.is_set():
                raise RuntimeError('Claude request cancelled')
            session.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding='utf-8', cwd=self._workdir(), env=env, **own_process_group())
            session.env = env
            request.process, request.admission, request.env = session.process, session.admission, env
        session.request = request
        session.pid = session.process.pid
        if dropped:
            _session_log.info('session open-turn thinking dropped: session=%s blocks=%d how=%s', session.ident[:8] + ':' + str(session.pid), dropped,
                              getattr(session, 'spawn_how', None))
        threading.Thread(target=session.read, daemon=True).start()
        session.send({'type': 'control_request', 'request_id': 'hermes-init', 'request': {'subtype': 'initialize', 'hooks': None}})
        replay_history(frames, session.send, lambda: session.receive(request, timeout), names, session=True)

    def _response(self, model, assistants, calls, emitted, usage, admission, cost, extra=None, *, parsed_calls=None,
                  unparsed=False, tool_stream=None):
        """Native's answer as Hermes' message and final chunk, for per-call and session mode alike.

        ``parsed_calls`` (the calls whose arguments parsed) is what the carrier projects when ``calls`` also holds
        unparsed ones, which make the finish ``length`` (#164 #221). With a ``tool_stream``, the final chunk repeats
        no call already streamed.

        Returns the end of the text the stream has not carried yet as a chunk (None when it carried it all), the
        message and the final chunk, whose ``_response`` is the non-streaming response."""
        blocks = [b for a in assistants for b in a['content']]
        text = ''.join(b.get('text', '') for b in blocks if b.get('type') == 'text')
        tail = None
        if emitted != text:
            if not text.startswith(emitted):
                raise RuntimeError('Native final text differs from incremental stream')
            tail = self._chunk(model, {'content': text[len(emitted):]})
        thinking = ''.join(b.get('thinking', '') for b in blocks if b.get('type') == 'thinking') or None
        message = {'role': 'assistant', 'content': text or None, 'tool_calls': calls or None,
                   'reasoning_content': thinking if text or calls else None}
        carrier = {'type': CARRIER, 'version': 1, 'messages': assistants,
                   'projection': projection(message if parsed_calls is None else {**message, 'tool_calls': parsed_calls or None})}
        message['reasoning_details'] = [carrier]
        # An upstream refusal is Hermes' content_filter, as core's Anthropic transport maps it (even with a tool
        # call cut off by the classifier, which must not run): terminal, one fallback try, never retried as an
        # empty reply. Its reason rides stop_details, not a content block.
        refused = any(a.get('stop_reason') == 'refusal' for a in assistants)
        if refused:
            details = next((a['stop_details'] for a in assistants if isinstance(a.get('stop_details'), dict)), {})
            explanation, category = details.get('explanation'), details.get('category')
            reason = (explanation.strip() if isinstance(explanation, str) and explanation.strip() else
                      f'provider refusal category: {category}' if isinstance(category, str) and category else None)
            # The request id is what Anthropic support needs to look a refusal up (#341).
            request_id = _request_id(admission.request_id)
            logger.warning('Claude refused the request: model=%s request_id=%s category=%s', model, request_id, category)
            message['refusal'] = f'{reason or "provider refusal"} (request_id={request_id})' if request_id else reason
            # The cut-off call stays out of what Hermes acts on: Hermes promotes a refusal to the text it shows
            # only when nothing else is in the message, so with the call kept the user read "no explanation".
            # The carrier above still holds native's turn as sent, refused tool_use included.
            message['tool_calls'], calls = None, []
        inp = usage['input_tokens'] + usage.get('cache_read_input_tokens', 0) + usage.get('cache_creation_input_tokens', 0)
        normalized_usage = {'prompt_tokens': inp, 'completion_tokens': usage['output_tokens'], 'total_tokens': inp + usage['output_tokens'], 'prompt_tokens_details': {'cached_tokens': usage.get('cache_read_input_tokens', 0)}, 'cache_creation_input_tokens': usage.get('cache_creation_input_tokens', 0), 'native_usage': usage,
                            'completion_tokens_details': {'reasoning_tokens': usage.get('output_tokens_details', {}).get('thinking_tokens', 0)},
                            'native_cost': cost}
        # Send core the cache write tiers Claude Code reported.
        if tiers := cache_write_tiers(usage):
            normalized_usage['cache_creation'] = tiers
        normalized_usage['native_admission'] = {'upstream_requests': int(admission.used), 'blocked_requests': admission.denied, 'request_id': admission.request_id, **(extra or {})}
        if admission.unrestored:
            normalized_usage['native_admission']['unrestored'] = admission.unrestored
        finish = 'content_filter' if refused else 'length' if unparsed else 'tool_calls' if calls else ('length' if any(a.get('stop_reason') in ('max_tokens', 'model_context_window_exceeded') for a in assistants) else 'stop')
        # Claude's message names the model an alias (`opus`) resolved to; core reads a stream's from its last chunk.
        answered = assistants[-1].get('model') or model
        response = obj({'id': assistants[-1].get('id', 'claude-native'), 'model': answered, 'object': 'chat.completion', 'choices': [{'index': 0, 'finish_reason': finish, 'message': message}], 'usage': normalized_usage})
        if tool_stream is None:
            late = [dict(tc, index=i) for i, tc in enumerate(calls)]
        else:
            # Calls already streamed are not repeated; a refused one gets only what makes its arguments parse.
            late = tool_stream.close_refused() if refused else [
                dict(tc, index=len(tool_stream.slots) + i) for i, tc in enumerate(c for c in calls if not tool_stream.streamed(c['id']))]
        chunk = self._chunk(answered, {'content': None, 'tool_calls': late or None, 'reasoning_details': [carrier], **({'refusal': message['refusal']} if refused else {})}, finish, normalized_usage)
        chunk._response = response
        return tail, message, chunk

    @staticmethod
    def _chunk(model, delta, finish=None, usage=None):
        return obj({'id': 'claude-native', 'model': model, 'object': 'chat.completion.chunk', 'choices': [{'index': 0, 'delta': {'content': None, 'tool_calls': None, 'reasoning_details': None, **delta}, 'finish_reason': finish}], 'usage': usage})


# ---------------------------------------------------------------------------------------------
# Session mode (opt-in, CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE=1): one live native session per Hermes
# conversation. Hermes still receives every tool call and runs it; native's call to the hermes
# SDK MCP server parks until the next step brings Hermes' result. Sessions are found by history,
# never by client identity (Hermes builds request-local clients and closes them freely).
# ---------------------------------------------------------------------------------------------
# A user-idle session is kept as long as native's prompt cache (1 h TTL from the last request): while it lives, a reply
# reads the history from cache in place, whereas a respawn replays it first. Both limits stay below native's 3,900 s
# clear_tool_uses idle trigger. The environment override exists for tests only.
SESSION_IDLE_SECONDS = float(os.environ.get('CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_IDLE_SECONDS') or 3600)
SESSION_PARKED_IDLE_SECONDS = 3600
# The pool holds the session_pool setting's count of sessions (default 8), cut to what a quarter of physical RAM holds
# at this size each: the measured RSS of a session native (355-400 MB). A cap below one turns session mode off.
SESSION_POOL_DEFAULT = 8
SESSION_NATIVE_BYTES = 400 * 1024 * 1024
# Session launches in a row that fail before admission (a CLI whose control protocol changed) before session mode turns
# off for the rest of the process, so every later turn runs per-call instead of trying the launch again.
SESSION_LAUNCH_FAILURES = 2
# Native persists an MCP result longer than the tool's maxResultSizeChars (UTF-16 units; 50,000 for an MCP tool
# without _meta) under <config>/projects/.../tool-results and keeps a ~2 KB <persisted-output> stub in its history.
# _meta raises the limit up to native's hard ceiling (500,000 in 2.1.285). Longer results, and is_error results native
# middle-truncates past 11,024 chars, go through a full replay instead; the margin covers a CLI that wraps the text.
SESSION_RESULT_CHARS = 500_000
SESSION_RESULT_SAFE, SESSION_ERROR_SAFE = SESSION_RESULT_CHARS - 5_000, 10_000
# Native's optional per-message tool-result budget (tengu_hawthorn_steeple) counts UTF-16 units.
SESSION_ROUND_CHARS = 200_000
SESSION_ROUND_SAFE = SESSION_ROUND_CHARS - 5_000
_session_log = logging.getLogger(__name__)
_session_lock = threading.Lock()
_session_pool = []
_session_reaper = None
_session_noted = set()
_session_failures, _session_off = 0, False
# Log-only parity hand-over from a checkout's rebuild to the spawn that follows it on the same thread.
_parity_handover = threading.local()
# The telemetry setting (applied per spawn) and the proxy route are fixed for a session's life: a change starts a new one.
_SESSION_LAUNCH_KEYS = ('HOME', 'CLAUDE_CONFIG_DIR', 'CLAUDE_CODE_OAUTH_TOKEN', 'DO_NOT_TRACK', *QUIET_TRAFFIC,
                     'HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy', 'NO_PROXY', 'no_proxy', 'NODE_EXTRA_CA_CERTS')
_SESSION_LAUNCH_PREFIXES = ('ANTHROPIC_', 'CLAUDE_SUBSCRIPTION_DIRECTSDK_', 'CLAUDE_CODE_USE_')


def _file_digest(path):
    """sha256 of a file's bytes, or None when there is no path or it cannot be read."""
    if not path:
        return None
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _session_enabled(env):
    """CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE when set, on or off; otherwise the active profile's session_mode setting.

    A multi-profile desktop backend or gateway loads only its launch home's .env into the process environment,
    so the setting is how a routed profile turns session mode on."""
    value = (env.get('CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE') or '').strip().lower()
    if not (value in ('1', 'true', 'yes', 'on') if value else session_mode_enabled()) or _session_off:
        return False
    cap = _session_cap()
    if cap < 1:
        _session_note(logging.INFO, f'session mode off: the pool cap is {cap} (session_pool {_session_configured()}, '
                      f'{_physical_ram() or 0:,} bytes of RAM at {SESSION_NATIVE_BYTES:,} per native in a quarter of it); '
                      'every call runs per-call')
        return False
    return True


def _session_launched(error=None):
    """Record a fresh session launch: admitted (``error`` None) or failed before admission with ``error``."""
    global _session_failures, _session_off
    with _session_lock:
        _session_failures = 0 if error is None else _session_failures + 1
        if error is None or _session_off or _session_failures < SESSION_LAUNCH_FAILURES:
            return
        _session_off = True
    _session_log.warning('session mode off for this process: %d session launches in a row failed before admission (last: %s); '
                         'every call runs per-call', _session_failures, type(error).__name__)


def _session_note(level, message, *, key=None):
    """Log ``message`` once per process."""
    key = message if key is None else key
    with _session_lock:
        if key in _session_noted:
            return
        _session_noted.add(key)
    _session_log.log(level, message)


def _credential_pool_strategy():
    # Core's public strategy getter folds both unknown values and failed reads into fill_first.
    # Inspect the same config (including frozen runtime config) so those cases keep the live login.
    try:
        from agent.credential_pool import _load_config_safe
        from hermes_cli.config import FailedConfigRead
        config = _load_config_safe()
        if config is None or isinstance(config, FailedConfigRead):
            return 'unreadable'
        strategies = config.get('credential_pool_strategies', {})
        strategy = str(strategies.get(PLUGIN_ID) or 'fill_first').strip().lower()
    except Exception:
        return 'unreadable'
    if strategy in ('fill_first', 'round_robin', 'least_used', 'random'):
        return strategy
    return 'unknown'


def _live_session_login(scope, keys, messages, proposed):
    """Use the login of a unique live native for this profile and history before normal checkout."""
    now = time.monotonic()
    with _session_lock:
        matches = []
        for session in _session_pool:
            if session.busy or session.pool_scope != scope:
                continue
            n = len(session.consumed)
            if (keys[:n] == session.consumed and _session_expects(session.expect, messages[n:])
                    and now - session.last_used <= _session_idle_limit(session) and session.alive()):
                matches.append(session)
        return matches[0].pooled_login if len(matches) == 1 else proposed


def _physical_ram():
    """Physical memory in bytes, None when the platform does not say (sysconf on POSIX, GlobalMemoryStatusEx on Windows)."""
    try:
        if os.name == 'nt':
            import ctypes

            class Status(ctypes.Structure):
                _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong)] + [(name, ctypes.c_ulonglong) for name in (
                    'ullTotalPhys', 'ullAvailPhys', 'ullTotalPageFile', 'ullAvailPageFile', 'ullTotalVirtual', 'ullAvailVirtual', 'ullAvailExtendedVirtual')]
            status = Status(dwLength=ctypes.sizeof(Status))
            return status.ullTotalPhys if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else None
        ram = os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES')
        return ram if ram > 0 else None
    except (AttributeError, OSError, ValueError):
        return None


def _session_configured():
    configured = session_pool()
    return SESSION_POOL_DEFAULT if configured is None else configured


def _session_cap():
    """Sessions kept at once: min(session_pool, floor(RAM / 4 / SESSION_NATIVE_BYTES)); the setting alone when RAM is unknown."""
    configured, ram = _session_configured(), _physical_ram()
    return configured if ram is None else min(configured, ram // (4 * SESSION_NATIVE_BYTES))


def _message_key(message):
    role = message.get('role')
    if role == 'assistant':
        # The native carrier is replay-relevant: same visible text with other native blocks is another history.
        carriers = [d for d in message.get('reasoning_details') or [] if isinstance(d, dict) and d.get('type') == CARRIER]
        native = hashlib.sha256(json.dumps(carriers, sort_keys=True).encode('utf-8')).hexdigest() if carriers else None
        return json.dumps(['assistant', projection(message, for_comparison=True), native], sort_keys=True)
    if role == 'tool':
        return json.dumps(['tool', message.get('tool_call_id'), message.get('content'), message.get('is_error')], sort_keys=True)
    return json.dumps([role, message.get('content')], sort_keys=True)


# Set once native changed an image that SESSION_IMAGE_CHARS and _SIDE let through (a Claude Code update with other limits).
# Such a round ends the native and the next step starts cold; later images are replayed until this process restarts.
_native_changes_images = False


def _session_expects(expect, suffix):
    if not suffix:
        return False
    if expect == 'user':
        return all(m.get('role') == 'user' for m in suffix)
    if _native_changes_images and any(isinstance(m.get('content'), list) for m in suffix):
        return False
    return (len(suffix) == len(expect) and all(m.get('role') == 'tool' and _mcp_content(m) is not None for m in suffix)
            and {m.get('tool_call_id') for m in suffix} == expect)


def _json_key(value):
    """Exact JSON identity, as native's JSON sees it: true is not 1 (Python's True == 1), while 1 and 1.0 are one number.
    Native's numbers are doubles, so integers past 2**53 that round to the same double are one number too."""
    if isinstance(value, dict):
        return 'object', tuple(sorted((k, _json_key(v)) for k, v in value.items()))
    if isinstance(value, list):
        return 'array', tuple(_json_key(v) for v in value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return 'number', float(value)
        except OverflowError:
            return 'number', math.inf if value > 0 else -math.inf
    return type(value).__name__, value


def _utf16_len(text):
    return len(text) if text.isascii() else len(text.encode('utf-16-le', 'surrogatepass')) // 2


def _step_effort(body):
    """The effort a session step asks for, None when it names none."""
    return (json.loads(body).get('output_config') or {}).get('effort')


_EFFORT_RANK = {'low': 0, 'medium': 1, 'high': 2, 'xhigh': 3, 'max': 4}


def _effort_covers(native, step):
    """Whether a native launched at effort ``native`` may answer a step asking for ``step``: never less effort.

    Unknown levels only match themselves (identity already keeps named and unnamed apart)."""
    if native == step:
        return True
    return native in _EFFORT_RANK and step in _EFFORT_RANK and _EFFORT_RANK[native] >= _EFFORT_RANK[step]


def _ident_body(body):
    """``body`` as session reuse identity: a named effort counts only as being named.

    Claude Code writes its launch effort into its environment row near the top of the conversation (a per-message
    effort row, sticky for every later turn), so a kept-alive native thinks at its launch effort for life, and a
    native launched at another effort sends a different conversation prefix: a full cache rewrite. One conversation
    therefore keeps one native across effort changes, as long as that native's effort covers the step
    (``_effort_covers``); a step asking for more rebuilds it once, at the higher effort. Whether an effort is named
    at all still counts, and key order is kept (a schema's property order is part of the request)."""
    parsed = json.loads(body)
    out = parsed.get('output_config')
    if isinstance(out, dict) and out.get('effort'):
        parsed['output_config'] = {**out, 'effort': '*'}
    return json.dumps(parsed, separators=(',', ':'))


def _gen_fields(body):
    """Log-only: the generation settings in a session's body, which key reuse and can drop the message cache when they
    change (thinking, effort). Settings only, never message or tool content; a schema format shows as `json`."""
    parsed = json.loads(body)
    out = parsed.get('output_config') or {}
    thinking = parsed.get('thinking') or {}
    stop = parsed.get('stop_sequences')
    values = [('thinking', thinking.get('type')), ('effort', out.get('effort')), ('format', 'json' if out.get('format') else None),
              ('max_tokens', parsed.get('max_tokens')), ('temperature', parsed.get('temperature')), ('top_p', parsed.get('top_p')),
              ('stops', len(stop) if isinstance(stop, list) else None),
              ('ctx_edits', len((parsed.get('context_management') or {}).get('edits') or []) if 'context_management' in parsed else None)]
    return 'gen=' + ','.join(f'{k}:{"-" if v is None else v}' for k, v in values)


def _images(content):
    """The image blocks of a tool result's content, in order."""
    return [b for b in content if isinstance(b, dict) and b.get('type') == 'image'] if isinstance(content, list) else []


def _kept_as_sent(kept, sent):
    """Native's own copy of a tool result holds exactly the blocks a replay would send; only text may follow them."""
    def plain(blocks):
        return [{k: v for k, v in b.items() if k != 'cache_control'} if isinstance(b, dict) else b for b in blocks]
    return (isinstance(kept, list) and plain(kept[:len(sent)]) == plain(sent)
            and all(isinstance(b, dict) and b.get('type') == 'text' for b in kept[len(sent):]))


# Native keeps an MCP image byte for byte only up to a size; past it, it recompresses (Claude Code 2.1.355, measured with
# evals/directsdk_image_limits.py: 670,340 base64 characters kept, 799,356 not). Kept well below that.
SESSION_IMAGE_CHARS, SESSION_IMAGE_SIDE = 600_000, 1_990


def _image_side(media, data):
    """The longer side of a PNG or JPEG in pixels, None when the bytes are not that format."""
    raw = base64.b64decode(data, validate=True)
    if media == 'image/png' and raw[:8] == b'\x89PNG\r\n\x1a\n' and raw[12:16] == b'IHDR' and len(raw) >= 24:
        return max(int.from_bytes(raw[16:20], 'big'), int.from_bytes(raw[20:24], 'big'))
    if media == 'image/jpeg' and raw[:2] == b'\xff\xd8':
        at = 2
        while at + 9 <= len(raw) and raw[at] == 0xff:
            marker = raw[at + 1]
            if marker == 0xff:  # a fill byte
                at += 1
            elif 0xc0 <= marker <= 0xcf and marker not in (0xc4, 0xc8, 0xcc):
                return max(int.from_bytes(raw[at + 5:at + 7], 'big'), int.from_bytes(raw[at + 7:at + 9], 'big'))
            else:
                at += 2 + int.from_bytes(raw[at + 2:at + 4], 'big')
    return None


def _side(source):
    try:
        return _image_side(source.get('media_type'), source['data'])
    except ValueError:  # not base64
        return None


def _mcp_content(message):
    """A Hermes tool result as MCP reply blocks, None when native could not take it over its parked call.

    Text, and PNG or JPEG images small enough that native keeps them in its history as a replay would send them.
    Anything else (a larger image, a document, an error with an image, a malformed block) is replayed on a new native."""
    content = message.get('content')
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}]
    if not isinstance(content, list) or message.get('is_error'):
        return None
    try:
        blocks = content_blocks(content)
    except (RequestRejected, AttributeError, KeyError, TypeError, ValueError):
        return None
    out = []
    for block in blocks:
        source = block.get('source')
        if block.get('type') == 'text' and set(block) == {'type', 'text'} and isinstance(block['text'], str) and block['text']:
            if out and out[-1]['type'] == 'text':
                return None  # native may join them, a replay does not
            out.append({'type': 'text', 'text': block['text']})
        elif (block.get('type') == 'image' and set(block) == {'type', 'source'} and isinstance(source, dict) and source.get('type') == 'base64'
              and isinstance(source.get('data'), str) and len(source['data']) <= SESSION_IMAGE_CHARS
              and 0 < (_side(source) or 0) <= SESSION_IMAGE_SIDE):
            out.append({'type': 'image', 'data': source['data'], 'mimeType': source['media_type']})
        else:
            return None
    return out if _images(blocks) else None  # a list of text alone is replayed, as before


def _result_text(message):
    content = message['content']
    return content if isinstance(content, str) else ''.join(b['text'] for b in _mcp_content(message) if b['type'] == 'text')


def _session_oversize(message):
    """A Hermes tool result native would not keep verbatim if it arrived as an MCP reply (it measures UTF-16 units)."""
    content, limit = _result_text(message), SESSION_ERROR_SAFE if message.get('is_error') else SESSION_RESULT_SAFE
    return len(content) > limit or (2 * len(content) > limit and _utf16_len(content) > limit)


def _session_idle_limit(session):
    return SESSION_IDLE_SECONDS if session.expect == 'user' else max(SESSION_IDLE_SECONDS, SESSION_PARKED_IDLE_SECONDS)


def _ends_step(message):
    """Whether native's turn stops here for Hermes: it now calls its tools, or it was refused."""
    return message.get('stop_reason') in ('tool_use', 'refusal') or any(b.get('type') == 'tool_use' for b in message['content'])


def _native_text(content):
    if isinstance(content, str):
        return content
    return ''.join(b.get('text', '') for b in content or [] if isinstance(b, dict) and b.get('type') == 'text')


class NativeSession:
    def __init__(self, ident, first, login=None):
        self.ident, self.first, self.login = ident, first, login
        self.pool_scope = self.pooled_login = None
        self.effort = None  # the effort native was launched at, which it keeps for life (``_ident_body``)
        self.consumed, self.expect = [], None
        self.process = self.admission = self.root = self.pid = self.env = None
        self.manifest = []
        self.events = queue.Queue()
        self.lock = threading.Lock()  # stdin writes and the parked/results tables
        self.parked, self.results, self.claimed, self.calls = {}, {}, set(), []
        self.busy, self.last_used, self.killed = True, time.monotonic(), False
        self.owner = lambda: None
        self.request = None
        self.io_cancelled = threading.Event()

    def alive(self):
        # A native someone else collected (Hermes' Kanban dispatcher calls waitpid(-1, WNOHANG) every tick) reads as
        # exited here: Popen.poll() takes ECHILD as exit 0, so the checkout retires the session and the turn replays.
        if self.killed or self.process is None or not unreaped(self.process):
            return False
        if os.name != 'nt' and hasattr(os, 'waitid'):
            try:
                exited = os.waitid(os.P_PID, self.process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            except ChildProcessError:
                return False
            if exited is not None:
                kill_process_tree(self.process)
                return False
            return True
        return self.process.poll() is None

    def attach(self, request):
        with request.lock:
            if request.cancelled.is_set():
                raise RuntimeError('Claude request cancelled')
            self.request = request
            request.process, request.admission, request.env = self.process, self.admission, self.env

    @staticmethod
    def detach(request):
        with request.lock:
            request.process = request.admission = None

    def send(self, row):
        if row.get('type') == 'user':
            row = {**row, 'text_not_typed': True}
        with self.lock:
            self._write(row)

    def _write(self, row):
        request = self.request
        def cancel():
            self.io_cancelled.set()
            self.admission.abort()
            wait_out_refresh(self.env, lambda: unreaped(self.process))
            kill_process_tree(self.process)
        send_native(self.process, json.dumps(row, allow_nan=False) + '\n', self.admission.timeout, cancel,
                    lambda: self.io_cancelled.is_set() or (request is not None and request.process is self.process and request.cancelled.is_set()))

    def read(self):
        try:
            for line in self.process.stdout:
                event = json.loads(line)
                if event.get('type') == 'control_request' and event.get('request', {}).get('subtype') == 'mcp_message':
                    self._mcp(event['request_id'], event['request'].get('message') or {})
                elif event.get('type') != 'control_response':
                    self.events.put(event)
        except Exception as error:
            self.events.put(error)
        finally:
            if os.name != 'nt' and hasattr(os, 'waitid') and unreaped(self.process, block=True):
                kill_process_tree(self.process)
            self.process.wait()
            self.events.put(None)

    def _mcp(self, request_id, message):
        method = message.get('method')
        with self.lock:
            if method == 'tools/call':
                tool_id = self._tool_use_id(message.get('params') or {})
                self.claimed.add(tool_id)
                self.parked[tool_id] = (request_id, message.get('id'))
                self._answer(tool_id)
                return
            result = {}
            if method == 'initialize':
                result = {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'hermes', 'version': '1'}}
            elif method == 'tools/list':
                result = {'tools': [dict(tool, _meta={'anthropic/maxResultSizeChars': SESSION_RESULT_CHARS}) for tool in self.manifest]}
            self._reply(request_id, {'jsonrpc': '2.0', 'id': message['id'], 'result': result} if 'id' in message else {'jsonrpc': '2.0', 'result': {}})

    def _tool_use_id(self, params):
        """The step's tool_use a tools/call answers. Claude Code names it in _meta["claudecode/toolUseId"], its own key
        and absent from Anthropic's Agent SDK; without it, the first unclaimed call of the step with this tool name and
        exactly these arguments (identical calls are replayed instead: see unpaired). The first call can arrive before the
        step settles (read it from the relay's capture), later ones after the next step re-armed the relay."""
        tool_id = (params.get('_meta') or {}).get('claudecode/toolUseId')
        if tool_id:
            return tool_id
        blocks = (((self.admission.capture.message if self.admission is not None else None) or {}).get('content') or []) + self.calls
        key = _json_key(params.get('arguments') or {})
        return next((b.get('id') for b in blocks if isinstance(b, dict) and b.get('type') == 'tool_use' and b.get('id') not in self.claimed
                     and b.get('name') == PREFIX + str(params.get('name')) and _json_key(b.get('input') or {}) == key), None)

    def unpaired(self):
        """True when the parked calls include identical ones (same name and arguments). An RPC without
        claudecode/toolUseId may answer either, and native may dispatch them out of call order, so which result answers
        which is unknown. Earlier RPCs that carried the ID prove nothing about these, so this never trusts them."""
        with self.lock:
            keys = [(block.get('name'), _json_key(block.get('input') or {})) for block in self.calls]
            return len(set(keys)) < len(keys)

    def _reply(self, request_id, mcp_response):
        self._write({'type': 'control_response', 'response': {'subtype': 'success', 'request_id': request_id, 'response': {'mcp_response': mcp_response}}})

    def _answer(self, tool_id):
        if tool_id in self.parked and tool_id in self.results:
            request_id, rpc_id = self.parked.pop(tool_id)
            content, is_error = self.results.pop(tool_id)
            self._reply(request_id, {'jsonrpc': '2.0', 'id': rpc_id, 'result': {'content': content, 'isError': is_error}})

    def deliver(self, results):
        """Hermes' tool results, answered as native asks for each parked call (in native's order)."""
        with self.lock:
            self.results.update(results)
            for tool_id in results:
                self._answer(tool_id)

    def receive(self, request, timeout):
        deadline = time.monotonic() + timeout
        while True:
            if request.cancelled.is_set():
                raise RuntimeError('Claude request cancelled')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Claude request timed out')
            try:
                event = self.events.get(timeout=min(remaining, .2))
            except queue.Empty:
                continue
            if request.cancelled.is_set():
                raise RuntimeError('Claude request cancelled')
            if isinstance(event, Exception):
                raise RuntimeError('Invalid native stream-json output: ' + repr((getattr(event, 'doc', None) or str(event))[:300])) from event
            return event

    def kill(self, reason, why=None):
        with self.lock:
            if self.killed:
                return
            self.killed = True
        _session_log.info('session kill: session=%s reason=%s%s', self.ident[:8] + ':' + str(self.pid), reason, f' why={why}' if why else '')
        if self.process is not None and refresh_in_flight(self.env) and unreaped(self.process):
            # As Request.cancel: killed now, native would lose the login it is refreshing (#864). The relay closes at
            # once, the rest follows off this thread; _kill_draining waits for it when Hermes exits.
            _session_log.info('session kill: session=%s waits for Claude Code to save its refreshed login', self.ident[:8] + ':' + str(self.pid))
            self.admission.abort()
            try:
                threading.Thread(target=self._end, daemon=True, name='directsdk-refresh-settle').start()
                return
            except RuntimeError:
                pass  # the interpreter is exiting and starts no more threads: wait here
        self._end()

    def _end(self):
        if self.process is not None:
            wait_out_refresh(self.env, lambda: unreaped(self.process))
            kill_process_tree(self.process)
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if self.admission is not None:
            self.admission.close()
        if self.root is not None:
            shutil.rmtree(self.root, ignore_errors=True)


_KEY_PARTS = {'assistant': ('role', 'projection', 'carrier'), 'tool': ('role', 'call_id', 'content', 'is_error')}


# Keyed per process: the divergence log compares a row's two sides within one gateway, and an unkeyed
# hash of a short message ("yes") could be recovered from the log by guessing.
_LOG_HASH_KEY = os.urandom(32)


def _short_hash(text):
    return hmac.new(_LOG_HASH_KEY, text.encode('utf-8'), hashlib.sha256).hexdigest()[:12] if text is not None else '-'


def _divergence(consumed, keys, messages, expect, why):
    """Ids, counts and hashes for a diverged session (no message text): where the request left the
    consumed history and what kind of change it was. Keys hold only replayed fields, so metadata
    (stamps, ids Hermes adds) never diverges a session; every divergence is a change in those bytes."""
    n = len(consumed)
    if why == 'suffix':
        tail = messages[n:]
        ids = {m.get('tool_call_id') for m in tail if m.get('role') == 'tool'}
        want = 'user' if expect == 'user' else f'tools:{len(expect or ())}'
        got = ','.join(sorted({str(m.get('role')) for m in tail})) or 'none'
        matched = 0 if expect == 'user' else len(ids & set(expect or ()))
        # Tool results with list content (a screenshot, say): replayed unless ``_mcp_content`` can hand them over.
        nonstr = sum(1 for m in tail if m.get('role') == 'tool' and not isinstance(m.get('content'), str))
        return (f'why=suffix at={n} consumed={n} request={len(keys)} expect={want} got={got}:{len(tail)} '
                f'matched_ids={matched} hash=-/{_short_hash(keys[n] if n < len(keys) else None)} nonstr={nonstr}')
    i = next((j for j, (a, b) in enumerate(zip(consumed, keys)) if a != b), min(n, len(keys)))
    old, new = (consumed[i] if i < n else None), (keys[i] if i < len(keys) else None)
    if new is None:
        shape = 'truncated'
    elif keys[i + 1:n + 1] == consumed[i:n]:
        shape = 'insert'
    elif i < n - 1 and keys[i:n - 1] == consumed[i + 1:n]:
        shape = 'delete'
    elif keys[i + 1:n] == consumed[i + 1:n]:
        shape = 'replace-one'
    else:
        shape = 'other'
    differ = sum(a != b for a, b in zip(consumed, keys))
    role_old = role_new = parts = '-'
    common = '-'
    if old is not None and new is not None:
        a, b = json.loads(old), json.loads(new)
        role_old, role_new = a[0], b[0]
        names = _KEY_PARTS.get(a[0], ('role', 'content'))
        if a[0] != b[0] or len(a) != len(b):
            parts = 'role'
        else:
            parts = '+'.join(names[k] if k < len(names) else str(k) for k in range(len(a)) if a[k] != b[k]) or 'none'
        head = next((k for k, (x, y) in enumerate(zip(old, new)) if x != y), min(len(old), len(new)))
        tail_len = next((k for k, (x, y) in enumerate(zip(reversed(old), reversed(new))) if x != y), min(len(old), len(new)))
        common = f'{head}/{tail_len}'
    elif old is not None:
        role_old = json.loads(old)[0]
    return (f'why=prefix at={i} consumed={n} request={len(keys)} shape={shape} rows_differ={differ} '
            f'role={role_old}/{role_new} parts={parts} key_chars={len(old or "")}/{len(new or "")} '
            f'common_chars={common} hash={_short_hash(old)}/{_short_hash(new)}')


def _session_checkout(ident, keys, messages, first, login=None, effort=None):
    """The idle session whose consumed history prefixes this request and expects its suffix, marked busy.

    A session of the same conversation (same first answer) is retired when that conversation diverged
    or its launch configuration (CLI, auth, config dir) changed. One that differs only in model,
    system prompt, tools or generation fields is a fork, such as a review on another model: both stay,
    and the idle limit and pool LRU reclaim whichever goes unused."""
    now, stale, matches, how, oversize, diverged = time.monotonic(), [], [], 'cold', None, []
    _parity_handover.prev, _parity_handover.drop, retired = None, None, []  # the sessions this checkout retires for divergence
    with _session_lock:
        for session in list(_session_pool):
            if session.busy:
                continue
            n = len(session.consumed)
            if not session.alive() or now - session.last_used > _session_idle_limit(session):
                stale.append(session)
            elif session.ident == ident and keys[:n] == session.consumed and _session_expects(session.expect, messages[n:]):
                if _effort_covers(getattr(session, 'effort', None), effort):
                    matches.append(session)
                else:
                    # The step asks for more effort than this native was launched at: replay on one launched higher.
                    retired.append(session)
                    stale.append(session)
                    how = 'rebuild:effort'
            elif first is not None and session.first == first and (session.ident == ident or session.login != login):
                # This conversation diverged (compaction, edit, interrupt, changed prompt/tools/model).
                why = 'ident' if session.ident != ident else ('prefix' if keys[:n] != session.consumed else 'suffix')
                if why != 'ident':
                    diverged.append((session, list(session.consumed), session.expect, why))
                retired.append(session)
                stale.append(session)
                how = 'rebuild:' + why
        found = matches[0] if len(matches) == 1 else None
        suffix = messages[len(found.consumed):] if found is not None else []
        if found is not None and found.expect != 'user' and (any(_session_oversize(m) for m in suffix)
                                                           or sum(_utf16_len(_result_text(m)) for m in suffix) > SESSION_ROUND_SAFE):
            # Answered over MCP, native would rewrite this result (a stub, or a cut error): replay the history on a new native.
            stale.append(found)
            found, how, oversize = None, 'rebuild:oversize', found
        elif found is not None and found.expect != 'user' and found.unpaired():
            # Identical calls whose RPCs native may not send in call order: replay Hermes' results on a new native.
            stale.append(found)
            found, how = None, 'rebuild:unpaired'
        elif found is not None:
            found.busy, how = True, 'reused'
        elif matches:
            how = 'rebuild:ambiguous'  # never pick by pool order; replay instead
        for session in stale:
            _session_pool.remove(session)
    try:  # log only: the exact native this rebuild retires, when there is exactly one, hands over its last profile
        old = (oversize if how == 'rebuild:oversize' else stale[-1] if how == 'rebuild:unpaired'
               else retired[0] if how in ('rebuild:prefix', 'rebuild:suffix', 'rebuild:ident', 'rebuild:effort') and len(retired) == 1 else None)
        if old is not None and old.admission is not None and old.admission.parity:
            _parity_handover.prev = (old.pid, old.admission.parity)
        # The open-turn thinking the retired native's spawn dropped, so the rebuild drops the same (not log only).
        _parity_handover.drop = getattr(old, 'drop_turn', None) if old is not None else None
    except Exception:
        pass
    for session, consumed, expect, why in diverged:
        try:
            _session_log.info('session diverged: session=%s %s', session.ident[:8] + ':' + str(session.pid),
                              _divergence(consumed, keys, messages, expect, why))
        except Exception as error:  # a diagnostic must never fail a request
            _session_log.info('session diverged: session=%s why=%s diagnostic-failed=%s',
                              session.ident[:8] + ':' + str(session.pid), why, type(error).__name__)
    for session in stale:
        session.kill('tool-result-over-mcp-limit' if session is oversize else 'stale-or-diverged')
    return found, how


def _session_trim(room, cap):
    """Evict least-recently-used idle sessions until ``room`` more fit under ``cap`` (caller holds the lock)."""
    idle = sorted((s for s in _session_pool if not s.busy), key=lambda s: (s.expect != 'user', s.last_used))
    evict = idle[:max(0, len(_session_pool) + room - cap)]
    for s in evict:
        _session_pool.remove(s)
    return evict


def _session_admit(session):
    """Reserve a pool slot for a new busy session; False when every slot is busy."""
    global _session_reaper
    cap = _session_cap()
    with _session_lock:
        # Start the reaper before reserving anything: a failed start leaves no reservation and allows a retry.
        if _session_reaper is None:
            reaper = threading.Thread(target=_session_reap, daemon=True)
            try:
                reaper.start()
            except Exception as error:
                _session_log.warning('session reaper did not start (%s); this step runs per-call', error)
                return False
            _session_reaper = reaper
        evict = _session_trim(1, cap)
        admitted = len(_session_pool) < cap
        if admitted:
            _session_pool.append(session)
    for s in evict:
        s.kill('lru')
    return admitted


def _session_release(session, request):
    """Publish the settled session for reuse, unless its step was cancelled (then kill it). True when published.

    The owner is set before this runs, so a cancel() whose request flag lands after the check below still finds
    the session idle and owned in _session_cancel_owned (cancel flags requests first, then sweeps owned sessions)."""
    cap = _session_cap()
    with _session_lock:
        cancelled = request.cancelled.is_set()
        if cancelled:
            if session in _session_pool:
                _session_pool.remove(session)
            evict = [session]
        else:
            session.busy, session.last_used = False, time.monotonic()
            evict = _session_trim(0, cap)
    if not cancelled and session.root is not None:
        with suppress(OSError):
            os.utime(session.root)  # in use: another Hermes process must not sweep it (_sweep_dead_requests)
    for s in evict:
        s.kill('cancelled-during-handoff' if cancelled else 'lru')
    return not cancelled


def _session_cancel_owned(client):
    with _session_lock:
        owned = [s for s in _session_pool if not s.busy and s.owner() is client]
        for s in owned:
            _session_pool.remove(s)
    for s in owned:
        s.kill('cancelled-while-parked')


def _session_discard(session, reason='step-failed-or-poisoned', why=None):
    with _session_lock:
        if session in _session_pool:
            _session_pool.remove(session)
    session.kill(reason, why)


def _session_reap():
    while True:
        time.sleep(min(30, SESSION_IDLE_SECONDS / 2))
        now = time.monotonic()
        with _session_lock:
            stale = [s for s in _session_pool if not s.busy and (not s.alive() or now - s.last_used > _session_idle_limit(s))]
            for s in stale:
                _session_pool.remove(s)
        for s in stale:
            s.kill('idle-reaper')


@atexit.register
def _session_shutdown():
    with _session_lock:
        sessions = list(_session_pool)
        _session_pool.clear()
    for session in sessions:
        session.kill('exit')
