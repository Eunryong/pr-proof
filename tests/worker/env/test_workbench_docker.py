"""모델이 명령을 돌려 보는 작업대 (app/worker/env/workbench.py). 실제 Docker로 확인한다."""

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest

from app.worker.env.install import Limits
from app.worker.env.workbench import Workbench, opened
from app.worker.git import repo
from app.worker.sandbox import docker_cli
from tests.sandbox_names import TEST_NAMES

pytestmark = pytest.mark.docker

LIMITS: Final = Limits(memory_gb=1, cpus=1, install_timeout_s=300, step_timeout_s=60)


def _benches() -> str:
    prefix = f"name={TEST_NAMES.container_prefix}-bench-"
    return docker_cli.run("ps", "-aq", "--filter", prefix).stdout.strip()


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    (path / "backend").mkdir(parents=True)
    (path / "README.md").write_text("backend에서 make\n")
    (path / "backend" / ".env.template").write_text("KEY=\n")
    (path / "outside").symlink_to("/etc/hostname")
    for args in (("init", "-q"), ("add", "-A")):
        subprocess.run(["git", *args], cwd=path, check=True)
    repo.record_git_dir(path)
    return path


@pytest.fixture
def bench(source: Path) -> Iterator[Workbench]:
    with opened(source, LIMITS, lifetime_s=600, names=TEST_NAMES) as bench:
        yield bench
    assert _benches() == ""  # 블록을 나가면 컨테이너가 남지 않는다


def test_commands_see_the_repository_and_keep_changes_inside(
    bench: Workbench, source: Path
) -> None:
    first = bench.run({"command": "cat README.md backend/.env.template; ls -a; id -u"})
    assert first.startswith("종료 코드 0")
    assert "backend에서 make" in first and "KEY=" in first
    assert "outside" not in first and ".git\n" not in first  # 링크와 git 폴더는 복사하지 않는다
    bench.run({"command": "echo changed > README.md; cd backend"})
    kept = bench.run({"command": "cat README.md; pwd"})
    assert "changed" in kept and "/work\n" in kept  # 파일은 남고 cd는 남지 않는다
    assert (source / "README.md").read_text() == "backend에서 make\n"


def test_failure_comes_back_as_text_with_its_exit_code(bench: Workbench) -> None:
    assert bench.run({"command": "echo why >&2; exit 3"}).startswith("종료 코드 3")
    missing = bench.run({"command": "true", "image": "pr-proof-no-such-image:none"})
    assert missing.startswith("컨테이너를 띄우지 못함")
    assert bench.run({"command": "echo back"}).endswith("back\n")


def test_network_goes_only_through_the_proxy(bench: Workbench) -> None:
    through = bench.run({"command": "apt-get update -qq && echo reached"})
    assert "reached" in through
    direct = "env -u http_proxy -u HTTP_PROXY -u https_proxy -u HTTPS_PROXY apt-get update 2>&1"
    without = bench.run({"command": f"rm -rf /var/lib/apt/lists/*; {direct} | tail -5"})
    assert "Temporary failure resolving" in without
