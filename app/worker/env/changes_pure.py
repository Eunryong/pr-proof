"""지금 환경이 PR이 바꾼 것에 맞는지 묻기 (DESIGN 4.5 "PR에 맞추기"): 프롬프트, 답 읽기, 캐시 키.
계산만 한다. 실행은 app/worker/env/changes.py가 한다."""

import json
from collections.abc import Mapping, Sequence
from typing import Final

from app.worker.core.cache_key_pure import model_cache_key, prompt_version, text_hash
from app.worker.core.prompt_text_pure import load
from app.worker.env.history_pure import HISTORY_DIR

SYSTEM_PROMPT: Final = load(__file__, "changes", history_dir=HISTORY_DIR)
SCHEMA: Final[Mapping[str, object]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["change_needed", "reason"],
    "properties": {"change_needed": {"type": "boolean"}, "reason": {"type": "string"}},
}
PROMPT_VERSION: Final = prompt_version(SYSTEM_PROMPT, SCHEMA, "1")


def key(
    recipe: Mapping[str, object] | None, changed: Sequence[tuple[str, str]],
    reads: Mapping[str, str], model: str,
) -> str:  # fmt: skip
    """처방, PR이 더하고 고치고 지운 파일의 목록, 처방이 기댄 파일의 내용이 같으면 같은 물음이다.
    이미 바뀐 파일을 또 고친 커밋에서는 다시 묻지 않는다."""
    asked = {"changes": [list(c) for c in changed], "recipe": recipe, "reads": dict(reads)}
    return model_cache_key("env", model, PROMPT_VERSION, asked)


def build_prompt(
    recipe: Mapping[str, object] | None, changed: Sequence[tuple[str, str]], events: int
) -> str:
    shown = "(없음. 저장소에 돌릴 것이 없었다)"
    if recipe is not None:
        shown = json.dumps(recipe, ensure_ascii=False, indent=2)
    listed = "\n".join(f"{kind} {json.dumps(path, ensure_ascii=False)}" for kind, path in changed)
    body = (
        f"지금의 환경 처방:\n{shown}\n\nPR이 바꾼 파일 (A 더함, M 고침, D 지움, T 종류 바뀜):\n"
        f"{listed}\n\n환경의 이력: {events}건"
    )
    tag = text_hash(body)[:16]
    return f"<<<DATA tag={tag}>>>\n{body}\n<<<END DATA tag={tag}>>>\n"


def parse(data: Mapping[str, object]) -> tuple[bool, str]:
    """(환경을 바꿔야 하는지, 이유). 모양이 틀리면 ValueError."""
    needed, reason = data.get("change_needed"), data.get("reason")
    if not isinstance(needed, bool) or not isinstance(reason, str) or not reason.strip():
        raise ValueError("change_needed와 reason이 있어야 함")
    return needed, reason.strip()
