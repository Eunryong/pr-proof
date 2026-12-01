"""Chat 형식과 Vertex AI Gemini `:generateContent`의 요청·응답 사이 변환 (외부 호출 없음).

백엔드의 도구 루프는 대화를 Chat 형식(`chat_pure`: system·user·assistant·tool 메시지, 함수 도구,
`response_format`)으로 쌓는다. 보내기 직전에 `to_request`가 Gemini 요청 본문으로 바꾸고, 받은 답은
`to_chat_response`가 Chat 응답 모양으로 되돌린다.

Gemini 3은 함수 호출 조각에 붙은 `thoughtSignature`를 다음 요청에서 그대로 돌려받아야 한다. 그래서
모델의 조각(parts)을 응답의 `message.gemini_parts`에 그대로 담고, 대화 기록의 assistant 메시지가
그 값을 가지고 있으면 `to_request`가 글과 도구 호출로 다시 만들지 않고 그대로 보낸다.
"""

import json
from collections.abc import Mapping, Sequence
from typing import Final

GEMINI_PARTS: Final = "gemini_parts"  # assistant 메시지에 원래 조각을 담는 칸
_TOOL_RESULT_KEY: Final = "content"


def to_request(payload: Mapping[str, object], thinking: str = "") -> dict[str, object]:
    """`chat_pure.build_chat_request`의 본문을 `:generateContent` 본문으로 바꾼다. 모델 이름은
    주소에 들어가므로 본문에 넣지 않는다. `thinking`이 있으면 추론 수준(`thinkingLevel`)으로
    넣는다."""
    messages = payload.get("messages")
    system, contents = _contents(messages if isinstance(messages, list) else [])
    body: dict[str, object] = {"contents": contents}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        body["tools"] = [{"functionDeclarations": [_declaration(t) for t in tools]}]
    config = _generation_config(payload.get("response_format"))
    if thinking:
        config["thinkingConfig"] = {"thinkingLevel": thinking}
    if config:
        body["generationConfig"] = config
    return body


def _contents(messages: Sequence[object]) -> tuple[str, list[dict[str, object]]]:
    system: list[str] = []
    contents: list[dict[str, object]] = []
    call_names: dict[str, str] = {}  # 도구 호출 id → 함수 이름 (functionResponse에 이름이 든다)
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        role = message.get("role")
        text = message.get("content")
        text = text if isinstance(text, str) else ""
        if role == "system":
            system.append(text)
        elif role == "user":
            _append(contents, "user", [{"text": text}])
        elif role == "assistant":
            _append(contents, "model", _model_parts(message, call_names))
        elif role == "tool":
            call_id = message.get("tool_call_id")
            name = call_names.get(call_id, "") if isinstance(call_id, str) else ""
            part = {"functionResponse": {"name": name, "response": {_TOOL_RESULT_KEY: text}}}
            _append(contents, "user", [part])
    return "\n\n".join(s for s in system if s), contents


def _model_parts(message: Mapping[str, object], call_names: dict[str, str]) -> list[object]:
    calls = message.get("tool_calls")
    calls = calls if isinstance(calls, list) else []
    for call in calls:
        fn = call.get("function") if isinstance(call, Mapping) else None
        if isinstance(fn, Mapping) and isinstance(call.get("id"), str):
            call_names[call["id"]] = str(fn.get("name", ""))
    kept = message.get(GEMINI_PARTS)
    if isinstance(kept, list) and kept:
        return list(kept)
    parts: list[object] = []
    text = message.get("content")
    if isinstance(text, str) and text:
        parts.append({"text": text})
    for call in calls:
        fn = call.get("function") if isinstance(call, Mapping) else None
        if not isinstance(fn, Mapping):
            continue
        parts.append({"functionCall": {"name": fn.get("name"), "args": _args(fn.get("arguments"))}})
    return parts or [{"text": ""}]


def _args(raw: object) -> dict[str, object]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _append(contents: list[dict[str, object]], role: str, parts: list[object]) -> None:
    """같은 역할이 이어지면 한 차례로 묶는다. 한 번에 부른 도구들의 결과는 한 차례에 든다."""
    if contents and contents[-1]["role"] == role:
        previous = contents[-1]["parts"]
        assert isinstance(previous, list)
        previous.extend(parts)
    else:
        contents.append({"role": role, "parts": list(parts)})


def _declaration(tool: object) -> dict[str, object]:
    fn = tool.get("function") if isinstance(tool, Mapping) else None
    fn = fn if isinstance(fn, Mapping) else {}
    declaration: dict[str, object] = {
        "name": str(fn.get("name", "")),
        "description": str(fn.get("description", "")),
    }
    parameters = fn.get("parameters")
    if isinstance(parameters, Mapping):
        declaration["parametersJsonSchema"] = dict(parameters)
    return declaration


def _generation_config(response_format: object) -> dict[str, object]:
    if not isinstance(response_format, Mapping):
        return {}
    kind = response_format.get("type")
    if kind == "json_schema":
        spec = response_format.get("json_schema")
        schema = spec.get("schema") if isinstance(spec, Mapping) else None
        config: dict[str, object] = {"responseMimeType": "application/json"}
        if isinstance(schema, Mapping):
            config["responseJsonSchema"] = dict(schema)
        return config
    if kind == "json_object":
        return {"responseMimeType": "application/json"}
    return {}


def to_chat_response(data: object, model: str) -> dict[str, object] | None:
    """`:generateContent`의 응답을 `chat_pure.parse_chat_response`가 읽는 모양으로 바꾼다. 생각
    조각(`thought`)의 글은 답에 넣지 않는다. 형식이 깨졌으면 None."""
    if not isinstance(data, Mapping):
        return None
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return None
    first = candidates[0]
    if not isinstance(first, Mapping):
        return None
    content = first.get("content")
    raw_parts = content.get("parts") if isinstance(content, Mapping) else None
    parts = [p for p in raw_parts if isinstance(p, Mapping)] if isinstance(raw_parts, list) else []
    texts: list[str] = []
    calls: list[dict[str, object]] = []
    for part in parts:
        call = part.get("functionCall")
        if isinstance(call, Mapping) and isinstance(call.get("name"), str):
            args = call.get("args")
            calls.append({
                "id": f"call_{len(calls)}",
                "type": "function",
                "function": {
                    "name": call["name"],
                    "arguments": json.dumps(args if isinstance(args, Mapping) else {},
                                            ensure_ascii=False),
                },
            })  # fmt: skip
        elif isinstance(part.get("text"), str) and not part.get("thought"):
            texts.append(str(part["text"]))
    message: dict[str, object] = {"role": "assistant", "content": "".join(texts)}
    if calls:
        message["tool_calls"] = calls
    if parts:
        message[GEMINI_PARTS] = [dict(p) for p in parts]
    usage = data.get("usageMetadata")
    usage = usage if isinstance(usage, Mapping) else {}
    output = _int(usage.get("candidatesTokenCount"))
    thoughts = _int(usage.get("thoughtsTokenCount"))
    if thoughts is not None:
        output = (output or 0) + thoughts
    finish = first.get("finishReason")
    version = data.get("modelVersion")
    return {
        "model": version if isinstance(version, str) and version else model,
        "choices": [{
            "message": message,
            "finish_reason": "tool_calls" if calls else _finish(finish),
        }],
        "usage": {"prompt_tokens": _int(usage.get("promptTokenCount")),
                  "completion_tokens": output},
    }  # fmt: skip


def _finish(reason: object) -> str:
    if reason == "STOP":
        return "stop"
    if reason == "MAX_TOKENS":
        return "length"
    return str(reason).lower() if isinstance(reason, str) else ""


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None
