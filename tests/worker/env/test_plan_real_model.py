"""실제 모델(Vertex AI의 Gemini, `tests/real_vertex.py`)과 Docker로 확인한다: 모델이 작은 C
저장소의 처방을 쓰고 base에서 통과시킨다.

저장소는 zlib을 링크하는 C 프로그램이고, `make test`가 macOS의 경로(/opt/homebrew/bin/python3)로
파이썬 검사를 부른다. 명령은 README에만 적혀 있다. 모델은 시스템 패키지(C 컴파일러, zlib 개발 파일,
python3)를 설치하고 플랫폼의 차이를 맞춰야(make의 변수를 명령줄에서 바꾸는 등) base 실행이 통과한다.
결과만 본다: 처방이 정해지고 base 실행이 passed다. 같은 base의 두 번째 정하기는 저장한 처방을 쓴다.

이어서 처방이 기댄 README가 바뀐 두 커밋에서 모델이 저장한 처방을 다시 보는지 본다(4.5 "바뀐
base에서 옛 처방 먼저 돌려 보기"). 빌드와 상관없는 줄만 더하면 keep으로 답해 처방이 그대로다. 새
테스트 스크립트를 README에 더하면 옛 처방도 실패하지 않지만, 모델이 처방을 고쳐 그것을 돌린다.

모델과 Docker를 실제로 부르므로 `PR_PROOF_REAL_AI=1`이고 `pytest -m docker`일 때만 돈다. 호출은
정하기마다 회차당 1회, 모두 3–9회다.
"""

import fnmatch
import os
import subprocess
from pathlib import Path
from typing import Final

import pytest

from app.worker.config.repo_config_pure import CallSettings
from app.worker.env.install import Limits
from app.worker.env.plan import EnvReady, plan_environment
from app.worker.env.recipe_pure import recipe_json
from app.worker.git import repo
from app.worker.store.budget import CallBudget
from app.worker.store.state import Store
from app.worker.testing.test_run_pure import TestRun
from tests.sandbox_names import TEST_NAMES

from ... import real_vertex
from ...redis_stand_ins import MemoryKeys

REAL_AI_ENV: Final = "PR_PROOF_REAL_AI"
MODEL: Final = "sonnet"
LIMITS: Final = Limits(memory_gb=2, cpus=2, install_timeout_s=900, step_timeout_s=120)
FILES: Final = {
    "README.md": (
        "# hello-z\n\nzlib으로 문자열을 압축했다 푸는 작은 프로그램.\n\n"
        "## 빌드와 테스트 (macOS)\n\n```\nbrew install zlib python\nmake\nmake test\n```\n"
    ),
    "Makefile": (
        "CC ?= cc\nPYTHON = /opt/homebrew/bin/python3\n\n"
        "hello: hello.c\n\t$(CC) -o hello hello.c -lz\n\n"
        "test: hello\n\t$(PYTHON) test_hello.py\n\n.PHONY: test\n"
    ),
    "hello.c": (
        "#include <stdio.h>\n#include <string.h>\n#include <zlib.h>\n\n"
        "int main(void) {\n"
        '    const char *text = "hello hello hello";\n'
        "    unsigned char packed[128], plain[128];\n"
        "    uLongf packed_len = sizeof packed, plain_len = sizeof plain;\n"
        "    if (compress(packed, &packed_len, (const Bytef *)text, strlen(text) + 1) != Z_OK) "
        "return 1;\n"
        "    if (uncompress(plain, &plain_len, packed, packed_len) != Z_OK) return 1;\n"
        '    printf("%s\\n", plain);\n'
        "    return 0;\n}\n"
    ),
    "test_hello.py": (
        "import subprocess\nimport sys\n\n"
        'out = subprocess.run(["./hello"], capture_output=True, text=True, check=True).stdout\n'
        'if out.strip() != "hello hello hello":\n'
        '    sys.exit(f"unexpected output: {out!r}")\n'
        'print("ok")\n'
    ),
}

MORE_TEST: Final = (
    "import subprocess\n\n"
    'out = subprocess.run(["./hello"], capture_output=True, text=True, check=True).stdout\n'
    'assert out.count("hello") == 3, out\n'
    'print("more ok")\n'
)

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(
        os.environ.get(REAL_AI_ENV) != "1", reason=f"{REAL_AI_ENV}=1일 때만 실제 모델을 부른다"
    ),
]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


def _commit(clone: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        (clone / name).write_text(text)
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "change")
    return _git(clone, "rev-parse", "HEAD")


def _runs_file(recipe: object, name: str) -> bool:
    """처방의 빌드·테스트 명령 중 한 낱말이 name을 가리키는지(이름 그대로 또는 test_*.py 같은
    패턴). 모델은 새 파일의 이름 대신 저장소 전체를 덮는 패턴을 쓸 수 있다(지시문 5절)."""
    units = recipe_json(recipe)["units"]  # type: ignore[arg-type]
    steps = [step for u in units for step in [*u["build"], u["test"]] if step]
    commands = [step["command"] for step in steps]
    words = (w.strip("\"'") for c in commands for w in c.replace(";", " ").split())
    return any(fnmatch.fnmatch(name, w) for w in words)


def _no_builtin(side: Path) -> TestRun:
    """C 저장소라 Python 실행 방법을 고르면 실행하지 못한 것으로 돌려준다."""
    return TestRun(verdict="unrunnable", unrunnable_why="Python 실행 방법으로 돌릴 것이 없다")


def test_model_plans_a_c_repository_that_assumes_macos_and_base_passes(tmp_path: Path) -> None:
    clone = tmp_path / "hello-z"
    clone.mkdir()
    _git(clone, "init", "-q", "-b", "main")
    for name, text in FILES.items():
        (clone / name).write_text(text)
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "base")
    repo.record_git_dir(clone)
    base = _git(clone, "rev-parse", "HEAD")
    store = Store(tmp_path / "pipeline.db", MemoryKeys())

    def plan(at: str):  # noqa: ANN202
        budget = CallBudget(store, "o/hello-z", 0, at, CallSettings())
        return plan_environment(clone, at, store=store, budget=budget, model=MODEL,
                                read_code=real_vertex.backend().reading, limits=LIMITS,
                                builtin=_no_builtin, names=TEST_NAMES)  # fmt: skip

    first = plan(base)
    assert isinstance(first, EnvReady), first
    assert first.base_run.status == "passed", first
    assert not first.base_run.base_is_red
    assert "README.md" in first.reads, first.reads  # 명령은 README에만 있다
    again = plan(base)
    assert isinstance(again, EnvReady) and again.cached and again.plan_id == first.plan_id

    # README에 빌드와 상관없는 줄만 더함 → 다시 보고 그대로 둔다
    unrelated = _commit(clone, {"README.md": FILES["README.md"] + "\n## 라이선스\n\nMIT\n"})
    kept = plan(unrelated)
    print("\n(keep)", [r.summary for r in kept.rounds] if isinstance(kept, EnvReady) else kept)
    assert isinstance(kept, EnvReady) and not kept.cached, kept
    assert any("다시 봄" in r.summary for r in kept.rounds), kept.rounds
    assert any("그대로 두라고 답함" in r.summary for r in kept.rounds), kept.rounds
    assert kept.recipe == first.recipe

    # README에 새 테스트 스크립트를 더함 → 옛 처방은 실패하지 않지만 모델이 고쳐 그것도 돌린다
    readme = FILES["README.md"].replace("make test\n", "make test\npython3 test_more.py\n")
    more = _commit(clone, {"README.md": readme, "test_more.py": MORE_TEST})
    widened = plan(more)
    print("(widen)", [r.summary for r in widened.rounds] if isinstance(widened, EnvReady)
          else widened)  # fmt: skip
    assert isinstance(widened, EnvReady) and widened.base_run.status == "passed", widened
    assert widened.recipe != first.recipe, widened.recipe
    assert _runs_file(widened.recipe, "test_more.py"), widened.recipe
