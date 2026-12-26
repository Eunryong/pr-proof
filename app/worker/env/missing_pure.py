"""실패가 설치되지 않은 패키지 탓인지 묻기 (docs/DESIGN.md 4.13): 프롬프트와 답 읽기. 계산만
한다. 실행은 app/worker/env/missing.py가 한다."""

import json
from collections.abc import Mapping
from typing import Final

from app.worker.core.cache_key_pure import model_cache_key, prompt_version, text_hash
from app.worker.core.prompt_text_pure import load

SYSTEM_PROMPT: Final = load(__file__, "missing")
SCHEMA: Final[Mapping[str, object]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["not_installed", "reason"],
    "properties": {"not_installed": {"type": "boolean"}, "reason": {"type": "string"}},
}
PROMPT_VERSION: Final = prompt_version(SYSTEM_PROMPT, SCHEMA, "1")


def key(recipe: Mapping[str, object], failure: str, head_sha: str, model: str) -> str:
    asked = {"missing": text_hash(failure), "recipe": dict(recipe), "head": head_sha}
    return model_cache_key("env", model, PROMPT_VERSION, asked)


def build_prompt(recipe: Mapping[str, object], failure: str) -> str:
    shown = json.dumps(recipe, ensure_ascii=False, indent=2)
    body = f"환경 처방:\n{shown}\n\n실패한 출력:\n{failure}"
    tag = text_hash(body)[:16]
    return f"<<<DATA tag={tag}>>>\n{body}\n<<<END DATA tag={tag}>>>\n"


def parse(data: Mapping[str, object]) -> str:
    """설치되지 않은 것의 설명. 환경 탓이 아니면 빈 글. 모양이 틀리면 ValueError."""
    missing, reason = data.get("not_installed"), data.get("reason")
    if not isinstance(missing, bool) or not isinstance(reason, str):
        raise ValueError("not_installed와 reason이 있어야 함")
    return (reason.strip() or "설치되지 않은 패키지가 있음") if missing else ""
