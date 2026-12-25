"""Session mode: a tool result with images reaches the live native over its parked call, as a replay would send it."""
import base64

import pytest

import directsdk
import test_directsdk_session as session_tests
from test_directsdk_session import as_history, rig, step  # noqa: F401  (rig is a fixture)


def png(width=8, height=6, extra=0):
    return base64.b64encode(b'\x89PNG\r\n\x1a\n' + (13).to_bytes(4, 'big') + b'IHDR' + width.to_bytes(4, 'big') + height.to_bytes(4, 'big')
                            + b'\x08\x02\0\0\0' + b'\0' * extra).decode()


def jpeg(width=8, height=6):
    return base64.b64encode(b'\xff\xd8' + b'\xff\xe0\0\x04JF' + b'\xff\xc4\0\x03\0' + b'\xff\xc0\0\x0b\x08' + height.to_bytes(2, 'big')
                            + width.to_bytes(2, 'big') + b'\x01\x01\x11\0').decode()


DATA, OTHER = png(), jpeg()
PLAIN = "    if not force and size <= int("
# Native keeps an MCP image as an API image block. FAKE_IMAGE_RESIZE stands in for a native that recompresses it.
KEEPS = """    if any(b['type'] == 'image' for b in result['content']):
        return [b if b['type'] == 'text' else {'type':'image','source':{'type':'base64','media_type':b['mimeType'],'data':os.environ.get('FAKE_IMAGE_RESIZE') or b['data']}} for b in result['content']]
"""


@pytest.fixture(autouse=True)
def native_with_images(monkeypatch):
    assert session_tests.NATIVE.count(PLAIN) == 1
    monkeypatch.setattr(session_tests, 'NATIVE', session_tests.NATIVE.replace(PLAIN, KEEPS + PLAIN))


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
    directsdk._session_shutdown()
    messages[-1] = {'role': 'user', 'content': 'hello again'}
    step(rig.client(), messages)
    assert len(rig.spawned()) == 2
    assert [bare(sent(rig.upstream.bodies[-1], i)) for i in ids] == live


def test_an_image_native_changed_is_answered_then_replayed(rig):
    client = rig.client()
    client.env['FAKE_IMAGE_RESIZE'] = OTHER
    messages = [{'role': 'user', 'content': 'call probe in parallel'}]
    first = step(client, messages)
    messages.append(as_history(first))
    messages += [{'role': 'tool', 'tool_call_id': c.id, 'content': [picture()]} for c in first.choices[0].message.tool_calls]
    second = step(client, messages)
    assert second.choices[0].message.content
    messages += [as_history(second), {'role': 'user', 'content': 'hello'}]
    assert mode(step(client, messages)) != 'reused' and len(rig.spawned()) == 2


@pytest.mark.parametrize('extra, content', [
    ({'is_error': True}, [picture()]),
    ({}, [picture(media='image/tiff')]),
    ({}, [picture(media='image/jpeg')]),  # the bytes are a PNG
    ({}, [picture('not base64!')]),
    ({}, [picture(png(1991, 10))]),
    ({}, [picture(png(10, 1991))]),
    ({}, [picture(jpeg(10, 1991), 'image/jpeg')]),
    ({}, [picture(jpeg()[:12], 'image/jpeg')]),
    ({}, [picture(png(extra=450_000))]),
    ({}, [picture(), picture(png(1991, 10))]),
    ({}, [{'type': 'document', 'source': {'type': 'base64', 'media_type': 'application/pdf', 'data': DATA}}]),
    ({}, [])])
def test_what_native_could_not_keep_is_not_handed_to_it(extra, content):
    assert directsdk._mcp_content({'role': 'tool', 'tool_call_id': 'a', 'content': content, **extra}) is None


def test_text_results_keep_their_exact_form():
    assert directsdk._mcp_content({'content': ''}) == [{'type': 'text', 'text': ''}]
    assert directsdk._mcp_content({'content': 'x', 'is_error': True}) == [{'type': 'text', 'text': 'x'}]


def test_images_up_to_the_measured_size_are_handed_over():
    for source in (picture(png(1990, 1200)), picture(jpeg(1200, 1990), 'image/jpeg'), picture(png(extra=440_000))):
        (block,) = directsdk._mcp_content({'content': [source]})
        assert block['type'] == 'image' and source['image_url']['url'].endswith(block['data'])
