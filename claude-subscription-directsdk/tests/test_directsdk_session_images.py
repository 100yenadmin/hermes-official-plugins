"""Session mode: a tool result with images reaches the live native over its parked call, as a replay would send it."""
import base64
import json

import pytest

import admission
import directsdk
import test_directsdk_session as session_tests
from test_directsdk_session import as_history, rig, step  # noqa: F401  (rig is a fixture)


def png(width=8, height=6, extra=0):
    return base64.b64encode(b'\x89PNG\r\n\x1a\n' + (13).to_bytes(4, 'big') + b'IHDR' + width.to_bytes(4, 'big') + height.to_bytes(4, 'big')
                            + b'\x08\x02\0\0\0' + b'\0' * extra).decode()


def jpeg(width=8, height=6):
    return base64.b64encode(b'\xff\xd8' + b'\xff\xe0\0\x04JF' + b'\xff\xc4\0\x03\0' + b'\xff\xc0\0\x0b\x08' + height.to_bytes(2, 'big')
                            + width.to_bytes(2, 'big') + b'\x01\x01\x11\0').decode()


DATA, OTHER, BMP = png(), jpeg(), base64.b64encode(b'BM' + bytes(30)).decode()
PLAIN = "    if not force and size <= int("
# Native keeps an MCP image as an API image block. FAKE_IMAGE_RESIZE stands in for a native that recompresses it.
# FAKE_IMAGE_TURNED swaps the blocks' order in native's copy.
KEEPS = """    if any(b['type'] == 'image' for b in result['content']):
        return [b if b['type'] == 'text' else {'type':'image','source':{'type':'base64','media_type':b['mimeType'],'data':os.environ.get('FAKE_IMAGE_RESIZE') or b['data']}} for b in (result['content'][::-1] if os.environ.get('FAKE_IMAGE_TURNED') else result['content'])]
"""
# Native keeps the text of its own answers, so its next request repeats them.
DELTA = "            elif event['type'] == 'content_block_delta' and event['delta']['type'] == 'input_json_delta':\n"
WRITES = """            elif event['type'] == 'content_block_delta' and event['delta']['type'] == 'text_delta':
                message['content'][event['index']]['text'] += event['delta']['text']
"""


@pytest.fixture(autouse=True)
def native_with_images(monkeypatch):
    native = session_tests.NATIVE
    for line, extra in ((PLAIN, KEEPS), (DELTA, WRITES)):
        assert native.count(line) == 1
        native = native.replace(line, extra + line)
    monkeypatch.setattr(session_tests, 'NATIVE', native)
    monkeypatch.setattr(directsdk, '_native_changes_images', False, raising=False)


def picture(data=DATA, media='image/png'):
    return {'type': 'image_url', 'image_url': {'url': f'data:{media};base64,{data}'}}


def call(rig):
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(rig.client(), messages)
    messages.append(as_history(first))
    return messages, [c.id for c in first.choices[0].message.tool_calls]


def mode(response):
    return response.usage.model_dump()['native_admission']['session']


def sent(body, tool_id):
    return next(b['content'] for m in body['messages'] if isinstance(m['content'], list) for b in m['content']
                if b.get('type') == 'tool_result' and b['tool_use_id'] == tool_id)


def bare(blocks):
    return [{k: v for k, v in b.items() if k != 'cache_control'} for b in blocks]


@pytest.mark.parametrize('content', [[picture()], [{'type': 'text', 'text': 'Screenshot:'}, picture()],
                                     [{'type': 'text', 'text': 'Two:'}, picture(), picture(OTHER, 'image/jpeg')]])
def test_an_image_result_keeps_the_native_and_a_replay_sends_the_same_blocks(rig, content):
    messages, ids = call(rig)
    messages += [{'role': 'tool', 'tool_call_id': i, 'content': content} for i in ids]
    second = step(rig.client(), messages)
    assert mode(second) == 'reused' and len(rig.spawned()) == 1
    live = [bare(sent(rig.upstream.bodies[-1], i)) for i in ids]
    assert live == [directsdk.content_blocks(content)] * len(ids)
    messages += [as_history(second), {'role': 'user', 'content': 'hello'}]
    assert mode(step(rig.client(), messages)) == 'reused'
    # Native's own copy, no longer the newest row, which the relay would have repaired.
    assert [bare(sent(rig.upstream.bodies[-1], i)) for i in ids] == live
    directsdk._session_shutdown()
    messages[-1] = {'role': 'user', 'content': 'hello again'}
    step(rig.client(), messages)
    assert len(rig.spawned()) == 2
    assert [bare(sent(rig.upstream.bodies[-1], i)) for i in ids] == live


@pytest.mark.parametrize('change, value', [('FAKE_IMAGE_RESIZE', OTHER), ('FAKE_IMAGE_TURNED', '1')])
def test_an_image_native_changed_is_answered_then_replayed(rig, caplog, change, value):
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    client = rig.client()
    client.env[change] = value
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(client, messages)
    messages.append(as_history(first))
    messages += [{'role': 'tool', 'tool_call_id': c.id, 'content': [{'type': 'text', 'text': 'Screenshot:'}, picture()]} for c in first.choices[0].message.tool_calls]
    second = step(client, messages)
    assert second.choices[0].message.content
    assert any('reason=native-rewrote-tool-result' in r.getMessage() for r in caplog.records)
    messages += [as_history(second), {'role': 'user', 'content': 'hello'}]
    assert mode(step(client, messages)) != 'reused' and len(rig.spawned()) == 2


def test_after_one_changed_image_the_next_ones_are_replayed_and_text_is_not(rig, caplog):
    """A Claude Code update that shrinks images earlier costs one cold start per Hermes process, not one per image."""
    caplog.set_level('INFO', logger=directsdk._session_log.name)

    def round_with(client, content, ask):
        messages = [{'role': 'user', 'content': ask}]
        first = step(client, messages)
        messages.append(as_history(first))
        messages += [{'role': 'tool', 'tool_call_id': c.id, 'content': content} for c in first.choices[0].message.tool_calls]
        return mode(step(client, messages))

    client = rig.client()
    client.env['FAKE_IMAGE_RESIZE'] = OTHER
    shot = [{'type': 'text', 'text': 'Screenshot:'}, picture()]
    kills = lambda: sum('reason=native-rewrote-tool-result' in r.getMessage() for r in caplog.records)
    assert round_with(client, shot, 'call probe in parallel') == 'reused' and kills() == 1
    # Another chat: its image never reaches the live native, so nothing is changed and nothing starts cold.
    assert round_with(client, shot, 'call probe in parallel, another chat').startswith('rebuild') and kills() == 1
    assert round_with(client, 'plain text', 'call probe in parallel, a third chat') == 'reused' and kills() == 1


@pytest.mark.parametrize('extra, content', [
    ({'is_error': True}, [picture()]),
    ({}, [picture(BMP)]),  # Claude cannot read it: a note takes its place, a list of text alone
    ({}, [{'type': 'text', 'text': 'Screenshot:'}, picture(BMP), picture()]),  # the note is a second text in a row
    ({}, [picture('not base64!')]),
    ({}, [picture(png(1991, 10))]),
    ({}, [picture(png(10, 1991))]),
    ({}, [picture(jpeg(10, 1991), 'image/jpeg')]),
    ({}, [picture(jpeg()[:12], 'image/jpeg')]),
    ({}, [picture(png(extra=450_000))]),
    ({}, [picture(), picture(png(1991, 10))]),
    ({}, [{'type': 'document', 'source': {'type': 'base64', 'media_type': 'application/pdf', 'data': DATA}}]),
    ({}, [{'type': 'text', 'text': 'a'}, {'type': 'text', 'text': 'b'}, picture()]),
    ({}, [{'type': 'text', 'text': 'only text'}]),
    ({}, [{'type': 'text', 'text': 5}, picture()]),
    ({}, [{'type': 'image', 'source': 'abc'}]),
    ({}, [])])
def test_what_native_could_not_keep_is_not_handed_to_it(extra, content):
    assert directsdk._mcp_content({'role': 'tool', 'tool_call_id': 'a', 'content': content, **extra}) is None


@pytest.mark.parametrize('content', [
    [picture(media='image/tiff')], [picture(media='image/jpeg')], [picture(OTHER)], [picture(OTHER, 'image/jpg')],
    [{'type': 'image', 'source': {'data': OTHER, 'media_type': 'image/png', 'type': 'base64'}}], [picture(BMP), picture(OTHER)]])
def test_a_corrected_picture_is_handed_over_as_a_replay_sends_it(content):
    handed = directsdk._mcp_content({'role': 'tool', 'tool_call_id': 'a', 'content': content})
    kept = [b if b['type'] == 'text' else {'type': 'image', 'source': {'type': 'base64', 'media_type': b['mimeType'], 'data': b['data']}} for b in handed]
    _, frames = directsdk.prepare_history([{'role': 'tool', 'tool_call_id': 'a', 'content': content}])
    assert kept == directsdk.content_blocks(content) == frames[0]['message']['content'][0]['content']
    assert directsdk._kept_as_sent(kept, directsdk.content_blocks(content))


def test_text_results_keep_their_exact_form():
    assert directsdk._mcp_content({'content': ''}) == [{'type': 'text', 'text': ''}]
    assert directsdk._mcp_content({'content': 'x', 'is_error': True}) == [{'type': 'text', 'text': 'x'}]


def test_images_up_to_the_measured_size_are_handed_over():
    for source in (picture(png(1990, 1200)), picture(jpeg(1200, 1990), 'image/jpeg'), picture(png(extra=440_000))):
        (block,) = directsdk._mcp_content({'content': [source]})
        assert block['type'] == 'image' and source['image_url']['url'].endswith(block['data'])


def test_a_text_and_an_image_in_one_round_reach_their_own_calls(rig):
    messages, ids = call(rig)
    assert len(ids) == 2
    messages += [{'role': 'tool', 'tool_call_id': ids[0], 'content': 'PLAIN'}, {'role': 'tool', 'tool_call_id': ids[1], 'content': [picture()]}]
    assert mode(step(rig.client(), messages)) == 'reused' and len(rig.spawned()) == 1
    body = rig.upstream.bodies[-1]
    assert directsdk._native_text(sent(body, ids[0])) == 'PLAIN' and bare(sent(body, ids[1])) == directsdk.content_blocks([picture()])


def test_an_image_round_forwarded_in_another_order_is_answered_then_replayed(rig, caplog):
    caplog.set_level('INFO', logger=directsdk._session_log.name)
    client = rig.client()
    client.env['FAKE_REVERSE'] = '1'
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(client, messages)
    messages.append(as_history(first))
    messages += [{'role': 'tool', 'tool_call_id': c.id, 'content': [picture(data, media)]}
                 for c, data, media in zip(first.choices[0].message.tool_calls, (DATA, OTHER), ('image/png', 'image/jpeg'))]
    assert step(client, messages).choices[0].message.content
    assert any('reason=native-rewrote-tool-result' in r.getMessage() for r in caplog.records)


def test_the_key_order_inside_an_image_source_is_no_change():
    source = {'type': 'base64', 'media_type': 'image/png', 'data': DATA}
    rows = [{'type': 'tool_result', 'tool_use_id': 'a', 'content': [{'type': 'image', 'source': s}]} for s in (source, dict(reversed(source.items())))]
    assert len({json.dumps(admission._unmarked(row)) for row in rows}) == 1
    assert len({json.dumps(admission._unmarked(row['content'][0])) for row in rows}) == 1


def test_native_copies_are_compared_block_by_block():
    text, image = {'type': 'text', 'text': 'a'}, directsdk.content_blocks([picture()])[0]
    same = directsdk._kept_as_sent
    assert same([text, dict(image, cache_control={'type': 'ephemeral'}), {'type': 'text', 'text': 'reminder'}], [text, image])
    assert not any(same(kept, [text, image]) for kept in (None, 'a', [], [image, text], [text], [text, image, image]))


def rows(body):
    """A request's messages as the prompt cache sees them: no cache marks, block keys in any order."""
    return [(m['role'], [json.dumps(admission._unmarked(b), sort_keys=True) for b in m['content']]) for m in body['messages']]


def test_a_mislabelled_screenshot_never_breaks_the_chat(rig):
    """A person asks, a tool returns a JPEG marked PNG, the answer arrives, and the chat goes on: one process, and each
    request repeats the last one and sends what a replay sends. Before, Anthropic refused every message after it."""
    wrong = [{'type': 'text', 'text': 'Screenshot:'}, picture(OTHER, 'image/png')]
    messages, ids = call(rig)
    messages += [{'role': 'tool', 'tool_call_id': i, 'content': wrong} for i in ids]
    answer = step(rig.client(), messages)
    assert answer.choices[0].message.content.startswith('got ')
    messages += [as_history(answer), {'role': 'user', 'content': 'what is in the corner?'}]
    after = step(rig.client(), messages)
    assert after.choices[0].message.content == 'echo what is in the corner?'
    messages += [as_history(after), {'role': 'user', 'content': 'thanks'}]
    assert [mode(answer), mode(after), mode(step(rig.client(), messages))] == ['reused'] * 3 and len(rig.spawned()) == 1
    asked, answered, followed, thanked = map(rows, rig.upstream.bodies)
    assert answered[:len(asked)] == asked and followed[:len(answered)] == answered and thanked[:len(followed)] == followed
    for body in rig.upstream.bodies[1:]:
        for i in ids:
            assert [b.get('source', {}).get('media_type') for b in sent(body, i)] == [None, 'image/jpeg']
    assert messages[2]['content'] == wrong, "Hermes' own history is never rewritten"
    directsdk._session_shutdown()
    assert step(rig.client(), messages).choices[0].message.content == 'echo thanks' and len(rig.spawned()) == 2
    assert rows(rig.upstream.bodies[-1]) == thanked


def test_a_picture_claude_cannot_read_becomes_the_same_note_live_and_replayed(rig):
    messages, ids = call(rig)
    messages += [{'role': 'tool', 'tool_call_id': i, 'content': [picture(BMP), picture()]} for i in ids]
    answer = step(rig.client(), messages)
    assert mode(answer) == 'reused' and '[Image not attached: unsupported image format (image/bmp).]' in answer.choices[0].message.content
    messages += [as_history(answer), {'role': 'user', 'content': 'next'}]
    assert mode(step(rig.client(), messages)) == 'reused'
    live = rows(rig.upstream.bodies[-1])
    directsdk._session_shutdown()
    step(rig.client(), messages)
    assert rows(rig.upstream.bodies[-1]) == live


def test_pictures_with_the_right_label_and_text_keep_their_exact_bytes():
    gif, webp = (base64.b64encode(raw).decode() for raw in (b'GIF89a' + bytes(10), b'RIFF\x14\0\0\0WEBPVP8 ' + bytes(8)))
    for media, data in (('image/png', DATA), ('image/jpeg', OTHER), ('image/gif', gif), ('image/webp', webp)):
        source = {'data': data, 'type': 'base64', 'media_type': media}  # in the order the caller wrote it
        for block in ({'type': 'image', 'source': source}, {'source': source, 'type': 'image', 'cache_control': {'type': 'ephemeral'}}):
            assert json.dumps(directsdk.content_blocks([block])) == json.dumps([block])
        assert json.dumps(directsdk.content_blocks([picture(data, media)])) == json.dumps(
            [{'type': 'image', 'source': {'type': 'base64', 'media_type': media, 'data': data}}])
    for content in ('text', [{'type': 'text', 'text': 'a', 'citations': []}], [{'type': 'tool_result', 'tool_use_id': 'a', 'content': 'b'}],
                    [{'type': 'tool_result', 'content': [{'text': 'b', 'type': 'text'}], 'tool_use_id': 'a'}]):
        assert json.dumps(directsdk.content_blocks(content)) == json.dumps(content if isinstance(content, list) else [{'type': 'text', 'text': content}])


def test_valid_image_header_cannot_hide_damaged_base64_in_history():
    valid = png(extra=3000)
    # Native accepts whitespace. Keep the full encoding of the valid image as given.
    spaced = valid[:1800] + ' \t\r\n' + valid[1800:]
    damaged = spaced[:2500] + '!' + spaced[2501:]
    for _ in range(2):
        bad, good = directsdk.content_blocks([picture(damaged), picture(spaced)])
        assert bad == {'type': 'text', 'text': '[Image not attached: invalid base64 image data.]'}
        assert good['source']['data'] == spaced
