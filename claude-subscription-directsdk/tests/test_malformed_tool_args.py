"""Tests that malformed JSON in assistant tool_calls arguments degrades cleanly instead of raising JSONDecodeError (#536)."""
import json
import logging

import directsdk
import pytest


def test_prepare_history_degrades_malformed_tool_call_arguments(caplog):
    bad_args = '{"path": "foo.py", "content": "unterminated'
    messages = [
        {"role": "user", "content": "write foo.py"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "write_file", "arguments": bad_args},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
    ]

    with caplog.at_level(logging.WARNING):
        _system, frames = directsdk.prepare_history(messages)

    assistant_blocks = frames[1]["message"]["content"]
    assert assistant_blocks == [
        {
            "type": "tool_use",
            "id": "call_1",
            "name": f"{directsdk.PREFIX}write_file",
            "input": {"_unparsed_arguments": bad_args},
        }
    ]
    assert "Malformed JSON in assistant tool_calls arguments" in caplog.text


def test_prepare_history_treats_corrupted_carrier_arguments_as_mismatch_and_caps_raw_text():
    long_bad_args = '{"content": "' + ("x" * 5000)
    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {"name": "write_file", "arguments": long_bad_args},
                }
            ],
            "reasoning_details": [
                {
                    "type": directsdk.CARRIER,
                    "version": 1,
                    "projection": {
                        "content": "",
                        "tool_calls": [{"id": "call_2", "name": "write_file", "input": {"content": "valid"}}],
                    },
                    "messages": [{"role": "assistant", "content": [{"type": "thinking", "thinking": "stale"}]}],
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_2", "content": "ok"},
    ]

    _system, frames = directsdk.prepare_history(messages)
    tool_use = frames[1]["message"]["content"][0]
    assert tool_use["type"] == "tool_use"
    assert len(tool_use["input"]["_unparsed_arguments"]) == directsdk._UNPARSED_ARGUMENTS_CAP


@pytest.mark.parametrize(
    ("first_args", "second_args"),
    [
        ('{"value":"' + "x" * 2000 + "A", '{"value":"' + "x" * 2000 + "B"),
        ('{"value":', json.dumps({"_unparsed_arguments": '{"value":'})),
    ],
    ids=["same-bounded-prefix", "parsed-fallback-lookalike"],
)
def test_malformed_arguments_are_distinct_for_session_comparisons(first_args, second_args):
    def history(args):
        return [
            {"role": "user", "content": "run probe"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "probe", "arguments": args}},
            ]},
            {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        ]

    first, second = history(first_args), history(second_args)
    assert directsdk._message_key(first[1]) != directsdk._message_key(second[1])

    first_unparsed, second_unparsed = {}, {}
    _, first_frames = directsdk.prepare_history(first, unparsed_by_frame=first_unparsed)
    _, second_frames = directsdk.prepare_history(second, unparsed_by_frame=second_unparsed)
    assert first_frames == second_frames
    for frames in (first_frames, second_frames):
        frames[1]["message"]["content"].insert(0, {"type": "thinking", "thinking": "fixture"})
    _, dropped, turn = directsdk.drop_open_turn_thinking(first_frames, unparsed_by_frame=first_unparsed)
    assert dropped == 1
    assert directsdk.drop_open_turn_thinking(
        second_frames, turn, unparsed_by_frame=second_unparsed,
    ) == (second_frames, 0, None)
