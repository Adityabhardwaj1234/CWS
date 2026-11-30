"""Tool protocol: prompt text and the streaming parser."""

from __future__ import annotations

import json

import pytest

from claudebridge.toolproto import (
    ToolCall,
    ToolStreamParser,
    format_tool_calls,
    parse_tool_calls,
    protocol_header,
)


def run_parser(chunks):
    parser = ToolStreamParser()
    events = []
    for chunk in chunks:
        events.extend(parser.feed(chunk))
    events.extend(parser.close())
    return events


def text_of(events):
    return "".join(payload for kind, payload in events if kind == "text")


def tools_of(events):
    return [payload for kind, payload in events if kind == "tool"]


# --------------------------------------------------------------------------
# plain text
# --------------------------------------------------------------------------


def test_plain_text_is_passed_through_without_delay():
    events = run_parser(["Hello", " world", "!"])
    assert text_of(events) == "Hello world!"
    assert tools_of(events) == []


def test_text_with_angle_brackets_is_not_swallowed():
    events = run_parser(["a < b and c > d", " done"])
    assert text_of(events) == "a < b and c > d done"


def test_partial_marker_is_held_back_then_flushed():
    parser = ToolStreamParser()
    first = parser.feed("result is 4")
    assert text_of(first) == "result is 4"
    # a partial marker must not be emitted while it may still become a block
    assert text_of(parser.feed("<tool_ca")) == ""
    # ...and is released as normal text if the stream ends there
    assert text_of(parser.close()) == "<tool_ca"


def test_false_marker_prefix_is_flushed_on_close():
    events = run_parser(["value <", "3"])
    assert text_of(events) == "value <3"


# --------------------------------------------------------------------------
# tool calls
# --------------------------------------------------------------------------


def test_single_tool_call_across_chunks():
    payload = format_tool_calls([ToolCall("Read", {"file_path": "a.txt"})])
    events = run_parser([payload[i : i + 5] for i in range(0, len(payload), 5)])
    calls = tools_of(events)
    assert len(calls) == 1
    assert calls[0].name == "Read"
    assert calls[0].input == {"file_path": "a.txt"}
    assert calls[0].id.startswith("toolu_")


def test_text_before_tool_call_is_streamed_first():
    payload = "Reading the file now.\n" + format_tool_calls(
        [ToolCall("Read", {"file_path": "a.txt"})]
    )
    events = run_parser([payload])
    assert text_of(events) == "Reading the file now.\n"
    assert len(tools_of(events)) == 1


def test_multiple_tool_calls_in_one_block():
    payload = """<tool_calls>[{"name":"Read","input":{"file_path":"a"}},{"name":"Glob","input":{"pattern":"*.py"}}]</tool_calls>"""
    calls = tools_of(run_parser([payload]))
    assert [c.name for c in calls] == ["Read", "Glob"]
    assert calls[1].input == {"pattern": "*.py"}


def test_fenced_variant():
    payload = '```tool_calls\n[{"name":"Bash","input":{"command":"ls"}}]\n```'
    calls = tools_of(run_parser([payload]))
    assert len(calls) == 1
    assert calls[0].name == "Bash"


def test_anthropic_invoke_variant():
    payload = (
        '<function_calls><invoke name="Read"><parameter name="file_path">x.py</parameter>'
        "</invoke></function_calls>"
    )
    calls = tools_of(run_parser([payload]))
    assert calls[0].name == "Read"
    assert calls[0].input == {"file_path": "x.py"}


def test_parameter_value_is_json_decoded_when_possible():
    payload = (
        '<tool_calls><invoke name="Write"><parameter name="content">{&quot;a&quot;:1}'
        "</parameter></invoke></tool_calls>"
    )
    calls = tools_of(run_parser([payload]))
    assert calls and calls[0].input["content"] == {"a": 1}


def test_trailing_commas_are_repaired():
    payload = '<tool_calls>[{"name":"Read","input":{"file_path":"a.txt"},}]</tool_calls>'
    calls = tools_of(run_parser([payload]))
    assert calls[0].input == {"file_path": "a.txt"}


def test_single_quoted_python_dict_is_accepted():
    payload = "<tool_calls>[{'name': 'Read', 'input': {'file_path': 'a.txt'}}]</tool_calls>"
    calls = tools_of(run_parser([payload]))
    assert calls[0].name == "Read"


def test_unclosed_block_is_salvaged_on_close():
    payload = '<tool_calls>[{"name":"Read","input":{"file_path":"a.txt"}}]'
    events = run_parser([payload])
    calls = tools_of(events)
    assert len(calls) == 1


def test_text_after_tool_block_still_streams():
    payload = (
        format_tool_calls([ToolCall("Read", {"file_path": "a"})]) + "\nAll done."
    )
    events = run_parser([payload])
    assert "All done." in text_of(events)
    assert len(tools_of(events)) == 1


def test_two_separate_tool_blocks():
    payload = (
        format_tool_calls([ToolCall("Read", {"file_path": "a"})])
        + " mid "
        + format_tool_calls([ToolCall("Read", {"file_path": "b"})])
    )
    events = run_parser([payload])
    assert [c.input["file_path"] for c in tools_of(events)] == ["a", "b"]
    assert "mid" in text_of(events)


def test_input_as_json_string_is_decoded():
    payload = '<tool_calls>[{"name":"Read","input":"{\\"file_path\\":\\"a.txt\\"}"}]</tool_calls>'
    calls = tools_of(run_parser([payload]))
    assert calls[0].input == {"file_path": "a.txt"}


def test_arguments_key_alias():
    payload = '<tool_calls>[{"name":"Read","arguments":{"file_path":"a"}}]</tool_calls>'
    calls = tools_of(run_parser([payload]))
    assert calls[0].input == {"file_path": "a"}


def test_wrapped_tool_calls_object():
    payload = '<tool_calls>{"tool_calls":[{"name":"Read","input":{"file_path":"a"}}]}</tool_calls>'
    calls = tools_of(run_parser([payload]))
    assert calls[0].name == "Read"


def test_unknown_tool_names_pass_through():
    payload = '<tool_calls>[{"name":"mcp__server__thing","input":{"x":1}}]</tool_calls>'
    calls = tools_of(run_parser([payload]))
    assert calls[0].name == "mcp__server__thing"


def test_garbage_payload_produces_no_calls_and_no_text():
    payload = "<tool_calls>not json at all</tool_calls>"
    events = run_parser([payload])
    assert tools_of(events) == []
    assert text_of(events) == ""


def test_parser_handles_unicode():
    payload = format_tool_calls([ToolCall("Write", {"content": "héllo ✓"})])
    calls = tools_of(run_parser([payload]))
    assert calls[0].input["content"] == "héllo ✓"


def test_large_payload_streams_incrementally():
    big = "x" * 50_000
    payload = format_tool_calls([ToolCall("Write", {"content": big})])
    events = run_parser([payload[i : i + 512] for i in range(0, len(payload), 512)])
    calls = tools_of(events)
    assert len(calls[0].input["content"]) == 50_000


def test_tool_call_ids_are_stable_and_unique():
    a = ToolCall("Read", {"file_path": "a"})
    b = ToolCall("Read", {"file_path": "a"})
    c = ToolCall("Read", {"file_path": "b"})
    assert a.id == b.id
    assert a.id != c.id


# --------------------------------------------------------------------------
# parse_tool_calls direct
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        '[{"name":"Read","input":{"file_path":"a"}}]',
        '{"name":"Read","input":{"file_path":"a"}}',
        '{"tool_calls":[{"name":"Read","input":{"file_path":"a"}}]}',
        '  \n [ {"name":"Read","input":{"file_path":"a"}} ] \n',
    ],
)
def test_parse_tool_calls_shapes(payload):
    calls = parse_tool_calls(payload)
    assert len(calls) == 1 and calls[0].name == "Read"


def test_protocol_header_mentions_max_calls():
    assert "at most 5" in protocol_header(5)


def test_format_roundtrip():
    calls = [ToolCall("Read", {"file_path": "a"}), ToolCall("Bash", {"command": "ls -la"})]
    parsed = parse_tool_calls(format_tool_calls(calls))
    assert [(c.name, c.input) for c in parsed] == [(c.name, c.input) for c in calls]
