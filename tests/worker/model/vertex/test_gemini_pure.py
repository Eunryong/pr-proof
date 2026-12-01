"""`app/worker/model/vertex/gemini_pure.py` 단위 테스트: Chat 형식과 Gemini 형식 사이의 변환."""

import json

from app.worker.model.vertex import chat_pure, gemini_pure

SCHEMA = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}


def test_system_tools_and_schema_become_gemini_fields() -> None:
    payload = chat_pure.build_chat_request(
        model="gemini-3.8-flash",
        messages=[
            {"role": "system", "content": "지시"},
            {"role": "user", "content": "물음"},
        ],
        tools=chat_pure.reading_tools(),
        json_schema=SCHEMA,
    )
    body = gemini_pure.to_request(payload)
    assert body["systemInstruction"] == {"parts": [{"text": "지시"}]}
    assert body["contents"] == [{"role": "user", "parts": [{"text": "물음"}]}]
    declarations = body["tools"][0]["functionDeclarations"]
    assert [d["name"] for d in declarations] == ["read_file", "grep", "glob"]
    assert declarations[0]["parametersJsonSchema"]["required"] == ["path"]
    assert body["generationConfig"] == {
        "responseMimeType": "application/json",
        "responseJsonSchema": SCHEMA,
    }
    assert "model" not in body


def test_json_object_only_asks_for_json_and_no_format_adds_no_config() -> None:
    asked = chat_pure.build_chat_request(model="m", messages=[], json_object=True)
    assert gemini_pure.to_request(asked)["generationConfig"] == {
        "responseMimeType": "application/json"
    }
    plain = gemini_pure.to_request(chat_pure.build_chat_request(model="m", messages=[]))
    assert "generationConfig" not in plain and "systemInstruction" not in plain


def _gemini_answer(*parts: dict, **usage: int) -> dict:
    return {
        "candidates": [{"content": {"role": "model", "parts": list(parts)},
                        "finishReason": "STOP"}],
        "usageMetadata": usage,
        "modelVersion": "gemini-3.8-flash-001",
    }  # fmt: skip


def test_answer_text_skips_thoughts_and_counts_thinking_tokens_as_output() -> None:
    raw = _gemini_answer(
        {"text": "생각", "thought": True},
        {"text": '{"ok": true}'},
        promptTokenCount=10, candidatesTokenCount=5, thoughtsTokenCount=7,
    )  # fmt: skip
    parsed = chat_pure.parse_chat_response(gemini_pure.to_chat_response(raw, "m"))
    assert parsed is not None
    assert parsed.content == '{"ok": true}' and not parsed.tool_calls
    assert (parsed.input_tokens, parsed.output_tokens) == (10, 12)
    assert parsed.model_id == "gemini-3.8-flash-001" and parsed.finish_reason == "stop"


def test_function_calls_round_trip_with_their_thought_signature() -> None:
    call = {"functionCall": {"name": "read_file", "args": {"path": "a.py"}},
            "thoughtSignature": "c2ln"}  # fmt: skip
    second = {"functionCall": {"name": "glob", "args": {"pattern": "*.py"}}}
    parsed = chat_pure.parse_chat_response(
        gemini_pure.to_chat_response(_gemini_answer(call, second), "m")
    )
    assert parsed is not None
    assert [(c.name, json.loads(c.arguments_raw)) for c in parsed.tool_calls] == [
        ("read_file", {"path": "a.py"}),
        ("glob", {"pattern": "*.py"}),
    ]
    messages = [
        {"role": "user", "content": "읽어라"},
        chat_pure.assistant_message(parsed),
        chat_pure.tool_message(parsed.tool_calls[0].id, "X = 1"),
        chat_pure.tool_message(parsed.tool_calls[1].id, "a.py"),
    ]
    body = gemini_pure.to_request(chat_pure.build_chat_request(model="m", messages=messages))
    model_turn, results = body["contents"][1], body["contents"][2]
    assert model_turn == {"role": "model", "parts": [call, second]}  # 서명이 그대로 간다
    assert results == {
        "role": "user",
        "parts": [
            {"functionResponse": {"name": "read_file", "response": {"content": "X = 1"}}},
            {"functionResponse": {"name": "glob", "response": {"content": "a.py"}}},
        ],
    }


def test_assistant_message_without_kept_parts_is_rebuilt_from_text_and_calls() -> None:
    message = {
        "role": "assistant",
        "content": "읽겠다",
        "tool_calls": [{"id": "c1", "type": "function",
                        "function": {"name": "grep", "arguments": '{"pattern": "x"}'}}],
    }  # fmt: skip
    body = gemini_pure.to_request({"messages": [message]})
    assert body["contents"] == [{
        "role": "model",
        "parts": [{"text": "읽겠다"}, {"functionCall": {"name": "grep", "args": {"pattern": "x"}}}],
    }]  # fmt: skip


def test_broken_or_empty_answers_are_none() -> None:
    assert gemini_pure.to_chat_response([], "m") is None
    assert gemini_pure.to_chat_response({"candidates": []}, "m") is None
    assert gemini_pure.to_chat_response({"candidates": ["x"]}, "m") is None
    blocked = gemini_pure.to_chat_response({"candidates": [{"finishReason": "SAFETY"}]}, "m")
    parsed = chat_pure.parse_chat_response(blocked)
    assert parsed is not None and parsed.content == "" and parsed.finish_reason == "safety"


def test_thinking_level_goes_into_generation_config_only_when_given() -> None:
    asked = chat_pure.build_chat_request(model="m", messages=[], json_schema=SCHEMA)
    body = gemini_pure.to_request(asked, "medium")
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "medium"}
    assert body["generationConfig"]["responseJsonSchema"] == SCHEMA
    plain = gemini_pure.to_request(chat_pure.build_chat_request(model="m", messages=[]), "low")
    assert plain["generationConfig"] == {"thinkingConfig": {"thinkingLevel": "low"}}
    assert "thinkingConfig" not in gemini_pure.to_request(asked).get("generationConfig", {})
