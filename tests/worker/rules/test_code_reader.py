"""app/worker/rules/judge.py의 CodeReader: 위반 판단, PR 설명 확인, 이슈 확인이 같이 쓰는 호출의
인자. 모델은 부르지 않고 넘어간 인자만 본다."""

from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest

from app.worker.rules import judge


@pytest.mark.parametrize("command", [None, lambda args: ""])
def test_the_caller_decides_the_prompt_and_the_default_is_the_judges(
    tmp_path: Path, command
) -> None:
    seen: list[dict[str, object]] = []

    @contextmanager
    def reading(worktree, **options):
        yield lambda prompt, **kwargs: seen.append(kwargs)

    with ExitStack() as stack:
        code = judge.CodeReader(tmp_path, reading, stack, command)
        code.ask("q", system_prompt="설명 확인", max_tool_uses=3, model="m")
        code.ask("q", model="m")
    assert seen[0]["system_prompt"] == "설명 확인" and seen[0]["max_tool_uses"] == 3
    assert str(seen[1]["system_prompt"]).startswith(judge.SYSTEM_PROMPT)
    assert ("timeout" in seen[1]) == (command is not None)
