"""Prompt rendering: system, tools, history, delta mode, budgeting."""

from __future__ import annotations

import json

from claudebridge.transcript import (
    build_prompt,
    estimate_tokens,
    fingerprint,
    messages_prefix_len,
    render_message,
    render_tool_result,
    session_key,
    system_text,
)

TOOLS = [
    {
        "name": "Read",
        "description": "Read a file from disk",
        "input_schema": {
            "type": "object",
            "properties": {"file_path": {"type": "string"}},
            "required": ["file_path"],
        },
    }
]

MESSAGES = [
    {"role": "user", "content": "explain the bug"},
    {"role": "assistant", "content": [{"type": "text", "text": "Let me look."}]},
    {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "file contents"}
        ],
    },
]


def test_system_text_accepts_string_blocks_and_none():
    assert system_text("hi") == "hi"
    assert system_text([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]) == "a\n\nb"
    assert system_text(None) == ""
    assert system_text([{"type": "text", "text": "x", "cache_control": {"type": "ephemeral"}}]) == "x"


def test_full_prompt_contains_everything():
    prompt = build_prompt(messages=MESSAGES, system="be terse", tools=TOOLS)
    assert "<bridge_protocol>" in prompt
    assert "Tool protocol" in prompt
    assert "<tools>" in prompt and '"Read"' in prompt
    assert "<system>\nbe terse\n</system>" in prompt
    assert "explain the bug" in prompt
    assert "Let me look." in prompt
    assert "<tool_result id=\"toolu_1\">" in prompt
    assert "file contents" in prompt
    assert prompt.index("<conversation>") < prompt.index("<current_turn>")


def test_delta_prompt_only_has_new_messages():
    prompt = build_prompt(messages=MESSAGES, system="be terse", tools=TOOLS,
                          mode="delta", delta_index=2)
    assert "explain the bug" not in prompt
    assert "Let me look." not in prompt
    assert "file contents" in prompt
    assert "<bridge_protocol>" not in prompt


def test_empty_tools_are_explicit():
    prompt = build_prompt(messages=[{"role": "user", "content": "hi"}], tools=None)
    assert "You have no tools" in prompt


def test_tool_description_is_truncated():
    tools = [{"name": "X", "description": "d" * 5000, "input_schema": {"type": "object"}}]
    prompt = build_prompt(messages=[{"role": "user", "content": "hi"}], tools=tools,
                          max_tool_description=100)
    assert "d" * 100 in prompt
    assert "d" * 101 not in prompt


def test_tool_result_truncation_keeps_head_and_tail():
    big = "A" * 5000 + "TAILMARK"
    block = {"type": "tool_result", "tool_use_id": "t", "content": big}
    rendered = render_tool_result(block, max_chars=1000)
    assert "truncated" in rendered
    assert "TAILMARK" in rendered
    assert len(rendered) < 1400


def test_error_tool_result_is_flagged():
    block = {"type": "tool_result", "tool_use_id": "t", "content": "boom", "is_error": True}
    assert 'error="true"' in render_tool_result(block, 1000)


def test_images_become_placeholders():
    msg = {
        "role": "user",
        "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "..."}},
            {"type": "text", "text": "what is this"},
        ],
    }
    rendered = render_message(msg)
    assert "[image image/png attached]" in rendered
    assert "what is this" in rendered


def test_assistant_tool_use_is_rendered():
    msg = {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "checking"},
            {"type": "tool_use", "id": "toolu_9", "name": "Bash", "input": {"command": "ls"}},
        ],
    }
    rendered = render_message(msg)
    assert '<tool_use name="Bash" id="toolu_9">' in rendered
    assert '"command": "ls"' in rendered


def test_thinking_blocks_are_dropped():
    msg = {"role": "assistant", "content": [{"type": "thinking", "thinking": "hmm"},
                                            {"type": "text", "text": "answer"}]}
    assert render_message(msg).strip() == "<assistant_turn>\nanswer\n</assistant_turn>"


def test_history_budget_drops_oldest_messages():
    messages = [{"role": "user", "content": "old " + "x" * 4000},
                {"role": "assistant", "content": "old reply"},
                {"role": "user", "content": "recent question"}]
    prompt = build_prompt(messages=messages, max_history_chars=6000)
    assert "recent question" in prompt
    assert "old reply" in prompt or "omitted" in prompt


def test_estimate_tokens_is_monotonic():
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") >= 1
    assert estimate_tokens("a" * 1000) > estimate_tokens("a" * 100)


def test_fingerprints_change_with_content():
    a = fingerprint(MESSAGES, "sys")
    b = fingerprint(MESSAGES, "sys")
    c = fingerprint(MESSAGES, "other")
    assert a == b
    assert a != c


def test_session_key_prefers_header_then_metadata_then_fingerprint():
    messages = [{"role": "user", "content": "hi"}]
    assert session_key(messages, None, None, "abc") == "hdr:abc"
    assert session_key(messages, None, {"user_id": "u1"}) == "uid:u1"
    key = session_key(messages, "s", None)
    assert key.startswith("fp:")
    assert key == session_key(messages, "s", None)


def test_messages_prefix_len():
    a = [{"role": "user", "content": "1"}, {"role": "assistant", "content": "2"}]
    b = a + [{"role": "user", "content": "3"}]
    assert messages_prefix_len(a, b) == 2
    assert messages_prefix_len(b, a) == 2
    assert messages_prefix_len([], b) == 0
    assert messages_prefix_len(a, [{"role": "user", "content": "DIFFERENT"}]) == 0


def test_prompt_is_valid_json_for_tools():
    prompt = build_prompt(messages=[{"role": "user", "content": "hi"}], tools=TOOLS)
    start = prompt.index("<tools>\n") + len("<tools>\n")
    end = prompt.index("\n</tools>")
    parsed = json.loads(prompt[start:end])
    assert parsed[0]["name"] == "Read"
    assert parsed[0]["input_schema"]["required"] == ["file_path"]
