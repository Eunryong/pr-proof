"""판단과 수정의 모델이 명령을 돌리는 샌드박스 (app/worker/env/shell.py). 실제 Docker로 확인한다."""

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest

from app.worker.env.shell import CANCELLED, FIXED_IMAGE, Shell, ShellBase, opened
from app.worker.git import repo
from app.worker.sandbox import docker_cli
from tests.sandbox_names import TEST_NAMES

pytestmark = pytest.mark.docker

BASE: Final = ShellBase("debian:bookworm-slim", env={"KIND": "recipe"})


def _containers() -> str:
    prefix = f"name={TEST_NAMES.container_prefix}-"
    return docker_cli.run("ps", "-aq", "--filter", prefix).stdout.strip()


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    (path / "src").mkdir(parents=True)
    (path / "src" / "a.txt").write_text("one\n")
    (path / "gone.txt").write_text("x\n")
    (path / "outside").symlink_to("/etc/hostname")
    for args in (("init", "-q"), ("add", "-A")):
        subprocess.run(["git", *args], cwd=path, check=True)
    repo.record_git_dir(path)
    return path


@pytest.fixture
def shell(source: Path) -> Iterator[Shell]:
    before = _containers()
    with opened(source, lambda: BASE, names=TEST_NAMES) as shell:
        yield shell
    assert _containers() == before  # 블록을 나가면 컨테이너가 남지 않는다


def test_the_model_edits_reach_the_container_and_nothing_comes_back(
    shell: Shell, source: Path
) -> None:
    first = shell.run({"command": "cat src/a.txt; echo $KIND; ls; echo built > src/out.o"})
    assert first.startswith("종료 코드 0") and "one\nrecipe\n" in first and "outside" not in first
    (source / "src" / "a.txt").write_text("two\n")
    (source / "src" / "it's new.txt").write_text("new\n")
    (source / "gone.txt").unlink()
    (source / "gone.txt").mkdir()
    (source / "gone.txt" / "inner").write_text("in\n")
    second = shell.run({"command": 'cat src/a.txt "src/it\'s new.txt" gone.txt/inner src/out.o'})
    assert "two\nnew\nin\nbuilt\n" in second  # 빌드한 것은 남는다
    assert not (source / "src" / "out.o").exists()


def test_a_link_left_in_the_container_does_not_move_the_copy_outside(
    shell: Shell, source: Path, tmp_path: Path
) -> None:
    shell.run({"command": "rm src/a.txt && ln -s /source/gone.txt src/a.txt"})
    (source / "src" / "a.txt").write_text("fixed\n")
    assert "fixed\nx\n" in shell.run({"command": "cat src/a.txt gone.txt"})
    assert "Read-only file system" in shell.run({"command": "echo y > /source/gone.txt"})


def test_the_boundary_is_that_of_the_test_container(shell: Shell) -> None:
    out = shell.run({"command": "id -u; grep CapEff /proc/self/status; ls /sys/class/net"})
    assert "\n0\n" not in out.split("CapEff")[0] and "CapEff:\t0000000000000000" in out
    assert "eth0" not in out
    assert shell.run({"command": "true", "image": "alpine"}) == FIXED_IMAGE


def test_failures_come_back_as_text(source: Path) -> None:
    with opened(source, lambda: "의존성을 설치하지 못함", names=TEST_NAMES) as shell:
        assert shell.run({"command": "true"}) == "환경을 띄우지 못함: 의존성을 설치하지 못함"
    with opened(source, lambda: BASE, names=TEST_NAMES) as shell:
        assert shell.run({"command": "echo why >&2; exit 3"}).startswith("종료 코드 3")
        assert "one" in shell.run({"command": "cat src/a.txt"})
    with opened(source, lambda: BASE, names=TEST_NAMES, is_stale=lambda: True) as shell:
        assert shell.run({"command": "sleep 60"}) == CANCELLED
