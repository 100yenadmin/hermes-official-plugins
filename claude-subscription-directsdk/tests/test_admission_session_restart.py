"""Session native replacements preserve the completed tool-loop prefix (#84)."""
import copy
import json
import random

import pytest

import admission
import directsdk
import test_directsdk_session as session_tests
from admission import _breakpoints, _frame_first, _plain, pin_message_breakpoint, stable_request_context
from test_directsdk_session import as_history, rig, sse, step  # noqa: F401

MARKER = {'type': 'ephemeral', 'ttl': '1h'}
CONTEXT = [{'type': 'text', 'text': '<system-reminder>synthetic context</system-reminder>'},
           {'type': 'text', 'text': 'Synthetic account context.'}]


def turn(n, rounds):
    frame = [{'type': 'text', 'text': f'Turn {n}: run the steps.'},
             {'type': 'text', 'text': 'source pack ' * 200 if n == 1 else f'input {n}'}]
    messages = [{'role': 'user', 'content': frame}]
    for k in range(rounds):
        tool_id = f't{n}.{k}'
        messages += [
            {'role': 'assistant', 'content': [
                {'type': 'thinking', 'thinking': f'plan {tool_id}', 'signature': f'sig{tool_id}'},
                {'type': 'tool_use', 'id': tool_id, 'name': 'mcp__hermes__terminal',
                 'input': {'command': f'echo {tool_id}'}}]},
            {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': tool_id, 'content': f'result {tool_id}'}]},
        ]
    return messages


def native(messages, launch, dual=False):
    """The process keeps context on its launch frame; replay into a replacement omits it.

    Like the existing turn-start fixtures, native inserts a fixed env message and marks
    its trailing date; newer native also marks the last assistant block.
    """
    sent = copy.deepcopy(messages)
    sent[launch]['content'] = copy.deepcopy(CONTEXT) + sent[launch]['content']
    sent.insert(1, {'role': 'system', 'content': 'Primary working directory: /tmp/synthetic-session84'})
    if dual and len(sent) > 3:
        sent[-2]['content'][-1]['cache_control'] = copy.deepcopy(MARKER)
    sent.append({'role': 'system', 'content': [
        {'type': 'text', 'text': "Today's date is 2026-10-15.", 'cache_control': copy.deepcopy(MARKER)}]})
    return {'model': 'synthetic', 'messages': sent}


def wire(body):
    return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode()


def pinned(body, queried, memory):
    return json.loads(pin_message_breakpoint(wire(body), queried, memory))


def plain_prefix(messages):
    return wire([{'role': m['role'], 'content': [_plain(b) for b in m['content']]
                 if isinstance(m['content'], list) else m['content']} for m in messages])


@pytest.mark.parametrize('rounds', [1, 12], ids=['short-loop', 'long-loop'])
@pytest.mark.parametrize('dual', [False, True], ids=['one-native-mark', 'two-native-marks'])
def test_restart_boundaries_replay_completed_turn_prefix(rounds, dual):
    first, second, third = [turn(n, rounds) for n in (1, 2, 3)]
    p1 = {}
    opening = pinned(native(first[:1], 0, dual), first[0]['content'], p1)
    assert [_plain(b) for b in opening['messages'][0]['content']] == first[0]['content']
    p1_last = pinned(native(first + second, 0, dual), second[-1]['content'], p1)

    p2 = {}
    start3 = len(first + second) + 1  # native's env message precedes later turns
    p2_first = pinned(native(first + second + third[:1], len(first + second), dual), third[0]['content'], p2)
    # Every message of P1's last tool-step request, excluding its ephemeral date, recurs.
    assert plain_prefix(p2_first['messages'][:start3]) == plain_prefix(p1_last['messages'][:-1])
    assert p2 == {'context': {'index': start3, 'blocks': CONTEXT}}
    assert [_plain(b) for b in p2_first['messages'][start3]['content']] == third[0]['content']

    p2_last = pinned(native(first + second + third, len(first + second), dual), third[-1]['content'], p2)
    assert plain_prefix(p2_last['messages'][:start3]) == plain_prefix(p1_last['messages'][:-1])
    assert [_plain(b) for b in p2_last['messages'][start3]['content']] == third[0]['content']
    fourth = turn(4, rounds)
    p3 = {}
    start4 = len(first + second + third) + 1
    p3_first = pinned(native(first + second + third + fourth[:1], len(first + second + third), dual),
                      fourth[0]['content'], p3)
    assert plain_prefix(p3_first['messages'][:start4]) == plain_prefix(p2_last['messages'][:-1])
    for body in (p2_first, p2_last, p3_first):
        assert [_plain(b) for b in body['messages'][0]['content']] == first[0]['content']
        assert _breakpoints(body) <= 4


def test_session_date_normalization_preserves_remembered_context_drop():
    first, second = turn(1, 1), turn(2, 1)
    memory = {}
    for messages in (first + second[:1], first + second):
        body = native(messages, len(first), dual=True)
        date = body['messages'][-1]['content'][0]['text']
        env = body['messages'][1]['content']
        normalized = stable_request_context(wire(body), messages[-1]['content'], session=True)
        out = json.loads(pin_message_breakpoint(normalized, messages[-1]['content'], memory))
        assert out['messages'][1]['content'] == env + '\n\n' + date
        assert [_plain(b) for b in out['messages'][0]['content']] == first[0]['content']
        assert [_plain(b) for b in out['messages'][len(first) + 1]['content']] == second[0]['content']
        assert memory == {'context': {'index': len(first) + 1, 'blocks': CONTEXT}}
        assert len(out['messages']) == len(body['messages']) - 1
        assert _breakpoints(out) <= 4


def expected_wire(body, queried, drop=False):
    """Expected context-free layout and marker folding for these short-loop fixtures."""
    expected = copy.deepcopy(body)
    messages = expected['messages']
    if drop:
        content = messages[0]['content']
        messages[0]['content'] = content[len(CONTEXT):]
    last = max((i for i, m in enumerate(messages) if m['role'] == 'assistant'), default=-1)
    newest = messages[last + 1]
    matches = 0
    for sent, host in zip(newest['content'], queried):
        if _plain(sent) != _plain(host):
            break
        matches += 1
    target = newest['content'][matches - 1] if matches else messages[last]['content'][-1]
    target.setdefault('cache_control', messages[-1]['content'][0].pop('cache_control'))
    return wire(expected)


def test_kept_alive_and_per_call_wire_output_remains_byte_identical():
    first, second, third = [turn(n, 1) for n in (1, 2, 3)]
    memory = {}
    body = native(first[:1], 0)
    assert pin_message_breakpoint(wire(body), first[0]['content'], memory) == expected_wire(
        body, first[0]['content'], drop=True)
    for messages in (first, first + second, first + second + third):
        body, queried = native(messages, 0), messages[-1]['content']
        assert pin_message_breakpoint(wire(body), queried, memory) == expected_wire(body, queried, drop=True)
    # Per-call mode still drops only on the opening turn, regardless of launch position.
    for messages, launch, queried in ((first[:1], 0, first[0]['content']),
                                     (first + second + third[:1], len(first + second), third[0]['content']),
                                     (first + second + third, len(first + second), third[-1]['content'])):
        body = native(messages, launch)
        assert pin_message_breakpoint(wire(body), queried, None) == expected_wire(
            body, queried, drop=len(messages) == 1)


@pytest.mark.parametrize('case', ['missing-frame', 'duplicate-frame', 'frame-first', 'cache-control',
                                 'metadata', 'non-text', 'string-newest'])
def test_restart_discovery_fails_open(case):
    first, second = turn(1, 1), turn(2, 1)
    body = native(first + second[:1], len(first))
    newest = body['messages'][-2]['content']
    queried = second[0]['content']
    if case == 'missing-frame':
        queried = [{'type': 'text', 'text': 'absent'}]
    elif case == 'duplicate-frame':
        newest += copy.deepcopy(queried)
    elif case == 'frame-first':
        del newest[:len(CONTEXT)]
    elif case == 'cache-control':
        newest[0]['cache_control'] = MARKER
    elif case == 'metadata':
        newest[0]['citations'] = []
    elif case == 'non-text':
        newest[0] = {'type': 'image', 'source': {'type': 'url', 'url': 'https://example.invalid/image'}}
    elif case == 'string-newest':
        body['messages'][-2]['content'] = 'scalar'
    before = copy.deepcopy(body['messages'])
    memory = {}
    out = pinned(body, queried, memory)
    assert plain_prefix(out['messages']) == plain_prefix(before)
    assert memory['context'] is None
    # Discovery never retries, even when a later tool frame could otherwise match.
    valid = native(first + second[:1], len(first))['messages']
    if memory['context'] is None:
        assert not _frame_first(valid, second[0]['content'], memory)
        assert memory == {'context': None}


@pytest.mark.parametrize('case', ['short-history', 'wrong-role', 'changed-context', 'already-dropped', 'string-content'])
def test_recorded_context_mismatches_change_nothing(case):
    first, second = turn(1, 1), turn(2, 1)
    memory = {}
    pinned(native(first + second[:1], len(first)), second[0]['content'], memory)
    messages = native(first + second, len(first))['messages']
    index = memory['context']['index']
    if case == 'short-history':
        messages = messages[:index]
    elif case == 'wrong-role':
        messages[index]['role'] = 'assistant'
    elif case == 'changed-context':
        messages[index]['content'][0]['text'] += ' changed'
    elif case == 'already-dropped':
        del messages[index]['content'][:len(CONTEXT)]
    elif case == 'string-content':
        messages[index]['content'] = 'scalar'
    before = copy.deepcopy(messages)
    assert not _frame_first(messages, second[-1]['content'], memory)
    assert messages == before


@pytest.mark.parametrize('dual', [False, True])
def test_tool_result_restart_replays_context_free_kept_history(dual):
    from admission import restore_queried_turn
    first = turn(1, 2)
    memory = {}
    opening = pinned(native(first[:1], 0, dual), first[0]['content'], memory)
    assert [_plain(b) for b in opening['messages'][0]['content']] == first[0]['content']
    kept = pinned(native(first, 0, dual), first[-1]['content'], memory)
    # Native 2.1.306+ embeds the launch reminder inside the final result on restart.
    restarted = native(first, 0, dual)
    del restarted['messages'][0]['content'][:len(CONTEXT)]
    result = restarted['messages'][-2]['content'][-1]
    result['content'] = [{'type': 'text', 'text': result['content']}, *copy.deepcopy(CONTEXT)]
    queried = copy.deepcopy(first[-1]['content'])
    restored = restore_queried_turn(wire(restarted), queried)
    fresh_memory = {}
    replay = json.loads(pin_message_breakpoint(restored, queried, fresh_memory))
    assert plain_prefix(replay['messages']) == plain_prefix(kept['messages'])
    assert _breakpoints(replay) <= 4
    assert fresh_memory == {'context': None}
    # The step after the restart keeps the same completed prefix.
    later = native(first + turn(2, 0), 0, dual)
    del later['messages'][0]['content'][:len(CONTEXT)]
    later_out = pinned(later, later['messages'][-2]['content'], fresh_memory)
    assert plain_prefix(later_out['messages'][:len(replay['messages']) - 1]) == plain_prefix(replay['messages'][:-1])


# The stand-in keeps its own midnight row; a replacement only learns today's date.
DAY_ONE, DAY_TWO, DAY_THREE = '2031-02-01', '2031-02-02', '2031-02-03'
ENV = 'Synthetic environment'
CLOCK = r"""
from pathlib import Path
native_wire = wire
launch_day = None
date_rows = []
def wire():
    global launch_day
    rows = native_wire()
    day = Path(os.environ['FAKE_CLOCK']).read_text()
    day_line = "Today's date is %s." % day
    if launch_day is None:
        launch_day = day
        if len(rows) > 1:
            date_rows.append((len(rows)-1, day, day_line))
    if day != (date_rows[-1][1] if date_rows else launch_day):
        text = ("The date has changed. Today's date is now %s. No need to announce the new date \u2014 "
                "the user's own clock shows it.") % day
        date_rows.append((len(rows)-1, day, text))
    env = 'Synthetic environment'
    if not date_rows or date_rows[0][2].startswith('The date has changed.'):
        env += "\n\nToday's date is %s." % launch_day
    for index, _, text in reversed(date_rows):
        rows.insert(index+1, {'role':'system','content':[{'type':'text','text':text,
                                                         'cache_control':{'type':'ephemeral'}}]})
    rows.insert(1, {'role':'system','content':env})
    return rows

native_urlopen = urllib.request.urlopen
def retry_auth(request, **kwargs):
    try:
        return native_urlopen(request, **kwargs)
    except urllib.error.HTTPError as error:
        if error.code != 401 or not os.environ.get('FAKE_DATE_AUTH_RETRY'):
            raise
        error.close()
        return native_urlopen(request, **kwargs)
urllib.request.urlopen = retry_auth

"""


@pytest.fixture
def dated_rig(monkeypatch, tmp_path):
    native = session_tests.NATIVE.replace('def query():', CLOCK + 'def query():')
    native = native.replace('    if queue:\n        call_next()\n    else:', "    if queue and '--max-turns' not in sys.argv:\n        call_next()\n    else:")
    native = native.replace("    body = json.dumps({'messages': wire()}).encode()", """    request = {'messages': wire()}
    if os.environ.get('FAKE_DATE_FOUR_MARKS'):
        mark = {'type':'ephemeral'}
        request['system'] = [{'type':'text','text':'fixture system prompt','cache_control':mark}]
        request['tools'] = [{'name':'probe','input_schema':{'type':'object'},'cache_control':mark}]
        for row in reversed(request['messages']):
            if row['role'] == 'assistant':
                row['content'][-1]['cache_control'] = mark
                break
    body = json.dumps(request).encode()""")
    monkeypatch.setattr(session_tests, 'NATIVE', native)
    clock = tmp_path / 'clock'
    clock.write_text(DAY_ONE)
    return clock


def date_rows(body):
    return [m for m in body['messages'] if m['role'] == 'system' and 'date is' in str(m['content'])]


def round_step(rig, client, history, **kwargs):
    def reply(n, _):
        return sse(f'm{n}', [{'type': 'tool_use', 'id': f'toolu_date{n}', 'name': 'mcp__hermes__probe',
                             'input': {'key': str(n)}}], 'tool_use')

    rig.upstream.reply = reply
    response = step(client, history, **kwargs)
    call, = response.choices[0].message.tool_calls
    history.extend([as_history(response), {'role': 'tool', 'tool_call_id': call.id, 'content': f'result {call.id}'}])
    return rig.upstream.bodies[-1]


@pytest.mark.parametrize('session', [True, False], ids=['session', 'per-call'])
def test_midnight_replacements_keep_every_sent_row(dated_rig, rig, session):
    client = rig.client()
    client.env.update(FAKE_CLOCK=str(dated_rig), CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE=str(int(session)))
    history = [{'role': 'user', 'content': f'opening for midnight {session}'}]
    previous = []
    for n in range(10):
        if n == 4:
            dated_rig.write_text(DAY_TWO)
        if n in (4, 8) and session:
            directsdk._session_shutdown()
        body = round_step(rig, client, history)
        sent = body['messages']
        assert plain_prefix(sent[:len(previous)]) == plain_prefix(previous)
        if n < 4:
            assert date_rows(body) == [{'role': 'system', 'content': ENV + f"\n\nToday's date is {DAY_ONE}."}]
        elif n == 4:
            date_index = len(sent) - 1
        if n >= 4:
            assert DAY_TWO in str(sent[date_index])
        previous = sent
    assert len(rig.spawned()) == (3 if session else 10)


def test_live_midnight_row_replays_after_replacement(dated_rig, rig):
    client = rig.client()
    client.env['FAKE_CLOCK'] = str(dated_rig)
    history = [{'role': 'user', 'content': 'opening for live midnight'}]
    before = round_step(rig, client, history)['messages']
    dated_rig.write_text(DAY_TWO)
    live = round_step(rig, client, history)['messages']
    assert plain_prefix(live[:len(before)]) == plain_prefix(before)
    assert live[-1]['content'][0]['text'] == (
        f"The date has changed. Today's date is now {DAY_TWO}. No need to announce the new date — "
        "the user's own clock shows it.")
    later = round_step(rig, client, history)['messages']
    assert plain_prefix(later[:len(live)]) == plain_prefix(live)
    directsdk._session_shutdown()
    replayed = round_step(rig, client, history)['messages']
    assert plain_prefix(replayed[:len(later)]) == plain_prefix(later)


def test_two_midnights_keep_both_date_rows(dated_rig, rig):
    client = rig.client()
    client.env['FAKE_CLOCK'] = str(dated_rig)
    history = [{'role': 'user', 'content': 'opening for two midnights'}]
    previous = round_step(rig, client, history)['messages']
    for day in (DAY_TWO, DAY_THREE):
        dated_rig.write_text(day)
        directsdk._session_shutdown()
        body = round_step(rig, client, history)
        sent = body['messages']
        assert plain_prefix(sent[:len(previous)]) == plain_prefix(previous)
        assert day in str(sent[-1])
        previous = sent
    dates = date_rows(body)
    assert len(dates) == 3
    assert all(day in str(row) for row, day in zip(dates, (DAY_ONE, DAY_TWO, DAY_THREE)))


def test_edited_anchor_moves_its_date_to_the_latest_user(dated_rig, rig):
    client = rig.client()
    client.env['FAKE_CLOCK'] = str(dated_rig)
    history = [{'role': 'user', 'content': 'opening for edited anchor'}]
    round_step(rig, client, history)
    dated_rig.write_text(DAY_TWO)
    directsdk._session_shutdown()
    round_step(rig, client, history)
    directsdk._session_shutdown()
    history[2]['content'] = 'edited result'
    body = round_step(rig, client, history)
    dates = date_rows(body)
    assert len(dates) == 2 and DAY_ONE in str(dates[0])
    assert dates[-1] == body['messages'][-1] and DAY_TWO in str(dates[-1])
    assert dates[-1] == date_rows(round_step(rig, client, history))[-1]


def test_compaction_starts_fresh_date_memory(dated_rig, rig):
    client = rig.client()
    client.env['FAKE_CLOCK'] = str(dated_rig)
    history = [{'role': 'user', 'content': 'opening before compaction'}]
    round_step(rig, client, history)
    dated_rig.write_text(DAY_TWO)
    directsdk._session_shutdown()
    assert len(date_rows(round_step(rig, client, history))) == 2
    compacted = [{'role': 'user', 'content': 'compacted summary'}] + history[1:]
    dates = date_rows(round_step(rig, client, compacted))
    assert len(dates) == 1 and DAY_TWO in str(dates[0])


def test_date_cache_marks_move_off_the_date(dated_rig, rig):
    client = rig.client()
    client.env.update(FAKE_CLOCK=str(dated_rig), FAKE_DATE_FOUR_MARKS='1')
    history = [{'role': 'user', 'content': 'opening for marks'}]
    round_step(rig, client, history)
    dated_rig.write_text(DAY_TWO)
    at_midnight = round_step(rig, client, history)
    directsdk._session_shutdown()
    after = round_step(rig, client, history)
    for body in (at_midnight, after):
        dates = date_rows(body)
        assert len(dates) == 2 and _breakpoints(dates[-1]) == 0
        assert _breakpoints(body) == 4
        newest_user = next(row for row in reversed(body['messages']) if row['role'] == 'user')
        assert _breakpoints(newest_user) == 1


@pytest.mark.parametrize('session', [True, False], ids=['session', 'per-call'])
def test_a_job_that_opens_alike_every_day_only_ever_sees_today(dated_rig, rig, session):
    """The date memory is keyed by how a conversation opens, and a scheduled job opens with the same prompt each day."""
    client = rig.client()
    client.env.update(FAKE_CLOCK=str(dated_rig), CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE=str(int(session)))
    for day in (DAY_ONE, DAY_TWO, '2031-02-03'):
        dated_rig.write_text(day)
        job = [{'role': 'user', 'content': 'daily report'}]
        for _ in range(2):  # the opening request, then one with history
            rows = date_rows(round_step(rig, client, job))
            assert len(rows) == 1 and day in str(rows[0])
        directsdk._session_shutdown()


def said(*texts, day=DAY_ONE, live=()):
    """A request as native builds it: texts take turns (user first), the environment behind the first one. `day` is the
    environment's date; `live` holds (texts before it, day) of the rows a running native adds itself."""
    rows = [{'role': 'assistant' if i % 2 else 'user', 'content': [{'type': 'text', 'text': text}]} for i, text in enumerate(texts)]
    for at, new in reversed(live):
        rows.insert(at, {'role': 'system', 'content': f"The date has changed. Today's date is now {new}. No need to announce it."})
    rows.insert(1, {'role': 'system', 'content': f"Env\n\nToday's date is {day}."})
    return rows


def send(memory, rows, arrives=True):
    """What goes upstream for `rows`, as text; `arrives` False is a request that never left."""
    _, record = admission._replay_dates(rows, memory)
    if arrives and record:
        admission.remember_dates(type('Gate', (), {'staged_dates': (memory, record)})())
    return [row['content'] if isinstance(row['content'], str) else row['content'][0]['text'] for row in rows]


def days(sent):
    return [text[-11:-1] if text.startswith('Env') else text.split('date is ')[1].removeprefix('now ')[:10] for text in sent if 'date is' in text]


def test_dates_follow_only_as_far_as_the_history_repeats():
    memory = admission.DateMemory()
    send(memory, said('open'))
    send(memory, said('open', 'a', 'yes', day=DAY_TWO))
    long = send(memory, said('open', 'a', 'yes', 'b', 'ok', day=DAY_THREE))
    assert days(long) == [DAY_ONE, DAY_TWO, DAY_THREE]
    # The old "yes" is edited and said again later: its date must not follow it behind the newer one.
    edited = send(memory, said('open', 'a', 'no', 'b', 'ok', 'c', 'yes', day=DAY_THREE))
    assert days(edited) == [DAY_ONE, DAY_THREE] and DAY_THREE in edited[-1]
    more = send(memory, said('open', 'a', 'no', 'b', 'ok', 'c', 'yes', 'd', 'on', day=DAY_THREE))
    assert more[:len(edited)] == edited and days(more) == [DAY_ONE, DAY_THREE]


@pytest.mark.parametrize('live', [True, False], ids=['announced by a running native', 'brought by a new one'])
def test_a_date_can_go_back(live):
    memory = admission.DateMemory()
    send(memory, said('open'))
    there = send(memory, said('open', 'a', 'flying west', day=DAY_TWO))
    back = (said('open', 'a', 'flying west', 'b', 'landed', live=((3, DAY_TWO), (5, DAY_ONE))) if live
            else said('open', 'a', 'flying west', 'b', 'landed', day=DAY_ONE))
    sent = send(memory, back)
    assert days(sent) == [DAY_ONE, DAY_TWO, DAY_ONE] and sent[-1].endswith((f'{DAY_ONE}.', 'announce it.'))
    if not live:
        assert sent[:len(there)] == there


def test_chats_that_open_alike_do_not_disturb_each_other():
    memory = admission.DateMemory()
    send(memory, said('daily report'))
    first = send(memory, said('daily report', 'a', 'more', day=DAY_TWO))
    assert days(send(memory, said('daily report', day=DAY_THREE))) == [DAY_THREE]
    assert days(send(memory, said('daily report', 'other answer', 'more', day=DAY_THREE))) == [DAY_THREE]
    again = send(memory, said('daily report', 'a', 'more', 'b', 'and', day=DAY_THREE))
    assert again[:len(first)] == first and days(again) == [DAY_ONE, DAY_TWO, DAY_THREE]


def test_a_job_that_opens_and_answers_alike_continues_todays_run():
    memory = admission.DateMemory()
    for day in (DAY_ONE, DAY_TWO, DAY_THREE):
        assert days(send(memory, said('report', day=day))) == [day]
        assert days(send(memory, said('report', 'OK', 'next', day=day))) == [day]
        assert days(send(memory, said('report', 'OK', 'next', 'OK', 'last', day=day))) == [day]


def test_a_retry_is_not_taken_for_another_chat_that_opened_alike():
    memory = admission.DateMemory()
    send(memory, said('report'))
    send(memory, said('report', 'a', 'x'))
    send(memory, said('report', day=DAY_TWO))
    resumed = send(memory, said('report', 'a', 'x', 'b', 'y', day=DAY_TWO))
    assert days(resumed) == [DAY_ONE, DAY_TWO]
    assert send(memory, said('report', 'a', 'x', 'b', 'y', day=DAY_TWO)) == resumed


def test_a_shortened_retry_keeps_its_date():
    memory = admission.DateMemory()
    send(memory, said('open', 'a', 'x'))
    send(memory, said('open', 'a', 'x', 'b', 'y'))
    retried = send(memory, said('open', 'a', 'x', day=DAY_TWO))
    on = send(memory, said('open', 'a', 'x', 'b', 'z', day=DAY_TWO))
    assert on[:len(retried)] == retried and days(on) == [DAY_ONE, DAY_TWO] and on[-1] == 'z'


def test_a_day_already_said_is_not_announced_twice():
    memory = admission.DateMemory()
    send(memory, said('open', 'a', 'x'))
    replaced = send(memory, said('open', 'a', 'x', 'b', 'y', day=DAY_TWO))
    live = send(memory, said('open', 'a', 'x', 'b', 'y', 'c', 'z', live=((7, DAY_TWO),)))
    assert live[:len(replaced)] == replaced and days(live) == [DAY_ONE, DAY_TWO]


def test_an_unusual_layout_of_the_same_day_is_left_alone():
    memory = admission.DateMemory()
    send(memory, said('open'))
    rows = said('open', 'a', 'x') + [{'role': 'system', 'content': f"Today's date is {DAY_ONE}."}]
    changed, _ = admission._replay_dates(rows, memory)
    assert not changed and rows == said('open', 'a', 'x') + [{'role': 'system', 'content': f"Today's date is {DAY_ONE}."}]


def test_a_branch_keeps_its_own_dates():
    memory = admission.DateMemory()
    send(memory, said('open', 'a', 'left', 'b', 'yes'))
    send(memory, said('open', 'a', 'right', 'b'))
    right = send(memory, said('open', 'a', 'right', 'b', 'yes', day=DAY_TWO))
    left = send(memory, said('open', 'a', 'left', 'b', 'yes', 'c', 'go', live=((7, DAY_TWO),)))
    assert days(right) == days(left) == [DAY_ONE, DAY_TWO]
    assert DAY_TWO in left[-1] and left[-2] == 'go' and DAY_TWO not in left[6]


def test_a_request_that_never_left_is_not_remembered():
    memory = admission.DateMemory()
    send(memory, said('open', 'a', 'more'))
    send(memory, said('open', 'a', 'more', 'b', 'on', day=DAY_TWO), arrives=False)
    assert days(send(memory, said('open', 'a', 'more', 'b', 'on', day=DAY_THREE))) == [DAY_ONE, DAY_THREE]


def test_random_chats_repeat_what_they_sent_and_end_with_today():
    """Days that pass or go back, replaced processes, edits, retries and requests that never left, in any order."""
    def date(day):
        return f'2031-{1 + day // 28:02}-{1 + day % 28:02}'
    for seed in range(300):
        draw, memory, today = random.Random(seed), admission.DateMemory(), 0
        texts, started, live, before = ['open'], 0, [], None
        for step in range(40):
            act = draw.random()
            if act < .12:
                today = max(0, today + draw.choice((1, 1, 1, 2, -1)))
            if act > .93 and len(texts) > 1:
                started, live = today, []
            if .85 < act < .9 and len(texts) > 4:
                texts[draw.randrange(3, len(texts))] += '!'
                started, live, before = today, [], None
            if before and draw.random() > .1:
                texts += [f'a{len(texts)}', draw.choice(('yes', 'ok', f'u{len(texts)}'))]
            if date(today) != (live[-1][1] if live else date(started)):
                live.append((len(texts), date(today)))
            sent = send(memory, said(*texts, day=date(started), live=live), arrives=(arrives := draw.random() > .05))
            assert days(sent)[-1] == date(today), (seed, step)
            assert before is None or sent[:len(before)] == before, (seed, step)
            before = sent if arrives else before


def test_a_text_and_its_block_list_are_the_same_row():
    result = {'type': 'tool_result', 'tool_use_id': 't'}
    rows = [{'role': 'user', 'content': [{**result, 'content': form, 'cache_control': {'type': 'ephemeral'}}]}
            for form in ('out', [{'type': 'text', 'text': 'out'}])] + [{'role': 'user', 'content': [{**result, 'content': 'out', 'is_error': False}]}] + [{'role': 'user', 'content': 'out'}, {'role': 'user', 'content': [{'type': 'text', 'text': 'out'}]}]
    keys = [admission._row_key(row) for row in rows]
    assert keys[0] == keys[1] == keys[2] != keys[3] == keys[4]
    assert admission._row_key({'role': 'user', 'content': [{**result, 'content': 'out', 'is_error': True}]}) != keys[0]


def test_a_chat_in_use_keeps_its_date_memory():
    memory = directsdk._date_memory('used', 'sonnet', '1h')
    for i in range(600):
        directsdk._date_memory(f'other-{i}', 'sonnet', '1h')
        if i % 100 == 0:
            assert directsdk._date_memory('used', 'sonnet', '1h') is memory


def test_date_memory_is_bounded():
    memory = directsdk._date_memory('bounded-chat', 'sonnet', '1h')
    for i in range(1000):
        directsdk._date_memory(f'fixture-{i}', 'sonnet', '1h')
    assert len(directsdk._DATE_MEMORIES) <= 256
    assert directsdk._date_memory('bounded-chat', 'sonnet', '1h') is not memory


@pytest.mark.parametrize('session', [True, False], ids=['session', 'per-call'])
def test_auth_retry_sends_the_same_date_row_once(dated_rig, rig, monkeypatch, session):
    client = rig.client()
    client.env.update(FAKE_CLOCK=str(dated_rig), FAKE_DATE_AUTH_RETRY='1',
                      CLAUDE_SUBSCRIPTION_DIRECTSDK_SESSION_MODE=str(int(session)))
    history = [{'role': 'user', 'content': f'opening for auth refresh {session}'}]
    before = round_step(rig, client, history)['messages']
    dated_rig.write_text(DAY_TWO)
    directsdk._session_shutdown()
    handler = rig.upstream.server.RequestHandlerClass
    post, refused = handler.do_POST, []

    def reject_once(self):
        if refused:
            return post(self)
        refused.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
        error = b'{"error":{"type":"authentication_error","message":"fixture expired"}}'
        self.send_response(401)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(error)))
        self.end_headers()
        self.wfile.write(error)

    monkeypatch.setattr(handler, 'do_POST', reject_once)
    accepted = round_step(rig, client, history)
    assert refused == [accepted]
    dates = date_rows(accepted)
    assert len(dates) == 2 and DAY_TWO in str(dates[-1])
    assert plain_prefix(accepted['messages'][:len(before)]) == plain_prefix(before)
