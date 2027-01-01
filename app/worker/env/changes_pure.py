"""지금 환경이 PR이 바꾼 것에 맞는지 묻기 (DESIGN 4.5 "PR에 맞추기"): 프롬프트, 답 읽기, 캐시 키.
계산만 한다. 실행은 app/worker/env/changes.py가 한다."""

import json
from collections.abc import Mapping, Sequence
from typing import Final

from app.worker.core.cache_key_pure import model_cache_key, prompt_version, text_hash
from app.worker.core.prompt_text_pure import load
from app.worker.env.history_pure import HISTORY_DIR

SYSTEM_PROMPT: Final = load(__file__, "changes", history_dir=HISTORY_DIR)
_CHECK: Final = ("what", "command", "problem", "left_out")
SCHEMA: Final[Mapping[str, object]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["checks", "reason"],
    "properties": {
        "checks": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": list(_CHECK),
                "properties": {name: {"type": "string"} for name in _CHECK},
            },
        },
        "reason": {"type": "string"},
    },
}
PROMPT_VERSION: Final = prompt_version(SYSTEM_PROMPT, SCHEMA, "1")


def key(
    recipe: Mapping[str, object] | None, changed: Sequence[tuple[str, str]],
    reads: Mapping[str, str], model: str,
) -> str:  # fmt: skip
    """처방, PR이 더하고 고치고 지운 파일의 목록, 처방이 기댄 파일의 내용이 같으면 같은 물음이다.
    PR이 이미 바꾼 파일을 또 고친 커밋에서는 다시 묻지 않는다."""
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
    """(환경을 바꿔야 하는지, 이유). PR의 코드에 있는 빌드와 테스트 중 처방이 돌리지 않고 일부러 뺀
    이유도 없는 것이 하나라도 있으면 바꿔야 한다. 모양이 틀리면 ValueError."""
    checks, reason = data.get("checks"), data.get("reason")
    if not isinstance(checks, list) or not isinstance(reason, str) or not reason.strip():
        raise ValueError("checks와 reason이 있어야 함")
    missing = []
    for check in checks:
        if not isinstance(check, dict) or not all(isinstance(check.get(n), str) for n in _CHECK):
            raise ValueError("checks의 줄마다 what, command, problem, left_out이 있어야 함")
        what, command, problem, left_out = (check[n].strip() for n in _CHECK)
        if not what:
            raise ValueError("checks의 what이 비어 있음")
        if not left_out and (problem or not command):
            missing.append(what)
    if not missing:
        return False, reason.strip()
    return True, f"{reason.strip()} (돌지 않는 것: {', '.join(missing)})"
