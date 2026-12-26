"""위반 판단과 수정 작성의 모델이 명령을 돌리는 샌드박스 (DESIGN 4.5, 4.7, 8.4).

모델의 `run_command`가 닿는 곳이다. 환경 준비가 정한 환경에서 띄우고, 경계는 테스트를 돌리는
컨테이너와 같다(`sandbox/container.py`의 `running`): 네트워크가 없고, 호스트 UID이고, 권한이 없고,
비밀값이 없다. PR의 코드가 도는 곳이라 환경 처방을 정하는 작업대(`workbench.py`, base만 있고
프록시로 밖에 닿는다)보다 좁다.

/work는 저장소의 일반 파일만 복사한 임시 폴더다. 명령이 무엇을 바꿔도 worktree에 닿지 않는다.
명령을 돌리기 전에 worktree에서 그사이 바뀐 파일을 /work에 맞춘다. 컨테이너가 쓸 수 있는 폴더에
호스트가 쓰면 심어 둔 링크를 따라갈 수 있어, 호스트는 읽기 전용으로 붙인 폴더(SOURCE_DIR)에만 쓰고
/work로 옮기는 일은 컨테이너 안에서 한다.
"""

import logging
import os
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from app.worker.env import install_pure
from app.worker.env.workbench import COMMAND_TIMEOUT_S, MAX_OUTPUT_CHARS
from app.worker.git import repo
from app.worker.model.claude.workdir import copy_regular_files
from app.worker.sandbox import container, docker_cli
from app.worker.sandbox.container import run_in_sandbox

SOURCE_DIR: Final = "/source"  # 저장소의 지금 파일 (읽기 전용)
FIXED_IMAGE: Final = "이 컨테이너의 환경은 정해져 있어 image를 바꿀 수 없다. command만 준다."
CANCELLED: Final = "새 커밋이 올라와 멈춤. 더 부르지 말고 마무리한다."
# 명령 줄 하나에 넘기는 경로 수. 리눅스의 인자 길이 한도(인자마다 128KB, 모두 2MB) 안이다
_PATHS_PER_COMMAND: Final = 200
_COPY_WAITS: Final = (0.2, 0.5, 1.0)  # 복사가 실패했을 때 다시 하기까지
_COPY_ALL: Final = f"cp -a {SOURCE_DIR}/. ."
# 지운 파일은 지우고, 바뀐 파일은 링크를 따라가지 않게 지운 뒤 다시 놓는다
_COPY_CHANGED: Final = (
    f'for f; do rm -rf "./$f"; if [ -f "{SOURCE_DIR}/$f" ]; then '
    f'mkdir -p "$(dirname "./$f")" && cp -p "{SOURCE_DIR}/$f" "./$f" || exit 1; fi; done'
)

log = logging.getLogger(__name__)

Signature = tuple[int, int, int, int]


@dataclass(frozen=True)
class ShellBase:
    """컨테이너를 띄울 환경. image가 없으면 샌드박스 기본 이미지다."""

    image: str | None = None
    mounts: tuple[tuple[Path, str], ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    memory_gb: float = docker_cli.MEMORY_LIMIT_GB
    cpus: float = 1


class Shell:
    """열려 있는 동안 컨테이너 하나를 들고 명령을 돌린다. 컨테이너는 첫 명령에서 띄운다."""

    def __init__(
        self, source: Path, prepare: Callable[[], ShellBase | str], stack: ExitStack,
        names: docker_cli.Names, is_stale: Callable[[], bool] | None,
    ) -> None:  # fmt: skip
        self._source, self._prepare, self._stack = source, prepare, stack
        self._names, self._is_stale = names, is_stale
        self._base: ShellBase | str | None = None
        self._container: str | None = None
        self._mirror = Path()
        self._seen: dict[str, Signature] = {}
        self._turn = threading.Lock()

    def run(self, args: Mapping[str, str]) -> str:
        """`run_command` 도구. 명령의 실패는 글로 돌려주고, docker가 실패하면 SandboxError다. 나란히
        도는 호출이 같이 쓰면 명령은 온 순서대로 하나씩 돈다."""
        with self._turn:
            return self._run(args)

    def _run(self, args: Mapping[str, str]) -> str:
        if "image" in args:
            return FIXED_IMAGE
        if self._base is None:
            self._base = self._prepare()
        if isinstance(self._base, str):
            return f"환경을 띄우지 못함: {self._base}"
        if self._container is None:
            self._start(self._base)
        else:
            self._sync()
        assert self._container is not None
        started = time.monotonic()
        result = run_in_sandbox(
            self._container, ["sh", "-c", args["command"]], env=dict(self._base.env),
            timeout=COMMAND_TIMEOUT_S, is_stale=self._is_stale,
        )  # fmt: skip
        seconds = time.monotonic() - started
        if result.cancelled:
            self._container = None
            return CANCELLED
        status = f"종료 코드 {result.returncode}"
        if result.timed_out:
            status = f"{COMMAND_TIMEOUT_S}초 안에 끝나지 않아 멈춤"
        log.info("모델 명령 (%s, %.0f초): %s", status, seconds, args["command"][:200])
        state = docker_cli.container_state(self._container)
        if state is None or not state.running:
            self._container = None
            status += ". 컨테이너가 사라져 다음 명령은 처음 상태에서 시작함"
        tail = install_pure.output_tail(result.stdout, result.stderr, MAX_OUTPUT_CHARS)
        return f"{status} ({seconds:.0f}초)\n{tail}"

    def _start(self, base: ShellBase) -> None:
        root = Path(self._stack.enter_context(tempfile.TemporaryDirectory(
            prefix="pr-proof-shell-", ignore_cleanup_errors=True
        )))  # fmt: skip
        self._mirror, work = root / "source", root / "work"
        self._mirror.mkdir()
        work.mkdir()
        self._seen = {}
        self._refresh()
        name = self._stack.enter_context(container.running(
            work, [(self._mirror, SOURCE_DIR), *base.mounts], memory_gb=base.memory_gb,
            cpus=base.cpus, names=self._names, image=base.image,
        ))  # fmt: skip
        self._inside(name, _COPY_ALL)
        self._container = name

    def _sync(self) -> None:
        assert self._container is not None
        before = self._seen
        changed = self._refresh()
        try:
            for i in range(0, len(changed), _PATHS_PER_COMMAND):
                self._copy(self._container, changed[i : i + _PATHS_PER_COMMAND])
        except docker_cli.SandboxError:
            self._seen = before  # 다음 명령이 같은 파일을 다시 옮긴다
            raise

    def _copy(self, name: str, paths: Sequence[str]) -> None:
        """방금 바뀐 파일은 컨테이너에 잠깐 보이지 않을 수 있어 몇 번 다시 한다."""
        for wait in _COPY_WAITS:
            try:
                return self._inside(name, _COPY_CHANGED, paths)
            except docker_cli.SandboxError:
                time.sleep(wait)
        self._inside(name, _COPY_CHANGED, paths)

    def _refresh(self) -> list[str]:
        """worktree의 지금 파일을 읽기 전용 폴더에 맞추고, 바뀌거나 지워진 경로를 돌려준다."""
        now: dict[str, Signature] = {}
        for rel in repo.list_files(self._source):
            try:
                info = os.lstat(self._source / rel)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                now[rel] = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_mode)
        gone = sorted(set(self._seen) - set(now))
        changed = sorted(rel for rel, mark in now.items() if self._seen.get(rel) != mark)
        for rel in (*gone, *changed):
            old = self._mirror / rel
            if old.is_dir():  # 폴더가 파일로 바뀌었다. 이 폴더에는 일반 파일과 폴더만 있다
                shutil.rmtree(old)
            else:
                old.unlink(missing_ok=True)
        copy_regular_files(self._source, changed, self._mirror)
        self._seen = now
        return [*gone, *changed]

    def _inside(self, name: str, script: str, paths: Sequence[str] = ()) -> None:
        done = run_in_sandbox(name, ["sh", "-c", script, "sh", *paths])
        if done.returncode != 0:
            raise docker_cli.SandboxError(
                f"저장소를 컨테이너에 복사하지 못함 ({done.returncode}): {done.stderr[-500:]}"
            )


@contextmanager
def opened(
    source: Path,
    prepare: Callable[[], ShellBase | str],
    *,
    names: docker_cli.Names = docker_cli.DEFAULT_NAMES,
    is_stale: Callable[[], bool] | None = None,
) -> Iterator[Shell]:
    """source(worktree)의 셸. 블록을 나가면 컨테이너와 임시 폴더를 지운다.

    prepare는 첫 명령에서 한 번 부르고, 환경을 갖추지 못하면 그 까닭을 돌려준다. 모델이 명령을
    돌리지 않으면 아무것도 굽거나 띄우지 않는다."""
    with ExitStack() as stack:
        yield Shell(source, prepare, stack, names, is_stale)
