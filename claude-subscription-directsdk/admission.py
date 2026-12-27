"""Request-scoped native HTTP admission; credentials are forwarded, never persisted."""
import base64
import codecs
import copy
import errno
import gzip
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import selectors
import socket
import socketserver
import ssl
import sys
import threading
import time
from urllib.parse import unquote, urlsplit
import urllib.request


UNCACHEABLE = ('thinking', 'redacted_thinking')
# Anthropic's cache lookup checks at most this many positions back from a breakpoint, the breakpoint
# itself included, and allows this many breakpoints across tools, system and messages.
LOOKBACK = 20
MAX_BREAKPOINTS = 4
# Longest byte silence after the headers before the stream counts as dead. Anthropic documents no ping
# cadence ("any number of ping events"); this is native's own byte-level watchdog against api.anthropic.com
# (180 s, native 2.1.263-2.1.286). Behind this relay native widens its watchdog to 300 s, the same as Hermes'
# compression floor and stall detector, so a silent upstream surfaced as a stall instead of this error.
# Pings alone do not count while a text or a tool call must be flowing (Capture.must_flow): an answer stopped there
# on 27 December 2026 and Hermes waited its 900 s. On live answers the longest pause inside those parts was 0.5 s.
UPSTREAM_IDLE_SECONDS = 180
# Longest wait for the upstream to accept the connection and finish TLS. A cancel cannot interrupt this stage (the
# socket is not ours to close yet), and the request's own timeout can be half an hour.
CONNECT_SECONDS = 30
# Probe a quiet upstream socket so a dead path fails in ~30 s instead of waiting on TCP retransmits.
KEEPALIVE = (('TCP_KEEPIDLE', 15), ('TCP_KEEPALIVE', 15), ('TCP_KEEPINTVL', 5), ('TCP_KEEPCNT', 3))
GZIP_HOSTS = ('api.anthropic.com',)
STREAMING_HOSTS = ('api.anthropic.com',)
_gzip_latched = None
_GZIP_CA_ENV = ('SSL_CERT_FILE', 'SSL_CERT_DIR', 'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE', 'NODE_EXTRA_CA_CERTS')
# Claude Code 2.1.302's origin-400 test. JavaScript's `$` never matches before a trailing newline, hence `\Z`;
# _JS_TRIM is what String.prototype.trimEnd removes (str.rstrip() keeps U+FEFF, strips U+001C-001F and U+0085).
_GO_BAD_JSON = re.compile(r'^bad json: (?:invalid character |unexpected EOF\Z|unexpected end of JSON input\Z|EOF\Z)')
_JS_TRIM = ' \t\n\v\f\r\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'


def _gzip_eligible(gate, payload, headers):
    target = gate.upstream
    return (target.hostname in GZIP_HOSTS and target.port in (None, 443) and not gate.proxy
            and not any(name in os.environ for name in _GZIP_CA_ENV)
            and os.environ.get('CLAUDE_CODE_GZIP_REQUEST_BODIES', '').lower() not in ('0', 'false', 'no', 'off')
            and len(payload) >= 4096 and _gzip_latched is None and 'Content-Encoding' not in headers)


def _rejection_kind(response, body):
    if response.status not in (400, 403, 415):
        return None
    if not (response.getheader('request-id') or '').startswith('req_') and response.getheader('cf-ray') is None:
        return 'non_anthropic_rejection'
    if response.status == 415:
        return 'unsupported_encoding'
    if response.status != 400:
        return None
    text = body[:8192].decode('utf-8', errors='replace')
    try:
        value = json.loads(text)
    except ValueError:
        return 'invalid_json_at_origin' if _GO_BAD_JSON.match(text.rstrip(_JS_TRIM)) else None
    if not isinstance(value, dict):
        return None
    error = value.get('error')
    if isinstance(error, dict):
        details, message = error.get('details'), error.get('message')
        if (isinstance(details, dict) and details.get('error_code') == 'request_body_encoding_unsupported') \
                or (isinstance(message, str) and message.startswith('Unsupported Content-Encoding')):
            return 'unsupported_encoding'
        # The message prefix counts only in a full Anthropic error envelope; the bad_json string is matched untrimmed.
        if value.get('type') == 'error' and isinstance(error.get('type'), str) and isinstance(message, str) \
                and message.startswith(('The request body is not valid JSON',
                                        'Failed to parse request: could not parse request body as JSON')):
            return 'invalid_json_at_origin'
    elif value.get('reason') == 'bad_json' and isinstance(error, str) and _GO_BAD_JSON.match(error):
        return 'invalid_json_at_origin'
    return None


def rejected_window_reset(response):
    """Epoch seconds a used-up plan window reopens, from the 429 that rejected it; None for any other answer.

    Every answer carries the window's reset, so only a rejected window makes it this 429's reset: a throttle
    while the window is open must not bench the route for hours.
    """
    if response.status != 429 or (response.getheader('anthropic-ratelimit-unified-status') or '').strip() != 'rejected':
        return None
    try:
        reset = float(response.getheader('anthropic-ratelimit-unified-reset') or '')
    except ValueError:
        return None
    return round(reset) if math.isfinite(reset) and reset > 0 else None


PLAN_WINDOW_HEADERS = ('anthropic-ratelimit-unified-status', 'anthropic-ratelimit-unified-representative-claim',
                       'anthropic-ratelimit-unified-reset')


def rejected_window_headers(response):
    """The plan-window headers of a 429 that rejected a used-up window, else None: what Hermes reads (its
    ``record_plan_window``) to move a pooled login on the first limit answer instead of retrying the spent one."""
    if rejected_window_reset(response) is None:
        return None
    return {name: response.getheader(name) for name in PLAN_WINDOW_HEADERS if response.getheader(name)}


class UpstreamIdle(OSError):
    """The upstream sent headers, then nothing (or only pings in the middle of an answer) for UPSTREAM_IDLE_SECONDS."""


# A plain OSError names no failure by its class: an unreachable network raises one with only an errno
# (#549). Winsock reports its own codes, so both spellings count.
_NETWORK_ERRNOS = {code: name for name in ('ENETUNREACH', 'ENETDOWN', 'EHOSTUNREACH', 'EHOSTDOWN', 'ENETRESET')
                   for code in (getattr(errno, name, None), getattr(errno, 'WSA' + name, None)) if code is not None}


def failure_label(exc):
    """The relay's failure label: the exception class, plus the errno name for a plain network OSError."""
    name = type(exc).__name__
    if type(exc) is OSError and exc.errno in _NETWORK_ERRNOS:
        return f'{name}.{_NETWORK_ERRNOS[exc.errno]}'
    return name


def keepalive(sock):
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        return
    for name, value in KEEPALIVE:
        if hasattr(socket, name):
            try:
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
            except OSError:
                pass  # Not every platform accepts every knob (older Windows, macOS spellings).


class QueriedTurnMismatch(ValueError):
    """The native request could not be reconciled with Hermes' tool results."""


# Winsock: shutdown() does not wake a recv blocked in another thread; closesocket() cancels pending calls.
# Without it close() waits for a hung upstream (the single-threaded relay is stuck in getresponse()).
# socket.close() is not enough: http.client holds makefile() refs, so it never reaches closesocket().
_CANCEL_BY_CLOSE = os.name == 'nt'


def _plain(block):
    return {k: v for k, v in block.items() if k != 'cache_control'} if isinstance(block, dict) else block


def _plain_tree(value):
    """``value`` without any ``cache_control``, nested ones included."""
    if isinstance(value, dict):
        return {k: _plain_tree(v) for k, v in value.items() if k != 'cache_control'}
    return [_plain_tree(v) for v in value] if isinstance(value, list) else value


def _breakpoints(value):
    """Every ``cache_control`` in ``value``: nested ones (tool_result content) and a top-level one included."""
    count, pending = 0, [value]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            count += 'cache_control' in node
            pending += (v for k, v in node.items() if k != 'cache_control')
        elif isinstance(node, list):
            pending += node
    return count


def _drop_context(content, count):
    """Drop native's leading context, retaining at most one of its cache markers."""
    mark = next((b['cache_control'] for b in content[:count] if 'cache_control' in b), None)
    del content[:count]
    if mark is not None:
        content[0].setdefault('cache_control', mark)


def _frame_first(messages, queried, memory=None):
    """Drop native's prepended account context and memory from Hermes' turn (#77, #195).

    Only drop plain text before one exact occurrence of the queried frame. A marker on
    dropped context moves onto the frame with setdefault, never multiplying. Per-call
    mode changes only the opening request. A live session replays that opening as native
    built it: remember its leading count and plain-content digest, then repeat the drop
    only on an identical replay. Keep the existing ``permutation`` memory key for that count.

    A restarted process prepends context to its newest user frame (#84). Discover it once
    and drop it at the remembered position on every request, leaving previous turns intact.
    Returns whether the turn changed."""
    if any(m.get('role') == 'assistant' for m in messages):
        if isinstance(memory, dict) and 'permutation' in memory:
            first = next((m for m in messages if m.get('role') == 'user'), {})
            content = first.get('content')
            if not isinstance(content, list):
                return False
            digest = hashlib.sha256(json.dumps([_plain(b) for b in content], sort_keys=True).encode()).hexdigest()
            if digest != memory['sha256']:
                return False
            k, _ = memory['permutation']
            _drop_context(content, k)
            return True
        if isinstance(memory, dict):
            if 'context' not in memory:
                memory['context'] = None  # Discover once, before later tool frames can match.
                index = next((i for i in reversed(range(len(messages)))
                              if messages[i].get('role') == 'user'), None)
                content = messages[index].get('content') if index is not None else None
                if isinstance(content, list) and queried and len(content) > len(queried):
                    want = [_plain(b) for b in queried]
                    starts = [k for k in range(len(content) - len(queried) + 1)
                              if [_plain(b) for b in content[k:k + len(queried)]] == want]
                    if len(starts) == 1 and starts[0] > 0:
                        leading = content[:starts[0]]
                        if all(isinstance(b, dict) and b.get('type') == 'text'
                               and set(b) <= {'type', 'text'} for b in leading):
                            memory['context'] = {'index': index, 'blocks': copy.deepcopy(leading)}
            context = memory['context']
            if isinstance(context, dict):
                index, leading = context['index'], context['blocks']
                if index >= len(messages):
                    return False
                message = messages[index]
                content = message.get('content')
                if (message.get('role') != 'user' or not isinstance(content, list)
                        or len(content) <= len(leading)
                        or [_plain(b) for b in content[:len(leading)]] != leading):
                    return False
                _drop_context(content, len(leading))
                return True
        return False
    first = next((m for m in messages if m.get('role') == 'user'), {})
    content = first.get('content')
    if not isinstance(content, list) or not queried or len(content) <= len(queried):
        return False
    want = [_plain(b) for b in queried]
    starts = [k for k in range(len(content) - len(queried) + 1)
              if [_plain(b) for b in content[k:k + len(queried)]] == want]
    if len(starts) != 1 or starts[0] == 0:
        return False
    k = starts[0]
    if not all(isinstance(b, dict) and b.get('type') == 'text' and set(b) <= {'type', 'text', 'cache_control'}
               for b in content[:k]):
        return False
    if isinstance(memory, dict):
        memory.update(permutation=(k, len(queried)),
                      sha256=hashlib.sha256(json.dumps([_plain(b) for b in content], sort_keys=True).encode()).hexdigest())
    _drop_context(content, k)
    return True


# The only system text the relay moves: native's date line, exactly as its opening request ends the environment
# message (bare on 2.1.299, wrapped in a system-reminder on 2.1.292 and 2.1.319). Any other trailing text stays put,
# since moving text that varies per request into the environment message would change the prefix from message 1 on
# every request.
_DATE_LINE = re.compile(r"(?:<system-reminder>\n)?Today's date is (\d{4}-\d{2}-\d{2})\.(?:\n</system-reminder>)?")
_ENV_DATE = re.compile(_DATE_LINE.pattern + r'\Z')
_LIVE_DATE = re.compile(r"The date has changed\. Today's date is now (\d{4}-\d{2}-\d{2})\.")
_SENT_HISTORIES = 4  # per DateMemory: chats that open alike, and branches of one chat


class DateMemory:
    """What the conversations that open alike last sent upstream: per history the date in its environment message, a
    short digest of each row (date rows left out), and the later date rows with the number of rows before them."""

    def __init__(self):
        self.lock = threading.Lock()
        self.sent = []  # (front line, rows, dates), the last used one at the end


def _date_text(row, *, last=False):
    content = row['content']
    if isinstance(content, str):
        return content, None
    block = content[-1 if last else 0] if content else {}
    return block.get('text', '') if block.get('type') == 'text' else '', block


def _row_key(row, text=None):
    """Eight bytes naming a row by what it says: the forms a live native and a replay use for the same text (a string or
    one text block, also inside a tool result, with or without `is_error: false`) and cache marks make no difference."""
    def listed(content):
        return [{'type': 'text', 'text': content}] if isinstance(content, str) else content
    blocks = [_unmarked(b) for b in listed(row['content'])]
    blocks = [{**{k: v for k, v in b.items() if k != 'is_error' or v},
               'content': [_unmarked(c) if isinstance(c, dict) else c for c in listed(b.get('content')) or ()]}
              if b.get('type') == 'tool_result' else b for b in blocks]
    if text is not None:
        blocks[-1] = {'type': 'text', 'text': text}
    return hashlib.sha256(json.dumps([row['role'], blocks], ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                          .encode('utf-8', 'surrogatepass')).digest()[:8]


def _common_rows(a, b):
    n = min(len(a), len(b)) // 8
    return next((i for i in range(n) if a[8 * i:8 * i + 8] != b[8 * i:8 * i + 8]), n)


def _replay_dates(messages, memory):
    """Keep a day change where it happened, as a live native does: it leaves the environment's date and adds a row behind
    the newest user row. A new native brings only the new date, which in the environment message would change the
    prefix from message 1 on and rewrite the whole chat. So as far as this history repeats the one sent last, its
    dates are repeated too, and a date that differs from the newest of them is added behind the newest user row.
    Runs after reminder cleanup, so the rows are those that go upstream. Returns whether the messages changed, and what
    to remember once they were sent (``remember_dates``)."""
    env = next((row for row in messages if row['role'] == 'system'), None)
    env_text, env_block = _date_text(env, last=True) if env is not None else ('', None)
    front = _ENV_DATE.search(env_text)
    if not front or front.start() == 0:
        return False, None  # no environment message, or a date alone
    rows, announced, marks = [], [], []
    for row in messages:
        if row['role'] == 'system' and row is not env and rows and (rows[-1]['role'] == 'user' or rows[-1] is env):
            line, block = _date_text(row)
            day = _DATE_LINE.fullmatch(line) or _LIVE_DATE.match(line)
            if day and len(line) <= 512:
                alone = block is None or len(row['content']) == 1
                marks.append((rows[-1]['content'], (block or {}).get('cache_control', row.get('cache_control') if alone else None)))
                announced.append((len(rows), day[1], line, block is None))
                if alone:
                    continue
                row = {**row, 'content': row['content'][1:]}
        rows.append(row)
    keys = b''.join(_row_key(row, env_text[:front.start()].rstrip() if row is env else None) for row in rows)
    opened = next((i for i, row in enumerate(rows) if row['role'] == 'assistant'), None)
    base, repeated, best = None, 0, (-1, 0)
    if opened is not None:  # a conversation that opens takes native's layout, whatever opened alike before it
        with memory.lock:
            for sent in memory.sent:
                # First the request sent last, asked again; then a history this one continues, the same as an earlier
                # one, one it left at some row (an edit): a job that opens and answers alike every day continues
                # today's opening, not yesterday's run.
                n, size = _common_rows(sent[1], keys), len(sent[1]) // 8
                rank = ((3 if sent is memory.sent[-1] else 1) if n == size == len(rows) else 2 if n == size else 0, n)
                if rank >= best and (n > opened or n == size):
                    base, repeated, best = sent, n, rank
    if base is None:
        return False, (None, (front[0], keys, announced))
    line, dates = base[0], [date for date in base[2] if date[0] <= repeated]
    first = _DATE_LINE.fullmatch(line)[1]
    # A live native's own rows stay where it put them, unless that day is already said there; what a new native brings
    # has no place yet.
    known = [date[:2] for date in dates]
    for date in announced:
        if date[:2] in known:
            known.remove(date[:2])
        elif _LIVE_DATE.match(date[2]) and date[1] != next((d[1] for d in reversed(dates) if d[0] <= date[0]), first):
            dates = sorted(dates + [date], key=lambda d: d[0])
    _, day, text, scalar = announced[-1] if announced else (0, front[1], front[0], isinstance(env['content'], str))
    if day != (dates[-1][1] if dates else first):
        newest = max(i for i, row in enumerate(rows) if row['role'] == 'user')
        dates = [date for date in dates if date[0] <= newest + 1] + [(newest + 1, day, text, scalar)]
    if line == front[0] and (dates == announced or not dates and day == first):
        return False, (base if repeated == len(base[1]) // 8 else None, (line, keys, announced))
    updated = env_text[:front.start()] + line
    if env_block is None:
        env['content'] = updated
    else:
        env_block['text'] = updated
    for blocks, mark in marks:
        if mark is not None and isinstance(blocks, list) and blocks and isinstance(blocks[-1], dict):
            blocks[-1].setdefault('cache_control', mark)
    messages.clear()
    for i, row in enumerate(rows, 1):
        messages.append(row)
        messages += [{'role': 'system', 'content': text if scalar else [{'type': 'text', 'text': text}]}
                     for at, _, text, scalar in dates if at == i]
    return True, (base if repeated == len(base[1]) // 8 else None, (line, keys, dates))


def remember_dates(gate):
    """The request is on its way: from now on its dates are part of the history. A history that only grew replaces its
    earlier record; one that left it (an edit, a branch, another chat) gets a record of its own."""
    staged, gate.staged_dates = getattr(gate, 'staged_dates', None), None
    if staged:
        memory, (base, record) = staged
        with memory.lock:
            memory.sent = [sent for sent in memory.sent if sent is not base and sent[1] != record[1]][1 - _SENT_HISTORIES:] + [record]


def stable_request_context(payload, queried, *, session=False):
    """Keep native's per-request context in the prefix later requests replay.

    Native splits today's date out of the environment into a trailing system message
    and prepends reminders to the newest user frame. Neither position recurs when
    signed thinking is replayed (#40), and new user turns lose their cache prefix (#36).
    Append that date line (no other trailing text) after two newlines to the first system
    message, keeping a string a string; drop only plain text before the whole queried frame,
    found exactly once, on later user turns, which native already omits from tool-result steps. Removed cache markers move with setdefault, never multiply.
    Session relays relocate only the date, including its replayed system row inside
    later history: their launch reminders belong to #84's remembered context
    dropping, not per-call stripping. If the session environment
    already contains a date (including yesterday's on rollover), leave native's date
    layout alone rather than append a second date and change its kept-alive prefix.
    A chat's date memory is applied in ``pin_message_breakpoint``, once launch reminders are gone.
    Assistant text/thinking, tool-result-only turns, opening-turn reminders and
    top-level system/tools are never touched.
    An already-stable or unexpectedly shaped payload forwards unchanged."""
    try:
        body = json.loads(payload)
        messages = body['messages']
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            return payload
        for message in messages:
            content = message['content']
            if message.get('role') not in ('system', 'user', 'assistant') or not isinstance(content, (str, list)):
                return payload
            if isinstance(content, list) and any(not isinstance(b, dict) or not isinstance(b.get('type'), str)
                    or (b['type'] == 'text' and not isinstance(b.get('text'), str)) for b in content):
                return payload
        if queried is not None and (not isinstance(queried, list) or any(not isinstance(b, dict) for b in queried)):
            return payload
        changed = False
        env = next((m for m in messages[:-1] if m.get('role') == 'system'), None)
        dates = []
        candidates = enumerate(messages) if session else enumerate(messages[-1:], len(messages) - 1)
        for index, message in candidates:
            content = message.get('content')
            if message is env or message.get('role') != 'system':
                continue
            tail = {'type': 'text', 'text': content} if isinstance(content, str) else (
                content[0] if isinstance(content, list) and content else {})
            if tail.get('type') == 'text' and _DATE_LINE.fullmatch(tail.get('text', '')):
                # A date alone moves with its message; a date leading a per-step reminder (native 2.1.311 on
                # Fable, #243) moves alone and leaves the reminder where it was.
                dates.append((index, message, tail, isinstance(content, str) or len(content) == 1))
        if env is not None and len(dates) == 1:
            index, last, tail, whole = dates[0]
            original, line = env['content'], '\n\n' + tail['text']
            target = {'type': 'text', 'text': original} if isinstance(original, str) else (original[-1] if original else {})
            if target.get('type') == 'text' and not target['text'].endswith(tail['text']) \
                    and not (session and _DATE_LINE.search(target['text'])):
                if isinstance(original, str):
                    env['content'] = original + line
                else:
                    target['text'] += line
                if whole:
                    mark = tail.get('cache_control', last.get('cache_control'))
                    messages.pop(index)
                else:
                    mark = tail.get('cache_control')
                    del last['content'][0]
                previous = messages[index - 1]['content'] if index else []
                if mark is not None and isinstance(previous, list) and previous:
                    previous[-1].setdefault('cache_control', mark)
                changed = True
        newest = next((m for m in reversed(messages) if m.get('role') == 'user'), {})
        blocks = newest.get('content')
        if not session and queried and any(b.get('type') != 'tool_result' for b in queried) and isinstance(blocks, list) \
                and any(m.get('role') == 'assistant' for m in messages):
            frame = [_plain(b) for b in queried]
            hits = [i for i in range(len(blocks) - len(frame) + 1) if [_plain(b) for b in blocks[i:i + len(frame)]] == frame]
            k = hits[0] if len(hits) == 1 else None
            if k and all(b.get('type') == 'text' and set(b) <= {'type', 'text', 'cache_control'} for b in blocks[:k]):
                mark = next((b['cache_control'] for b in blocks[:k] if 'cache_control' in b), None)
                del blocks[:k]
                if mark is not None:
                    blocks[0].setdefault('cache_control', mark)
                changed = True
        return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8') if changed else payload
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return payload


def _opens_turn(message):
    """A user message carrying anything but tool results: a new turn, or a /steer row after them."""
    content = message.get('content')
    return message.get('role') == 'user' and (isinstance(content, str) or any(
        not isinstance(b, dict) or b.get('type') != 'tool_result' for b in content or []))


def _keep_turn_mark(body, messages, last, target):
    """Keep a breakpoint where the open turn's thinking starts, so the next turn still reads it (#122).

    Once a user message carries more than tool results (the next turn, or a /steer row), the
    entries written after the open turn's first thinking block stop matching; #122's captures
    read back only the newest entry written before it, by the turn's first call or by the call
    whose answer first thought. Anthropic's lookup walks back at most LOOKBACK positions from a
    breakpoint, so after a longer loop the recurring breakpoint cannot reach that entry and the
    read falls back to tools and system: the whole conversation is written again. Out of that
    reach, the block carries a mark of its own, which reads the entry an earlier request of the
    turn wrote there (as its recurring breakpoint) and keeps it alive through the loop.

    The open turn starts at the latest user message with more than tool results before the last
    assistant message; the mark goes on the last cacheable block of the user message right
    before the turn's first assistant message with thinking. Distance is counted per block,
    without the API's merging of tool_use and tool_result runs, so an error only marks early.
    The mark takes the TTL of the next mark after it, so native's order of TTLs holds. It is
    added only while the request stays within MAX_BREAKPOINTS, counting every marker in the body
    (a host marker restoration carried into tool_result content takes a slot too); at the limit
    (2.1.287+ marks two message blocks) a native mark between it and the marked recurring
    breakpoint moves there instead, and otherwise nothing changes. Returns whether a mark was placed."""
    opening = max((i for i in range(last) if _opens_turn(messages[i])), default=None)
    if opening is None:
        return False
    thought = next((i for i in range(opening + 1, last + 1) if messages[i].get('role') == 'assistant'
                    and isinstance(messages[i].get('content'), list)
                    and any(isinstance(b, dict) and b.get('type') in UNCACHEABLE for b in messages[i]['content'])), None)
    if thought is None:
        return False
    frame = next((i for i in range(thought - 1, opening, -1) if messages[i].get('role') == 'user'), opening)
    content = messages[frame].get('content')
    if not isinstance(content, list):
        return False
    j = next((k for k in reversed(range(len(content)))
              if isinstance(content[k], dict) and content[k].get('type') not in UNCACHEABLE), None)
    if j is None or 'cache_control' in content[j] or (frame, j) >= target[:2]:
        return False
    span = sum(len(m['content']) if isinstance(m.get('content'), list) else 1 for m in messages[frame:target[0]])
    if span - j + target[1] + 1 <= LOOKBACK:
        return False  # The recurring breakpoint's own lookback still reaches it.
    marks = [(i, k, b) for i, m in enumerate(messages) if isinstance(m.get('content'), list)
             for k, b in enumerate(m['content']) if isinstance(b, dict) and 'cache_control' in b]
    later = [(i, k, b) for i, k, b in marks if (frame, j) < (i, k)]
    if not later:
        return False
    if _breakpoints(body) < MAX_BREAKPOINTS:
        content[j]['cache_control'] = copy.deepcopy(later[0][2]['cache_control'])
        return True
    spare = next((b for i, k, b in later if (i, k) < target[:2]), None)
    if spare is None or 'cache_control' not in target[2]:
        return False
    content[j]['cache_control'] = spare.pop('cache_control')
    return True


def pin_message_breakpoint(payload, queried, memory=None, *, gate=None):
    """Keep the recurring message ``cache_control`` on content the next request replays unchanged.

    Native attaches per-request context (today's date, the account-email reminder, whatever a
    later CLI adds) to the turn it answers and puts the message breakpoint on or after it. The
    next request replays that turn without it, so the cached prefix never recurs and every
    tool round re-writes the whole history (issue #14, second cause).

    What does recur is known without reading native's text: everything through the last
    assistant message, plus the leading blocks of the newest turn that equal the frame Hermes
    queried. The first block native added or changed ends that span. When that block is a
    tool_result (parallel calls, native's reminder on the last result), a breakpoint on the
    unchanged results before it measured no cache hit even though they replay byte-identical
    (#33, cause unknown), so the span ends at the preceding assistant message.
    Claude Code 2.1.287+ marks two message blocks from the second request on: the last
    tool_use of the turn and its trailing per-request ``role: system`` message (#33). That
    message never recurs, so its entry is never read and each round is written twice. Marks
    after the span are therefore folded into one on its last block; a native mark inside the
    span recurs and stays. After a tool loop longer than the cache lookback, one more mark
    keeps the open turn's start readable for the next turn (``_keep_turn_mark``, #122).
    The count grows by at most that one mark and only within Anthropic's four across tools,
    system and messages; system and tools marks are never touched, and a moved or added
    marker keeps native's own order of TTLs.
    The breakpoint never moves later; content changes only where ``_frame_first`` drops
    native's prepended context. Any payload that does not parse forwards as is."""
    if not queried:
        return payload
    try:
        body = json.loads(payload)
        messages = body['messages']
        reordered = _frame_first(messages, queried, memory)
        dated, date_memory = False, getattr(gate, 'date_memory', None)
        if date_memory is not None:
            gate.staged_dates = None
            try:
                history = date_memory()
                dated, record = _replay_dates(messages, history)
                gate.staged_dates = (history, record) if record else None
            except Exception:  # dates must never fail a request: forward it as if there were no memory
                return pin_message_breakpoint(payload, queried, memory)
        blocks = [(i, j, b) for i, m in enumerate(messages) if isinstance(m.get('content'), list)
                  for j, b in enumerate(m['content'])]
        marked = [(i, j, b) for i, j, b in blocks if isinstance(b, dict) and 'cache_control' in b]
        if not marked and not reordered and not dated:
            return payload
        last = max((i for i, m in enumerate(messages) if m.get('role') == 'assistant'), default=-1)
        stable = [(i, j, b) for i, j, b in blocks if i <= last]
        newest = messages[last + 1] if last + 1 < len(messages) else {}
        if newest.get('role') == 'user' and isinstance(newest.get('content'), list):
            prefix = []
            for j, (sent, host) in enumerate(zip(newest['content'], queried)):
                if _plain(sent) != _plain(host):
                    break
                prefix.append((last + 1, j, sent))
            rest = newest['content'][len(prefix):]
            if not (rest and isinstance(rest[0], dict) and rest[0].get('type') == 'tool_result'):
                stable += prefix
        target = next(((i, j, b) for i, j, b in reversed(stable)
                       if isinstance(b, dict) and b.get('type') not in UNCACHEABLE), None)
        after = [b for i, j, b in marked if target is not None and (target[0], target[1]) < (i, j)]
        folded = target is not None and bool(after)
        if folded:
            moved = [b.pop('cache_control') for b in after][0]
            target[2].setdefault('cache_control', moved)
        turn = target is not None and _keep_turn_mark(body, messages, last, target)
        if not (reordered or folded or turn or dated):
            return payload
        return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return payload


def drop_message_breakpoints(payload):
    """Remove native's message ``cache_control`` marks from a tool-less one-shot.

    Hermes' auxiliary calls (compression summaries, titles) send one user turn and no tools, and
    nothing replays that turn: each summary carries a different transcript and, for LCM-style
    summarizers, a per-call nonce. Native still marks the turn for its 1-hour cache, so every such
    call paid a cache write (2x input) that no later request read. Message marks go; system and
    tools marks stay, so a stable system prompt is still cached across calls. Content never
    changes, and a payload that does not parse forwards as is."""
    try:
        body = json.loads(payload)
        dropped = False
        for message in body['messages']:
            content = message.get('content')
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.pop('cache_control', None) is not None:
                        dropped = True
        if not dropped:
            return payload
        return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    except (ValueError, TypeError, KeyError, AttributeError):
        return payload


def stream_tool_input(payload):
    """Ask the API to stream every tool's arguments as the model writes them (``eager_input_streaming``).

    Native turns fine-grained tool streaming on only for a first-party base URL, so behind this relay its
    tools go out without the flag and the API holds a large argument (a whole file in one ``write_file``)
    until it is complete. Hermes' stall detector then sees minutes of silence and cancels a healthy call.
    A value native already set wins, and a payload with no tools or that does not parse forwards as is."""
    try:
        body = json.loads(payload)
        tools = [t for t in body.get('tools') or () if isinstance(t, dict) and 'eager_input_streaming' not in t]
        if not tools:
            return payload
        for tool in tools:
            tool['eager_input_streaming'] = True
        return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    except (ValueError, TypeError, AttributeError):
        return payload


def restore_queried_turn(payload, queried, memory=None, *, row=None, parsed=None):
    """Restore a uniquely anchored tool-result frame without dropping protected content.

    Only trailing bare text is removable. Split/joined text runs are equivalent
    for matching, but never across media, metadata or cache directives. Restore
    the host's original representation and retain unambiguously mapped markers.
    The frame is the newest user row, or message ``row`` of an already ``parsed`` body (``restore_spawn_row``).
    With a session's ``memory``, the native's first request records the row it cleaned (see
    ``restore_spawn_row``). A re-issued first request at that index restores as any newest row does (anything past
    Hermes' frame there is native's own addition) and records the row again as sent this time.
    """
    first = isinstance(memory, dict) and row is None and 'spawn_row' not in memory
    if first:
        memory['spawn_row'] = None  # only the native's first request records its row
    kept = memory.get('spawn_row') if isinstance(memory, dict) and row is None else None
    if not isinstance(queried, list) or not queried:
        return payload
    strict = any(isinstance(block, dict) and block.get('type') == 'tool_result' for block in queried)
    # An ordinary user-only frame is outside restoration scope, byte for byte.
    if not strict:
        return payload

    def unmatched():
        raise QueriedTurnMismatch('Native request does not uniquely match Hermes tool results')

    def bare_text(block):
        return (isinstance(block, dict) and set(block) == {'type', 'text'}
                and block['type'] == 'text' and isinstance(block['text'], str))

    def restore_content(sent, host):
        # Scalar/list equivalence is allowed only for text with no metadata or markers.
        if isinstance(host, str) or isinstance(sent, str):
            def text(value):
                if isinstance(value, str):
                    return value
                if isinstance(value, list) and all(bare_text(b) for b in value):
                    return ''.join(b['text'] for b in value)
                return None
            left, right = text(sent), text(host)
            if left is None or right is None or not left.startswith(right):
                return unmatched()
            return copy.deepcopy(host)
        if isinstance(sent, list) and isinstance(host, list):
            return restore_sequence(sent, host)
        if sent != host:
            return unmatched()
        return copy.deepcopy(host)

    def restore_block(sent, host):
        if not isinstance(sent, dict) or not isinstance(host, dict):
            return unmatched()
        restored = copy.deepcopy(host)
        if host.get('type') == 'tool_result':
            left_error, right_error = sent.get('is_error', False), host.get('is_error', False)
            # Missing means false; numeric 0 is not a protocol boolean.
            if type(left_error) is not bool or type(right_error) is not bool or left_error != right_error:
                return unmatched()
            ignored = {'content', 'is_error', 'cache_control'}
            if {k: v for k, v in sent.items() if k not in ignored} != {k: v for k, v in host.items() if k not in ignored}:
                return unmatched()
            if ('content' in sent) != ('content' in host):
                return unmatched()
            if 'content' in host:
                restored['content'] = restore_content(sent['content'], host['content'])
        elif _plain(sent) != _plain(host):
            return unmatched()
        if 'cache_control' in sent:
            if 'cache_control' in host and sent['cache_control'] != host['cache_control']:
                return unmatched()
            restored['cache_control'] = copy.deepcopy(sent['cache_control'])
        return restored

    def restore_sequence(sent, host):
        restored = []
        i = j = 0
        while i < len(host):
            if j >= len(sent):
                return unmatched()
            if bare_text(host[i]) and bare_text(sent[j]):
                host_end, sent_end = i + 1, j + 1
                while host_end < len(host) and bare_text(host[host_end]):
                    host_end += 1
                while sent_end < len(sent) and bare_text(sent[sent_end]):
                    sent_end += 1
                original = ''.join(b['text'] for b in host[i:host_end])
                actual = ''.join(b['text'] for b in sent[j:sent_end])
                # Extensions before a protected host block are insertions, not suffixes.
                if not (actual.startswith(original) if host_end == len(host) else actual == original):
                    return unmatched()
                restored.extend(copy.deepcopy(host[i:host_end]))
                i, j = host_end, sent_end
            else:
                restored.append(restore_block(sent[j], host[i]))
                i += 1
                j += 1
        if any(not bare_text(b) for b in sent[j:]):
            return unmatched()
        return restored

    try:
        body = json.loads(payload) if parsed is None else parsed
        messages = body['messages']
        last_assistant = max((i for i, m in enumerate(messages) if m.get('role') == 'assistant'), default=-1)
        index = last_assistant + 1 if row is None else row
        newest = messages[index] if index < len(messages) else {}
        native = newest.get('content') if newest.get('role') == 'user' else None
        if not isinstance(native, list):
            return unmatched()

        result_ids = [block.get('tool_use_id') for block in queried
                      if isinstance(block, dict) and block.get('type') == 'tool_result']
        if any(not isinstance(result_id, str) or not result_id for result_id in result_ids) or len(set(result_ids)) != len(result_ids):
            return unmatched()

        native_ids = [b.get('tool_use_id') for b in native if isinstance(b, dict) and b.get('type') == 'tool_result']
        # Unique ordered result IDs anchor the complete frame; no substring search or
        # reminder-pattern stripping can accidentally choose another host span.
        if result_ids != native_ids:
            return unmatched()
        restored = restore_sequence(native, queried)
        if (first or (kept and kept['index'] == index)) and native != restored:
            try:
                digest, chars = _sent_digest(native)
            except (ValueError, RecursionError):
                digest = None  # a row the digest cannot take: record nothing new
            if digest is not None:
                # Hermes' frame by reference (released when the relay closes) and a digest of native's row.
                memory['spawn_row'] = {'index': index, 'frame': queried, 'sent': digest, 'chars': chars, 'missed': None}
                if memory.get('spawn_row_closed'):
                    memory['spawn_row'] = None  # the relay closed meanwhile: keep nothing
        if native == restored:
            return payload
        newest['content'] = restored
        return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    except QueriedTurnMismatch:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return unmatched()


def _sent_digest(content):
    """sha256 and length of a row's content as sent, cache_control aside, over its ASCII-escaped JSON (any text,
    a lone surrogate included, encodes), the same form at spawn and on later requests."""
    plain = json.dumps(_plain_tree(content), sort_keys=True)
    return hashlib.sha256(plain.encode('ascii')).hexdigest(), len(plain)


def restore_spawn_row(payload, memory):
    """Session mode, its own pass after ``restore_queried_turn``: clean the tool-result row a native was spawned at.

    A native whose first query answers a replayed tool-result row appends its context (the account reminder on a
    subscription login) inside that row and keeps it, so once the row is no longer the newest it went upstream
    with it while a successor replays it without. The first request recorded the row's index, Hermes' frame and a
    digest of the row exactly as native sent it (cache_control aside), which pins both the frame and native's
    addition. This pass cleans only that row, and only while it still equals that sent row, to the first request's
    content. Anything else, and any failure here, returns its input unchanged; ``kept['missed']`` says why
    (index:chars now/at spawn:why, log only). Nothing here touches ``unrestored`` or any other decision input."""
    kept = memory.get('spawn_row') if isinstance(memory, dict) else None
    if not kept:
        return payload
    try:
        i = kept['index']
        kept['missed'] = f'{i}:-/{kept["chars"]}:error'
        body = json.loads(payload)
        messages = body['messages']
        if i == max((k for k, m in enumerate(messages) if m.get('role') == 'assistant'), default=-1) + 1:
            kept['missed'] = None
            return payload  # the newest row again (a re-issued first request): restore_queried_turn decided it
        row = messages[i] if i < len(messages) else None
        content = row.get('content') if isinstance(row, dict) and row.get('role') == 'user' else None
        if not isinstance(content, list):
            kept['missed'] = f'{i}:-/{kept["chars"]}:shape'
            return payload
        digest, chars = _sent_digest(content)
        if digest != kept['sent']:
            kept['missed'] = f'{i}:{chars}/{kept["chars"]}:differs'
            return payload
        kept['missed'] = f'{i}:{chars}/{kept["chars"]}:unmatched'
        cleaned = restore_queried_turn(payload, kept['frame'], row=i, parsed=body)
        kept['missed'] = None
        return cleaned
    except Exception:
        return payload


_ROLE_CODES = {'user': 'u', 'assistant': 'a', 'system': 's'}
# Keyed row digests for the parity log: a per-process key that never leaves memory, and only indexes and block kinds
# are ever logged, never a digest or any text.
_ROW_KEY = secrets.token_bytes(32)
_BLOCK_KINDS = frozenset(('text', 'thinking', 'redacted_thinking', 'tool_use', 'tool_result', 'image', 'document'))


def _unmarked(block):
    """A block without its cache mark, and a tool_result's nested blocks without theirs: marks move between requests
    and are not row bytes. Only those protocol positions; a ``cache_control`` key inside tool input is data and stays.
    Those blocks' own keys are sorted (protocol fields: native writes a live tool_result as ``tool_use_id, type,
    content``, a replay as ``type, tool_use_id, content``); key order inside data such as tool input is kept."""
    if not isinstance(block, dict):
        return block
    out = {k: block[k] for k in sorted(block) if k != 'cache_control'}
    if block.get('type') == 'tool_result' and isinstance(block.get('content'), list):
        out['content'] = [_sorted_source({k: b[k] for k in sorted(b) if k != 'cache_control'}) if isinstance(b, dict) else b
                          for b in block['content']]
    return _sorted_source(out)


def _sorted_source(block):
    """An image's or document's ``source`` holds protocol fields too: their order is no change either."""
    if block.get('type') in ('image', 'document') and isinstance(block.get('source'), dict):
        block['source'] = {k: block['source'][k] for k in sorted(block['source'])}
    return block


def _block_kind(block):
    if isinstance(block, str):
        return 'str'
    kind = block.get('type') if isinstance(block, dict) else None
    return kind if isinstance(kind, str) and kind in _BLOCK_KINDS else '?'


def row_digests(messages):
    """Per message row, per block: (kind, keyed digest of the block without marks). Same-length edits that
    ``row_profile`` cannot see change the digest. A block's own keys are sorted (``_unmarked``): native writes a live tool_result as
    ``tool_use_id, type, content`` and a replay as ``type, tool_use_id, content``, which the API reads as the same
    prefix (synthetic capture 2026-11-24: the rebuild read the full cache); unsorted, every live tool result looked
    changed (eva 11-24: each such ``byte_diff`` was the retired native's first live tool result)."""
    rows = []
    for message in messages:
        content = message.get('content')
        blocks = content if isinstance(content, list) else [content]
        rows.append(tuple((_block_kind(b), hmac.new(_ROW_KEY, json.dumps(_unmarked(b), ensure_ascii=False,
                    separators=(',', ':')).encode('utf-8', 'surrogatepass'), hashlib.sha256).digest()[:8])
                    for b in blocks))
    return rows


# Request fields outside ``messages`` that decide whether a cached message prefix can be read: a change to any of them
# means no earlier entry matches, so the boundary mark is skipped.
_IDENTITY_FIELDS = ('model', 'system', 'tools', 'tool_choice', 'thinking', 'output_config', 'context_management')


def _has_image(content):
    for b in content if isinstance(content, list) else ():
        if isinstance(b, dict) and (b.get('type') == 'image' or (b.get('type') == 'tool_result' and _has_image(b.get('content')))):
            return True
    return False


def request_identity(body):
    """A keyed digest of a request's cache-relevant fields outside ``messages``, marks removed (system blocks' and
    tools' own ``cache_control``; a key of that name inside a tool schema is data and stays)."""
    out = {}
    for field in _IDENTITY_FIELDS:
        value = body.get(field)
        if field in ('system', 'tools') and isinstance(value, list):
            value = [{k: v for k, v in b.items() if k != 'cache_control'} if isinstance(b, dict) else b for b in value]
        out[field] = value
    # Adding or removing images anywhere in the prompt invalidates the cached message prefix (Anthropic's prompt-caching
    # docs), so whether any image is present is part of the identity.
    out['images'] = any(_has_image(m.get('content')) for m in body.get('messages') or [] if isinstance(m, dict))
    return hmac.new(_ROW_KEY, json.dumps(out, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                    .encode('utf-8', 'surrogatepass'), hashlib.sha256).digest()[:8]


def _byte_diff(new, old):
    """The first row of ``old`` whose bytes ``new`` changed or lacks (trailing per-request system rows excluded), as
    log fields; None when every row is byte-identical, or when either profile has no digests."""
    if len(new) < 3 or len(old) < 3:
        return None
    (rows, stable, digests), (before, kept, earlier) = new[:3], old[:3]
    i = next((k for k in range(kept) if k >= stable or digests[k] != earlier[k] or rows[k][0] != before[k][0]), None)
    if i is None:
        return None
    a = earlier[i]
    b = digests[i] if i < stable else ()
    k = next((j for j in range(max(len(a), len(b))) if j >= len(a) or j >= len(b) or a[j] != b[j]), None)
    if k is None:  # the blocks are identical: only the role changed
        k, kind_a, kind_b = '-', '-', '-'
    else:
        kind_a = a[k][0] if k < len(a) else '-'
        kind_b = b[k][0] if k < len(b) else '-'
    role_a, role_b = before[i][0], (rows[i][0] if i < stable else '-')
    role = role_a if role_a == role_b else f'{role_a}/{role_b}'
    return i, f'byte_role={role} byte_block={k} byte_kinds={kind_a}/{kind_b}'


def _payload_chars(block):
    """Characters of a block's text-like payloads: text, thinking and its signature, nested tool_result text, base64
    data, and a tool_use input's serialized length."""
    if isinstance(block, str):
        return len(block)
    if not isinstance(block, dict):
        return 0
    n = sum(len(block[k]) for k in ('text', 'thinking', 'signature', 'data') if isinstance(block.get(k), str))
    if block.get('type') == 'tool_use':
        n += len(json.dumps(block.get('input'), separators=(',', ':'), ensure_ascii=False))
    source = block.get('source')
    if isinstance(source, dict) and isinstance(source.get('data'), str):
        n += len(source['data'])
    inner = block.get('content')
    if isinstance(inner, (str, list)):
        n += sum(_payload_chars(b) for b in ([inner] if isinstance(inner, str) else inner))
    return n


def row_profile(messages):
    """Per message row: (role code, block count, text-like characters); and how many rows come before the
    trailing per-request ``role: system`` rows, which the next request never repeats."""
    rows = []
    for message in messages:
        content = message.get('content')
        blocks = content if isinstance(content, list) else [content]
        rows.append((_ROLE_CODES.get(message.get('role'), '?'), len(blocks), sum(_payload_chars(b) for b in blocks)))
    stable = len(rows)
    while stable and rows[stable - 1][0] == 's':
        stable -= 1
    return rows, stable


def _parity_diff(new, old):
    """The first row of ``old`` that ``new`` changed or lacks, both without trailing per-request system rows, and
    its fields (``old/new``; a missing row reads ``-``); None when every row of ``old`` is unchanged."""
    rows, stable, before, kept = new[0], new[1], old[0], old[1]
    i = next((k for k in range(kept) if k >= stable or rows[k] != before[k]), None)
    if i is None:
        return None
    a, b = before[i], (rows[i] if i < stable else ('-', '-', '-'))
    role = a[0] if a[0] == b[0] else f'{a[0]}/{b[0]}'
    return i, f'role={role} blocks={a[1]}/{b[1]} chars={a[2]}/{b[2]}'


def mark_retired_prefix(gate, payload):
    """Session mode, a rebuilt native's first request: one more cache mark where the retired native's last request ended.

    That request's cache entry ends there, but a rebuild's request carries more rows after it and its only message
    mark is at its end; the API looks back only about 20 blocks from a mark, so a long tail rewrites the whole
    conversation even when every earlier row is unchanged (live probe 2026-11-23: a 31-block tail read 0, the same
    request with this mark read the old entry). Marks only when the parity hand-over (``gate.parity_prev``) shows
    every row of the retired native's last request unchanged here, the request has rows after them, that row's last
    block has no mark, and fewer than 4 marks are present. Reads the hand-over without consuming it (``observe_parity``
    does), changes nothing else, and any failure forwards the payload as is."""
    handed = getattr(gate, 'parity_prev', None)
    if handed is None or not isinstance(getattr(gate, 'first_turn', None), dict):
        return payload
    try:
        body = json.loads(payload)
        messages = body['messages']
        profile = row_profile(messages)
        old = handed[1]
        kept = old[1]
        if kept < 1 or kept >= profile[1] or _parity_diff(profile, old) is not None or _breakpoints(body) >= 4:
            return payload
        content = messages[kept - 1].get('content')
        if not isinstance(content, list) or not content or not isinstance(content[-1], dict) \
                or 'cache_control' in content[-1]:
            return payload
        mark = _donor_mark(body, kept - 1, len(content) - 1)
        if mark is None:
            return payload
        # Only the tier travels: a system mark's `scope` (global) has no meaning on a message block.
        content[-1]['cache_control'] = {k: mark[k] for k in ('type', 'ttl') if k in mark}
        return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    except Exception:
        return payload


def mark_last_equal_row(gate, payload):
    """Session mode with ``rebuild_boundary_mark`` on (default off), a rebuilt native's first request: one more cache
    mark at the end of the last row before the first row that differs from the retired native's last request.

    The retired native's requests wrote cache entries ending at each of their last rows, from its spawn row on. When
    a rebuild's replay changes an earlier row or lacks a native-only row (native's mid-conversation ``role: system``
    row a replay never carries), session.17's mark is refused and the request's only message mark sits at its end;
    the API looks back about 20 blocks from a mark, so a change further back rewrites the whole conversation
    (eva 11-24: 382k at 05:48Z, 325k and 375k at 08:40Z and 08:47Z). A mark at the last equal row ``b`` lets the API
    find an entry ending within about 20 blocks before ``b``. Requires the hand-over (``gate.parity_prev``) with keyed
    row digests and the request identity (model, system, tools, tool_choice, thinking, output_config,
    context_management, whether any image is present) equal to this request's; every row ``0..b`` equal in role and per-block digests; ``b`` a
    user or assistant row with list content; fewer than 4 marks. The mark goes on row ``b``'s last block that can
    carry one (thinking and redacted_thinking cannot), walking back within the row; a block already marked there
    means nothing is added. When no row differs, ``b`` is the retired request's last row (session.17's place, now
    also checked byte for byte). The TTL comes from the next mark, nested tool_result marks included
    (``_donor_mark_nested``). Reads the hand-over without
    consuming it; sets ``gate.boundary_note`` for the parity line; any failure forwards the payload as is."""
    handed = getattr(gate, 'parity_prev', None)
    if handed is None or not isinstance(getattr(gate, 'first_turn', None), dict):
        return payload
    gate.boundary_note = ' boundary=-:error'
    try:
        old = handed[1]
        if len(old) < 4:
            gate.boundary_note = ' boundary=-:no_digests'
            return payload
        body = json.loads(payload)
        messages = body['messages']
        rows, stable = row_profile(messages)
        digests = row_digests(messages)
        if request_identity(body) != old[3]:
            gate.boundary_note = ' boundary=-:identity'
            return payload
        if _breakpoints(body) >= 4:
            gate.boundary_note = ' boundary=-:marks'
            return payload
        before, kept, earlier = old[0], old[1], old[2]
        k = next((i for i in range(min(kept, stable)) if rows[i][0] != before[i][0] or digests[i] != earlier[i]), None)
        if k is None:
            if kept >= stable:
                gate.boundary_note = ' boundary=-:no_tail'
                return payload
            k = kept
        b = k - 1
        if b < 0:
            gate.boundary_note = ' boundary=-:row0'
            return payload
        message = messages[b]
        content = message.get('content')
        if message.get('role') not in ('user', 'assistant') or not isinstance(content, list):
            gate.boundary_note = f' boundary=-:row{b}'
            return payload
        j = len(content) - 1
        while j >= 0 and isinstance(content[j], dict) and content[j].get('type') in ('thinking', 'redacted_thinking') \
                and 'cache_control' not in content[j]:
            j -= 1
        if j < 0 or not isinstance(content[j], dict):
            gate.boundary_note = f' boundary=-:block{b}'
            return payload
        if 'cache_control' in content[j]:
            gate.boundary_note = f' boundary={b}.{j}:present'
            return payload
        mark = _donor_mark_nested(body, b, j)
        if mark is None:
            gate.boundary_note = ' boundary=-:donor'
            return payload
        # Only the tier travels: a system mark's `scope` (global) has no meaning on a message block.
        content[j]['cache_control'] = {key: mark[key] for key in ('type', 'ttl') if key in mark}
        out = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        gate.boundary_note = f' boundary={b}.{j}'
        return out
    except Exception:
        return payload


def _donor_mark_nested(body, row, block):
    """``_donor_mark`` with marks nested in a tool_result's content counted at their place (before the block's own),
    for session.21's boundary mark: a nested 1h mark after the boundary must not be passed over for a later 5m one."""
    marks = []
    for tool in body.get('tools') or []:
        if isinstance(tool, dict):
            marks.append(((-2, 0, 1, 0), tool.get('cache_control')))
    system = body.get('system')
    for k, b in enumerate(system if isinstance(system, list) else []):
        if isinstance(b, dict):
            marks.append(((-1, k, 1, 0), b.get('cache_control')))
    for r, message in enumerate(body.get('messages') or []):
        content = message.get('content') if isinstance(message, dict) else None
        for k, b in enumerate(content if isinstance(content, list) else []):
            if not isinstance(b, dict):
                continue
            inner = b.get('content') if b.get('type') == 'tool_result' else None
            for n, x in enumerate(inner if isinstance(inner, list) else []):
                if isinstance(x, dict):
                    marks.append(((r, k, 0, n), x.get('cache_control')))
            marks.append(((r, k, 1, 0), b.get('cache_control')))
    marks = [(at, m) for at, m in marks if isinstance(m, dict) and m.get('type') == 'ephemeral']
    after = [m for at, m in marks if at > (row, block, 1, 0)]
    before = [m for at, m in marks if at < (row, block, 1, 0)]
    return after[0] if after else (before[-1] if before else None)


def _donor_mark(body, row, block):
    """The cache mark the new one copies: the next genuine mark after (row, block) in API order (tools, system,
    messages), else the one before it, so TTLs stay non-increasing (the API rejects a 1h mark after a 5m one). Only
    protocol positions count (a tool's own, system blocks, message content blocks), never a field inside a schema."""
    marks = []
    for tool in body.get('tools') or []:
        if isinstance(tool, dict):
            marks.append(((-2, 0), tool.get('cache_control')))
    system = body.get('system')
    for k, b in enumerate(system if isinstance(system, list) else []):
        if isinstance(b, dict):
            marks.append(((-1, k), b.get('cache_control')))
    for r, message in enumerate(body.get('messages') or []):
        content = message.get('content') if isinstance(message, dict) else None
        for k, b in enumerate(content if isinstance(content, list) else []):
            if isinstance(b, dict):
                marks.append(((r, k), b.get('cache_control')))
    marks = [(at, m) for at, m in marks if isinstance(m, dict) and m.get('type') == 'ephemeral']
    after = [m for at, m in marks if at > (row, block)]
    before = [m for at, m in marks if at < (row, block)]
    return after[0] if after else (before[-1] if before else None)


_SELF_NOTES = 3  # byte-only self notes per native: the first may be routine, so a few, not one


def _byte_field(byte):
    """` byte_diff=<row> byte_role= byte_block= byte_kinds=`, `none`, or `-` when no digests were available."""
    if byte is False:
        return ' byte_diff=-'
    if byte is None:
        return ' byte_diff=none'
    return f' byte_diff={byte[0]} {byte[1]}'


def _row_kinds(profile, row):
    """A row's block kinds with counts in first-seen order (`thinking1.text1.tool_use3`), `-` when absent or unknown."""
    if len(profile) < 3 or row >= profile[1]:
        return '-'
    counts = {}
    for kind, _ in profile[2][row]:
        counts[kind] = counts.get(kind, 0) + 1
    return '.'.join(f'{k}{n}' for k, n in counts.items()) or '-'


def _row_fields(new, old, row):
    """` row_kinds=<old>/<new> row_chars=<old>/<new>` for the first differing row, `` when every row matches."""
    if row is None:
        return ''
    chars = lambda p: str(p[0][row][2]) if row < p[1] else '-'
    return f' row_kinds={_row_kinds(old, row)}/{_row_kinds(new, row)} row_chars={chars(old)}/{chars(new)}'


def remember_sent(gate):
    """Log only: once a request has gone upstream (``conn.request`` returned), record its profile as its conversation's
    latest for a later cold spawn's ``cold_prev=`` line; a request that never left (connection refused) is not recorded.
    A cancel landing after the send still records it (it went upstream); a closed relay has no callback."""
    remember, profile = getattr(gate, 'remember', None), getattr(gate, 'parity', None)
    if remember is None or not profile:
        return
    try:
        remember(profile)
    except Exception:
        pass


def observe_parity(gate, payload):
    """Session mode, log only: profile the rows of each forwarded request (lengths, counts and role codes, never
    text) and queue notes for the session thread, which logs them at step end; nothing is logged here. Notes once
    per native when a row an earlier request sent has changed, and on a rebuilt native's first request where its
    rows first differ from the retired native's last request; and on a cold native's first request, where its rows
    first differ from the last request this process sent for the same conversation (``gate.cold_prev``; it never adds
    a cache mark), with that row's block kinds and characters on both sides (``row_kinds=``, ``row_chars=``). Any
    failure skips the note."""
    if not isinstance(getattr(gate, 'first_turn', None), dict):
        return
    try:
        handed, gate.parity_prev = gate.parity_prev, None  # consumed by the first attempt, whatever happens next
        cold, gate.cold_prev = getattr(gate, 'cold_prev', None), None
        body = json.loads(payload)
        messages = body['messages']
        profile = row_profile(messages)
        try:
            profile = profile + (row_digests(messages),)
            profile = profile + (request_identity(body),)
        except Exception:
            pass  # counts only (the byte fields read `-`), or no identity (no boundary mark)
        previous, gate.parity = gate.parity, profile
        if gate.cancelled:
            gate.parity = None  # closed meanwhile: keep nothing
            return
        notes = []
        if handed is not None:
            pid, old = handed
            diff = _parity_diff(profile, old)
            byte = _byte_diff(profile, old) if len(profile) > 2 and len(old) > 2 else False
            notes.append(f'prev={pid} first_diff=' + (f'{diff[0]} {diff[1]}' if diff else 'none role=- blocks=- chars=-')
                         + f' rows={profile[1]}/{old[1]}' + _byte_field(byte) + getattr(gate, 'boundary_note', ''))
        if cold is not None:
            pid, old = cold
            diff = _parity_diff(profile, old)
            byte = _byte_diff(profile, old) if len(profile) > 2 and len(old) > 2 else False
            row = byte[0] if byte else (diff[0] if diff else None)
            notes.append(f'cold_prev={pid} first_diff=' + (f'{diff[0]} {diff[1]}' if diff else 'none role=- blocks=- chars=-')
                         + f' rows={profile[1]}/{old[1]}' + _byte_field(byte) + _row_fields(profile, old, row))
        if previous is not None:
            counts = _parity_diff(profile, previous)
            byte = _byte_diff(profile, previous) if len(profile) > 2 and len(previous) > 2 else False
            if counts and not gate.parity_logged:
                # Once per native. A count change and an earlier same-length edit can arrive together: the byte field
                # names the earliest changed row.
                gate.parity_logged = True
                notes.append(f'self_diff row={counts[0]} {counts[1]} rows={profile[1]}' + _byte_field(byte))
            elif byte and (counts is None or byte[0] < counts[0]) and getattr(gate, 'parity_self_left', _SELF_NOTES) > 0:
                # A same-length change the counts cannot see, alone or before a later count change; a few per native,
                # since the first may be routine.
                gate.parity_self_left = getattr(gate, 'parity_self_left', _SELF_NOTES) - 1
                notes.append(f'self_bytes rows={profile[1]}' + _byte_field(byte))
        gate.parity_notes = gate.parity_notes + notes
    except Exception:
        pass


_COLD_NOTES = 2  # a native's first requests always get a cold note; then the first that opens a user turn


def _is_user_turn(message):
    """A user row that carries more than tool results: it opens a new user turn."""
    if message.get('role') != 'user':
        return False
    content = message.get('content')
    blocks = content if isinstance(content, list) else [content]
    return any(not (isinstance(b, dict) and b.get('type') == 'tool_result') for b in blocks)


def _thinking_blocks(messages):
    count = 0
    for message in messages:
        content = message.get('content') if message.get('role') == 'assistant' else None
        for block in content if isinstance(content, list) else ():
            if isinstance(block, dict) and block.get('type') in ('thinking', 'redacted_thinking'):
                count += 1
    return count


_WIRE_WORDS = frozenset({'5m', '1h', 'adaptive', 'enabled', 'disabled', 'summarized', 'omitted', 'updates'})


def _word(value):
    """A known wire enum (a TTL, a thinking type or display) as logged; anything else logs as `?`."""
    return value if value in _WIRE_WORDS else '?'


def _cold_note(body):
    """Log fields of one forwarded request: cache marks (row.block:ttl), system block lengths, the thinking setting, and thinking blocks in the open turn, the turn it closed and the whole history. Counts,
    positions and keyed digests only, never text."""
    messages = body.get('messages') or []
    marks = []
    for i, block in enumerate(body.get('system') or []):
        if isinstance(block, dict) and isinstance(block.get('cache_control'), dict):
            marks.append(f"s{i}:{_word(block['cache_control'].get('ttl', '5m'))}")
    for i, message in enumerate(messages):
        content = message.get('content')
        for j, block in enumerate(content if isinstance(content, list) else ()):
            if isinstance(block, dict) and isinstance(block.get('cache_control'), dict):
                marks.append(f"m{i}.{j}:{_word(block['cache_control'].get('ttl', '5m'))}")
    system, digests = [], []
    for block in body.get('system') or []:
        raw = json.dumps(_unmarked(block) if isinstance(block, dict) else block, ensure_ascii=False,
                         separators=(',', ':')).encode('utf-8', 'surrogatepass')
        system.append(str(len(raw)))
        digests.append(hmac.new(_ROW_KEY, raw, hashlib.sha256).digest()[:8])
    turns = [i for i, m in enumerate(messages) if _is_user_turn(m)]
    last = turns[-1] if turns else -1
    stable = len(messages)
    while stable and messages[stable - 1].get('role') == 'system':
        stable -= 1  # trailing per-request system rows (native's reminders) follow the turn's own row
    opens = 'user' if stable and last == stable - 1 else 'tool'
    closed = messages[turns[-2] + 1:last] if opens == 'user' and len(turns) > 1 else []
    thinking = body.get('thinking') if isinstance(body.get('thinking'), dict) else {}
    return (opens, digests, f"opens={opens} rows={len(messages)} think={_word(thinking['type']) if 'type' in thinking else '-'}:{_word(thinking['display']) if 'display' in thinking else '-'}"
            f" marks={','.join(marks) or '-'} sys={','.join(system) or '-'}"
            f" open_think={_thinking_blocks(messages[last + 1:])} closed_think={_thinking_blocks(closed)}"
            f" hist_think={_thinking_blocks(messages)}")


def observe_cold(gate, payload):
    """Session mode, log only: queue a cold note for a native's first two requests and for the first later request
    that opens a new user turn, where a second large cache write after a mid-turn spawn lands. Any failure skips it."""
    if not isinstance(getattr(gate, 'first_turn', None), dict):
        return
    try:
        if getattr(gate, 'cold_turn_logged', False) and getattr(gate, 'cold_seen', 0) >= _COLD_NOTES:
            return  # every note this native gets is taken: no more hashing or parsing
        # A request repeated byte for byte (native's retry after an auth refresh, say) is not a new request.
        sent = hashlib.sha256(payload).digest()
        if sent == getattr(gate, 'cold_last', None):
            return
        gate.cold_last = sent
        gate.cold_seen = getattr(gate, 'cold_seen', 0) + 1
        n = gate.cold_seen
        if n > _COLD_NOTES and getattr(gate, 'cold_turn_logged', False):
            return
        opens, digests, note = _cold_note(json.loads(payload))
        previous, gate.cold_system = getattr(gate, 'cold_system', None), digests
        if n > _COLD_NOTES and opens != 'user':
            return
        if n > 1 and opens == 'user':
            gate.cold_turn_logged = True
        # Which system blocks changed since this native's previous request (indexes only; the digests stay in memory).
        changed = '-' if previous is None else ','.join(str(i) for i in range(max(len(digests), len(previous)))
                                                        if i >= len(digests) or i >= len(previous) or digests[i] != previous[i]) or 'none'
        gate.cold_notes = getattr(gate, 'cold_notes', []) + [f'n={n} {note} sys_changed={changed}']
    except Exception:
        pass


class Capture:
    def __init__(self):
        self.message = None
        self.complete = False
        self.pending = ''
        self.decoder = codecs.getincrementaldecoder('utf-8')()
        self.arguments = {}
        self.unparsed = []
        self.lenient_tool_input = False
        # (id, native name, raw arguments) of each call whose streamed arguments did not parse.
        self.unparsed_calls = []
        # The error Anthropic sent inside a 200 stream: its headers were out before the fault (overload, limit).
        self.error = {}
        self.unstreamed = False
        self.events = 0  # all but pings
        self.part = None  # the newest content block's type

    def must_flow(self):
        """Whether the answer is where events follow each other closely: in or right after a text or a tool call.

        Not before the first part, nor while Claude thinks."""
        return self.part in ('text', 'tool_use')

    def feed(self, chunk):
        self.pending += self.decoder.decode(chunk)
        while match := re.search(r'\r?\n\r?\n', self.pending):
            frame, self.pending = self.pending[:match.start()], self.pending[match.end():]
            data = '\n'.join(line[5:].lstrip(' ') for line in frame.split('\n') if line.startswith('data:'))
            if data:
                self.event(json.loads(data))

    def event(self, event):
        self.events += event['type'] != 'ping'
        handler = {
            'message_start': self._start,
            'content_block_start': self._block_start,
            'content_block_delta': self._block_delta,
            'content_block_stop': self._block_stop,
            'message_delta': self._delta,
            'message_stop': self._stop,
            'error': self._error,
        }.get(event['type'])
        if handler:
            handler(event)

    def _start(self, event):
        self.message = copy.deepcopy(event['message'])

    def _block_start(self, event):
        self.message['content'].append(copy.deepcopy(event['content_block']))
        self.part = event['content_block'].get('type')

    def _block_delta(self, event):
        delta = event['delta']
        block = self.message['content'][event['index']]
        field = {'text_delta':'text', 'thinking_delta':'thinking', 'signature_delta':'signature'}.get(delta['type'])
        if field:
            block[field] = block.get(field, '') + delta[field]
        elif delta['type'] == 'input_json_delta':
            index = event['index']
            self.arguments[index] = self.arguments.get(index, '') + delta['partial_json']
        elif delta['type'] == 'citations_delta':
            block.setdefault('citations', []).append(copy.deepcopy(delta['citation']))

    def _block_stop(self, event):
        index = event['index']
        if index in self.arguments:
            # A no-argument tool call streams one input_json_delta with an empty partial_json.
            raw = self.arguments.pop(index)
            try:
                try:
                    parsed = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError:
                    # Raw tabs or newlines inside strings can occur in complete calls (#538). Keep the
                    # call for delivery, but don't publish a session whose history needed lenient parsing.
                    parsed = json.loads(raw, strict=False)
                    self.lenient_tool_input = True
                self.message['content'][index]['input'] = parsed
            except ValueError:
                # Streamed tool input is not validated (``eager_input_streaming``): a reply cut at max_tokens ends
                # mid-argument, and the API can stream invalid JSON. Dropped from native's turn at message_stop; the
                # client hands it to Hermes with finish ``length``, so it is never run.
                block = self.message['content'][index]
                self.unparsed.append(index)
                self.unparsed_calls.append((block.get('id'), block.get('name'), raw))

    def _delta(self, event):
        self.message.update(event.get('delta', {}))
        self.message['usage'].update(event.get('usage', {}))

    def _error(self, event):
        if isinstance(event.get('error'), dict):
            self.error = event['error']

    def whole(self, body):
        """An unstreamed answer: how native asks again when a stream broke before its first byte."""
        try:
            message = json.loads(body)
        except ValueError:
            return
        if isinstance(message, dict) and message.get('stop_reason') and isinstance(message.get('content'), list):
            self.message, self.complete, self.unstreamed = message, True, True

    def _stop(self, event):
        for index in sorted(self.unparsed, reverse=True):
            del self.message['content'][index]
        self.complete = bool(self.message and self.message.get('stop_reason') and not self.arguments)


def upstream_proxy(upstream):
    """``(host, port, tunnel_headers)`` of the HTTP CONNECT proxy for ``upstream``, or ``None``.

    The relay opens the upstream connection itself, so native's own proxy handling never runs;
    honor the same variables with the standard library's rules: ``https_proxy``/``HTTPS_PROXY``
    then ``http_proxy``/``HTTP_PROXY`` (lowercase wins, as for native), ``NO_PROXY`` exceptions.
    A proxy is only a CONNECT tunnel: TLS and certificate checks still end at the upstream host.
    """
    if upstream.scheme != 'https':
        return None
    proxies = urllib.request.getproxies_environment()
    if 'no' in proxies:
        proxies['no'] = proxies['no'].replace(' ', ',')  # native also accepts space-separated entries
    if urllib.request.proxy_bypass_environment(f'{upstream.hostname}:{upstream.port or 443}', proxies):
        return None
    raw = proxies.get('https') or proxies.get('http')
    if not raw:
        return None
    proxy = urlsplit(raw if '://' in raw else 'http://' + raw)
    try:
        port = proxy.port or 80
    except ValueError:
        port = None
    # Before proxy support the relay always connected directly; an unusable proxy keeps that rather
    # than breaking a setup that worked. The message never quotes the URL: it may carry credentials.
    if proxy.scheme != 'http' or not proxy.hostname or port is None:
        logging.getLogger(__name__).warning(
            'ignoring HTTPS_PROXY for the relay: only an http://host[:port] CONNECT proxy is supported '
            '(SOCKS and TLS-to-proxy are not); connecting directly')
        return None
    headers = None
    if proxy.username is not None:
        credentials = unquote(proxy.username) + ':' + unquote(proxy.password or '')
        headers = {'Proxy-Authorization': 'Basic ' + base64.b64encode(credentials.encode()).decode()}
    return proxy.hostname, port, headers


class _Server(HTTPServer):
    """HTTPServer that stays quiet about a client that hung up before reading our answer.

    Native (Bun's own HTTP client) sends a throwaway warm-up probe (observed as a GET/HEAD to
    an `/api/hello`-style path) ahead of the real `/v1/messages` POST on every turn. Handler only
    implements do_POST, so http.server's default dispatch answers the probe with a 501
    ("Unsupported method") via send_error(); native never reads that body and disconnects
    immediately, so the write raises BrokenPipeError/ConnectionResetError while send_error() is
    still writing it. The 501 itself is expected and harmless to the real request (see the
    archived hermes-plugin-claude-subscription-directsdk#17); the only bug worth fixing is
    socketserver's default handle_error() dumping a scary-looking traceback to stderr for this
    exact, harmless, every-turn race. Anything else still gets the real traceback.
    """
    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)

    def server_bind(self):
        # HTTPServer.server_bind also asks DNS for the bound address's name (socket.getfqdn) only to fill
        # server_name, which nothing here reads. Every call starts a relay, and on a host whose resolver stalls on
        # 127.0.0.1 the first call of each process waited out that lookup (35 s on one macOS host).
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[0], self.server_address[1]


class Admission:
    def __init__(self, upstream, timeout, queried=None, first_turn=None, *, proxy=None, context=None):
        """``proxy`` (``(host, port, tunnel_headers)``) replaces the proxy-variable lookup and ``context`` the
        default TLS context; both come from the plugin's upstream settings (``directsdk_setup.resolve_upstream``)."""
        self.upstream = urlsplit(upstream)
        self.queried = queried
        self.first_turn = first_turn
        host = self.upstream.hostname
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = host == 'localhost'
        if (self.upstream.scheme != 'https' and not (self.upstream.scheme == 'http' and local)) or not host or self.upstream.username or self.upstream.password or self.upstream.query or self.upstream.fragment:
            raise ValueError('Native upstream must be HTTPS or a loopback HTTP fixture')
        self.timeout = timeout
        self.proxy = proxy if proxy is not None else upstream_proxy(self.upstream)
        self.context = context
        self.lock = threading.Lock()
        self.sockets = set()
        self.cancelled = False
        self.used = False
        self.denied = 0
        # Ask the API to stream tool arguments; off for a conversation whose streamed arguments came back invalid.
        self.eager = True
        self.auth_retry_used = False
        self.transport_retry_used = False
        self.forwarded = False
        self.request_id = None
        self.status = None
        self.reset_at = None
        self.plan_window = None
        self.failure = None
        self.failure_source = None
        self.unrestored = None
        # Log-only row parity (session mode): the latest profile, a retired native's handed-over one, queued notes.
        self.parity = self.parity_prev = self.cold_prev = self.remember = None
        self.parity_notes, self.parity_logged, self.parity_self_left = [], False, _SELF_NOTES
        # Session.21 (setting rebuild_boundary_mark, default off): the rebuild mark goes at the last equal row.
        self.boundary_mark, self.boundary_note = False, ''
        # Log-only cold notes (session mode): requests seen, queued notes, whether a later user turn was noted.
        self.cold_seen, self.cold_notes, self.cold_turn_logged, self.cold_system, self.cold_last = 0, [], False, None, None
        self.capture = Capture()
        self.error_body = b''
        self.prefix = '/admit/' + secrets.token_urlsafe(32)
        self.server = _Server(('127.0.0.1', 0), Handler)
        self.server.admission = self
        # _serve() calls handle_request() once the listener is readable; it selects again before accepting, and must
        # not wait there: a connection gone in between would hold the loop, and close() with it.
        self.server.timeout = 0
        self.url = f'http://127.0.0.1:{self.server.server_port}' + self.prefix
        # close() wakes the loop through this pair at once; serve_forever() noticed a shutdown only at its next poll,
        # up to 50 ms after close() asked, on every step.
        selector = None
        try:
            self._wake, self._waker = socket.socketpair()
            # Made here, not in the thread: an epoll that cannot be had (out of descriptors) fails the relay's start.
            selector = selectors.DefaultSelector()
            selector.register(self.server, selectors.EVENT_READ)
            selector.register(self._wake, selectors.EVENT_READ)
            self.thread = threading.Thread(target=self._serve, args=(selector,), daemon=True)
            self.thread.start()
        except BaseException:
            # Out of descriptors or threads: the listener must not outlive the relay that could not start.
            self.server.server_close()
            for each in (selector, getattr(self, '_wake', None), getattr(self, '_waker', None)):
                if each is not None:
                    each.close()
            raise

    def _serve(self, selector):
        with selector:
            while True:
                ready = [key.fileobj for key, _ in selector.select()]
                if self._wake in ready:
                    return
                self.server.handle_request()

    def error_text(self):
        """The upstream's own message for a non-200 answer, '' when none was captured."""
        if self.capture.error:
            return str(self.capture.error.get('message') or self.capture.error.get('type') or '')
        text = self.error_body.decode('utf-8', errors='replace')
        try:
            message = json.loads(text)['error']['message']
        except (ValueError, KeyError, TypeError):
            return text
        return message if isinstance(message, str) else text

    def rearm(self, timeout, queried):
        """Session mode: admit exactly one more upstream request (the next Hermes step), under that step's timeout,
        anchored on that step's queried frame."""
        with self.lock:
            self.timeout, self.used, self.denied, self.queried = timeout, False, 0, queried
            self.request_id = self.status = self.failure = self.unrestored = self.reset_at = None
            self.capture, self.error_body = Capture(), b''
            self.plan_window = self.failure_source = None
            self.forwarded = False
            kept = self.first_turn.get('spawn_row') if isinstance(self.first_turn, dict) else None
            if kept:
                kept['missed'] = None  # each step logs only its own spawn-row outcome
            # Each step may buy its own refresh re-issue (#162), as each per-call request does.
            self.auth_retry_used = False

    def abort(self):
        with self.lock:
            self.cancelled = True
            for sock in self.sockets:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # Peer may have closed between the read and cancellation.
                if _CANCEL_BY_CLOSE:
                    try:
                        # detach() marks the object closed (no later double close) and hands back the OS handle.
                        fd = sock.detach()
                        if fd is not None and fd >= 0:
                            socket.close(fd)
                    except OSError:
                        pass

    def close(self):
        if isinstance(self.first_turn, dict):
            self.first_turn['spawn_row_closed'] = True  # set first: a first request recording meanwhile drops it
            if self.first_turn.get('spawn_row'):
                self.first_turn['spawn_row'] = None  # the remembered frame may hold base64 images
        self.abort()
        self.parity = self.parity_prev = self.cold_prev = self.remember = None
        try:
            self._waker.send(b'\0')
        except OSError:
            pass  # Already closed: a second close().
        self.thread.join()
        self.server.server_close()
        self._wake.close()
        self._waker.close()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        gate = self.server.admission
        with gate.lock:
            gate.sockets.add(self.request)
            cancelled = gate.cancelled
        try:
            self.request.settimeout(gate.timeout)
            if cancelled:
                self.request.shutdown(socket.SHUT_RDWR)
            super().setup()
        except BaseException:
            with gate.lock:
                gate.sockets.discard(self.request)
            raise

    def finish(self):
        try:
            super().finish()
        finally:
            with self.server.admission.lock:
                self.server.admission.sockets.discard(self.request)

    def log_message(self, *args):
        pass  # Native authorization and the per-call route must never enter logs.

    def _connect_upstream(self):
        gate, target = self.server.admission, self.server.admission.upstream
        timeout = min(gate.timeout, CONNECT_SECONDS)
        if target.scheme == 'https':
            if gate.proxy:
                proxy_host, proxy_port, tunnel_headers = gate.proxy
                conn = http.client.HTTPSConnection(proxy_host, proxy_port, timeout=timeout, context=gate.context or ssl.create_default_context())
                conn.set_tunnel(target.hostname, target.port or 443, headers=tunnel_headers)
            else:
                conn = http.client.HTTPSConnection(target.hostname, target.port, timeout=timeout, context=gate.context or ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(target.hostname, target.port, timeout=timeout)
        try:
            conn.connect()
            sock = conn.sock
            sock.settimeout(gate.timeout)
            keepalive(sock)
            with gate.lock:
                if gate.cancelled:
                    conn.close()
                    return None, None
                gate.sockets.add(sock)
            return conn, sock
        except BaseException:
            conn.close()
            raise

    def _allows_auth_retry(self):
        """One extra upstream round for native to refresh a revoked OAuth login and re-issue (#162).

        Claude Code refreshes the shared login and re-issues the whole request when Anthropic
        rejects its token with 401; the one-per-call gate denied that retry and the refreshed
        token never reached upstream, so every later request failed the same way. Only a first
        attempt that was itself an auth error buys the retry: a retried 401, any other status
        (rate limit, 5xx, stall) and any other body shape stay denied as before.
        """
        gate = self.server.admission
        if gate.auth_retry_used or gate.transport_retry_used or gate.status != 401:
            return False
        try:
            answer = json.loads(gate.error_body.decode('utf-8', errors='replace').strip())
        except ValueError:
            return False
        error = answer.get('error') if isinstance(answer, dict) else None
        if not isinstance(error, dict) or error.get('type') != 'authentication_error':
            return False
        gate.auth_retry_used = True
        gate.error_body = b''  # The retry's own answer is the one Hermes reports, or none if it never gets one.
        gate.status = gate.request_id = None
        gate.failure_source = None
        return True

    def _allows_transport_retry(self):
        """One extra upstream round for native to retry a transport failure before delivery.

        Upstream-side only, and only before the first body byte reached the client.
        """
        gate = self.server.admission
        # Session replay and parity state was already advanced while preparing this request.
        # Keep the existing session admission rule until a retry can preserve that state.
        if (isinstance(gate.first_turn, dict) or gate.transport_retry_used or gate.auth_retry_used or gate.cancelled or gate.forwarded
                or gate.failure_source not in ('upstream_connect', 'upstream_send', 'upstream_read')):
            return False
        gate.transport_retry_used = True
        gate.failure = None
        gate.failure_source = None
        gate.status = None
        gate.request_id = None
        gate.reset_at = gate.plan_window = None
        gate.error_body = b''
        gate.capture = Capture()
        return True

    def do_POST(self):
        global _gzip_latched
        gate = self.server.admission
        path = urlsplit(self.path)
        if path.path != gate.prefix + '/v1/messages' or self.headers.get('Origin'):
            self.send_error(404)
            return
        with gate.lock:
            if gate.cancelled or (gate.used and not self._allows_auth_retry() and not self._allows_transport_retry()):
                gate.denied += 1
                body = b'{"type":"error","error":{"type":"invalid_request_error","message":"HERMES_MODEL_ADMISSION_CONSUMED"}}'
                self.send_response(400)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            gate.used = True
        conn = None
        upstream_socket = None
        stage = 'request'
        try:
            self.connection.settimeout(gate.timeout)
            payload = self.rfile.read(int(self.headers['Content-Length']))
            if getattr(gate, 'one_shot', False):
                payload = drop_message_breakpoints(payload)
            try:
                payload = restore_queried_turn(payload, gate.queried, gate.first_turn)
            except QueriedTurnMismatch as exc:
                # Restoration is hygiene, not a gate: a frame it cannot prove lossless forwards
                # exactly as native built it (the pre-restoration behaviour), so a CLI that
                # reshapes its tool results degrades to an uncached tail, never a failed turn.
                gate.unrestored = str(exc)
            payload = restore_spawn_row(payload, getattr(gate, 'first_turn', None))
            payload = stable_request_context(payload, gate.queried,
                                             session=isinstance(getattr(gate, 'first_turn', None), dict))
            payload = pin_message_breakpoint(payload, gate.queried, gate.first_turn, gate=gate)
            if gate.eager:
                payload = stream_tool_input(payload)
            payload = (mark_last_equal_row if getattr(gate, 'boundary_mark', False) else mark_retired_prefix)(gate, payload)
            observe_parity(gate, payload)
            observe_cold(gate, payload)
            target = gate.upstream
            stage = 'upstream_connect'
            conn, upstream_socket = self._connect_upstream()
            if conn is None:
                return
            # Request identity and payload remain native; only HTTP transfer encoding changes.
            headers = {k:v for k,v in self.headers.items() if k.lower() not in ('host','connection','content-length','transfer-encoding','proxy-authorization','proxy-connection','accept-encoding')}
            headers['Accept-Encoding'] = 'identity'
            route = target.path.rstrip('/') + '/v1/messages' + ('?' + path.query if path.query else '')
            compressed = _gzip_eligible(gate, payload, self.headers)
            wire = payload
            if compressed:
                pad = b'\n' + bytes(secrets.choice(b' \t') for _ in range(secrets.randbelow(257)))
                wire = gzip.compress(payload + pad, compresslevel=3, mtime=0)
            stage = 'upstream_send'
            conn.request('POST', route, wire, {**headers, 'Content-Encoding': 'gzip'} if compressed else headers)
            remember_sent(gate)
            remember_dates(gate)
            stage = 'upstream_read'
            response = conn.getresponse()
            prefix = b''
            if compressed and response.status in (400, 403, 415):
                # Recorded before the body read, so a failed read still reports this answer as an identity send would.
                gate.request_id = response.getheader('request-id') or response.getheader('x-request-id')
                gate.status = response.status
                prefix = response.read(65536)
                reason = _rejection_kind(response, prefix)
                if reason:
                    gate.request_id = gate.status = None  # The resend reports its own answer, or none.
                    if _gzip_latched is None:
                        _gzip_latched = reason
                        logging.getLogger(__name__).warning('request gzip disabled: %s status=%s', reason, response.status)
                    with gate.lock:
                        gate.sockets.discard(upstream_socket)
                    response.close()
                    conn.close()
                    with gate.lock:
                        if gate.cancelled:
                            return
                    conn, upstream_socket = self._connect_upstream()
                    if conn is None:
                        return
                    stage = 'upstream_send'
                    conn.request('POST', route, payload, headers)
                    stage = 'upstream_read'
                    response = conn.getresponse()
                    prefix = b''
            del headers, payload, wire
            gate.request_id = response.getheader('request-id') or response.getheader('x-request-id')
            gate.status = response.status
            gate.reset_at = rejected_window_reset(response)
            gate.plan_window = rejected_window_headers(response)
            stage = 'client_write'
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in ('connection','transfer-encoding','server','date'):
                    self.send_header(key, value)
            self.send_header('Connection', 'close')
            self.end_headers()
            idle = min(gate.timeout, UPSTREAM_IDLE_SECONDS)
            if not response.isclosed():
                upstream_socket.settimeout(idle)
            if response.status == 200 and (response.getheader('Content-Type') or '').startswith('application/json'):
                stage = 'upstream_read'
                prefix = response.read()
                gate.capture.whole(prefix)
            # Only where tool arguments are known to stream: a gateway (``upstream_url``) may ignore that wish, and
            # without it a large call arrives in one piece after nothing but pings.
            streams = gate.eager and target.hostname in STREAMING_HOSTS
            events, moved = 0, time.monotonic()
            while True:
                stage = 'upstream_read'
                if gate.capture.events != events:
                    events, moved = gate.capture.events, time.monotonic()
                left = moved + idle - time.monotonic() if streams and gate.capture.must_flow() else idle
                if left <= 0:
                    raise UpstreamIdle(f'only pings in the middle of an answer for {idle:g} s')
                if not response.isclosed():
                    upstream_socket.settimeout(left)
                try:
                    chunk = prefix or response.read1(65536)
                    prefix = b''
                except TimeoutError as exc:  # socket.timeout is TimeoutError since 3.10.
                    raise UpstreamIdle(f'nothing new from upstream for {idle:g} s') from exc
                if not chunk:
                    break
                stage = 'response'
                if response.status == 200:
                    gate.capture.feed(chunk)
                elif len(gate.error_body) < 65536:
                    gate.error_body += chunk  # The rejection reason ("prompt is too long", "adaptive thinking is not supported"), bounded.
                stage = 'client_write'
                gate.forwarded = True
                self.wfile.write(chunk)
                self.wfile.flush()
        except (OSError, http.client.HTTPException) as exc:
            gate.failure = failure_label(exc)
            gate.failure_source = stage
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            gate.failure = failure_label(exc)
            gate.failure_source = 'request'
        finally:
            with gate.lock:
                gate.sockets.discard(upstream_socket)
            if conn:
                conn.close()
            self.close_connection = True
