"""환경 처방을 정하는 모델이 명령을 돌려 보는 작업대 (DESIGN 4.5 "환경 처방 정하기", 8.4).

모델의 `run_command`가 닿는 곳이다. 명령은 모두 일회용 컨테이너 안에서 돌고 호스트에서는 돌지
않는다. 저장소는 일반 파일만 복사해 넣고 호스트 경로는 하나도 붙이지 않으므로, 컨테이너에서 무엇을
바꿔도 worktree에 닿지 않는다. 비밀값은 넣지 않는다. 시스템 층을 굽는 컨테이너와 같은 root와
권한이고(`install.SYSTEM_CAPS`), 바깥에는 공용 주소에만 연결하는 프록시로만 닿는다
(`sandbox/egress.py`).

컨테이너는 첫 명령에서 띄우고, 모델이 시작 이미지를 바꾸면 새로 띄운다. 여기서 해 본 것은 처방이
되지 않는다. 처방은 모델이 답으로 쓰고, 프로그램이 처음부터 다시 굽고 돌려 확인한다.
"""

import logging
import tempfile
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Final

from app.worker.env import install_pure
from app.worker.env.install import SYSTEM_CAPS, Limits, resolve_image
from app.worker.env.install_pure import BakeFailed
from app.worker.env.recipe_pure import ENV_ROOT, OVERLAY_DIR, SRC_DIR
from app.worker.git import repo
from app.worker.model.claude.workdir import copy_regular_files
from app.worker.sandbox import docker_cli, egress
from app.worker.sandbox.container import WORKDIR, run_in_sandbox
from app.worker.sandbox.egress import Egress

START_IMAGE: Final = "debian:bookworm-slim"
# 명령 하나의 상한. 모델 쪽 도구 대기 시간(`claude_cli.MCP_TOOL_TIMEOUT_MS`, 660초)보다 짧다. 더
# 오래 걸리는 일은 모델이 뒤에서 돌리고 나눠 본다
COMMAND_TIMEOUT_S: Final = 600
# 돌려주는 출력의 끝 글자 수. 도구 결과의 상한(`mcp_pure.MAX_RESULT_CHARS`)은 앞을 남기는데, 실패한
# 까닭은 출력의 끝에 있다
MAX_OUTPUT_CHARS: Final = 7000
_COPY_TIMEOUT_S: Final = 300

log = logging.getLogger(__name__)


class Workbench:
    """열려 있는 동안 컨테이너 하나를 들고 명령을 돌린다."""

    def __init__(
        self, source: Path, limits: Limits, names: docker_cli.Names, lifetime_s: float,
        stack: ExitStack,
    ) -> None:  # fmt: skip
        self._source, self._limits, self._names = source, limits, names
        self._lifetime_s, self._stack = lifetime_s, stack
        self._net: Egress | None = None
        self._container: str | None = None

    def run(self, args: Mapping[str, str]) -> str:
        """`run_command` 도구. 명령의 실패는 글로 돌려주고, docker가 실패하면 SandboxError다."""
        image = args.get("image")
        if image is not None or self._container is None:
            failed = self._start(image or START_IMAGE)
            if failed is not None:
                return f"컨테이너를 띄우지 못함: {failed.step}\n{failed.output_tail}"
        assert self._container is not None and self._net is not None
        seen, started = len(self._net.events()), time.monotonic()
        result = run_in_sandbox(self._container, ["sh", "-c", args["command"]],
                                env=self._net.env(), timeout=COMMAND_TIMEOUT_S)  # fmt: skip
        seconds = time.monotonic() - started
        tail = install_pure.output_tail(result.stdout, result.stderr, MAX_OUTPUT_CHARS)
        status = f"종료 코드 {result.returncode}"
        if result.timed_out:
            status = f"{COMMAND_TIMEOUT_S}초 안에 끝나지 않아 멈춤"
        log.info("작업대 명령 (%s, %.0f초): %s", status, seconds, args["command"][:200])
        if result.returncode != 0 or result.timed_out:
            tail += install_pure.egress_note(self._net.events()[seen:], tail)
        state = docker_cli.container_state(self._container)
        if state is None or not state.running:
            self._container = None
            status += ". 컨테이너가 사라져 다음 명령은 처음 상태에서 시작함"
        return f"{status} ({seconds:.0f}초)\n{tail}"

    def _start(self, image: str) -> BakeFailed | None:
        digest = resolve_image(image)
        if isinstance(digest, BakeFailed):
            return digest
        if self._container is not None:
            docker_cli.remove_container(self._container)
            self._container = None
        if self._net is None:
            self._net = self._stack.enter_context(egress.opened(self._names, self._lifetime_s))
        name = f"{self._names.container_prefix}-bench-{uuid.uuid4().hex[:12]}"
        self._stack.callback(docker_cli.remove_container, name)
        caps = [arg for cap in SYSTEM_CAPS for arg in ("--cap-add", cap)]
        docker_cli.run(
            "run", "-d", "--name", name, "--network", self._net.network,
            *docker_cli.resources(self._limits.memory_gb, self._limits.cpus),
            "--cap-drop", "ALL", *caps, *docker_cli.NO_NEW_PRIVILEGES,
            "-e", "HOME=/tmp", "-w", WORKDIR, "--entrypoint", "", digest, "sleep", "infinity",
        )  # fmt: skip
        prepared = run_in_sandbox(
            name, ["sh", "-c", f"mkdir -p {ENV_ROOT} {SRC_DIR} {OVERLAY_DIR}"], timeout=60
        )
        if prepared.returncode != 0:
            why = "이미지에 sh와 timeout(coreutils)이 있어야 함\n" + prepared.stderr[-1000:]
            return BakeFailed("system", f"image ({image})", prepared.returncode, why)
        with tempfile.TemporaryDirectory(prefix="pr-proof-bench-") as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            copy_regular_files(self._source, repo.list_files(self._source), work)
            docker_cli.run("cp", "-a", f"{work}/.", f"{name}:{WORKDIR}/", timeout=_COPY_TIMEOUT_S)
        self._container = name
        return None


@contextmanager
def opened(
    source: Path,
    limits: Limits,
    *,
    lifetime_s: float,
    names: docker_cli.Names = docker_cli.DEFAULT_NAMES,
) -> Iterator[Workbench]:
    """source(base의 side worktree)의 작업대. 블록을 나가면 컨테이너와 네트워크를 지운다.

    lifetime_s는 이 블록이 끝나는 가장 늦은 때까지의 초다(`egress.opened`)."""
    with ExitStack() as stack:
        yield Workbench(source, limits, names, lifetime_s, stack)
