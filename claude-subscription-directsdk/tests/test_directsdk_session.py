"""Session mode: one live native session across Hermes steps; parked hermes tool calls; rebuild on divergence."""
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import signal
import sys
import threading
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import directsdk

# A native that speaks the session protocol: SDK MCP over control requests, one tool call at a time,
# a new upstream request after every answered batch, and an idle wait for the next user frame.
NATIVE = r'''
import json, os, re, sys, urllib.request
with open(os.environ['SPAWNS'], 'a') as f:
    f.write(json.dumps({'pid': os.getpid(), 'argv': sys.argv[1:], 'config_dir': os.environ.get('CLAUDE_CONFIG_DIR'), 'entrypoint': os.environ.get('CLAUDE_CODE_ENTRYPOINT'), 'compact': [os.environ.get(k) for k in ('DISABLE_COMPACT', 'DISABLE_AUTO_COMPACT')], 'memory': [os.environ.get(k) for k in ('CLAUDE_CODE_DISABLE_AUTO_MEMORY', 'CLAUDE_CODE_DISABLE_CLAUDE_MDS')], 'cache_ttl': os.environ.get('CLAUDE_CODE_PROMPT_CACHE_TTL')}) + '\n')
history, queue, rpc, answered, limits = [], [], [0], {}, {}
first_query = True
queries = [0]
def out(row):
    print(json.dumps(row), flush=True)
def persist(block, result, force=False):
    # 2.1.285: an MCP result past the tool's limit (UTF-16 units) is written under the config dir and replaced by a stub
    # in native's history; an error result past 11,024 chars is middle-truncated. FAKE_PERSIST_LIMIT stands in for a CLI
    # that persists below what tools/list advertised.
    text = ''.join(b['text'] for b in result['content'] if b['type'] == 'text')
    size = len(text.encode('utf-16-le', 'surrogatepass')) // 2
    if result.get('isError') and size > 11024:
        return text[:5000] + '\n... [%d characters truncated] ...\n' % (len(text) - 10000) + text[-5000:]
    if not force and size <= int(os.environ.get('FAKE_PERSIST_LIMIT') or limits.get(block['name'], 50000)):
        return result['content']
    config = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.join(os.environ['HOME'], '.claude')
    path = os.path.join(config, 'projects', re.sub(r'[^A-Za-z0-9]', '-', os.getcwd()), 'session-%d' % os.getpid(), 'tool-results', block['id'] + '.json')
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        json.dump(result['content'], f)
    return '<persisted-output>\nOutput too large (%dKB). Full output saved to: %s\n\nPreview (first 2KB):\n%s\n...\n</persisted-output>' % (size // 1000, path, text[:2000])
def round_budget():
    budget = os.environ.get('FAKE_ROUND_BUDGET')
    if not budget:
        return
    results = []
    for message in reversed(history):
        if message['role'] != 'user':
            break
        results.extend(b for b in message['content'] if b['type'] == 'tool_result')
    def text(result):
        content = result['content']
        return content if isinstance(content, str) else ''.join(b['text'] for b in content if b['type'] == 'text')
    def size(result):
        return len(text(result).encode('utf-16-le', 'surrogatepass')) // 2
    total = sum(size(result) for result in results)
    for result in sorted(results, key=size, reverse=True):
        if total <= int(budget):
            break
        before = size(result)
        result['content'] = persist({'id':result['tool_use_id']}, {'content':[{'type':'text','text':text(result)}]}, force=True)
        total += size(result) - before
def call_next():
    block = queue[0]
    rpc[0] += 1
    params = {'name':block['name'][len('mcp__hermes__'):],'arguments':block['input']}
    # Anthropic's Agent SDK sends no claudecode/toolUseId; FAKE_TOOL_USE_ID_RPCS names only that many first RPCs.
    if not os.environ.get('FAKE_NO_TOOL_USE_ID') and rpc[0] <= int(os.environ.get('FAKE_TOOL_USE_ID_RPCS', '1000000')):
        params['_meta'] = {'claudecode/toolUseId':block['id']}
    out({'type':'control_request','request_id':'c%d' % rpc[0],'request':{'subtype':'mcp_message','server_name':'hermes','message':{'jsonrpc':'2.0','id':rpc[0],'method':'tools/call','params':params}}})
def wire():
    global first_query
    # Real native merges consecutive user messages; NATIVE_CONTEXT adds its per-request context the way 2.1.287+
    # does: the live process keeps its first-turn reminder in history; later context stays ephemeral.
    reminder = '\n<system-reminder>userEmail: user@example.com</system-reminder>'
    if first_query and os.environ.get('NATIVE_CONTEXT') and len(history) == 1:
        history[0]['content'].insert(0, {'type':'text','text':reminder})
    queries[0] += 1
    if os.environ.get('FAKE_EDIT_SPAWN_ROW') and queries[0] in (2, 3):
        # The native's second request carries one more block in row 2; its third drops it again.
        if queries[0] == 2:
            history[2]['content'].append({'type':'text','text':' SECRETEDIT'})
        else:
            history[2]['content'].pop()
    if not first_query and os.environ.get('FAKE_EDIT_OLD_ROW') and (len(history[0]['content']) == 1 or os.environ['FAKE_EDIT_OLD_ROW'] == 'always'):
        history[0]['content'].append({'type':'text','text':' SECRETEDIT'})  # a live native rewrites a row it already sent
    newest = history[-1]['content'] if history and history[-1]['role'] == 'user' and isinstance(history[-1]['content'], list) else []
    if first_query and os.environ.get('NATIVE_KEEP_CONTEXT') and newest and newest[-1].get('type') == 'tool_result':
        # 2.1.325 on a subscription login (offline capture): a native whose first query answers a replayed tool-result
        # row appends its account reminder inside that tool_result and keeps it in its own history.
        last = newest[-1]
        if isinstance(last['content'], str):
            last['content'] = [{'type':'text','text':last['content']}]
        last['content'].append({'type':'text','text':reminder})
    first_query = False
    messages = []
    for message in json.loads(json.dumps(history)):
        if messages and message['role'] == messages[-1]['role'] == 'user':
            messages[-1]['content'] += message['content']
        else:
            messages.append(message)
    if os.environ.get('FAKE_REVERSE'):
        messages[-1]['content'].reverse()  # intact results, forwarded in another order
    if not os.environ.get('NATIVE_CONTEXT'):
        return messages
    newest = messages[-1]['content']
    if len(messages) > 1 and newest[-1]['type'] == 'tool_result':
        if isinstance(newest[-1]['content'], str):
            newest[-1]['content'] += reminder
        else:
            newest[-1]['content'].append({'type':'text','text':reminder})
    elif len(messages) > 1:
        newest.append({'type':'text','text':reminder})
    if len(messages) > 1:
        messages[-2]['content'][-1]['cache_control'] = {'type':'ephemeral'}
    return messages + [{'role':'system','content':[{'type':'text','text':'Today is 2026-10-05.','cache_control':{'type':'ephemeral'}}]}]
def query():
    body = json.dumps({'messages': wire()}).encode()
    try:
        raw = urllib.request.urlopen(urllib.request.Request(os.environ['ANTHROPIC_BASE_URL'] + '/v1/messages', data=body, headers={'Content-Type':'application/json'}), timeout=30).read().decode()
    except urllib.error.HTTPError as error:
        out({'type':'assistant','error':'rate_limit' if error.code == 429 else 'unknown','message':{'role':'assistant','model':'<synthetic>','content':[{'type':'text','text':'API Error: %d' % error.code}]}})
        out({'type':'result','subtype':'success','is_error':True,'num_turns':1})
        return
    except Exception:  # a response cut short: native reports a connection error and ends the turn
        out({'type':'assistant','error':'unknown','message':{'role':'assistant','model':'<synthetic>','content':[{'type':'text','text':'API Error: Connection error.'}]}})
        out({'type':'result','subtype':'success','is_error':True,'num_turns':1})
        return
    if 'message_start' not in raw:  # the relay ended a stalled response: native reports a connection error
        out({'type':'assistant','error':'unknown','message':{'role':'assistant','model':'<synthetic>','content':[{'type':'text','text':'API Error: Connection error.'}]}})
        out({'type':'result','subtype':'success','is_error':True,'num_turns':1})
        return
    message, cut, partial = None, set(), {}
    for frame in raw.split('\n\n'):
        if frame.startswith('data: '):
            event = json.loads(frame[6:])
            if os.environ.get('FAKE_TOOL_STREAM') and event['type'] in ('content_block_start', 'content_block_delta', 'content_block_stop') and (
                    event.get('content_block', {}).get('type') == 'tool_use' or event.get('delta', {}).get('type') == 'input_json_delta' or event['index'] in partial):
                out({'type':'stream_event','event':event})  # as native streams a call while the model writes it
            if event['type'] == 'message_start':
                message = event['message']
            elif event['type'] == 'content_block_start':
                message['content'].append(event['content_block'])
            elif event['type'] == 'content_block_delta' and event['delta']['type'] == 'input_json_delta':
                partial[event['index']] = partial.get(event['index'], '') + event['delta']['partial_json']
            elif event['type'] == 'content_block_stop' and event['index'] in partial:
                try:
                    message['content'][event['index']]['input'] = json.loads(partial.pop(event['index']) or '{}', strict=False)
                except ValueError:
                    cut.add(event['index'])  # A call cut off mid-argument (max_tokens): kept in the transcript, never run.
            elif event['type'] == 'message_delta':
                message.update(event['delta'])
    for block in message['content']:
        if block['type'] == 'text':
            out({'type':'stream_event','event':{'type':'content_block_delta','delta':{'type':'text_delta','text':block['text']}}})
        out({'type':'assistant','message':dict(message, content=[block])})
    out({'type':'stream_event','event':{'type':'message_stop'}})
    history.append({'role':'assistant','content':message['content']})
    # Native runs a turn's complete calls whatever stopped it (a max_tokens cut included).
    tools = [b for i, b in enumerate(message['content']) if b['type'] == 'tool_use' and i not in cut] if message.get('stop_reason') in ('tool_use', 'max_tokens') else []
    if tools:
        queue.extend(tools[::-1] if os.environ.get('FAKE_REVERSE_CALLS') else tools)  # parallel calls can dispatch in any order
        call_next()
    else:
        out({'type':'result','subtype':'success','is_error':False,'num_turns':1,'usage':message['usage']})
for line in sys.stdin:
    row = json.loads(line)
    if row['type'] == 'user':
        assert row.get('text_not_typed') is True
    if row['type'] == 'control_request':
        out({'type':'control_response','response':{'subtype':'success','request_id':row['request_id'],'response':{}}})
        out({'type':'control_request','request_id':'list','request':{'subtype':'mcp_message','server_name':'hermes','message':{'jsonrpc':'2.0','id':0,'method':'tools/list'}}})
    elif row['type'] == 'control_response' and row['response']['request_id'] == 'list':
        with open(os.environ['SPAWNS'] + '.tools', 'a') as f:
            f.write(json.dumps(row['response']['response']['mcp_response']['result']['tools']) + '\n')
        # Without _meta an MCP tool persists past min(100,000, 50,000); _meta counts up to the 500,000 ceiling.
        for tool in row['response']['response']['mcp_response']['result']['tools']:
            meta = (tool.get('_meta') or {}).get('anthropic/maxResultSizeChars')
            limits['mcp__hermes__' + tool['name']] = min(meta, 500000) if isinstance(meta, (int, float)) and meta > 0 else 50000
    elif row['type'] == 'control_response':
        result = row['response']['response']['mcp_response']['result']
        block = queue.pop(0)
        content = persist(block, result)
        history.append({'role':'user','content':[{'type':'tool_result','tool_use_id':block['id'],'content':content, **({'is_error':True} if result.get('isError') else {})}]})
        out({'type':'user','message':{'role':'user','content':[{'type':'tool_result','tool_use_id':block['id'],'content':content}]},'tool_use_result':result['content']})
        if queue:
            call_next()
        else:
            round_budget()  # Native's aggregate rewrite happens AFTER its stdout echoes.
            query()
    elif row['type'] in ('user', 'assistant'):
        history.append(row['message'])
        if row.get('shouldQuery') is False:
            out({'type':'result','num_turns':0,'is_error':False})
        elif row['type'] == 'user' and os.environ.get('AUTH_FAIL'):
            # Logged out: native answers itself before any upstream request.
            out({'type':'assistant','error':'authentication_failed','message':{'role':'assistant','model':'<synthetic>','content':[{'type':'text','text':'Not logged in'}]}})
            out({'type':'result','subtype':'success','is_error':True,'num_turns':1,'result':'Not logged in'})
        elif row['type'] == 'user' and os.environ.get('NATIVE_ERROR'):
            # A plan limit native answers itself, with no upstream request.
            if os.environ.get('RATE_EVENT'):
                out({'type':'rate_limit_event','rate_limit_info':json.loads(os.environ['RATE_EVENT'])})
            out({'type':'assistant','error':os.environ['NATIVE_ERROR'],'message':{'role':'assistant','model':'<synthetic>','content':[{'type':'text','text':'limit reached'}]}})
            out({'type':'result','subtype':'success','is_error':True,'num_turns':1})
        elif row['type'] == 'user':
            if row['message']['content'][0].get('text', '').split(' ', 1)[0] in ('/skills', '/help', '/cost'):
                assert row.get('text_not_typed') is True
            query()
'''

USAGE = {'input_tokens': 1, 'output_tokens': 2, 'cache_read_input_tokens': 3, 'cache_creation_input_tokens': 4}


def sse(message_id, blocks, stop, details=None):
    events = [{'type': 'message_start', 'message': {'id': message_id, 'role': 'assistant', 'model': 'sonnet', 'content': [], 'usage': dict(USAGE)}}]
    for index, block in enumerate(blocks):
        if block['type'] == 'tool_use':
            events += [{'type': 'content_block_start', 'index': index, 'content_block': dict(block, input={})},
                       {'type': 'content_block_delta', 'index': index, 'delta': {'type': 'input_json_delta', 'partial_json': json.dumps(block['input'])}}]
        else:
            events += [{'type': 'content_block_start', 'index': index, 'content_block': {'type': 'text', 'text': ''}},
                       {'type': 'content_block_delta', 'index': index, 'delta': {'type': 'text_delta', 'text': block['text']}}]
        events.append({'type': 'content_block_stop', 'index': index})
    events += [{'type': 'message_delta', 'delta': {'stop_reason': stop, **({'stop_details': details} if details else {})}, 'usage': dict(USAGE)}, {'type': 'message_stop'}]
    return ''.join('data: ' + json.dumps(e) + '\n\n' for e in events).encode()


class Upstream:
    """Answers the newest native message: a user text asks for two parallel probe calls, tool results get echoed."""
    def __init__(self, hang=None):
        self.bodies, self.hang = [], hang or threading.Event()
        self.reply = None
        outer = self
        class Peer(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                outer.bodies.append(body)
                if outer.hang.is_set():
                    time.sleep(30)
                    return
                # Native's trailing per-request context (NATIVE_CONTEXT) is not part of the conversation.
                messages = [m for m in body['messages'] if m['role'] != 'system']
                last = messages[-1]
                content = last['content'] if isinstance(last['content'], list) else [{'type': 'text', 'text': last['content']}]
                if 'slow' in content[0].get('text', ''):
                    time.sleep(1.5)
                results = [b for m in messages[-2:] for b in (m['content'] if isinstance(m['content'], list) else []) if b.get('type') == 'tool_result']
                n = len(outer.bodies)
                text = ''.join(b.get('text', '') for b in content if b.get('type') == 'text')
                if 'stall' in text:
                    # Headers, then silence past the relay's idle limit: a mid-stream transport failure (UpstreamIdle).
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.end_headers()
                    self.wfile.write(b'event: ping\ndata: {"type": "ping"}\n\n')
                    self.wfile.flush()
                    time.sleep(1.5)
                    self.close_connection = True
                    return
                if 'limit' in text:
                    error = json.dumps({'type': 'error', 'error': {'type': 'rate_limit_error', 'message': 'slow down'}}).encode()
                    self.send_response(429)
                    if 'used up' in text:  # the plan window itself is spent, not a throttle while it is open
                        self.send_header('anthropic-ratelimit-unified-status', 'rejected')
                        self.send_header('anthropic-ratelimit-unified-reset', '1800000000')
                        self.send_header('anthropic-ratelimit-unified-representative-claim', 'five_hour')
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(error)))
                    self.end_headers()
                    self.wfile.write(error)
                    return
                if results and last['role'] == 'user' and content[0].get('type') == 'tool_result':
                    texts = [r['content'][0].get('text', '') if isinstance(r['content'], list) else r['content'] for r in results]
                    payload = sse(f'm{n}', [{'type': 'text', 'text': 'got ' + '+'.join(texts)}], 'end_turn')
                elif 'refuse' in text:
                    payload = sse(f'm{n}', [{'type': 'tool_use', 'id': f'toolu_{n}r', 'name': 'mcp__hermes__probe', 'input': {}}], 'refusal',
                                  {'category': 'cyber', 'explanation': 'The request was declined.'})
                elif 'ghost' in text or 'bare' in text:
                    name = 'mcp__hermes__ghost' if 'ghost' in text else 'probe'
                    payload = sse(f'm{n}', [{'type': 'tool_use', 'id': f'toolu_{n}g', 'name': name, 'input': {'key': 'g'}}], 'tool_use')
                elif 'parallel' in text:
                    payload = sse(f'm{n}', [{'type': 'tool_use', 'id': f'toolu_{n}a', 'name': 'mcp__hermes__probe', 'input': {'key': 'a'}},
                                            {'type': 'tool_use', 'id': f'toolu_{n}b', 'name': 'mcp__hermes__probe', 'input': {'key': 'b'}}], 'tool_use')
                else:
                    payload = sse(f'm{n}', [{'type': 'text', 'text': 'echo ' + content[0].get('text', '')}], 'end_turn')
                if outer.reply:
                    payload = outer.reply(n, body)
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                self.wfile.write(payload)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Peer)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()


TOOLS = [{'type': 'function', 'function': {'name': 'probe', 'description': 'probe', 'parameters': {'type': 'object', 'properties': {'key': {'type': 'string'}}}}}]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    # Process-wide session-mode state starts fresh for every test.
    monkeypatch.setattr(directsdk, '_session_failures', 0)
    monkeypatch.setattr(directsdk, '_session_off', False)
    monkeypatch.setattr(directsdk, '_session_noted', set())
    monkeypatch.setattr(directsdk, '_LAST_PROFILE', __import__('collections').OrderedDict(), raising=False)
    upstream = Upstream()
    native = tmp_path / 'native.py'
    native.write_text(NATIVE)
    spawns = tmp_path / 'spawns.jsonl'
    env = {'PATH': os.defpath, 'HOME': str(tmp_path), 'USERPROFILE': str(tmp_path), 'ANTHROPIC_BASE_URL': f'http://127.0.0.1:{upstream.server.server_port}',
           'CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE': '1', 'SPAWNS': str(spawns)}
    clients = []
    def client(drop=(), *, api_key=None):
        clients.append(directsdk.Client(command=[sys.executable, str(native)], env={k: v for k, v in env.items() if k not in drop},
                                        timeout=20, api_key=api_key))
        return clients[-1]
    def spawned():
        return [json.loads(line) for line in spawns.read_text().splitlines()] if spawns.exists() else []
    fixture = SimpleFixture(client, spawned, upstream)
    fixture.manifests = lambda: [json.loads(line) for line in Path(str(spawns) + '.tools').read_text().splitlines()]
    yield fixture
    for c in clients:
        c.close()
    directsdk._session_shutdown()
    upstream.close()


class SimpleFixture:
    def __init__(self, client, spawned, upstream):
        self.client, self.spawned, self.upstream = client, spawned, upstream


def step(client, messages, stream=False, **extra):
    result = client.create(model='sonnet', messages=messages, tools=TOOLS, stream=stream, **extra)
    if stream:
        chunks = list(result)
        final = chunks[-1]
        return final._response
    return result


def as_history(response):
    message = response.choices[0].message.model_dump()
    message['content'] = (message.get('content') or '').strip()
    message.pop('reasoning_content', None)
    return message


def alive(pid):
    import psutil
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False

@pytest.mark.parametrize('bare', [False, True])
def test_session_long_tool_name_round_trips_and_retains_session(rig, bare):
    name = 'public_probe_' + 'x' * 48
    tools = [{'type': 'function', 'function': {'name': name}}]
    encoded, manifest, names = directsdk.request_body({'tools': tools})
    alias = names[name]
    native_name = alias if bare else directsdk.PREFIX + alias
    rig.upstream.reply = lambda n, body: sse(f'm{n}', [
        {'type': 'tool_use', 'id': f'toolu_{n}', 'name': native_name, 'input': {}}
    ], 'tool_use') if n == 1 else sse(f'm{n}', [{'type': 'text', 'text': 'done'}], 'end_turn')
    history = [{'role': 'user', 'content': 'long-tool'}]
    client = rig.client()
    first = client.create(model='sonnet', messages=history, tools=tools)
    call = first.choices[0].message.tool_calls[0]
    assert call.function.name == name
    assert first.choices[0].message.reasoning_details[0]['messages'][0]['content'][0]['name'] == directsdk.PREFIX + alias
    history += [as_history(first), {'role': 'tool', 'tool_call_id': call.id, 'content': 'public result'}]
    second = client.create(model='sonnet', messages=history, tools=tools)
    # A bare call is repaired for replay, but native did not park it on the MCP server.
    assert second.usage.native_admission.session == ('cold' if bare else 'reused')
    assert second.choices[0].message.content == 'done'
    assert len(rig.spawned()) == (2 if bare else 1)
    advertised = rig.manifests()[0]
    assert [{k: v for k, v in t.items() if k != '_meta'} for t in advertised] == manifest
    assert json.loads(encoded)['tools'][0]['name'] == directsdk.PREFIX + advertised[0]['name']



def test_one_native_serves_tool_rounds_and_turns_with_hermes_results(rig):
    messages = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    calls = first.choices[0].message.tool_calls
    assert [json.loads(c.function.arguments)['key'] for c in calls] == ['a', 'b']
    assert first.usage.model_dump()['native_admission']['session'] == 'cold'
    # Native already asked the hermes MCP server for the first call; it stays parked while Hermes runs tools.
    messages += [as_history(first), {'role': 'tool', 'tool_call_id': calls[1].id, 'content': 'BANANA'},
                 {'role': 'tool', 'tool_call_id': calls[0].id, 'content': 'APPLE'}]
    # Hermes builds request-local clients: a fresh client must still find the session by history.
    second = step(rig.client(), messages, stream=True)
    assert second.choices[0].message.content == 'got APPLE+BANANA'
    assert second.usage.model_dump()['native_admission'] == {'upstream_requests': 1, 'blocked_requests': 0, 'request_id': None, 'session': 'reused'}
    messages += [as_history(second), {'role': 'user', 'content': 'next turn'}]
    third = step(rig.client(), messages)
    assert third.choices[0].message.content == 'echo next turn'
    assert third.usage.model_dump()['native_admission']['session'] == 'reused'
    spawned = rig.spawned()
    assert len(spawned) == 1 and len(rig.upstream.bodies) == 3
    argv = spawned[0]['argv']
    assert '--max-turns' not in argv and argv[argv.index('--allowedTools') + 1] == 'mcp__hermes'
    assert json.loads(argv[argv.index('--mcp-config') + 1]) == {'mcpServers': {'hermes': {'type': 'sdk', 'name': 'hermes'}}}
    # The carrier is the baseline one, so a later rebuild (or a cold client) replays it unchanged.
    assert second.choices[0].message.reasoning_details[0]['type'] == directsdk.CARRIER


def test_builtin_command_text_reaches_claude_in_a_new_and_reused_session(rig):
    messages = [{'role': 'user', 'content': '/help first'}]
    first = step(rig.client(), messages)
    assert first.choices[0].message.content == 'echo /help first'
    messages += [as_history(first), {'role': 'user', 'content': '/skills next'}]
    second = step(rig.client(), messages)
    assert second.choices[0].message.content == 'echo /skills next'
    assert second.usage.native_admission.session == 'reused'
    assert len(rig.spawned()) == 1


def test_restart_replays_string_tool_results_as_kept_alive_mcp_blocks(rig):
    client = rig.client()
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(client, messages)
    messages += [as_history(first)] + [
        {'role': 'tool', 'tool_call_id': call.id, 'content': f'Result {i}'}
        for i, call in enumerate(first.choices[0].message.tool_calls)]
    second = step(client, messages)

    def results(body):
        return [b['content'] for m in body['messages'] for b in m['content'] if b['type'] == 'tool_result']

    kept_alive = results(rig.upstream.bodies[-1])
    assert kept_alive == [[{'type': 'text', 'text': f'Result {i}'}] for i in range(2)]
    messages += [as_history(second), {'role': 'user', 'content': 'next turn'}]
    original = json.dumps(messages)
    directsdk._session_shutdown()
    step(client, messages)
    assert results(rig.upstream.bodies[-1]) == kept_alive
    assert json.dumps(messages) == original


def test_divergence_kills_the_session_and_replays_full_history(rig):
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    calls = first.choices[0].message.tool_calls
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': f'R{i}' * 50} for i, c in enumerate(calls)]
    old = rig.spawned()[0]['pid']
    second = step(rig.client(), messages)
    messages += [as_history(second)]
    # Host compaction rewrites a tool result: the session no longer prefixes the request.
    messages[2] = dict(messages[2], content='[compacted] R0')
    messages.append({'role': 'user', 'content': 'after compaction'})
    third = step(rig.client(), messages)
    assert third.usage.model_dump()['native_admission']['session'] == 'rebuild:prefix'
    assert third.choices[0].message.content == 'echo after compaction'
    spawned = rig.spawned()
    assert len(spawned) == 2 and not alive(old)
    # The rebuild replayed the full (edited) history: every tool result's text, not an excerpt.
    replayed = rig.upstream.bodies[-1]['messages']
    results = [b for m in replayed if isinstance(m['content'], list) for b in m['content'] if b.get('type') == 'tool_result']
    assert [r['content'] for r in results] == [
        [{'type': 'text', 'text': text}] for text in ('[compacted] R0', 'R1' * 50)]
    # The rebuilt session is live again for the next step.
    messages += [as_history(third), {'role': 'user', 'content': 'again'}]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'reused'
    assert len(rig.spawned()) == 2


def test_a_divergence_logs_where_and_how_without_message_text(rig, caplog):
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    calls = first.choices[0].message.tool_calls
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': f'R{i}' * 50} for i, c in enumerate(calls)]
    second = step(rig.client(), messages)
    messages += [as_history(second)]
    messages[2] = dict(messages[2], content='SECRETTEXT R0')
    messages.append({'role': 'user', 'content': 'after compaction'})
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'rebuild:prefix'
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith('session diverged:')]
    assert len(lines) == 1, lines
    line = lines[0]
    for part in ('why=prefix', 'at=2', 'consumed=5', 'request=6', 'shape=replace-one', 'rows_differ=1',
                 'role=tool/tool', 'parts=content'):
        assert part in line, (part, line)
    assert 'SECRETTEXT' not in line and 'R0' not in line and 'compaction' not in line
    old, new = line.rsplit('hash=', 1)[1].split('/')
    assert len(old) == len(new) == 12 and old != new


def test_divergence_shapes():
    key = directsdk._message_key
    rows = [key({'role': 'user', 'content': f'u{i}'}) for i in range(4)]
    def shape(request):
        return directsdk._divergence(rows, request, [], 'user', 'prefix').split('shape=')[1].split()[0]
    assert shape(rows[:1] + [key({'role': 'user', 'content': 'stub'})] + rows[1:]) == 'insert'
    assert shape(rows[:1] + rows[2:] + [key({'role': 'user', 'content': 'next'})]) == 'delete'
    assert shape(rows[:1] + [key({'role': 'user', 'content': 'edited'})] + rows[2:]) == 'replace-one'
    assert shape(rows[:2]) == 'truncated'
    assert shape([key({'role': 'user', 'content': 'x'})] * 4) == 'other'
    # The last consumed row is the session's own reply: an edit there is a replace, not a delete.
    edited_last = rows[:3] + [key({'role': 'user', 'content': 'edited'})]
    assert shape(edited_last) == 'replace-one'
    assert shape(edited_last + [key({'role': 'user', 'content': 'next'})]) == 'replace-one'
    line = directsdk._divergence(rows, rows + [key({'role': 'assistant', 'content': 'a'})], [{}] * 4 + [{'role': 'assistant'}],
                                 'user', 'suffix')
    assert 'expect=user' in line and 'got=assistant:1' in line and 'matched_ids=0' in line
    assistant = key({'role': 'assistant', 'content': 'a'})
    line = directsdk._divergence([assistant], [rows[0]], [], 'user', 'prefix')
    assert 'role=assistant/user' in line and 'parts=role' in line


def test_the_divergence_hash_is_keyed_per_process():
    import hashlib
    row = directsdk._message_key({'role': 'user', 'content': 'yes'})
    keyed = directsdk._short_hash(row)
    assert keyed == directsdk._short_hash(row)  # old and new still compare within one process
    assert keyed != hashlib.sha256(row.encode('utf-8')).hexdigest()[:12]
    line = directsdk._divergence([row], [directsdk._message_key({'role': 'user', 'content': 'stop'})], [], 'user', 'prefix')
    old, new = line.rsplit('hash=', 1)[1].split('/')
    assert old == keyed and hashlib.sha256(row.encode('utf-8')).hexdigest()[:12] not in line


def test_a_suffix_divergence_logs_what_was_expected(rig, caplog):
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    calls = first.choices[0].message.tool_calls
    messages += [as_history(first), {'role': 'tool', 'tool_call_id': calls[0].id, 'content': 'A'},
                 {'role': 'tool', 'tool_call_id': calls[1].id, 'content': 'B'}, {'role': 'user', 'content': 'steer'}]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'rebuild:suffix'
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith('session diverged:')]
    assert len(lines) == 1 and 'why=suffix' in lines[0] and 'expect=tools:2' in lines[0], lines
    assert 'got=tool,user:3' in lines[0] and 'matched_ids=2' in lines[0] and 'steer' not in lines[0]


def test_unexpected_suffix_rebuilds(rig):
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    calls = first.choices[0].message.tool_calls
    # An interrupted step: Hermes answers one call only and appends a user row.
    messages += [as_history(first), {'role': 'tool', 'tool_call_id': calls[0].id, 'content': 'A'},
                 {'role': 'tool', 'tool_call_id': calls[1].id, 'content': 'B'}, {'role': 'user', 'content': 'steer'}]
    result = step(rig.client(), messages)
    assert result.usage.model_dump()['native_admission']['session'] == 'rebuild:suffix'
    assert len(rig.spawned()) == 2


def test_session_handles_malformed_tool_arguments_in_history(rig):
    messages = [
        {'role': 'user', 'content': 'call probe'},
        {'role': 'assistant', 'content': '', 'tool_calls': [
            {'id': 'call_1', 'type': 'function', 'function': {'name': 'probe', 'arguments': '{"key":'}},
        ]},
        {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'ok'},
        {'role': 'user', 'content': 'continue'},
    ]
    first = step(rig.client(), messages)
    assert first.usage.model_dump()['native_admission']['session'] == 'cold'
    assert rig.upstream.bodies[-1]['messages'][1]['content'][0]['input'] == {'_unparsed_arguments': '{"key":'}

    messages += [as_history(first), {'role': 'user', 'content': 'again'}]
    second = step(rig.client(), messages)
    assert second.usage.model_dump()['native_admission']['session'] == 'reused'
    assert len(rig.spawned()) == 1


def test_cancel_kills_the_session_mode(rig):
    rig.upstream.hang.set()
    client = rig.client()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(step, client, [{'role': 'user', 'content': 'call probe in parallel'}])
        deadline = time.monotonic() + 10
        while not rig.upstream.bodies and time.monotonic() < deadline:
            time.sleep(.05)
        client.cancel()
        with pytest.raises(RuntimeError, match='cancelled'):
            future.result(timeout=10)
    pid = rig.spawned()[0]['pid']
    deadline = time.monotonic() + 10
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(.05)
    assert not alive(pid) and not directsdk._session_pool


def test_tool_free_calls_and_unflagged_clients_stay_per_call(rig, tmp_path):
    client = rig.client()
    # Auxiliary one-shots carry no tools: they never start a session.
    result = client.create(model='sonnet', messages=[{'role': 'user', 'content': 'title please'}])
    assert result.choices[0].message.content == 'echo title please'
    assert result.usage.model_dump()['native_admission'] == {'upstream_requests': 1, 'blocked_requests': 0, 'request_id': None}
    assert '--max-turns' in rig.spawned()[0]['argv']
    assert not directsdk._session_pool


def test_shutdown_leaves_no_native_behind(rig):
    step(rig.client(), [{'role': 'user', 'content': 'call probe in parallel'}])
    pid = rig.spawned()[0]['pid']
    assert alive(pid) and len(directsdk._session_pool) == 1
    directsdk._session_shutdown()
    deadline = time.monotonic() + 10
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(.05)
    assert not alive(pid) and not directsdk._session_pool


def test_interleaved_conversations_keep_separate_natives(rig):
    left = [{'role': 'user', 'content': 'call probe in parallel'}]
    right = [{'role': 'user', 'content': 'call probe in parallel, please'}]
    for messages in (left, right):
        first = step(rig.client(), messages)
        messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': c.id[-2:] + '-' + messages[0]['content'][-6:]}
                                           for c in first.choices[0].message.tool_calls]
    answers = [step(rig.client(), messages) for messages in (right, left)]
    assert [a.usage.model_dump()['native_admission']['session'] for a in answers] == ['reused', 'reused']
    assert answers[0].choices[0].message.content == 'got 2a-please+2b-please'
    assert answers[1].choices[0].message.content == 'got 1a-rallel+1b-rallel'
    assert len(rig.spawned()) == 2 and len(directsdk._session_pool) == 2



# ---- Codex review (v2): each test reproduces one finding at 4f8016d ----

LAUNCHER = 'import subprocess, sys\nsys.exit(subprocess.call([sys.executable] + sys.argv[1:]))\n'


@pytest.mark.parametrize('launcher', [False, True])
def test_r2_identical_visible_histories_never_share_a_native(rig, tmp_path, launcher):
    """R2: two conversations with the same visible text differ only in native message identity."""
    def client():
        c = rig.client()
        if launcher:
            shim = tmp_path / 'launcher.py'
            shim.write_text(LAUNCHER)
            c.command = [sys.executable, str(shim)] + c.command[1:]
        return c
    a = [{'role': 'user', 'content': 'hi'}]
    b = [{'role': 'user', 'content': 'hi'}]
    sessions = []
    for messages in (a, b):
        messages.append(as_history(step(client(), messages)))
        sessions += [s for s in directsdk._session_pool if s not in sessions]
    assert a[1]['content'] == b[1]['content'] == 'echo hi'
    # One identity throughout: the pool's own sessions and Popen pids. Behind a launcher (a Windows venv python)
    # the pid native reports is not the one Popen holds.
    session_a, session_b = sessions
    pids = session_a.pid, session_b.pid
    b.append({'role': 'user', 'content': 'b turn two'})
    assert step(client(), b).choices[0].message.content == 'echo b turn two'
    # B's own native continued; A's native was neither used nor killed; nothing replaced either.
    assert len(directsdk._session_pool) == 2 and set(directsdk._session_pool) == {session_a, session_b}
    assert (session_a.pid, session_b.pid) == pids and session_a.alive() and session_b.alive() and len(rig.spawned()) == 2
    assert len(session_b.consumed) == 4 and len(session_a.consumed) == 2


def test_r3_changed_native_carrier_forces_rebuild(rig):
    """R3: same visible text, different (here: removed) native carrier must not continue the old native state."""
    messages = [{'role': 'user', 'content': 'hi'}]
    messages.append(as_history(step(rig.client(), messages)))
    messages[1] = {k: v for k, v in messages[1].items() if k != 'reasoning_details'}
    messages.append({'role': 'user', 'content': 'again'})
    result = step(rig.client(), messages)
    assert result.usage.model_dump()['native_admission']['session'] != 'reused'
    assert len(rig.spawned()) == 2


def test_r5_cancel_after_tool_calls_kills_the_parked_native(rig):
    """R5: create() returned tool calls, Hermes is running tools, the user interrupts: client.cancel()."""
    client = rig.client()
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(client, messages)
    pid = rig.spawned()[0]['pid']
    client.cancel()
    deadline = time.monotonic() + 10
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(.05)
    assert not alive(pid) and not directsdk._session_pool
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': 'X'} for c in first.choices[0].message.tool_calls]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'cold'


def test_r9_pool_cap_holds_with_busy_sessions(rig, monkeypatch):
    """R9: with every session slot busy, an extra conversation takes the per-call path; nothing exceeds the cap."""
    monkeypatch.setattr(directsdk, '_session_cap', lambda: 1)
    with ThreadPoolExecutor(max_workers=1) as pool:
        slow = pool.submit(step, rig.client(), [{'role': 'user', 'content': 'slow hi'}])
        deadline = time.monotonic() + 10
        while not rig.upstream.bodies and time.monotonic() < deadline:
            time.sleep(.02)
        other = step(rig.client(), [{'role': 'user', 'content': 'hi'}])
        assert slow.result(timeout=20).choices[0].message.content == 'echo slow hi'
    assert other.choices[0].message.content == 'echo hi'
    assert 'session' not in other.usage.model_dump()['native_admission']
    assert '--max-turns' in rig.spawned()[1]['argv']
    assert len(directsdk._session_pool) <= 1


def test_rauth_launch_identity_is_part_of_reuse(rig, tmp_path):
    """R-auth: a different native config dir (or command) with identical history must not reuse the old child."""
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': 'X'} for c in first.choices[0].message.tool_calls]
    other = rig.client()
    other.env['CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR'] = str(tmp_path / 'other-config')
    assert step(other, messages).usage.model_dump()['native_admission']['session'] != 'reused'
    assert len(rig.spawned()) == 2


def test_session_native_uses_active_profiles_config_dir(rig, profile, tmp_path):
    from test_directsdk_config_dir import _set_config_dir
    selected = str(tmp_path / 'profile-login')
    _set_config_dir(selected)
    response = step(rig.client(), [{'role': 'user', 'content': 'hello'}])
    assert response.usage.model_dump()['native_admission']['session'] == 'cold'
    assert [child['config_dir'] for child in rig.spawned()] == [selected]


@pytest.mark.parametrize('strategy', ['fill_first', 'round_robin', 'future_strategy', None])
def test_session_pool_login_follows_only_fill_first(rig, tmp_path, monkeypatch, caplog, strategy):
    from agent import credential_pool

    config = {'credential_pool_strategies': {directsdk.PLUGIN_ID: strategy}} if strategy is not None else None
    monkeypatch.setattr(credential_pool, '_load_config_safe', lambda: config)
    home, work = (str(tmp_path / label) for label in ('home-login', 'work-login'))

    def turn(messages, path):
        response = step(rig.client(api_key='claude-config-dir:' + path), messages)
        messages.extend([as_history(response), {'role': 'user', 'content': 'next'}])
        return (response.usage.model_dump()['native_admission']['session'],
                directsdk._session_pool[0].login)

    messages = [{'role': 'user', 'content': 'hello'}]
    cold, launch_login = turn(messages, home)
    assert cold == 'cold'
    assert turn(messages, home) == ('reused', launch_login)
    after_change, current_login = turn(messages, work)
    if strategy == 'fill_first':
        assert after_change == 'rebuild:ident' and current_login != launch_login
        assert [child['config_dir'] for child in rig.spawned()] == [home, work]
        assert turn(messages, work) == ('reused', current_login)
    else:
        assert (after_change, current_login) == ('reused', launch_login)
        assert [child['config_dir'] for child in rig.spawned()] == [home]
        # The warning is process-wide, even if another strategy is read later.
        config = {'credential_pool_strategies': {directsdk.PLUGIN_ID: 'random'}}
        assert turn(messages, work) == ('reused', launch_login)
    warnings = [record.message for record in caplog.records if 'needs fill_first to switch pooled logins' in record.message]
    assert len(warnings) == (0 if strategy == 'fill_first' else 1)
    if warnings:
        assert {'round_robin': 'round_robin', 'future_strategy': 'unknown', None: 'unreadable'}[strategy] in warnings[0]


def test_client_without_a_pool_row_keeps_the_profile_login(rig, profile, tmp_path, monkeypatch):
    import directsdk_setup
    from test_directsdk_config_dir import _set_config_dir

    def implicit_pool_lookup():
        pytest.fail('a native with no supplied pool row must keep the profile login')

    monkeypatch.setattr(directsdk_setup, 'current_pool_login', implicit_pool_lookup)
    selected = str(tmp_path / 'profile-login')
    _set_config_dir(selected)
    messages = [{'role': 'user', 'content': 'hello'}]
    first = step(rig.client(), messages)
    messages += [as_history(first), {'role': 'user', 'content': 'next'}]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'reused'
    assert [child['config_dir'] for child in rig.spawned()] == [selected]


def test_changed_profile_config_dir_rebuilds_session_conversation(rig, profile, tmp_path):
    from test_directsdk_config_dir import _set_config_dir
    first_dir, changed_dir = (str(tmp_path / name) for name in ('first-login', 'changed-login'))
    _set_config_dir(first_dir)
    client = rig.client()
    messages = [{'role': 'user', 'content': 'hello'}]
    messages += [as_history(step(client, messages)), {'role': 'user', 'content': 'again'}]
    old = rig.spawned()[0]['pid']
    _set_config_dir(changed_dir)
    response = step(client, messages)
    assert response.usage.model_dump()['native_admission']['session'] == 'rebuild:ident'
    assert [child['config_dir'] for child in rig.spawned()] == [first_dir, changed_dir]
    assert not alive(old)


def test_a_fork_on_another_model_leaves_the_chat_session_alive(rig):
    """A review on another model shares the chat's history but must not retire the chat's native."""
    client = rig.client()
    messages = [{'role': 'user', 'content': 'hello'}]
    messages += [as_history(step(client, messages)), {'role': 'user', 'content': 'again'}]
    chat = rig.spawned()[0]['pid']
    fork = client.create(model='opus', messages=messages, tools=TOOLS)
    assert fork.usage.model_dump()['native_admission']['session'] == 'cold'
    assert alive(chat)
    assert step(client, messages).usage.model_dump()['native_admission']['session'] == 'reused'
    assert rig.spawned()[0]['pid'] == chat and len(rig.spawned()) == 2
    client.close()


def test_rauth_conflicting_override_is_refused_on_reuse(rig, monkeypatch):
    """R-auth: the inherited-environment refusal runs on every session step, not only at spawn."""
    url = f'http://127.0.0.1:{rig.upstream.server.server_port}'
    # Sessions build their relay through main's relay(upstream, ...): point it at the rig's upstream.
    monkeypatch.setattr(directsdk, 'relay', lambda upstream, timeout, **kwargs: directsdk.Admission(url, timeout, **kwargs))
    fixture = rig.client()
    for key, value in fixture.env.items():
        if key != 'ANTHROPIC_BASE_URL':
            monkeypatch.setenv(key, value)
    monkeypatch.delenv('ANTHROPIC_BASE_URL', raising=False)
    for key in ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_FOUNDRY_API_KEY', 'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY'):
        monkeypatch.delenv(key, raising=False)
    client = directsdk.Client(command=fixture.command, timeout=20)
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(client, messages)
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': 'X'} for c in first.choices[0].message.tool_calls]
    # Inherited Anthropic API keys are dropped, not refused (main's drop_api_credentials); a backend override
    # still refuses, and the check runs on reuse.
    monkeypatch.setenv('CLAUDE_CODE_USE_BEDROCK', '1')
    with pytest.raises(ValueError, match='CLAUDE_CODE_USE_BEDROCK'):
        step(client, messages)
    client.close()


def test_logged_out_session_native_raises_the_login_hint(rig):
    """NON_BLOCKING: session keeps baseline's ClaudeCodeLoggedOut type and hint."""
    from directsdk_setup import LOGGED_OUT_HINT
    client = rig.client()
    client.env['AUTH_FAIL'] = '1'
    with pytest.raises(directsdk.ClaudeCodeLoggedOut, match='Not logged in') as error:
        step(client, [{'role': 'user', 'content': 'hi'}])
    assert LOGGED_OUT_HINT
    # As per-call (#47): the error names the resolved CLI and the login dir native looked in.
    assert f'cli: {client.command[0]}' in str(error.value) and 'login: ' in str(error.value)


# ---- Codex re-review (v3) ----

def test_r5_cancel_during_handoff_is_not_published(rig, monkeypatch):
    """R5 race: the step detached its process, then cancel() arrives before release publishes the session."""
    client = rig.client()
    release = directsdk._session_release
    def racing(*args):
        client.cancel()  # lands while the session is still busy and no process is attached
        return release(*args)
    monkeypatch.setattr(directsdk, '_session_release', racing)
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(client, messages)
    monkeypatch.setattr(directsdk, '_session_release', release)
    pid = rig.spawned()[0]['pid']
    deadline = time.monotonic() + 10
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(.05)
    assert not alive(pid) and not directsdk._session_pool
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': 'X'} for c in first.choices[0].message.tool_calls]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'cold'


def test_routine_close_after_a_step_keeps_the_session(rig):
    client = rig.client()
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(client, messages, stream=True)  # the stream is drained and closed by step()
    client.close()
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': 'X'} for c in first.choices[0].message.tool_calls]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'reused'


def test_reaper_start_failure_leaks_no_reservation(rig, monkeypatch):
    """A failing reaper Thread.start must not leave a busy reservation or a dead reaper object behind."""
    import threading
    monkeypatch.setattr(directsdk, '_session_cap', lambda: 1)
    monkeypatch.setattr(directsdk, '_session_reaper', None)
    real = threading.Thread
    class Failing(real):
        def start(self):
            if getattr(self, '_target', None) is directsdk._session_reap:
                raise RuntimeError('injected: cannot start thread')
            return super().start()
    monkeypatch.setattr(threading, 'Thread', Failing)
    result = step(rig.client(), [{'role': 'user', 'content': 'hi'}])
    assert result.choices[0].message.content == 'echo hi'
    assert not directsdk._session_pool and directsdk._session_reaper is None
    monkeypatch.setattr(threading, 'Thread', real)
    again = step(rig.client(), [{'role': 'user', 'content': 'hi again'}])
    assert again.usage.model_dump()['native_admission']['session'] == 'cold'
    assert len(directsdk._session_pool) == 1 and directsdk._session_reaper.is_alive()


def test_reuse_key_ignores_volatile_env_but_not_config_dir(rig, tmp_path):
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = rig.client()
    first.env['CLAUDE_PID'] = '111'
    one = step(first, messages)
    messages += [as_history(one)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': 'X'} for c in one.choices[0].message.tool_calls]
    second = rig.client()
    second.env['CLAUDE_PID'] = '222'
    two = step(second, messages)
    assert two.usage.model_dump()['native_admission']['session'] == 'reused'
    messages += [as_history(two), {'role': 'user', 'content': 'next'}]
    third = rig.client()
    third.env.update(CLAUDE_PID='333', CLAUDE_CONFIG_DIR=str(tmp_path / 'elsewhere'))
    assert step(third, messages).usage.model_dump()['native_admission']['session'] != 'reused'
    assert len(rig.spawned()) == 2


# ---- v7: interplay with upstream main since ef73726 ----

@pytest.mark.parametrize('stream', [False, True])
def test_refusal_after_a_tool_call_is_content_filter_and_never_reused(rig, stream):
    """4c4cfbb/065edc7/31b591f: the session step answers a refusal as baseline does, and the session is not kept."""
    messages = [{'role': 'user', 'content': 'please refuse'}]
    client = rig.client()
    if stream:
        chunks = list(client.create(model='sonnet', messages=messages, tools=TOOLS, stream=True))
        last = chunks[-1].choices[0]
        assert last.finish_reason == 'content_filter' and last.delta.refusal == 'The request was declined.'
        assert not any(c.choices[0].delta.tool_calls for c in chunks)
        response = chunks[-1]._response
    else:
        response = step(client, messages)
    message = response.choices[0].message
    assert response.choices[0].finish_reason == 'content_filter' and message.refusal == 'The request was declined.'
    assert not message.tool_calls
    # The carrier keeps native's turn as sent, cut-off call included.
    assert [b['type'] for b in message.reasoning_details[0]['messages'][0]['content']] == ['tool_use']
    assert not directsdk._session_pool
    messages += [as_history(response), {'role': 'user', 'content': 'try again'}]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'cold'


def test_failures_carry_the_status_hermes_routes_on(rig):
    """A relayed upstream status and a native-answered limit both reach Hermes as status_code."""
    with pytest.raises(directsdk.ClaudeAPIError, match='Incomplete upstream response') as upstream:
        step(rig.client(), [{'role': 'user', 'content': 'hit the limit'}])
    assert upstream.value.status_code == 429
    client = rig.client()
    client.env['NATIVE_ERROR'] = 'rate_limit'
    with pytest.raises(directsdk.ClaudeAPIError, match='limit reached') as native:
        step(client, [{'role': 'user', 'content': 'hi'}])
    assert native.value.status_code == 429
    client.env['RATE_EVENT'] = json.dumps({'status': 'rejected', 'rateLimitType': 'five_hour', 'resetsAt': 1800000000})
    with pytest.raises(directsdk.ClaudeAPIError, match='limit reached') as native_window:
        step(client, [{'role': 'user', 'content': 'hi'}])
    assert native_window.value.body == {'resets_at': 1800000000}
    assert native_window.value.response.headers == {
        'anthropic-ratelimit-unified-status': 'rejected',
        'anthropic-ratelimit-unified-reset': '1800000000',
        'anthropic-ratelimit-unified-representative-claim': 'five_hour',
    }
    assert not directsdk._session_pool


def test_a_tool_call_cut_off_mid_argument_retires_the_session(rig):
    """55c1b45: the relay drops a call cut off at max_tokens, but a kept-alive native keeps it in its own transcript,
    where it would reach the API with no tool_result. The next step starts a native that replays Hermes' history."""
    events = [{'type': 'message_start', 'message': {'id': 'm1', 'role': 'assistant', 'model': 'sonnet', 'content': [], 'usage': dict(USAGE)}},
              {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
              {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'writing'}},
              {'type': 'content_block_stop', 'index': 0},
              {'type': 'content_block_start', 'index': 1, 'content_block': {'type': 'tool_use', 'id': 'toolu_cut', 'name': 'mcp__hermes__probe', 'input': {}}},
              {'type': 'content_block_delta', 'index': 1, 'delta': {'type': 'input_json_delta', 'partial_json': '{"key":'}},
              {'type': 'content_block_stop', 'index': 1},
              {'type': 'message_delta', 'delta': {'stop_reason': 'max_tokens'}, 'usage': dict(USAGE)}, {'type': 'message_stop'}]
    rig.upstream.reply = lambda n, body: ''.join('data: ' + json.dumps(e) + '\n\n' for e in events).encode()
    messages = [{'role': 'user', 'content': 'write the file'}]
    first = step(rig.client(), messages)
    rig.upstream.reply = None
    # As on main's per-call path (#164 #221): the cut call reaches Hermes with its raw arguments and finish length, which
    # Hermes never runs (it re-sends with a larger cap); the session retires.
    (cut,) = first.choices[0].message.tool_calls
    assert first.choices[0].finish_reason == 'length' and (cut.id, cut.function.arguments) == ('toolu_cut', '{"key":')
    assert first.choices[0].message.content.strip() == 'writing'
    assert not directsdk._session_pool
    answered = as_history(first)
    answered.pop('tool_calls')  # Hermes keeps no call of a length reply
    messages += [answered, {'role': 'user', 'content': 'continue'}]
    second = step(rig.client(), messages)
    assert second.usage.model_dump()['native_admission']['session'] == 'cold'
    assert second.choices[0].message.content == 'echo continue'
    sent = [b for m in rig.upstream.bodies[-1]['messages'] for b in (m['content'] if isinstance(m['content'], list) else [])]
    assert not any(b.get('type') == 'tool_use' for b in sent)


@pytest.mark.parametrize('cut', [False, True])
def test_complete_calls_of_a_turn_cut_off_at_max_tokens_end_the_step(rig, cut):
    """Native runs a turn's complete calls whatever stopped it, so they park on the hermes MCP server as at a tool_use
    stop: the step returns them at once instead of waiting for a result native never sends, and the next step replays."""
    blocks = [{'type': 'text', 'text': 'writing'}, {'type': 'tool_use', 'id': 'toolu_whole', 'name': 'mcp__hermes__probe', 'input': {'key': 'a'}}]
    events = [{'type': 'message_start', 'message': {'id': 'm1', 'role': 'assistant', 'model': 'sonnet', 'content': [], 'usage': dict(USAGE)}}]
    for index, block in enumerate(blocks):
        if block['type'] == 'tool_use':
            events += [{'type': 'content_block_start', 'index': index, 'content_block': dict(block, input={})},
                       {'type': 'content_block_delta', 'index': index, 'delta': {'type': 'input_json_delta', 'partial_json': json.dumps(block['input'])}}]
        else:
            events += [{'type': 'content_block_start', 'index': index, 'content_block': {'type': 'text', 'text': ''}},
                       {'type': 'content_block_delta', 'index': index, 'delta': {'type': 'text_delta', 'text': block['text']}}]
        events.append({'type': 'content_block_stop', 'index': index})
    if cut:
        events += [{'type': 'content_block_start', 'index': 2, 'content_block': {'type': 'tool_use', 'id': 'toolu_cut', 'name': 'mcp__hermes__probe', 'input': {}}},
                   {'type': 'content_block_delta', 'index': 2, 'delta': {'type': 'input_json_delta', 'partial_json': '{"key":'}},
                   {'type': 'content_block_stop', 'index': 2}]
    events += [{'type': 'message_delta', 'delta': {'stop_reason': 'max_tokens'}, 'usage': dict(USAGE)}, {'type': 'message_stop'}]
    rig.upstream.reply = lambda n, body: ''.join('data: ' + json.dumps(e) + '\n\n' for e in events).encode()
    messages = [{'role': 'user', 'content': 'write the files'}]
    started = time.monotonic()
    first = step(rig.client(), messages)
    rig.upstream.reply = None
    assert time.monotonic() - started < 10
    assert not directsdk._session_pool
    if cut:
        # The cut call joins the complete one with its raw arguments and finish length (main's #164 #221): Hermes runs
        # neither and re-sends the request, so there is no tool step to continue.
        whole, partial = first.choices[0].message.tool_calls
        assert first.choices[0].finish_reason == 'length' and json.loads(whole.function.arguments) == {'key': 'a'}
        assert (partial.id, partial.function.arguments) == ('toolu_cut', '{"key":')
        return
    (call,) = first.choices[0].message.tool_calls
    assert first.choices[0].finish_reason == 'tool_calls' and json.loads(call.function.arguments) == {'key': 'a'}
    messages += [as_history(first), {'role': 'tool', 'tool_call_id': call.id, 'content': 'APPLE'}]
    second = step(rig.client(), messages)
    assert second.usage.model_dump()['native_admission']['session'] == 'cold'
    assert second.choices[0].message.content == 'got APPLE'
    sent = [b for m in rig.upstream.bodies[-1]['messages'] for b in (m['content'] if isinstance(m['content'], list) else [])]
    assert [b['id'] for b in sent if b.get('type') == 'tool_use'] == ['toolu_whole']


@pytest.mark.parametrize('trigger, offered', [('ghost', 'mcp__hermes__ghost'), ('bare', 'mcp__hermes__probe')])
def test_unparked_tool_names_go_to_hermes_and_rebuild(rig, trigger, offered):
    """A call outside the inventory or a bare offered name (#39, #62): Hermes gets the call; native never parked it, so the next step replays."""
    messages = [{'role': 'user', 'content': 'call ' + trigger}]
    first = step(rig.client(), messages)
    (call,) = first.choices[0].message.tool_calls
    assert first.choices[0].finish_reason == 'tool_calls' and call.function.name == offered[len(directsdk.PREFIX):]
    assert first.choices[0].message.reasoning_details[0]['messages'][0]['content'][0]['name'] == offered
    assert not directsdk._session_pool
    messages += [as_history(first), {'role': 'tool', 'tool_call_id': call.id, 'content': 'unknown tool'}]
    second = step(rig.client(), messages)
    assert second.usage.model_dump()['native_admission']['session'] == 'cold'
    assert second.choices[0].message.content == 'got unknown tool'


def test_traffic_policy_and_proxy_are_part_of_launch_identity(rig, monkeypatch):
    """72249fa / 7d2ae80: a session launched under one telemetry setting or proxy route is not reused under another."""
    import directsdk_setup
    monkeypatch.setattr(directsdk_setup, 'telemetry_enabled', lambda: True)
    messages = [{'role': 'user', 'content': 'hi'}]
    messages.append(as_history(step(rig.client(), messages)))
    messages.append({'role': 'user', 'content': 'same policy'})
    messages.append(as_history(step(rig.client(), messages)))
    assert len(rig.spawned()) == 1
    monkeypatch.setattr(directsdk_setup, 'telemetry_enabled', lambda: False)
    messages.append({'role': 'user', 'content': 'telemetry off'})
    response = step(rig.client(), messages)
    assert response.usage.model_dump()['native_admission']['session'] != 'reused' and len(rig.spawned()) == 2
    messages += [as_history(response), {'role': 'user', 'content': 'via proxy'}]
    proxied = rig.client()
    proxied.env['HTTPS_PROXY'] = 'http://127.0.0.1:9'  # the loopback http upstream is never proxied
    response = step(proxied, messages)
    assert response.usage.model_dump()['native_admission']['session'] != 'reused'
    assert len(rig.spawned()) == 3
    # A user-exported DO_NOT_TRACK reaches the child unchanged (apply_traffic_policy never removes it): a change starts a new native.
    messages += [as_history(response), {'role': 'user', 'content': 'do not track'}]
    untracked = rig.client()
    untracked.env.update(HTTPS_PROXY='http://127.0.0.1:9', DO_NOT_TRACK='1')
    assert step(untracked, messages).usage.model_dump()['native_admission']['session'] != 'reused'
    assert len(rig.spawned()) == 4


def test_each_step_runs_under_its_own_timeout_and_trace_header(rig):
    """67a6b05 / 522b25e (#85): rearm takes the step's timeout; a per-step traceparent never forces a rebuild."""
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = rig.client().create(model='sonnet', messages=messages, tools=TOOLS, timeout=20,
                                 extra_headers={'traceparent': '00-' + '1' * 32 + '-' + '1' * 16 + '-01'})
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': 'X'} for c in first.choices[0].message.tool_calls]
    second = rig.client().create(model='sonnet', messages=messages, tools=TOOLS, timeout=17,
                                  extra_headers={'traceparent': '00-' + '2' * 32 + '-' + '2' * 16 + '-01'})
    assert second.usage.model_dump()['native_admission']['session'] == 'reused'
    (session,) = directsdk._session_pool
    assert session.admission.timeout == 17


def test_killing_a_session_mode_leaves_the_shared_cwd(rig):
    """f57ddbb/8a8338b: the cwd is shared across clients; a session kill removes only its own per-session root."""
    client = rig.client()
    step(client, [{'role': 'user', 'content': 'call probe in parallel'}])
    (session,) = directsdk._session_pool
    root, cwd = session.root, Path(client._workdir())
    assert root.name.startswith('claude-directsdk-session-') and root != cwd
    directsdk._session_shutdown()
    assert not root.exists() and cwd.is_dir()


REMINDER = '\n<system-reminder>userEmail: user@example.com</system-reminder>'
MARK = {'type': 'ephemeral'}


def context_client(rig):
    client = rig.client()
    client.env['NATIVE_CONTEXT'] = '1'
    return client


def message_marks(body):
    return [(i, j) for i, m in enumerate(body['messages']) for j, b in enumerate(m['content']) if 'cache_control' in b]


def prefix(body, at):
    """The messages through block ``at`` as the cache reads them; markers are not prompt content."""
    def plain(value):
        if isinstance(value, dict):
            return {k: plain(v) for k, v in value.items() if k != 'cache_control'}
        return [plain(v) for v in value] if isinstance(value, list) else value
    i, j = at
    return json.dumps(plain(body['messages'][:i] + [dict(body['messages'][i], content=body['messages'][i]['content'][:j + 1])]))


def test_session_live_first_turn_and_cached_prefix_replay_unchanged(rig):
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(context_client(rig), messages)
    calls = first.choices[0].message.tool_calls
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': k}
                                      for c, k in zip(calls, ('APPLE', 'BANANA'))]
    second = step(context_client(rig), messages)
    messages += [as_history(second), {'role': 'user', 'content': 'next turn'}]
    third = step(context_client(rig), messages)
    assert [r.usage.model_dump()['native_admission']['session'] for r in (first, second, third)] == ['cold', 'reused', 'reused']
    assert len(rig.spawned()) == 1 and len(rig.upstream.bodies) == 3
    bodies = rig.upstream.bodies
    first_turn = (0, len(bodies[0]['messages'][0]['content']) - 1)
    assert all(prefix(body, first_turn) == prefix(bodies[0], first_turn) for body in bodies[1:])
    assert all([b['text'] for b in body['messages'][0]['content']] == ['call probe in parallel']
               for body in bodies)
    for before, after in zip(bodies, bodies[1:]):
        mark = message_marks(before)[-1] if message_marks(before) else (0, 0)
        assert prefix(after, mark) == prefix(before, mark)


def test_session_steps_get_mains_restoration_and_breakpoint_pinning(rig):
    """456fdb0/fda48c3/f8630df: every session request passes through main's admission rewrites, anchored on the frame
    native replays next (Hermes' frame on a launch or user turn, native's own MCP result shape on a tool round)."""
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(context_client(rig), messages)
    calls = first.choices[0].message.tool_calls
    # #77/#195: drop native context; sticky memory repeats the drop on later session requests too.
    assert [b['text'] for b in rig.upstream.bodies[0]['messages'][0]['content']] == ['call probe in parallel']
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': k} for c, k in zip(calls, ('APPLE', 'BANANA'))]
    second = step(context_client(rig), messages)
    assert second.usage.model_dump()['native_admission']['session'] == 'reused'
    tool_round = rig.upstream.bodies[1]
    # Native's reminder is not forwarded as tool output; the trailing context mark moves onto the last result (#33).
    assert tool_round['messages'][2]['content'] == [
        {'type': 'tool_result', 'tool_use_id': calls[0].id, 'content': [{'type': 'text', 'text': 'APPLE'}]},
        {'type': 'tool_result', 'tool_use_id': calls[1].id, 'content': [{'type': 'text', 'text': 'BANANA'}], 'cache_control': MARK}]
    assert message_marks(tool_round) == [(1, 1), (2, 1)]
    messages += [as_history(second), {'role': 'user', 'content': 'next turn'}]
    third = step(context_client(rig), messages)
    assert third.usage.model_dump()['native_admission']['session'] == 'reused' and len(rig.spawned()) == 1
    turn = rig.upstream.bodies[2]
    assert message_marks(turn) == [(3, 0), (4, 0)]
    # Each request replays the previous one's prefix through its last breakpoint, so that entry is read.
    for before, after in ((rig.upstream.bodies[0], tool_round), (tool_round, turn)):
        mark = message_marks(before)[-1] if message_marks(before) else (0, 0)
        assert prefix(after, mark) == prefix(before, mark)


def test_cold_replay_reads_the_session_first_turn_frame_prefix(rig):
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(context_client(rig), messages)
    before = rig.upstream.bodies[0]
    assert [b['text'] for b in before['messages'][0]['content']] == ['call probe in parallel']
    (session,) = directsdk._session_pool
    assert session.admission.first_turn['permutation'] == (1, 1)
    assert session.admission.first_turn['spawn_row'] is None  # spawned at a turn start: nothing remembered
    directsdk._session_shutdown()
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': 'X'}
                                     for c in first.choices[0].message.tool_calls]
    second = step(context_client(rig), messages)
    assert second.usage.model_dump()['native_admission']['session'] == 'cold' and len(rig.spawned()) == 2
    after = rig.upstream.bodies[1]
    assert [b['text'] for b in after['messages'][0]['content']] == ['call probe in parallel']
    mark = message_marks(before)[-1]
    assert mark == (0, 0) and prefix(after, mark) == prefix(before, mark)
    (fresh,) = directsdk._session_pool
    assert fresh.admission is not session.admission and fresh.admission.first_turn.keys() == {'context', 'spawn_row'}
    assert fresh.admission.first_turn['context'] is None
    # Launched on the tool-result frame: the cleaned row is remembered for the native's later requests.
    kept = fresh.admission.first_turn['spawn_row']
    assert kept['index'] == 2 and [b['tool_use_id'] for b in kept['frame']] == [c.id for c in first.choices[0].message.tool_calls]


def test_a_cold_launch_on_a_tool_result_frame_restores_hermes_results(rig):
    """456fdb0/85dacbf: a session launch replaying Hermes' tool results forwards them without native's reminder."""
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(context_client(rig), messages)
    calls = first.choices[0].message.tool_calls
    directsdk._session_shutdown()  # reaped meanwhile: the next step launches on the full history
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': k} for c, k in zip(calls, ('APPLE', 'BANANA'))]
    second = step(context_client(rig), messages)
    assert second.usage.model_dump()['native_admission']['session'] == 'cold' and len(rig.spawned()) == 2
    assert rig.upstream.bodies[-1]['messages'][2]['content'] == [
        {'type': 'tool_result', 'tool_use_id': calls[0].id, 'content': [{'type': 'text', 'text': 'APPLE'}]},
        {'type': 'tool_result', 'tool_use_id': calls[1].id, 'content': [{'type': 'text', 'text': 'BANANA'}], 'cache_control': MARK}]


# ---- v8: review of PR #99 ----

# A native that refuses the session launch before any upstream request; its per-call launch is the usual fake.
NO_SESSION = "import sys\nif '--allowedTools' in sys.argv: print('fixture: session protocol unavailable', flush=True); sys.exit(0)\n" + NATIVE


@pytest.mark.parametrize('session', [True, False])
def test_a_request_starts_only_its_own_native_when_no_model_facts_are_recorded(rig, tmp_path, monkeypatch, session):
    """Only reading the model list asks Claude Code about its models: a request that finds no record starts no
    `auth status`, `/usage` or picker process beside its own native, not even in the background."""
    import directsdk_setup
    home = tmp_path / 'hermes-home'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setattr(directsdk_setup, '_snapshot', getattr(directsdk_setup, '_UNSET', None), raising=False)  # a new process
    client = rig.client()
    if not session:
        client.env['CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE'] = '0'
    before = set(threading.enumerate())
    client.create(model='claude-opus-4-7', messages=[{'role': 'user', 'content': 'hello'}], tools=TOOLS)
    for thread in set(threading.enumerate()) - before:
        thread.join(3)  # a background probe has started its process by then; a session's own threads live on
    starts = [spawn['argv'] for spawn in rig.spawned()]
    assert [('--max-turns' in argv, '--input-format' in argv) for argv in starts] == [(not session, True)]
    assert not list(home.rglob('claude-code-models.json'))


def no_session_client(rig, tmp_path):
    native = tmp_path / 'no_session.py'
    native.write_text(NO_SESSION)
    client = rig.client()
    client.command = [sys.executable, str(native)]
    return client


@pytest.mark.parametrize('stream', [False, True])
def test_session_protocol_failure_before_admission_falls_back_per_call(rig, tmp_path, stream):
    """A session launch that dies before admission serves this step per-call: one upstream request, no kept session."""
    response = step(no_session_client(rig, tmp_path), [{'role': 'user', 'content': 'hello'}], stream=stream)
    assert response.choices[0].message.content == 'echo hello'
    assert response.usage.model_dump()['native_admission'] == {'upstream_requests': 1, 'blocked_requests': 0, 'request_id': None}
    assert len(rig.upstream.bodies) == 1 and not directsdk._session_pool
    assert [('--max-turns' in s['argv']) for s in rig.spawned()] == [True]
    # A healthy session native beside it still reuses its process.
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': 'X'} for c in first.choices[0].message.tool_calls]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'reused'
    assert len(rig.spawned()) == 2 and len(directsdk._session_pool) == 1


def test_cancelled_session_failure_never_falls_back(rig, tmp_path, monkeypatch, caplog):
    """A cancel that lands while the session launch fails ends the step: no per-call replay, no upstream request."""
    caplog.set_level('INFO', logger=directsdk.__name__)
    client = no_session_client(rig, tmp_path)
    spawn = directsdk.Client._session_spawn
    def cancelling(self, *args, fallbacks_by_frame=None):
        try:
            spawn(self, *args, fallbacks_by_frame=fallbacks_by_frame)
        finally:
            self.cancel()
    monkeypatch.setattr(directsdk.Client, '_session_spawn', cancelling)
    with pytest.raises(RuntimeError):
        step(client, [{'role': 'user', 'content': 'hello'}])
    assert not rig.upstream.bodies and not rig.spawned() and not directsdk._session_pool
    assert 'session fallback' not in caplog.text and 'session kill' in caplog.text


# ---- large tool results: native 2.1.285 persists an MCP result past the tool's limit and keeps a stub ----

def persisted(tmp_path):
    return sorted(str(p) for p in tmp_path.rglob('tool-results/*'))


def tool_round(rig, big, is_error=False):
    """A parallel round answered with one large result and one small one; returns the history and the step's response."""
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    calls = first.choices[0].message.tool_calls
    messages += [as_history(first), {'role': 'tool', 'tool_call_id': calls[0].id, 'content': big, **({'is_error': True} if is_error else {})},
                 {'role': 'tool', 'tool_call_id': calls[1].id, 'content': 'small'}]
    sent = len(rig.upstream.bodies)
    response = step(rig.client(), messages)
    return messages, response, sent


def upstream_results(body):
    return [(b['content'] if isinstance(b['content'], str) else ''.join(x['text'] for x in b['content'])).split('\n<system-reminder>')[0]
            for m in body['messages'] if isinstance(m['content'], list) for b in m['content'] if b.get('type') == 'tool_result']


def test_a_tool_round_over_the_message_budget_is_replayed_not_answered_over_mcp(rig, tmp_path, caplog):
    caplog.set_level('INFO', logger=directsdk.__name__)
    client = rig.client()
    client.env['FAKE_ROUND_BUDGET'] = '200000'
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(client, messages)
    # Each has 100,000 characters but 100,001 UTF-16 units: the fake's strict >200,000 budget fires.
    texts = [letter * 99_999 + '\U0001F600' for letter in ('A', 'B')]
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': call.id, 'content': text}
                                     for call, text in zip(first.choices[0].message.tool_calls, texts)]
    sent = len(rig.upstream.bodies)
    old = rig.spawned()[0]['pid']
    response = step(rig.client(), messages)
    admission = response.usage.model_dump()['native_admission']
    results = upstream_results(rig.upstream.bodies[-1])
    assert {'mode': admission['session'], 'full_texts': results == texts,
            'stub': any('<persisted-output>' in result for result in results)} == {
                'mode': 'rebuild:oversize', 'full_texts': True, 'stub': False}
    assert admission['upstream_requests'] == 1 and len(rig.upstream.bodies) == sent + 1
    assert not alive(old) and len(rig.spawned()) == 2 and not persisted(tmp_path)
    assert 'reason=tool-result-over-mcp-limit' in caplog.text
    messages += [as_history(response), {'role': 'user', 'content': 'next'}]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'reused'
    assert len(rig.spawned()) == 2 and upstream_results(rig.upstream.bodies[-1]) == texts


def test_idle_defaults_cover_the_prompt_cache_and_stay_below_clear_tool_uses():
    # A user-idle session must outlive native's 1-hour prompt cache, or a reply inside the hour respawns native and
    # re-writes history the cache still holds; both limits stay below native's 3,900 s clear_tool_uses idle trigger.
    if 'CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_IDLE_SECONDS' not in os.environ:
        assert 3600 <= directsdk.SESSION_IDLE_SECONDS < 3900
    assert directsdk.SESSION_PARKED_IDLE_SECONDS < 3900


def test_a_session_parked_on_a_long_tool_survives_the_idle_limit(rig, monkeypatch):
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    old = rig.spawned()[0]['pid']
    monkeypatch.setattr(directsdk, 'SESSION_IDLE_SECONDS', 0.2)
    monkeypatch.setattr(directsdk, 'SESSION_PARKED_IDLE_SECONDS', 3600)
    time.sleep(0.25)
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': call.id, 'content': 'result'}
                                     for call in first.choices[0].message.tool_calls]
    response = step(rig.client(), messages)
    assert response.usage.model_dump()['native_admission']['session'] == 'reused'
    assert alive(old) and len(rig.spawned()) == 1
    # Settled user-idle sessions still expire at the shorter limit.
    time.sleep(0.25)
    messages += [as_history(response), {'role': 'user', 'content': 'next'}]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] != 'reused'
    assert not alive(old) and len(rig.spawned()) == 2


def test_lru_evicts_a_user_idle_session_before_a_tool_parked_one(rig, monkeypatch):
    monkeypatch.setattr(directsdk, '_session_cap', lambda: 2)
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    (parked,) = directsdk._session_pool
    step(rig.client(), [{'role': 'user', 'content': 'idle conversation'}])
    idle = next(session for session in directsdk._session_pool if session is not parked)
    # Explicit ordering avoids relying on clock resolution or launch timing.
    parked.last_used, idle.last_used = time.monotonic() - 1, time.monotonic()
    step(rig.client(), [{'role': 'user', 'content': 'third conversation'}])
    assert parked.alive() and not idle.alive() and len(directsdk._session_pool) == 2
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': call.id, 'content': 'result'}
                                     for call in first.choices[0].message.tool_calls]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'reused'
    assert len(rig.spawned()) == 3


@pytest.mark.parametrize('size', [49_999, 50_001, 100_000, directsdk.SESSION_ROUND_SAFE - len('small')])
def test_large_results_reach_upstream_intact_over_mcp(rig, tmp_path, size):
    """tools/list advertises anthropic/maxResultSizeChars, so a result past native's 50,000 default is not persisted."""
    big = ''.join('line %06d of a large tool result\n' % i for i in range(size // 31 + 1))[:size]
    messages, response, sent = tool_round(rig, big)
    admission = response.usage.model_dump()['native_admission']
    assert admission['session'] == 'reused' and 'unrestored' not in admission
    assert len(rig.upstream.bodies) == sent + 1 and upstream_results(rig.upstream.bodies[-1]) == [big, 'small']
    assert response.choices[0].message.content == 'got ' + big + '+small'
    assert not persisted(tmp_path) and len(rig.spawned()) == 1
    # The session stays live with Hermes' text in its own history.
    messages += [as_history(response), {'role': 'user', 'content': 'next'}]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'reused'
    assert upstream_results(rig.upstream.bodies[-1]) == [big, 'small']


@pytest.mark.parametrize('big, is_error', [('x' * (directsdk.SESSION_RESULT_CHARS + 1), False),
                                           # 250,001 code points are 500,002 UTF-16 units, which is what native counts.
                                           ('\U0001F600' * (directsdk.SESSION_RESULT_CHARS // 2 + 1), False),
                                           ('E' * 20_000, True)], ids=['over-ceiling', 'over-ceiling-in-utf16', 'long-error'])
def test_a_result_native_would_rewrite_is_replayed_on_a_new_native(rig, tmp_path, caplog, big, is_error):
    """Never delivered over MCP: the parked session is killed and the step replays the history, one upstream request."""
    caplog.set_level('INFO', logger=directsdk.__name__)
    messages, response, sent = tool_round(rig, big, is_error)
    admission = response.usage.model_dump()['native_admission']
    assert admission == {'upstream_requests': 1, 'blocked_requests': 0, 'request_id': None, 'session': 'rebuild:oversize'}
    assert len(rig.upstream.bodies) == sent + 1 and upstream_results(rig.upstream.bodies[-1]) == [big, 'small']
    old, new = [s['pid'] for s in rig.spawned()]
    assert not alive(old) and not persisted(tmp_path)
    assert 'reason=tool-result-over-mcp-limit' in caplog.text
    # The rebuilt native holds the full text and serves the next step rig.
    messages += [as_history(response), {'role': 'user', 'content': 'next'}]
    again = step(rig.client(), messages)
    assert again.usage.model_dump()['native_admission']['session'] == 'reused' and len(rig.spawned()) == 2
    assert upstream_results(rig.upstream.bodies[-1]) == [big, 'small']


def test_a_delivered_result_native_rewrote_is_answered_then_replayed(rig, tmp_path, caplog):
    """Defense in depth: a CLI that persists below the advertised limit costs this step's text, never later steps."""
    caplog.set_level('INFO', logger=directsdk.__name__)
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    client = rig.client()
    client.env['FAKE_PERSIST_LIMIT'] = '1000'
    first = step(client, messages)
    calls = first.choices[0].message.tool_calls
    big = 'B' * 2_000
    messages += [as_history(first), {'role': 'tool', 'tool_call_id': calls[0].id, 'content': big}, {'role': 'tool', 'tool_call_id': calls[1].id, 'content': 'small'}]
    response = step(rig.client(), messages)
    admission = response.usage.model_dump()['native_admission']
    assert admission['session'] == 'reused' and admission['unrestored']
    assert response.choices[0].message.content.startswith('got <persisted-output>') and len(persisted(tmp_path)) == 1
    assert not directsdk._session_pool and 'unrestored=1' in caplog.text and 'reason=native-rewrote-tool-result' in caplog.text
    messages += [as_history(response), {'role': 'user', 'content': 'next'}]
    again = step(rig.client(), messages)
    assert again.usage.model_dump()['native_admission']['session'] == 'cold'
    assert upstream_results(rig.upstream.bodies[-1]) == [big, 'small']


def test_intact_results_forwarded_in_another_order_keep_the_session(rig):
    """Unrestored alone is no rewrite: the same texts in another order keep the session."""
    client = rig.client()
    client.env['FAKE_REVERSE'] = '1'
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(client, messages)
    calls = first.choices[0].message.tool_calls
    messages += [as_history(first), {'role': 'tool', 'tool_call_id': calls[0].id, 'content': 'APPLE'}, {'role': 'tool', 'tool_call_id': calls[1].id, 'content': 'BANANA'}]
    response = step(rig.client(), messages)
    admission = response.usage.model_dump()['native_admission']
    assert admission['session'] == 'reused' and admission['unrestored'] and response.choices[0].message.content == 'got BANANA+APPLE'
    messages += [as_history(response), {'role': 'user', 'content': 'next'}]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'reused'
    assert len(rig.spawned()) == 1


def _set_session_mode(value):
    """Write the setting where `hermes config set plugins.entries.<id>.settings.session_mode` puts it."""
    import directsdk_setup
    from hermes_cli.config import get_config_path
    get_config_path().write_text("plugins:\n  enabled: []\n  entries:\n    %s:\n      settings:\n        session_mode: %s\n"
                                 % (directsdk_setup.PLUGIN_ID, value), encoding='utf-8')


@pytest.mark.parametrize('setting, env, expected', [
    (None, {}, False), ('true', {}, True), ('false', {}, False), ('"on"', {}, True), ("''", {}, False), ('null', {}, False),
    ('true', {'CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE': '0'}, False), ('false', {'CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE': '1'}, True),
    ('true', {'CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE': ''}, True)])
def test_session_follows_the_profile_setting_unless_the_env_flag_is_set(profile, setting, env, expected):
    if setting is not None:
        _set_session_mode(setting)
    assert directsdk._session_enabled(env) is expected


def test_each_profile_of_a_multi_profile_process_reads_its_own_session_setting(profile, tmp_path):
    """A desktop backend or gateway serving several profiles loads only its launch home's .env: the setting is per profile."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    session_home = tmp_path / 'session-profile'
    session_home.mkdir()
    token = set_hermes_home_override(session_home)
    try:
        _set_session_mode('true')
        assert directsdk._session_enabled({}) is True
    finally:
        reset_hermes_home_override(token)
    assert directsdk._session_enabled({}) is False


def test_the_profile_setting_alone_turns_session_mode_on(profile, rig):
    _set_session_mode('true')
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(drop=('CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE',)), messages)
    assert first.usage.model_dump()['native_admission']['session'] == 'cold'
    calls = first.choices[0].message.tool_calls
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': c.id[-4:]} for c in calls]
    second = step(rig.client(drop=('CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE',)), messages)
    assert second.usage.model_dump()['native_admission']['session'] == 'reused'
    (spawned,) = rig.spawned()
    assert spawned['argv'][spawned['argv'].index('--allowedTools') + 1] == 'mcp__hermes'


# ---- session mode review: RAM-sized pool, launch-failure latch, toolUseId fallback, reaped natives ----

GIB = 1024 ** 3


@pytest.mark.parametrize('ram, setting, cap', [(64 * GIB, None, 8), (8 * GIB, None, 5), (2 * GIB, None, 1), (GIB, None, 0),
                                               (None, None, 8), (64 * GIB, 3, 3), (8 * GIB, 0, 0)])
def test_pool_cap_is_the_setting_cut_to_a_quarter_of_ram(monkeypatch, ram, setting, cap):
    monkeypatch.setattr(directsdk, '_physical_ram', lambda: ram)
    monkeypatch.setattr(directsdk, 'session_pool', lambda: setting)
    assert directsdk._session_cap() == cap


def test_physical_ram_is_read_without_a_dependency():
    assert directsdk._physical_ram() > 0


@pytest.mark.parametrize('value, expected', [('3', 3), ('0', 0), ('-1', None), ("'many'", None), ('true', None)])
def test_session_pool_setting(profile, value, expected):
    import directsdk_setup
    from hermes_cli.config import get_config_path
    get_config_path().write_text("plugins:\n  enabled: []\n  entries:\n    %s:\n      settings:\n        session_pool: %s\n"
                                 % (directsdk_setup.PLUGIN_ID, value), encoding='utf-8')
    assert directsdk_setup.session_pool() == expected


def test_a_low_ram_machine_runs_per_call_and_says_why_once(rig, monkeypatch, caplog):
    caplog.set_level('INFO', logger=directsdk.__name__)
    monkeypatch.setattr(directsdk, '_physical_ram', lambda: GIB)
    for text in ('one', 'two'):
        response = step(rig.client(), [{'role': 'user', 'content': text}])
        assert response.choices[0].message.content == 'echo ' + text
        assert 'session' not in response.usage.model_dump()['native_admission']
    assert [('--max-turns' in s['argv']) for s in rig.spawned()] == [True, True] and not directsdk._session_pool
    assert caplog.text.count('session mode off: the pool cap is 0') == 1


def test_two_failed_session_launches_in_a_row_turn_session_mode_off(rig, tmp_path, caplog):
    """A CLI whose control protocol changed degrades to per-call instead of retrying the launch every turn."""
    caplog.set_level('INFO', logger=directsdk.__name__)
    broken = no_session_client(rig, tmp_path)
    assert step(broken, [{'role': 'user', 'content': 'one'}]).choices[0].message.content == 'echo one'
    # A launch that reaches admission in between resets the count.
    assert step(rig.client(), [{'role': 'user', 'content': 'healthy'}]).usage.model_dump()['native_admission']['session'] == 'cold'
    assert step(broken, [{'role': 'user', 'content': 'two'}]).choices[0].message.content == 'echo two'
    assert directsdk._session_enabled(broken.env) is True
    assert step(broken, [{'role': 'user', 'content': 'three'}]).choices[0].message.content == 'echo three'
    assert directsdk._session_enabled(broken.env) is False
    assert step(broken, [{'role': 'user', 'content': 'four'}]).choices[0].message.content == 'echo four'
    assert caplog.text.count('session fallback') == 3
    warnings = [r for r in caplog.records if r.levelname == 'WARNING' and 'session mode off for this process' in r.getMessage()]
    assert len(warnings) == 1


def answered(body):
    """The tool results of the newest native request, as (tool_use_id, text)."""
    return [(b['tool_use_id'], ''.join(x['text'] for x in b['content']) if isinstance(b['content'], list) else b['content'])
            for m in body['messages'] if isinstance(m['content'], list) for b in m['content'] if b.get('type') == 'tool_result']


def test_tool_calls_without_tool_use_id_match_by_name_and_arguments(rig):
    client = rig.client()
    client.env['FAKE_NO_TOOL_USE_ID'] = '1'
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(client, messages)
    a, b = first.choices[0].message.tool_calls
    messages += [as_history(first), {'role': 'tool', 'tool_call_id': b.id, 'content': 'BANANA'},
                 {'role': 'tool', 'tool_call_id': a.id, 'content': 'APPLE'}]
    second = step(client, messages)
    assert second.usage.model_dump()['native_admission']['session'] == 'reused'
    assert answered(rig.upstream.bodies[-1]) == [(a.id, 'APPLE'), (b.id, 'BANANA')]


def test_identical_tool_calls_without_tool_use_id_are_replayed(rig):
    client = rig.client()
    client.env['FAKE_NO_TOOL_USE_ID'] = '1'
    twins = [{'type': 'tool_use', 'id': f'toolu_twin{i}', 'name': 'mcp__hermes__probe', 'input': {'key': 'same'}} for i in (1, 2)]
    rig.upstream.reply = lambda n, body: sse(f'm{n}', twins, 'tool_use')
    messages = [{'role': 'user', 'content': 'call probe twice'}]
    first = step(client, messages)
    rig.upstream.reply = None
    one, two = first.choices[0].message.tool_calls
    assert (one.id, two.id) == ('toolu_twin1', 'toolu_twin2')
    messages += [as_history(first), {'role': 'tool', 'tool_call_id': two.id, 'content': 'TWO'},
                 {'role': 'tool', 'tool_call_id': one.id, 'content': 'ONE'}]
    second = step(client, messages)
    # Native may dispatch identical calls in either order: which RPC was which is unknown, so the results are replayed.
    assert second.usage.model_dump()['native_admission']['session'] == 'rebuild:unpaired'
    assert sorted(answered(rig.upstream.bodies[-1])) == [('toolu_twin1', 'ONE'), ('toolu_twin2', 'TWO')]


@pytest.mark.parametrize('tool_use_id', [False, True])
def test_identical_tool_calls_dispatched_out_of_order_keep_their_results(rig, tool_use_id):
    client = rig.client()
    client.env['FAKE_REVERSE_CALLS'] = '1'
    if not tool_use_id:
        client.env['FAKE_NO_TOOL_USE_ID'] = '1'
    twins = [{'type': 'tool_use', 'id': f'toolu_twin{i}', 'name': 'mcp__hermes__probe', 'input': {'key': 'same'}} for i in (1, 2)]
    rig.upstream.reply = lambda n, body: sse(f'm{n}', twins, 'tool_use')
    messages = [{'role': 'user', 'content': 'call probe twice'}]
    first = step(client, messages)
    rig.upstream.reply = None
    messages += [as_history(first), {'role': 'tool', 'tool_call_id': 'toolu_twin1', 'content': 'ONE'},
                 {'role': 'tool', 'tool_call_id': 'toolu_twin2', 'content': 'TWO'}]
    second = step(client, messages)
    # Named or not, identical calls are replayed before any upstream request sees a guessed pairing.
    assert second.usage.model_dump()['native_admission']['session'] == 'rebuild:unpaired'
    assert sorted(answered(rig.upstream.bodies[-1])) == [('toolu_twin1', 'ONE'), ('toolu_twin2', 'TWO')]
    assert len(rig.spawned()) == 2


def test_identical_unnamed_calls_after_a_named_one_are_replayed(rig):
    """An earlier RPC that carried claudecode/toolUseId says nothing about later ones: unnamed identical calls
    dispatched out of order must not swap results."""
    client = rig.client()
    client.env.update(FAKE_TOOL_USE_ID_RPCS='2', FAKE_REVERSE_CALLS='1')
    twins = [{'type': 'tool_use', 'id': f'toolu_twin{i}', 'name': 'mcp__hermes__probe', 'input': {'key': 'same'}} for i in (1, 2)]
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(client, messages)  # two distinct calls, both named
    rig.upstream.reply = lambda n, body: sse(f'm{n}', twins, 'tool_use')
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': c.id} for c in first.choices[0].message.tool_calls]
    second = step(client, messages)  # identical calls, unnamed, dispatched B then A
    rig.upstream.reply = None
    assert second.usage.model_dump()['native_admission']['session'] == 'reused'
    messages += [as_history(second), {'role': 'tool', 'tool_call_id': 'toolu_twin1', 'content': 'ONE'},
                 {'role': 'tool', 'tool_call_id': 'toolu_twin2', 'content': 'TWO'}]
    third = step(client, messages)
    assert third.usage.model_dump()['native_admission']['session'] == 'rebuild:unpaired'
    assert sorted(answered(rig.upstream.bodies[-1]))[-2:] == [('toolu_twin1', 'ONE'), ('toolu_twin2', 'TWO')]


def test_tool_call_arguments_match_as_exact_json(rig):
    """true is not 1: Python equality would pair the second call's RPC with the first call."""
    client = rig.client()
    client.env.update(FAKE_NO_TOOL_USE_ID='1', FAKE_REVERSE_CALLS='1')
    calls = [{'type': 'tool_use', 'id': 'toolu_true', 'name': 'mcp__hermes__probe', 'input': {'value': True}},
             {'type': 'tool_use', 'id': 'toolu_one', 'name': 'mcp__hermes__probe', 'input': {'value': 1}}]
    rig.upstream.reply = lambda n, body: sse(f'm{n}', calls, 'tool_use')
    messages = [{'role': 'user', 'content': 'call probe twice'}]
    first = step(client, messages)
    rig.upstream.reply = None
    messages += [as_history(first), {'role': 'tool', 'tool_call_id': 'toolu_true', 'content': 'TRUE'},
                 {'role': 'tool', 'tool_call_id': 'toolu_one', 'content': 'ONE'}]
    second = step(client, messages)
    assert second.usage.model_dump()['native_admission']['session'] == 'reused'
    assert sorted(answered(rig.upstream.bodies[-1])) == [('toolu_one', 'ONE'), ('toolu_true', 'TRUE')]


def test_integers_native_rounds_together_count_as_identical_calls():
    """Native parses JSON into doubles: 2**53 and 2**53 + 1 arrive as one number, so their calls are ambiguous."""
    key = directsdk._json_key
    assert key({'value': 9007199254740992}) == key({'value': 9007199254740993})
    assert key({'value': 9007199254740992}) != key({'value': 9007199254740994})
    assert key({'value': True}) != key({'value': 1}) and key({'value': 1}) == key({'value': 1.0})
    assert key({'value': 10 ** 400}) == key({'value': 10 ** 401})  # both overflow to Infinity, as in native
    session = directsdk.NativeSession('ident', None)
    session.calls = [{'type': 'tool_use', 'id': 'a', 'name': 'mcp__hermes__probe', 'input': {'value': 9007199254740992}},
                     {'type': 'tool_use', 'id': 'b', 'name': 'mcp__hermes__probe', 'input': {'value': 9007199254740993}}]
    assert session.unpaired()


def test_a_launch_admitted_between_failed_launches_resets_the_count(rig, tmp_path):
    """An admitted launch whose step failed upstream (here a 429) still proves the launch works."""
    broken = no_session_client(rig, tmp_path)
    step(broken, [{'role': 'user', 'content': 'one'}])
    with pytest.raises(directsdk.ClaudeAPIError):
        step(rig.client(), [{'role': 'user', 'content': 'hit the limit'}])
    step(broken, [{'role': 'user', 'content': 'two'}])
    assert directsdk._session_enabled(broken.env) is True


def test_an_admitted_stream_closed_early_resets_the_count(rig, tmp_path):
    """Stream.close() ends the generator with GeneratorExit, past the except path: the admitted launch still counts."""
    broken = no_session_client(rig, tmp_path)
    step(broken, [{'role': 'user', 'content': 'one'}])
    stream = rig.client().create(model='sonnet', messages=[{'role': 'user', 'content': 'hello'}], tools=TOOLS, stream=True)
    next(iter(stream))
    stream.close()
    assert directsdk._session_failures == 0
    step(broken, [{'role': 'user', 'content': 'two'}])
    assert directsdk._session_enabled(broken.env) is True


def test_a_launch_counts_once_admitted_not_when_its_stream_ends(rig, tmp_path):
    """Another chat's failed launch while an admitted stream is still open must not switch session mode off."""
    broken = no_session_client(rig, tmp_path)
    step(broken, [{'role': 'user', 'content': 'one'}])
    stream = rig.client().create(model='sonnet', messages=[{'role': 'user', 'content': 'hello'}], tools=TOOLS, stream=True)
    chunks = iter(stream)
    next(chunks)
    step(broken, [{'role': 'user', 'content': 'two'}])
    assert directsdk._session_enabled(broken.env) is True
    list(chunks)
    assert directsdk._session_failures == 1


def test_session_mode_replaces_an_inherited_entrypoint(rig):
    """A desktop entrypoint makes native send a summary request the relay denies; the session runs as hermes-agent,
    the name subscriptions meter like the CLI (anthropics/claude-code#97074), as per-call does (replay test).
    Claude Code's own compaction stays off: Hermes owns the context. Since 2.1.299 either flag also stops idle
    compaction, which an attended session runs after ~54 min idle, before the session's idle reaper fires."""
    client = rig.client()
    client.env['CLAUDE_CODE_ENTRYPOINT'] = 'claude-desktop'
    step(client, [{'role': 'user', 'content': 'hello'}])
    (spawned,) = rig.spawned()
    assert spawned['entrypoint'] == 'hermes-agent'
    assert spawned['compact'] == ['1', '1']


def test_session_native_is_told_not_to_load_its_memory_or_claude_md(rig):
    """Hermes owns memory and instructions (#195). A parent's "0" forces auto memory on in Claude Code; Hermes' wins."""
    client = rig.client()
    client.env['CLAUDE_CODE_DISABLE_AUTO_MEMORY'] = '0'
    step(client, [{'role': 'user', 'content': 'hello'}])
    (spawned,) = rig.spawned()
    assert spawned['memory'] == ['1', '1']


@pytest.mark.skipif(os.name == 'nt', reason='POSIX reaping')
def test_a_session_native_reaped_elsewhere_is_replayed_not_failed(rig):
    """Hermes' Kanban dispatcher calls os.waitpid(-1, WNOHANG) every tick and can collect an exited session native
    before its owner does (teknium's review of #89). That native counts as exited: the next turn replays on a new one."""
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    (session,) = directsdk._session_pool
    process = session.process
    # Hold the owner's wait lock so this test, like the dispatcher, collects the exit before the session's reader.
    with process._waitpid_lock:
        os.kill(process.pid, signal.SIGKILL)
        assert os.waitpid(process.pid, 0)[0] == process.pid
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': 'X'} for c in first.choices[0].message.tool_calls]
    second = step(rig.client(), messages)
    assert second.choices[0].message.content == 'got X+X'
    assert second.usage.model_dump()['native_admission']['session'] in ('cold', 'rebuild:prefix', 'rebuild:suffix')
    assert len(rig.spawned()) == 2 and len(directsdk._session_pool) == 1 and directsdk._session_pool[0] is not session



def test_session_result_never_enters_per_call_drain(rig, monkeypatch):
    def forbidden(*args):
        pytest.fail('session entered per-call drain')
    monkeypatch.setattr(directsdk, '_hand_off', forbidden)
    client = rig.client()
    messages = [{'role': 'user', 'content': 'hello'}]
    first = step(client, messages)
    process = directsdk._session_pool[0].process
    assert process.poll() is None and process not in directsdk._draining
    messages += [as_history(first), {'role': 'user', 'content': 'again'}]
    assert step(client, messages).usage.native_admission.session == 'reused'
    assert len(rig.spawned()) == 1


def test_session_restart_and_per_call_fallback_share_conversation_id(rig, monkeypatch):
    messages = [{'role': 'user', 'content': 'hello'}]
    first = step(rig.client(), messages)
    messages += [as_history(first), {'role': 'user', 'content': 'again'}]
    directsdk._session_shutdown()
    second = step(rig.client(), messages)
    messages += [as_history(second), {'role': 'user', 'content': 'fallback'}]
    directsdk._session_shutdown()
    monkeypatch.setattr(directsdk, '_session_admit', lambda session: False)
    assert 'session' not in step(rig.client(), messages).usage.model_dump()['native_admission']
    ids = [child['argv'][child['argv'].index('--session-id') + 1] for child in rig.spawned()]
    assert len(ids) == 3 and len(set(ids)) == 1


def test_session_user_frames_survive_reuse_and_replay(rig):
    from test_directsdk_session_restart_reminder import tool
    tools = [tool('probe'), tool('skill_view')]
    client = rig.client()
    messages = [{'role': 'user', 'content': 'hello'}]
    def ask():
        return client.create(model='sonnet', messages=messages, tools=tools)
    first = ask()
    messages += [as_history(first), {'role': 'user', 'content': 'again'}]
    second = ask()
    kept = json.loads(json.dumps(rig.upstream.bodies[-1]['messages']))
    assert len(rig.spawned()) == 1
    # No skills reminder rides the user frames (upstream declined it, #30).
    assert all('skill_view(name)' not in json.dumps(frame) for frame in kept if frame['role'] == 'user')
    # Restart the same turn: the user frames are exactly what the kept-alive native sent.
    directsdk._session_shutdown()
    ask()
    assert [m for m in rig.upstream.bodies[-1]['messages'] if m['role'] == 'user'] == [
        m for m in kept if m['role'] == 'user']
    assert len(rig.spawned()) == 2
    # A tool continuation carries no reminder and replay strips old assistant usage (#92).
    messages += [as_history(second), {'role': 'user', 'content': 'call probe in parallel'}]
    third = ask()
    messages += [as_history(third)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': 'X'}
                                     for c in third.choices[0].message.tool_calls]
    directsdk._session_shutdown()
    ask()
    wire = rig.upstream.bodies[-1]['messages']
    assert all('usage' not in m for m in wire if m['role'] == 'assistant')
    assert all('skill_view(name)' not in json.dumps(b) for b in wire[-1]['content'])


@pytest.mark.parametrize('session_mode', ['0', '1'])
def test_auxiliary_one_shot_never_uses_session(rig, session_mode):
    client = rig.client()
    client.env['CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE'] = session_mode
    response = client.create(model='sonnet', messages=[{'role': 'user', 'content': 'summary'}],
                             hermes_auxiliary=True)
    assert 'session' not in response.usage.model_dump()['native_admission']
    assert not directsdk._session_pool
    assert '--max-turns' in rig.spawned()[0]['argv']
    # The real-binary cache-wire eval separately proves the one-shot has no message mark.


@pytest.mark.parametrize('phase', ['initialize', 'replay', 'mcp'])
def test_session_stdin_writes_are_bounded_and_abort_relay(tmp_path, phase):
    import subprocess
    script = tmp_path / 'blocked.py'
    script.write_text('import time; time.sleep(30)')
    process = subprocess.Popen([sys.executable, str(script)], stdin=subprocess.PIPE,
                               text=True, **directsdk.own_process_group())
    session = directsdk.NativeSession('fixture', None)
    session.process = process
    session.admission = directsdk.Admission('http://127.0.0.1:1', .15)
    row = {'type': 'user', 'message': {'role': 'user', 'content': 'x' * 1_000_000}}
    start = time.monotonic()
    try:
        with pytest.raises(TimeoutError, match='timed out'):
            if phase == 'mcp':
                session._reply('fixture', row)
            elif phase == 'initialize':
                session.send({'type': 'control_request', 'request': row})
            else:
                session.send(row)
        assert time.monotonic() - start < 3
        assert session.admission.cancelled
        process.wait(timeout=3)
    finally:
        session.kill('test-cleanup')
        process.stdin.close()


def test_session_reader_clears_unreaped_group_before_wait(monkeypatch):
    from types import SimpleNamespace
    calls = []
    process = SimpleNamespace(stdout=[], wait=lambda: calls.append('wait'))
    session = directsdk.NativeSession('fixture', None)
    session.process = process
    monkeypatch.setattr(directsdk.os, 'waitid', lambda *args: None, raising=False)
    monkeypatch.setattr(directsdk, 'unreaped', lambda p, block=False: calls.append(('unreaped', block)) or True)
    monkeypatch.setattr(directsdk, 'kill_process_tree', lambda p: calls.append('kill'))
    session.read()
    if os.name != 'nt':
        assert calls == [('unreaped', True), 'kill', 'wait']
    assert session.events.get_nowait() is None


def test_session_kill_never_signals_a_reaped_process(monkeypatch):
    from types import SimpleNamespace
    calls = []
    process = SimpleNamespace(wait=lambda **kwargs: calls.append('wait'))
    session = directsdk.NativeSession('fixture', None)
    session.process = process
    monkeypatch.setattr(directsdk, 'unreaped', lambda p, block=False: False)
    # kill_process_tree lives in process_tree now and checks its own unreaped.
    monkeypatch.setattr(sys.modules[directsdk.kill_process_tree.__module__], 'unreaped', lambda p, block=False: False)
    monkeypatch.setattr(directsdk.os, 'killpg', lambda *args: pytest.fail('signalled reaped group'), raising=False)
    if os.name == 'nt':
        process.poll = lambda: 0
    session.kill('idle-reaper')
    session.kill('lru')
    assert calls == ['wait']


def test_cancel_during_active_session_turn_kills_native_and_next_turn_replays(rig):
    client = rig.client()
    messages = [{'role': 'user', 'content': 'hello'}]
    first = step(client, messages)
    process = directsdk._session_pool[0].process
    messages += [as_history(first), {'role': 'user', 'content': 'slow turn'}]
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(step, client, messages)
        deadline = time.monotonic() + 3
        while len(rig.upstream.bodies) < 2 and time.monotonic() < deadline:
            time.sleep(.01)
        assert len(rig.upstream.bodies) == 2
        client.cancel()
        with pytest.raises(RuntimeError, match='cancelled'):
            future.result(timeout=3)
    process.wait(timeout=3)
    assert not directsdk._session_pool
    assert step(rig.client(), messages).usage.native_admission.session == 'cold'


def test_close_during_active_session_turn_leaves_the_step_running(rig):
    """Main #378 on session steps: Hermes' auxiliary cache closes clients bound to another live loop, so close()
    must not cancel a step in flight; the step answers and its session stays for the next turn."""
    client = rig.client()
    messages = [{'role': 'user', 'content': 'hello'}]
    first = step(client, messages)
    messages += [as_history(first), {'role': 'user', 'content': 'slow turn'}]
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(step, client, messages)
        deadline = time.monotonic() + 3
        while len(rig.upstream.bodies) < 2 and time.monotonic() < deadline:
            time.sleep(.01)
        assert len(rig.upstream.bodies) == 2
        client.close()
        second = future.result(timeout=5)
    assert second.usage.native_admission.session == 'reused'
    messages += [as_history(second), {'role': 'user', 'content': 'three'}]
    assert step(rig.client(), messages).usage.native_admission.session == 'reused' and len(rig.spawned()) == 1


def test_a_session_step_streams_its_tool_calls_as_written(rig):
    """Main's #326/#164 on the session path: the call's header and argument fragments reach Hermes as native streams
    them, the final chunk repeats none of it, and the response still carries the whole call."""
    events = [{'type': 'message_start', 'message': {'id': 'm1', 'role': 'assistant', 'model': 'sonnet', 'content': [], 'usage': dict(USAGE)}},
              {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'tool_use', 'id': 'toolu_s', 'name': 'mcp__hermes__probe', 'input': {}}},
              {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': '{"key":'}},
              {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': ' "a"}'}},
              {'type': 'content_block_stop', 'index': 0},
              {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': dict(USAGE)}, {'type': 'message_stop'}]
    rig.upstream.reply = lambda n, body: ''.join('data: ' + json.dumps(e) + '\n\n' for e in events).encode()
    client = rig.client()
    client.env['FAKE_TOOL_STREAM'] = '1'
    chunks = list(client.create(model='sonnet', messages=[{'role': 'user', 'content': 'probe it'}], tools=TOOLS, stream=True))
    rig.upstream.reply = None
    streamed = [tc for c in chunks[:-1] for tc in (c.choices[0].delta.tool_calls or [])]
    assert streamed[0].id == 'toolu_s' and streamed[0].function.name == 'probe'
    assert ''.join(tc.function.arguments or '' for tc in streamed) == '{"key": "a"}'
    assert not chunks[-1].choices[0].delta.tool_calls and chunks[-1].choices[0].finish_reason == 'tool_calls'
    (call,) = chunks[-1]._response.choices[0].message.tool_calls
    assert call.id == 'toolu_s' and json.loads(call.function.arguments) == {'key': 'a'}


@pytest.mark.parametrize(('captured_literal', 'replayed_literal'), [(True, False), (False, True), (False, False)],
                         ids=['literal-to-escaped', 'escaped-to-literal', 'escaped-unchanged'])
def test_session_delivers_control_chars_without_reusing_the_other_variant(rig, captured_literal, replayed_literal):
    args = {'key': 'a\tb'}
    escaped = json.dumps(args)
    literal = escaped.replace(r'\t', '\t')
    payload = sse('m1', [{'type': 'tool_use', 'id': 'toolu_tab', 'name': 'mcp__hermes__probe', 'input': args}], 'tool_use')
    if captured_literal:
        payload = payload.replace(json.dumps(escaped).encode(), json.dumps(literal).encode())
    rig.upstream.reply = lambda n, body: payload

    messages = [{'role': 'user', 'content': 'probe it'}]
    client = rig.client()
    client.env['FAKE_TOOL_STREAM'] = '1'
    chunks = list(client.create(model='sonnet', messages=messages, tools=TOOLS, stream=True))
    rig.upstream.reply = None
    first = chunks[-1]._response
    assert first.choices[0].finish_reason == 'tool_calls'
    (call,) = first.choices[0].message.tool_calls
    assert (call.id, call.function.name, json.loads(call.function.arguments)) == ('toolu_tab', 'probe', args)
    streamed = ''.join(tc.function.arguments or '' for chunk in chunks for tc in chunk.choices[0].delta.tool_calls or [])
    assert streamed == (literal if captured_literal else escaped)
    assert json.loads(streamed, strict=False) == args
    assert bool(directsdk._session_pool) is not captured_literal

    history = as_history(first)
    if replayed_literal:
        history['tool_calls'][0]['function']['arguments'] = literal
    messages += [history, {'role': 'tool', 'tool_call_id': call.id, 'content': 'ok'}]
    second = step(rig.client(), messages)
    assert second.choices[0].message.content == 'got ok'
    assert (second.usage.native_admission.session == 'reused') == (not captured_literal and not replayed_literal)
    assert len(rig.spawned()) == (1 if not captured_literal and not replayed_literal else 2)


def test_session_steps_take_no_concurrency_slot(rig, monkeypatch):
    """Main's max_concurrent (#329) caps per-call processes; a session native is bounded by session_pool instead, so a
    session step never waits for, or holds, a max_concurrent place."""
    taken = []
    real = directsdk.concurrency.acquire
    def acquire(*args, **kwargs):
        taken.append(args[0])
        return (yield from real(*args, **kwargs))
    monkeypatch.setattr(directsdk.concurrency, 'acquire', acquire)
    messages = [{'role': 'user', 'content': 'hello'}]
    first = step(rig.client(), messages)
    assert first.usage.model_dump()['native_admission']['session'] == 'cold'
    messages += [as_history(first), {'role': 'user', 'content': 'again'}]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'reused'
    assert taken == []


def test_a_changed_gateway_ca_starts_a_new_session(rig, monkeypatch, tmp_path):
    """The relay and native load upstream_ca_file once, at spawn: a step after the CA changes (another path, or new
    content at the same path) must not reuse a session that still trusts the old bundle."""
    import directsdk_setup
    url = f'http://127.0.0.1:{rig.upstream.server.server_port}'
    ca = {'path': tmp_path / 'a.pem'}
    ca['path'].write_text('A')
    monkeypatch.setattr(directsdk, 'resolve_upstream', lambda: directsdk_setup.Upstream(
        url, None, None, True, {'NODE_EXTRA_CA_CERTS': str(ca['path'])}))
    messages = [{'role': 'user', 'content': 'hello'}]
    def next_step(text):
        result = step(rig.client(drop=('ANTHROPIC_BASE_URL',)), messages)
        messages.extend([as_history(result), {'role': 'user', 'content': text}])
        return result.usage.model_dump()['native_admission']['session']
    assert next_step('two') == 'cold'
    assert next_step('three') == 'reused' and len(rig.spawned()) == 1
    ca['path'].write_text('B')  # new content, same path
    assert next_step('four') != 'reused' and len(rig.spawned()) == 2
    assert next_step('five') == 'reused' and len(rig.spawned()) == 2
    ca['path'] = tmp_path / 'b.pem'  # another path, same content
    ca['path'].write_text('B')
    assert next_step('six') != 'reused' and len(rig.spawned()) == 3


def test_the_relays_ca_counts_even_when_hermes_exports_the_same_bundle(rig, monkeypatch, tmp_path):
    """Hermes' own NODE_EXTRA_CA_CERTS can name the file upstream_ca_file names: adding or removing the setting then
    leaves native's env unchanged but changes the relay's TLS context, so it still starts a new session."""
    import directsdk_setup
    url = f'http://127.0.0.1:{rig.upstream.server.server_port}'
    bundle = tmp_path / 'corp.pem'
    bundle.write_text('C')
    configured = {'on': False}
    monkeypatch.setattr(directsdk, 'resolve_upstream', lambda: directsdk_setup.Upstream(
        url, None, object() if configured['on'] else None, True,
        {'NODE_EXTRA_CA_CERTS': str(bundle)} if configured['on'] else {}))
    monkeypatch.setattr(directsdk, 'relay', lambda upstream, timeout, **kw: directsdk.Admission(
        upstream.url, timeout, **kw))
    messages = [{'role': 'user', 'content': 'hello'}]
    def next_step(text):
        client = rig.client(drop=('ANTHROPIC_BASE_URL',))
        client.env['NODE_EXTRA_CA_CERTS'] = str(bundle)
        result = step(client, messages)
        messages.extend([as_history(result), {'role': 'user', 'content': text}])
        return result.usage.model_dump()['native_admission']['session']
    assert next_step('two') == 'cold'
    assert next_step('three') == 'reused'
    configured['on'] = True
    assert next_step('four') != 'reused' and len(rig.spawned()) == 2
    configured['on'] = False
    assert next_step('five') != 'reused' and len(rig.spawned()) == 3


def _session_lines(caplog, prefix):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)]


# The refused turn carries a cut-off call, so its stop reason also fails the tool_use check: every condition that fired is named.
@pytest.mark.parametrize('text, why', [('please refuse', 'refusal+stop-mismatch'), ('call ghost', 'not-offered')])
def test_a_poisoned_step_names_which_condition_retired_it(rig, caplog, text, why):
    """The kill line's reason=step-failed-or-poisoned covers several conditions; why= names the ones that fired."""
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    step(rig.client(), [{'role': 'user', 'content': text}])
    (line,) = _session_lines(caplog, 'session kill:')
    assert line.endswith(' reason=step-failed-or-poisoned why=' + why), line


def test_a_raised_or_closed_step_names_how_it_ended(rig, caplog):
    """A step that raised names the exception type; a stream the caller closed first reads closed."""
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    with pytest.raises(directsdk.ClaudeAPIError):
        step(rig.client(), [{'role': 'user', 'content': 'hit the limit'}])
    stream = rig.client().create(model='sonnet', messages=[{'role': 'user', 'content': 'hello'}], tools=TOOLS, stream=True)
    next(iter(stream))
    stream.close()
    assert [line.rsplit(' ', 2)[1:] for line in _session_lines(caplog, 'session kill:')] == [
        ['reason=step-failed-or-poisoned', 'why=raised-ClaudeAPIError'], ['reason=step-failed-or-poisoned', 'why=closed']]


def _digests(line):
    return dict(field.split('=', 1) for field in line.split(' id=', 1)[1].split()[1:])


def test_the_step_line_carries_keyed_digests_of_each_identity_part(rig, caplog, monkeypatch):
    """tools=, sys=, launch=, body= and model= tell apart why a conversation was re-keyed; keyed hashes, never text."""
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    other = [dict(TOOLS[0], function=dict(TOOLS[0]['function'], description='probe two'))]
    def run(system, tools, launch=None, model='sonnet'):
        client = rig.client()
        if launch:
            client.env['CLAUDE_SUBSCRIPTION_DIRECTSDK_AUDIT_PROBE'] = launch
        client.create(model=model, messages=[{'role': 'system', 'content': system}, {'role': 'user', 'content': 'hi'}], tools=tools)
        return _digests(_session_lines(caplog, 'session step:')[-1])
    one, two, three, four = run('SYSTEM ONE', TOOLS), run('SYSTEM TWO', TOOLS), run('SYSTEM ONE', other), run('SYSTEM ONE', TOOLS, 'x')
    assert not any('SYSTEM' in line or 'probe two' in line for line in _session_lines(caplog, 'session step:'))
    for p in (one, two, three, four):
        assert p.pop('gen', '').startswith('thinking:')
    assert all(list(p) == ['tools', 'sys', 'launch', 'body', 'model'] and all(len(v) == 8 for v in p.values()) for p in (one, two, three, four))
    same = lambda a, b, keys: all(a[k] == b[k] for k in keys)
    assert one['sys'] != two['sys'] and same(one, two, ('tools', 'launch', 'body'))
    assert one['tools'] != three['tools'] and one['body'] != three['body'] and same(one, three, ('sys', 'launch'))
    assert one['launch'] != four['launch'] and same(one, four, ('tools', 'sys', 'body', 'model'))
    five = run('SYSTEM ONE', TOOLS, model='opus')
    five.pop('gen', None)
    assert one['model'] != five['model'] and one['model'] == directsdk._short_hash('sonnet')[:8] != hashlib.sha256(b'sonnet').hexdigest()[:8]
    # Keyed: not the plain sha256 of the input, and a new key changes every digest of the same inputs.
    body = directsdk.request_body({'model': 'sonnet', 'tools': TOOLS})[0]
    assert one['body'] == directsdk._short_hash(body)[:8] != hashlib.sha256(body.encode()).hexdigest()[:8]
    plain_tools = json.dumps(json.loads(body)['tools'])
    assert one['tools'] == directsdk._short_hash(plain_tools)[:8] != hashlib.sha256(plain_tools.encode()).hexdigest()[:8]
    monkeypatch.setattr(directsdk, '_LOG_HASH_KEY', os.urandom(32))
    rekeyed = run('SYSTEM ONE', TOOLS)
    rekeyed.pop('gen', None)
    assert all(rekeyed[k] != one[k] for k in one), (rekeyed, one)


def test_the_step_line_names_the_generation_settings_that_key_the_body(rig, caplog):
    """When body= changes, gen= says which setting did (thinking, effort, max_tokens...): settings only, never content."""
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    def run(**extra):
        rig.client().create(model='sonnet', messages=[{'role': 'user', 'content': 'SECRETTEXT hi'}], tools=TOOLS, **extra)
        return _digests(_session_lines(caplog, 'session step:')[-1])
    plain = run()
    high = run(max_tokens=1234, extra_body={'reasoning': {'enabled': True, 'effort': 'high'}})
    assert plain['body'] != high['body']
    fields = dict(kv.split(':', 1) for kv in high['gen'].split(','))
    assert fields['effort'] == 'high' and fields['max_tokens'] == '1234' and fields['thinking'] in ('adaptive', '-')
    assert list(fields) == ['thinking', 'effort', 'format', 'max_tokens', 'temperature', 'top_p', 'stops', 'ctx_edits']
    assert dict(kv.split(':', 1) for kv in plain['gen'].split(','))['effort'] == '-'
    assert not any('SECRETTEXT' in line or 'probe' in line for line in _session_lines(caplog, 'session step:'))


def test_a_digest_failure_logs_dashes_and_never_fails_the_step(rig, caplog, monkeypatch):
    """The digests run after the step was admitted: a failure there must not turn the step into an error."""
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    def broken(text):
        raise RuntimeError('digest failed')
    monkeypatch.setattr(directsdk, '_short_hash', broken)
    response = step(rig.client(), [{'role': 'user', 'content': 'hi'}])
    assert response.choices[0].message.content == 'echo hi'
    (line,) = _session_lines(caplog, 'session step:')
    assert line.endswith(' tools=- sys=- launch=- body=- model=-'), line


def _plain_tree(value):
    if isinstance(value, dict):
        return {k: _plain_tree(v) for k, v in value.items() if k != 'cache_control'}
    return [_plain_tree(v) for v in value] if isinstance(value, list) else value


# keeps_context=False is the control: a native that keeps nothing in the row.
@pytest.mark.parametrize('keeps_context', [False, True])
def test_a_native_spawned_at_a_tool_result_row_sends_that_row_with_the_same_bytes(rig, keeps_context):
    """The tool-result row a native was spawned at: its first request, its later requests and a successor's replay
    forward the same bytes (cache_control aside), or every later request misses the cache written before it."""
    def client():
        c = rig.client()
        if keeps_context:
            c.env['NATIVE_KEEP_CONTEXT'] = '1'
        return c
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(client(), messages)
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': f'R{i}'} for i, c in enumerate(first.choices[0].message.tool_calls)]
    directsdk._session_shutdown()
    second = step(client(), messages)  # a native spawned at the tool-result row
    assert second.usage.model_dump()['native_admission']['session'] == 'cold'
    messages += [as_history(second), {'role': 'user', 'content': 'again'}]
    third = step(client(), messages)  # the same native's next request
    assert third.usage.model_dump()['native_admission']['session'] == 'reused'
    directsdk._session_shutdown()
    messages += [as_history(third), {'role': 'user', 'content': 'once more'}]
    assert step(client(), messages).usage.model_dump()['native_admission']['session'] == 'cold'  # a successor replays
    rows = [_plain_tree([m for m in body['messages'] if m['role'] != 'system'][2]) for body in rig.upstream.bodies[1:4]]
    assert all(b['type'] == 'tool_result' for b in rows[0]['content'])
    assert rows[1] == rows[0], 'the spawned native changed the row on its next request'
    assert rows[2] == rows[0], 'the successor replayed the row with other bytes'


def _parity_lines(caplog):
    lines = _session_lines(caplog, 'session parity:')
    assert not any('SECRET' in line or 'probe' in line or 'R0' in line for line in lines), lines  # never text
    return lines


@pytest.mark.parametrize('edits', [False, True])
def test_a_native_that_changes_a_row_it_already_sent_logs_one_self_diff(rig, caplog, edits):
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    def client():
        c = rig.client()
        if edits:
            c.env['FAKE_EDIT_OLD_ROW'] = '1'
        return c
    messages = [{'role': 'user', 'content': 'SECRETTEXT hello'}]
    for text in ('SECRETTEXT again', 'SECRETTEXT third'):
        response = step(client(), messages)
        messages += [as_history(response), {'role': 'user', 'content': text}]
    assert step(client(), messages).usage.model_dump()['native_admission']['session'] == 'reused'
    pid = directsdk._session_pool[0].pid
    lines = _parity_lines(caplog)
    if not edits:
        assert lines == []
        return
    (line,) = lines  # once per native, though every later request differs
    assert line.split(' ', 3)[3] == f'self_diff row=0 role=u blocks=1/2 chars=16/27 rows=3 byte_diff=0 byte_role=u byte_block=1 byte_kinds=-/text' and f':{pid} ' in line, line


def test_a_rebuild_logs_the_first_row_that_differs_from_the_retired_natives_last_request(rig, caplog):
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    # An unexpected suffix (a user row while calls are pending) over an unchanged history: no row differs.
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    old = directsdk._session_pool[0].pid
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': f'R{i}' * 50} for i, c in enumerate(first.choices[0].message.tool_calls)]
    messages.append({'role': 'user', 'content': 'SECRETTEXT steer'})
    second = step(rig.client(), messages)
    assert second.usage.model_dump()['native_admission']['session'] == 'rebuild:suffix'
    (line,) = _parity_lines(caplog)
    assert line.split(' ', 3)[3] == f'prev={old} first_diff=none role=- blocks=- chars=- rows=3/1 byte_diff=none', line
    # A history edit (rebuild:prefix): the edited tool-result row is the first that differs.
    old = directsdk._session_pool[0].pid
    messages += [as_history(second)]
    messages[2] = dict(messages[2], content='SECRETTEXT R0')
    messages.append({'role': 'user', 'content': 'after'})
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'rebuild:prefix'
    line = _parity_lines(caplog)[-1]
    # The retired native had replayed 3 rows (results and steer in one row); the edit shortened row 2's text.
    assert line.split(' ', 3)[3] == f'prev={old} first_diff=2 role=u blocks=3/3 chars=216/129 rows=5/3 byte_diff=2 byte_role=u byte_block=0 byte_kinds=tool_result/tool_result', line


def test_a_failing_row_profile_leaves_the_request_and_the_step_intact(rig, caplog, monkeypatch):
    import admission
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    def broken(messages):
        raise RuntimeError('profile failed')
    monkeypatch.setattr(admission, 'row_profile', broken)
    messages = [{'role': 'user', 'content': 'hello'}]
    messages += [as_history(step(rig.client(), messages)), {'role': 'user', 'content': 'again'}]
    response = step(rig.client(), messages)
    assert response.choices[0].message.content == 'echo again' and response.usage.model_dump()['native_admission']['session'] == 'reused'
    assert _parity_lines(caplog) == []


def _spawn_at_tool_result_row(rig, env):
    """A native spawned at a tool-result row on the fake subscription login: it keeps its reminder in that row."""
    def client():
        c = rig.client()
        c.env.update(env, NATIVE_KEEP_CONTEXT='1')
        return c
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(client(), messages)
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': f'R{i}'} for i, c in enumerate(first.choices[0].message.tool_calls)]
    directsdk._session_shutdown()
    messages.append(as_history(step(client(), messages)))
    assert directsdk._session_pool[0].admission.first_turn['spawn_row']['index'] == 2
    return client, messages


def test_the_step_line_shows_a_spawn_row_left_uncleaned_only_on_that_step(rig, caplog):
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    client, messages = _spawn_at_tool_result_row(rig, {'FAKE_EDIT_SPAWN_ROW': '1'})
    for text in ('again', 'third'):
        messages.append({'role': 'user', 'content': text})
        response = step(client(), messages)
        assert response.usage.model_dump()['native_admission']['session'] == 'reused'
        messages.append(as_history(response))
    lines = _session_lines(caplog, 'session step:')[-2:]
    assert ' spawn_row_kept=2:' in lines[0] and lines[0].endswith(':differs') and 'SECRET' not in lines[0], lines[0]
    assert 'spawn_row_kept' not in lines[1], lines[1]


@pytest.mark.parametrize('record', [False, True])
def test_a_reused_step_leaves_launch_accounting_alone_with_or_without_a_spawn_row_record(rig, monkeypatch, record):
    if record:
        client, messages = _spawn_at_tool_result_row(rig, {})
    else:
        client, messages = rig.client, [{'role': 'user', 'content': 'hello'}]
        messages.append(as_history(step(client(), messages)))
    monkeypatch.setattr(directsdk, '_session_failures', 1)  # one failed launch elsewhere, since this native's launch
    messages.append({'role': 'user', 'content': 'again'})
    assert step(client(), messages).usage.model_dump()['native_admission']['session'] == 'reused'
    assert directsdk._session_failures == 1  # a reused step is no launch


def test_the_self_diff_latch_logs_once_per_native_however_often_old_rows_change(rig, caplog):
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    def client():
        c = rig.client()
        c.env['FAKE_EDIT_OLD_ROW'] = 'always'  # row 0 changes again on every request
        return c
    messages = [{'role': 'user', 'content': 'SECRETTEXT hello'}]
    for text in ('a', 'b', 'c', 'd'):
        messages += [as_history(step(client(), messages)), {'role': 'user', 'content': text}]
    lines = _parity_lines(caplog)
    assert len(lines) == 1 and ' self_diff row=0 ' in lines[0], lines


def test_parity_notes_are_logged_at_step_end_and_never_from_the_relay(rig, caplog, monkeypatch):
    import admission
    caplog.set_level('INFO')
    real, logged_in_relay = admission.observe_parity, []
    def watched(gate, payload):
        before = len(caplog.records)
        real(gate, payload)
        logged_in_relay.append(len(caplog.records) - before)
    monkeypatch.setattr(admission, 'observe_parity', watched)
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': 'R'} for c in first.choices[0].message.tool_calls]
    messages.append({'role': 'user', 'content': 'steer'})
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'rebuild:suffix'
    records = [r for r in caplog.records if r.getMessage().startswith('session parity:')]
    assert len(records) == 1 and records[0].threadName == threading.current_thread().name
    assert logged_in_relay and not any(logged_in_relay)


def test_a_failed_spawn_after_a_rebuild_leaves_no_hand_over_behind(rig, caplog, monkeypatch):
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    messages += [as_history(first)] + [{'role': 'tool', 'tool_call_id': c.id, 'content': 'R'} for c in first.choices[0].message.tool_calls]
    messages.append({'role': 'user', 'content': 'steer'})
    relay, calls = directsdk.relay, []
    def failing_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OSError('relay failed before it existed')
        return relay(*args, **kwargs)
    monkeypatch.setattr(directsdk, 'relay', failing_once)
    step(rig.client(), messages)  # the rebuilt spawn fails before its relay exists; the step falls back per-call
    assert getattr(directsdk._parity_handover, 'prev', None) is None and not _parity_lines(caplog)
    assert all(getattr(s.admission, 'parity_prev', None) is None for s in directsdk._session_pool)


def _fake_session(pid, ident, first, consumed, alive=True, profile=([('u', 1, 5)], 1)):
    from types import SimpleNamespace
    session = directsdk.NativeSession(ident, first, 'login')
    session.pid, session.consumed, session.expect, session.busy = pid, list(consumed), 'user', False
    session.alive = lambda: alive
    session.admission = SimpleNamespace(parity=profile, close=lambda: None)
    return session


def test_the_hand_over_comes_only_from_the_native_this_rebuild_retires(monkeypatch):
    """A dead review fork that shares the first answer sits earlier in the pool: it is retired too, but it is not
    the native this rebuild replaces, so it never hands over."""
    keys = ['["user", "q0"]', '["assistant", "a1"]', '["user", "q2"]']
    fork = _fake_session(11, 'fork-ident', keys[1], keys, alive=False)
    main = _fake_session(22, 'main-ident', keys[1], keys)
    monkeypatch.setattr(directsdk, '_session_pool', [fork, main])
    edited = ['["user", "q0 edited"]'] + keys[1:] + ['["user", "q4"]']
    found, how = directsdk._session_checkout('main-ident', edited, [{'role': 'user'}] * 4, keys[1], 'login')
    assert found is None and how == 'rebuild:prefix'
    assert directsdk._parity_handover.prev[0] == 22


def test_an_ambiguous_rebuild_hands_over_nothing(monkeypatch):
    keys = ['["user", "q0"]', '["assistant", "a1"]']
    twins = [_fake_session(pid, 'main-ident', keys[1], keys) for pid in (31, 32)]
    monkeypatch.setattr(directsdk, '_session_pool', list(twins))
    found, how = directsdk._session_checkout('main-ident', keys + ['["user", "q2"]'], [{'role': 'user'}] * 3, keys[1], 'login')
    assert found is None and how == 'rebuild:ambiguous'
    assert directsdk._parity_handover.prev is None



def test_a_session_step_carries_a_used_up_windows_reopening(rig):
    """Main 72eb3b8 on session steps: a 429 whose unified status is rejected tells core when the window reopens."""
    with pytest.raises(directsdk.ClaudeAPIError, match='Incomplete upstream response') as used_up:
        step(rig.client(), [{'role': 'user', 'content': 'hit the limit, window used up'}])
    assert used_up.value.status_code == 429 and used_up.value.body == {'resets_at': 1800000000}
    assert used_up.value.response.headers == {
        'anthropic-ratelimit-unified-status': 'rejected',
        'anthropic-ratelimit-unified-reset': '1800000000',
        'anthropic-ratelimit-unified-representative-claim': 'five_hour',
    }
    # A throttle while the window is open names no reopening, so core never benches the route for hours.
    with pytest.raises(directsdk.ClaudeAPIError, match='Incomplete upstream response') as throttle:
        step(rig.client(), [{'role': 'user', 'content': 'hit the limit'}])
    assert throttle.value.status_code == 429 and throttle.value.body is None


def test_a_session_relay_failure_names_its_transport_class(rig, monkeypatch):
    """Main b1d956b on session steps: a mid-stream relay failure keeps core's premature-close wording."""
    monkeypatch.setattr(sys.modules[directsdk.Admission.__module__], 'UPSTREAM_IDLE_SECONDS', 0.3)
    with pytest.raises(directsdk.ClaudeAPIError) as cut:
        step(rig.client(), [{'role': 'user', 'content': 'stall'}])
    assert 'relay failure UpstreamIdle' in str(cut.value) and '[response ended prematurely]' in str(cut.value)


def test_a_delegated_childs_session_native_writes_a_5m_cache_and_is_never_reused_at_1h(rig):
    """Main 6e427b9 on session steps: the child's native starts with the 5m tier; the same history asked without it
    (an ordinary 1h request) must not reuse that native, which read its tier at spawn."""
    messages = [{'role': 'user', 'content': 'hello'}]
    first = step(rig.client(), messages, hermes_cache_ttl='5m')
    assert first.usage.model_dump()['native_admission']['session'] == 'cold'
    assert [s['cache_ttl'] for s in rig.spawned()] == ['5m']
    messages += [as_history(first), {'role': 'user', 'content': 'two'}]
    child = step(rig.client(), messages, hermes_cache_ttl='5m')
    assert child.usage.model_dump()['native_admission']['session'] == 'reused' and len(rig.spawned()) == 1
    messages += [as_history(child), {'role': 'user', 'content': 'three'}]
    ordinary = step(rig.client(), messages)
    assert ordinary.usage.model_dump()['native_admission']['session'] == 'cold'
    assert [s['cache_ttl'] for s in rig.spawned()] == ['5m', None]


def test_a_5m_delegated_review_of_the_chats_history_leaves_the_chat_session_alive(rig):
    """A child sharing the chat's history at the 5m tier forks off it (cold), never retires the chat's 1h native."""
    client = rig.client()
    messages = [{'role': 'user', 'content': 'hello'}]
    messages += [as_history(step(client, messages)), {'role': 'user', 'content': 'again'}]
    chat = rig.spawned()[0]['pid']
    review = client.create(model='opus', messages=messages, tools=TOOLS, hermes_cache_ttl='5m')
    assert review.usage.model_dump()['native_admission']['session'] == 'cold'
    assert alive(chat)
    assert step(client, messages).usage.model_dump()['native_admission']['session'] == 'reused'
    assert rig.spawned()[0]['pid'] == chat and [s['cache_ttl'] for s in rig.spawned()] == [None, '5m']
    client.close()


def test_one_native_serves_a_conversation_across_effort_changes_and_a_reasoning_off_turn(rig):
    """Hermes changes the reasoning for single turns (its voice-turn route sends reasoning off). An effort change keeps
    the message cache, so the conversation keeps its native; a new native would rewrite the whole history."""
    messages = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'first turn'}]
    modes = []
    for turn, reasoning in enumerate(({'enabled': True, 'effort': 'high'}, {'enabled': False},
                                      {'enabled': True, 'effort': 'medium'}, {'enabled': True, 'effort': 'high'})):
        answer = step(rig.client(), messages, extra_body={'reasoning': reasoning})
        modes.append(answer.usage.model_dump()['native_admission']['session'])
        messages += [as_history(answer), {'role': 'user', 'content': f'turn {turn + 2}'}]
    assert modes == ['cold', 'reused', 'reused', 'reused']
    assert len(rig.spawned()) == 1


def test_a_step_that_names_no_effort_does_not_join_a_native_launched_at_a_named_one(rig):
    """A step with no effort runs at native's own default, so it never reuses a native that was launched at an effort."""
    messages = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'first turn'}]
    first = step(rig.client(), messages, extra_body={'reasoning': {'enabled': True, 'effort': 'high'}})
    messages += [as_history(first), {'role': 'user', 'content': 'second turn'}]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] != 'reused'


def test_session_identity_counts_an_effort_only_as_named():
    def body(**out):
        return json.dumps({'thinking': {'type': 'adaptive', 'display': 'summarized'}, 'output_config': out, 'max_tokens': 9})
    assert directsdk._ident_body(body(effort='high')) == directsdk._ident_body(body(effort='low'))
    assert directsdk._ident_body(body(effort='high')) != directsdk._ident_body(json.dumps({'thinking': {'type': 'adaptive', 'display': 'summarized'}, 'max_tokens': 9}))
    # Everything else still keys the session: a format, the thinking parameters, the output cap.
    assert directsdk._ident_body(body(effort='high')) != directsdk._ident_body(body(effort='high', format={'type': 'json_schema'}))
    assert directsdk._ident_body(body(effort='high')) != directsdk._ident_body(body(effort='high').replace('summarized', 'updates'))
    assert directsdk._ident_body(body(effort='high')) != directsdk._ident_body(body(effort='high').replace('9', '8'))
    # Key order is part of the request (a schema's property order): it still keys the session.
    first = json.dumps({'output_config': {'effort': 'high', 'format': {'schema': {'properties': {'a': {}, 'b': {}}}}}})
    swapped = json.dumps({'output_config': {'effort': 'high', 'format': {'schema': {'properties': {'b': {}, 'a': {}}}}}})
    assert directsdk._ident_body(first) != directsdk._ident_body(swapped)


def test_a_step_asking_for_more_effort_than_its_native_rebuilds_once_at_the_higher_effort(rig):
    """A native thinks at its launch effort for life, so a conversation that started on a reasoning-off turn (low) moves
    to a native launched at the higher effort when a later step asks for it; lower asks keep reusing that one."""
    messages = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'first turn'}]
    modes = []
    for turn, reasoning in enumerate(({'enabled': False}, {'enabled': True, 'effort': 'high'}, {'enabled': False},
                                      {'enabled': True, 'effort': 'medium'}, {'enabled': True, 'effort': 'high'})):
        answer = step(rig.client(), messages, extra_body={'reasoning': reasoning})
        modes.append(answer.usage.model_dump()['native_admission']['session'])
        messages += [as_history(answer), {'role': 'user', 'content': f'turn {turn + 2}'}]
    assert modes == ['cold', 'rebuild:effort', 'reused', 'reused', 'reused']
    assert len(rig.spawned()) == 2


def test_effort_cover_never_lowers_the_effort_a_step_asked_for():
    covers = directsdk._effort_covers
    assert covers('high', 'low') and covers('high', 'high') and covers('max', 'xhigh') and covers(None, None)
    assert not covers('low', 'high') and not covers('high', 'xhigh') and not covers('medium', 'max')
    # Unknown levels only match themselves.
    assert covers('turbo', 'turbo') and not covers('turbo', 'low') and not covers('high', 'turbo')


def test_a_cold_native_logs_the_first_row_it_no_longer_repeats_from_its_conversations_last_request(rig, caplog):
    """Log only: a cold spawn in a conversation this process already served names the first row that differs from
    that conversation's last request (`cold_prev=`), with that row's block kinds and characters on both sides; a new
    conversation has none, and the line adds no cache mark."""
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    messages = [{'role': 'user', 'content': 'SECRETTEXT hello'}]
    for text in ('SECRETTEXT again', 'SECRETTEXT third'):
        messages += [as_history(step(rig.client(), messages)), {'role': 'user', 'content': text}]
    old = directsdk._session_pool[0].pid
    directsdk._session_discard(directsdk._session_pool[0], 'test', 'test')  # e.g. a killed native, retried
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'cold'
    (line,) = [line for line in _parity_lines(caplog) if 'cold_prev=' in line]
    # The fake native keeps its first answer's text empty in its own transcript: that row is the first that differs.
    assert line.split(' ', 3)[3] == (f'cold_prev={old} first_diff=1 role=a blocks=1/1 chars=0/21 rows=5/3 '
                                     'byte_diff=1 byte_role=a byte_block=0 byte_kinds=text/text '
                                     'row_kinds=text1/text1 row_chars=0/21'), line
    # Another conversation (a new first row) spawns cold with no line.
    other = [{'role': 'user', 'content': 'SECRETTEXT elsewhere'}]
    assert step(rig.client(), other).usage.model_dump()['native_admission']['session'] == 'cold'
    assert len([line for line in _parity_lines(caplog) if 'cold_prev=' in line]) == 1


def test_a_cold_prior_comes_from_the_last_forwarded_request_even_when_that_step_failed(rig, caplog):
    """The relay records every request it sent upstream, so a native killed mid-step (the request went upstream, the step
    never finished) still leaves its last request as the comparison for the cold spawn that follows."""
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    messages = [{'role': 'user', 'content': 'SECRETTEXT hello'}]
    messages += [as_history(step(rig.client(), messages)), {'role': 'user', 'content': 'SECRETTEXT again'}]
    session = directsdk._session_pool[0]
    key = next(iter(directsdk._LAST_PROFILE))
    assert directsdk._LAST_PROFILE[key][1][1] == 1  # the first request's single row
    # A forwarded request that never completes a step: the relay saw it, so it is what a cold spawn compares with.
    import admission
    body = json.dumps({'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': 'x'}]}] * 4}).encode()
    admission.observe_parity(session.admission, body)
    # Profiled but not yet sent (a refused connection stops here): the last sent request stays the comparison.
    assert directsdk._LAST_PROFILE[key][1][1] == 1
    admission.remember_sent(session.admission)  # what the relay calls once conn.request() returned
    assert directsdk._LAST_PROFILE[key] == (session.pid, session.admission.parity) and session.admission.parity[1] == 4


def test_a_delegated_child_sharing_the_history_never_takes_the_chats_slot(rig):
    messages = [{'role': 'user', 'content': 'SECRETTEXT hello'}]
    step(rig.client(), messages)
    step(rig.client(), messages, hermes_cache_ttl='5m')
    keys = list(directsdk._LAST_PROFILE)
    assert len(keys) == 2 and keys[0][0] == keys[1][0] and {k[2] for k in keys} == {None, '5m'}


def test_a_failing_cold_lookup_leaves_the_spawn_in_session_mode(rig, monkeypatch):
    def broken(key):
        raise RuntimeError('lookup failed')
    monkeypatch.setattr(directsdk, '_last_profile', broken)
    messages = [{'role': 'user', 'content': 'hello'}]
    assert step(rig.client(), messages).usage.model_dump()['native_admission']['session'] == 'cold'


def test_the_name_of_the_model_that_answered_never_moves_a_session(rig):
    """The reply names Claude's own model (`claude-opus-5-6`) whatever was asked for (`opus`, `...[1m]`); the session
    goes by what was asked for, so a chat stays on its native and a replay still finds its history."""
    rig.upstream.reply = lambda n, body: sse(f'm{n}', [{'type': 'text', 'text': f'answer {n}'}], 'end_turn').replace(b'"sonnet"', b'"claude-opus-5-6"')
    for spawns, asked in enumerate(('opus', 'claude-opus-5-6[1m]'), 1):
        client, messages = rig.client(), [{'role': 'user', 'content': f'hello {asked}'}]
        for expected in ('cold', 'reused', 'reused'):
            reply = client.create(model=asked, messages=messages, tools=TOOLS)
            assert reply.model == 'claude-opus-5-6' and reply.usage.native_admission.session == expected
            chunks = list(client.create(model=asked, messages=messages + [as_history(reply), {'role': 'user', 'content': 'on'}], tools=TOOLS, stream=True))
            assert chunks[-1].model == 'claude-opus-5-6' and chunks[-1].usage.native_admission.session == 'reused'
            messages += [as_history(reply), {'role': 'user', 'content': 'on'}, as_history(chunks[-1]._response), {'role': 'user', 'content': 'more'}]
        assert len(rig.spawned()) == spawns
        assert all(s['argv'][s['argv'].index('--model') + 1] == 'claude-opus-5-6[1m]' for s in rig.spawned())
