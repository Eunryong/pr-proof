"""바뀐 파일에 닿는 테스트만 돌리기 (docs/DESIGN.md 4.14): 데이터, 고르기, 프롬프트와 답 읽기.
계산만 한다. 실행은 app/worker/env/subset.py가 한다."""

import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final

from app.worker.core import repo_map_pure
from app.worker.core.cache_key_pure import model_cache_key, prompt_version, text_hash
from app.worker.core.prompt_text_pure import load
from app.worker.env.recipe_pure import EnvRecipe, Unit, recipe_key

FILES: Final = "{files}"
SYSTEM_PROMPT: Final = load(__file__, "subset")
_STRINGS: Final[Mapping[str, object]] = {"type": "array", "items": {"type": "string"}}
SCHEMA: Final[Mapping[str, object]] = {
    "type": "object",
    "properties": {"units": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "name": {"type": "string"}, "paths": _STRINGS, "test_files": _STRINGS,
            "shared": _STRINGS, "command": {"type": "string"},
        },
        "required": ["name", "paths", "test_files", "shared", "command"],
    }}},
    "required": ["units"],
}  # fmt: skip


@dataclass(frozen=True)
class UnitMap:
    """묶음 하나에서 테스트를 고르는 데 드는 값. command가 비면 고를 수 없어 늘 전부 돌린다."""

    name: str
    paths: tuple[str, ...]
    test_files: tuple[str, ...]
    shared: tuple[str, ...]
    command: str


@dataclass(frozen=True)
class Picked:
    """묶음 하나에서 돌릴 것. files가 None이면 전부다. skip이면 바뀐 것이 이 묶음에 닿지 않는다."""

    unit: Unit
    files: tuple[str, ...] | None = None
    total: int = 0  # 이 묶음의 테스트 파일 수
    skip: bool = False

    def narrowed(self, command: str) -> Unit:
        """고른 파일만 돌리는 묶음. 고른 것이 없으면 빌드만 한다."""
        if self.files is None or self.unit.test is None:
            return self.unit
        if not self.files:
            return replace(self.unit, test=None)
        paths = " ".join(shlex.quote(f"/work/{f}") for f in self.files)
        return replace(
            self.unit, test=replace(self.unit.test, command=command.replace(FILES, paths))
        )


def build_prompt(recipe: EnvRecipe, folders: Sequence[str]) -> str:
    data: list[str] = []
    for unit in recipe.units:
        data += [f"묶음 {unit.name}:", *(f"- 빌드: {s.command}" for s in unit.build)]
        data += [f"- 테스트: {unit.test.command if unit.test else '(없음)'}", ""]
    data += ["폴더 (파일 수, 이름의 예):", *folders]
    body = "\n".join(data)
    tag = text_hash(body)[:16]
    return f"<<<DATA tag={tag}>>>\n{body}\n<<<END DATA tag={tag}>>>\n"


PROMPT_VERSION: Final = prompt_version(SYSTEM_PROMPT, SCHEMA, "1")


def key(recipe: EnvRecipe, model: str) -> str:
    return model_cache_key("env", model, PROMPT_VERSION, {"subset": recipe_key(recipe)})


def folders(files: Iterable[str], examples: int = 4) -> list[str]:
    """폴더마다 파일 수와 이름 몇 개."""
    names: dict[str, list[str]] = {}
    for f in sorted(files):
        folder, _, name = f.rpartition("/")
        names.setdefault(folder or ".", []).append(name)
    return [f"{d} ({len(n)}): {', '.join(n[:examples])}" for d, n in names.items()]


def parse(data: Mapping[str, object], recipe: EnvRecipe) -> tuple[UnitMap, ...]:
    """모델의 답. 이름이 처방과 다르거나 명령에 `{files}`가 없는 묶음은 고르지 않는다."""
    found: dict[str, UnitMap] = {}
    for item in data.get("units", []):
        lists = [tuple(str(x) for x in item[k]) for k in ("paths", "test_files", "shared")]
        command = str(item["command"])
        usable = FILES in command and all(lists[:2])
        found[str(item["name"])] = UnitMap(str(item["name"]), *lists, command if usable else "")
    return tuple(found.get(u.name) or UnitMap(u.name, (".",), (), (), "") for u in recipe.units)


def matches(path: str, globs: Iterable[str]) -> bool:
    return any(_glob(g).fullmatch(path) for g in globs)


def _glob(glob: str) -> re.Pattern[str]:
    out, i = "", 0
    glob = glob.removeprefix("./")
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] in "*?":
            out, i = out + ("[^/]*" if glob[i] == "*" else "[^/]"), i + 1
        else:
            out, i = out + re.escape(glob[i]), i + 1
    return re.compile(out)


def inside(path: str, folders_: Iterable[str]) -> bool:
    for folder in folders_:
        f = folder.removeprefix("./").rstrip("/")
        if f in ("", ".") or path == f or path.startswith(f"{f}/"):
            return True
    return False


def pick(
    recipe: EnvRecipe,
    maps: Sequence[UnitMap],
    edges: Mapping[str, Iterable[str]],
    files: Iterable[str],
    changed: Sequence[str],
) -> tuple[Picked, ...]:
    """묶음마다 돌릴 테스트. 어디에 쓰이는지 알 수 없는 파일, 공통 파일, 의존성 입력이 바뀌었으면
    그 묶음은 전부 돌린다."""
    now = frozenset(files)
    linked = {t for targets in edges.values() for t in targets} | {f for f, t in edges.items() if t}
    inputs = recipe.deps.inputs if recipe.deps is not None else ()
    out = []
    for unit, m in zip(recipe.units, maps, strict=True):
        tests = tuple(sorted(f for f in now if matches(f, m.test_files)))
        near = [c for c in changed if inside(c, m.paths)]
        hit = repo_map_pure.affected(edges, tests, changed)
        if not near and not hit:
            out.append(Picked(unit, (), len(tests), skip=True))
            continue
        whole = [
            c for c in near
            if matches(c, m.shared) or c in inputs or (c not in linked and c not in tests)
        ]  # fmt: skip
        everything = not m.command or not tests or whole
        out.append(Picked(unit, None if everything else hit, len(tests)))
    return tuple(out)


def content_key(
    plan_id: int, unit: Unit, paths: Iterable[str], blobs: Mapping[str, str]
) -> str:  # fmt: skip
    """묶음을 돌린 결과를 다시 쓰는 키: 처방, 명령, 읽는 파일의 내용."""
    parts = [str(plan_id), repr(unit), *(f"{p} {blobs[p]}" for p in sorted(paths) if p in blobs)]
    return text_hash("\n".join(parts))
