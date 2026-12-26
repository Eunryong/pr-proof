"""저장소의 파일이 서로 어떻게 이어지는지 (docs/DESIGN.md 4.14). 계산만 한다.

언어마다의 import 문법을 알지 않는다. 파일의 글에서 경로나 점으로 이은 이름처럼 생긴 것을 모두 찾아
저장소에 실제로 있는 파일에 맞춘다. 맞지 않는 것은 버리므로 넉넉하게 잇는 쪽으로 틀린다."""

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import PurePosixPath
from posixpath import normpath
from typing import Final

# 경로나 점으로 이은 이름: `./types`, `@/shared/lib/i18n`, `app.core.limiter`, `..models`
_NAME: Final = re.compile(r"[.@~]{0,2}/?[A-Za-z_][\w\-]*(?:[./\\:]+[\w\-\[\]()]+)*|\.{1,3}(?=\s)")
_WORD: Final = re.compile(r"\w+")
_INDEX: Final = frozenset({"index", "__init__", "mod", "main"})


class _Files:
    """저장소의 파일을 끝에서부터의 경로로 찾는다."""

    def __init__(self, files: Iterable[str]) -> None:
        self.all = frozenset(files)
        self.by_tail: dict[str, set[str]] = defaultdict(set)
        self.folders: dict[str, set[str]] = defaultdict(set)
        for f in self.all:
            path = PurePosixPath(f)
            self.folders[str(path.parent)].add(f)
            stem = path.name.split(".")[0]
            for name in {path.name, path.stem, stem}:
                self.by_tail[name].add(f)

    def find(self, source: str, name: str) -> set[str]:
        """source의 글에 나온 name이 가리키는 파일."""
        relative = name.startswith(".")
        if relative and "/" in name:
            return self._at(normpath(f"{PurePosixPath(source).parent}/{name}"))
        path = name.replace("::", "/").replace("\\", "/")
        if "/" not in path:
            path = path.lstrip(".").replace(".", "/") if path.count(".") else path
        path = path.lstrip("@~./")
        if not path or "/" not in path:
            return self._at(name) if name in self.all else self._beside(source, path)
        return self._tail(source, path)

    def _at(self, path: str) -> set[str]:
        found = {path} if path in self.all else set()
        parent, last = str(PurePosixPath(path).parent), PurePosixPath(path).name
        stem = {f for f in self.folders.get(parent, ()) if last and _stem_is(f, last)}
        inside = {
            f for f in self.folders.get(path, ()) if PurePosixPath(f).name.split(".")[0] in _INDEX
        }
        return found or stem or inside

    def _beside(self, source: str, name: str) -> set[str]:
        folder = str(PurePosixPath(source).parent)
        return {f for f in self.by_tail.get(name, ()) if str(PurePosixPath(f).parent) == folder}

    def _tail(self, source: str, path: str) -> set[str]:
        """끝이 path와 같은 파일. 여럿이면 source와 앞 경로가 가장 많이 겹치는 것."""
        parts = path.split("/")
        for end in range(len(parts), 1, -1):
            tail = "/".join(parts[:end])
            found = {
                f for f in self.by_tail.get(parts[end - 1], ())
                if f"/{f}".endswith(f"/{tail}") or f"/{_bare(f)}".endswith(f"/{tail}")
            }  # fmt: skip
            found |= {
                f for name in _INDEX for f in self.by_tail.get(name, ())
                if f"/{PurePosixPath(f).parent}".endswith(f"/{tail}")
            }  # fmt: skip
            if found:
                best = max(_shared(source, f) for f in found)
                return {f for f in found if _shared(source, f) == best}
        return set()


def _bare(path: str) -> str:
    p = PurePosixPath(path)
    return str(p.parent / p.name.split(".")[0])


def _stem_is(path: str, name: str) -> bool:
    file = PurePosixPath(path)
    return name in (file.stem, file.name.split(".")[0])


def _shared(a: str, b: str) -> int:
    count = 0
    for x, y in zip(a.split("/"), b.split("/"), strict=False):
        if x != y:
            break
        count += 1
    return count


def links(files: Iterable[str], texts: Mapping[str, str]) -> dict[str, frozenset[str]]:
    """파일 → 그 글이 가리키는 파일. texts는 글로 읽은 파일의 내용이다."""
    index, out = _Files(files), {}
    for path, text in texts.items():
        found: set[str] = set()
        for name in set(_NAME.findall(text)):
            found |= index.find(path, name)
        words = set(_WORD.findall(text))  # 폴더에서 이름으로 가져온 것 (`from app.core import x`)
        for f in tuple(found):
            if PurePosixPath(f).name.split(".")[0] in _INDEX:
                near = index.folders[str(PurePosixPath(f).parent)]
                found |= {n for n in near if PurePosixPath(n).name.split(".")[0] in words}
        out[path] = frozenset(found - {path})
    return out


def reach(edges: Mapping[str, Iterable[str]], start: str) -> frozenset[str]:
    """start에서 이어지는 파일 전부 (start 포함)."""
    seen, stack = {start}, [start]
    while stack:
        for nxt in edges.get(stack.pop(), ()):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return frozenset(seen)


def affected(
    edges: Mapping[str, Iterable[str]], tests: Sequence[str], changed: Iterable[str]
) -> tuple[str, ...]:
    """changed의 파일에 이어지는 시험 파일."""
    wanted = set(changed)
    back: dict[str, set[str]] = defaultdict(set)
    for source, targets in edges.items():
        for target in targets:
            back[target].add(source)
    seen, stack = set(wanted), list(wanted)
    while stack:
        for source in back.get(stack.pop(), ()):
            if source not in seen:
                seen.add(source)
                stack.append(source)
    return tuple(t for t in tests if t in seen)
