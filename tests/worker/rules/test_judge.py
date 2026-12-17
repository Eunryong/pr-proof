"""모델 판단이 어느 파일의 바뀐 곳을 보는지 (docs/DESIGN.md 4.5). 모델은 부르지 않는다: 호출 상한을
0으로 두면 물을 쌍이 모두 남은 쌍으로 나온다."""

from pathlib import Path
from typing import Final

import pytest

from app.worker.config.repo_config_pure import CallSettings
from app.worker.core.rule_pure import CheckMethod, Rule, RuleSource
from app.worker.rules.judge import Gap, Judged, judge
from app.worker.store.budget import CallBudget
from app.worker.store.state import Store

from ...redis_stand_ins import MemoryKeys

NO_CALLS: Final = CallSettings(pr_base=0, per_violation=0, pr_max=0)


def _rule(id: str, *scope: str) -> Rule:
    return Rule(id=id, text="규칙", source=RuleSource("README.md", "가드레일", "b"),
                origin="document", scope=scope, check=CheckMethod("model"),
                fix="model")  # fmt: skip


def _added(file: str, count: int = 1) -> str:
    body = "".join(f"+line {n}\n" for n in range(count))
    return (f"diff --git a/{file} b/{file}\nnew file mode 100644\n--- /dev/null\n"
            f"+++ b/{file}\n@@ -0,0 +1,{count} @@\n{body}")  # fmt: skip


def _judge(tmp_path: Path, rules: tuple[Rule, ...], files: dict[str, int]) -> Judged:
    wt = tmp_path / "wt"
    for file, count in files.items():
        (wt / file).parent.mkdir(parents=True, exist_ok=True)
        (wt / file).write_text("".join(f"line {n}\n" for n in range(count)))
    return _run(tmp_path, rules, "".join(_added(f, n) for f, n in files.items()))


def _run(tmp_path: Path, rules: tuple[Rule, ...], diff: str) -> Judged:
    def never(*_: object, **__: object) -> None:
        pytest.fail("모델 폴더를 열지 않아야 한다")

    store = Store(tmp_path / "pipeline.db", MemoryKeys())
    budget = CallBudget(store, "o/r", 1, "a" * 40, NO_CALLS)
    return judge(rules, tmp_path / "wt", diff, store=store, budget=budget, model="m",
                 read_code=never)  # type: ignore[arg-type]  # fmt: skip


def test_every_changed_file_in_scope_is_judged_whatever_its_type(tmp_path: Path) -> None:
    files = {"api/a.py": 1, "web/src/b.ts": 1, "web/c.css": 1, ".env.template": 1, "README.md": 1}
    everywhere, web, idle = _rule("R-all"), _rule("R-web", "web/**"), _rule("R-idle", "docs/**")
    result = _judge(tmp_path, (everywhere, web, idle), files)
    assert result.pairs == {"R-all": 5, "R-web": 2}
    assert (result.gaps["R-all"].kind, result.gaps["R-all"].pairs) == ("cap", 5)
    assert result.usage.hunks == 5
    # 규칙 둘이 남긴 쌍은 7이지만 보지 못한 곳은 5다
    assert (result.usage.left_hunks, result.usage.capped_hunks) == (5, 5)


def test_changed_file_that_cannot_be_read_is_left_not_passed(tmp_path: Path) -> None:
    (tmp_path / "wt").mkdir()
    (tmp_path / "wt" / "link.ts").symlink_to("/etc/hosts")
    result = _run(tmp_path, (_rule("R-all"),), _added("link.ts"))
    assert result.pairs == {"R-all": 1}
    assert result.gaps == {"R-all": Gap("unreadable", "link.ts", 1)}
    usage = result.usage
    assert (usage.hunks, usage.left_hunks, usage.capped_hunks) == (1, 1, 0)


def test_unreadable_file_keeps_the_gap_that_can_be_resumed(tmp_path: Path) -> None:
    """`/fix`는 호출 상한으로 남은 규칙을 이어 한다. 읽지 못한 파일이 그 까닭을 덮지 않는다."""
    (tmp_path / "wt").mkdir()
    (tmp_path / "wt" / "a.ts").write_text("line 0\n")
    (tmp_path / "wt" / "link.ts").symlink_to("/etc/hosts")
    result = _run(tmp_path, (_rule("R-all"),), _added("a.ts") + _added("link.ts"))
    assert (result.gaps["R-all"].kind, result.gaps["R-all"].pairs) == ("cap", 2)
