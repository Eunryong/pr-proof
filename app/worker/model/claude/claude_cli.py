"""claude CLI 호출 (docs/DESIGN.md 8.4). 모델 구현 `claude_backend.ClaudeCliBackend`의 아래층이다.
호출하는 쪽은 이 모듈이 아니라 `model_backend.ModelBackend`를 쓴다.

호출 모양은 다섯이다.

- `fix_tools`: 수정 작성. 모델 폴더를 cwd로 파일 도구 다섯 개와 파이프라인 도구 둘(규칙 검사,
  테스트)을 준다.
- `file_tools`: 파이프라인 도구가 없는 수정 작성. 파일 도구만 준다.
- `read_tools`: 위반 판단 등. 모델 폴더를 cwd로 읽기 도구 셋(Read, Grep, Glob)만 주고 구조화 출력을
  받는다(`run_structured`에 `read_in`을 준 호출).
- `command_tools`: 환경 처방 정하기. `read_tools`에 샌드박스의 명령 실행 도구를 더한다(`read_in`에
  `mcp_config`가 있는 호출).
- `no_tools`: 나머지 단계. 빈 임시 폴더를 cwd로 도구 없이 부르고 구조화 출력을 받는다.

모두 권한을 제한한 같은 옵션 위에 모양별 옵션을 더한다. 모델과 호출당 예산은 호출하는 쪽이 정한다.
파이프라인 도구는 파이프라인이 띄우는 stdio MCP 서버 하나로만 준다(`--mcp-config`와
`--strict-mcp-config`). CLI의 내장 명령 실행 도구(Bash)는 호스트에서 돌므로 주지 않는다. 명령은
파이프라인 도구로 샌드박스 컨테이너 안에서만 돈다.
"""

import json
import logging
import os
import subprocess
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final, Literal

from app.worker.model import usage_limit_pure
from app.worker.model.mcp_pure import COMMAND_TOOL_NAME, TOOL_NAMES

# FIX_TOOLS_TIMEOUT_S, AIEnvironmentError는 이 모듈에서 import하던 이름이라 다시 내보낸다
# (정의는 구현에 묶이지 않은 `model_backend`로 옮겼다)
from app.worker.model.model_backend import FIX_TOOLS_TIMEOUT_S as FIX_TOOLS_TIMEOUT_S
from app.worker.model.model_backend import AIEnvironmentError as AIEnvironmentError
from app.worker.model.model_backend import (
    AIErrorKind,
    EditResult,
    PermissionDenial,
    StructuredResult,
)

# 호출 한 번의 시간 상한(초). 넘으면 프로세스를 죽이고 TIMEOUT으로 돌려준다
DEFAULT_TIMEOUT_S: Final = 600.0
# --max-budget-usd에 소수 넷째 자리까지 넘기므로 이보다 작으면 0이 된다
MIN_BUDGET_USD: Final = 0.0001

NOT_LOGGED_IN: Final = "Not logged in"

# 권한 제한 옵션. --restricted가 실행 도구·WebFetch를 빼고, 파일 도구를 cwd 안으로 제한하고,
# user·project·local 설정 파일(PR이 넣은 .claude/ 포함)과 CLAUDE.md를 읽지 않는다.
# --allowedTools는 승인만 하고 도구 목록을 줄이지 않으므로(2.1.327에서 WebSearch, Task 등 21개가
# 보였다) 목록은 --tools로 정한다. 스킬·명령은 끄고, 세션 기록은 ~/.claude에 남기지 않는다
_COMMON_ARGS: Final = (
    "-p",
    "--restricted",
    "--strict-mcp-config",
    "--permission-mode",
    "dontAsk",
    "--disable-slash-commands",
    "--no-session-persistence",
    "--output-format",
    "stream-json",  # 첫 줄의 system/init에 도구 목록이 있다. json 형식에는 없다
    "--verbose",
)
FILE_TOOLS: Final = "Read,Grep,Glob,Write,Edit"
# 읽기만 하는 모양의 도구. 쓰기 도구와 명령 실행 도구는 없다
READ_TOOLS: Final = "Read,Grep,Glob"
PIPELINE_TOOLS: Final = ",".join(TOOL_NAMES)
CallShape = Literal[
    "file_tools", "fix_tools", "fix_command_tools", "read_tools", "command_tools", "no_tools"
]  # fmt: skip
# --tools는 내장 도구만 고른다. MCP 도구는 --mcp-config의 서버에서 오고, dontAsk 모드에서는
# --allowedTools에 이름이 있어야 부를 수 있다
_SHAPE_ARGS: Final[Mapping[str, tuple[str, ...]]] = {
    "file_tools": ("--tools", FILE_TOOLS, "--allowedTools", FILE_TOOLS),
    "fix_tools": ("--tools", FILE_TOOLS, "--allowedTools", f"{FILE_TOOLS},{PIPELINE_TOOLS}"),
    "fix_command_tools": (
        "--tools",
        FILE_TOOLS,
        "--allowedTools",
        f"{FILE_TOOLS},{PIPELINE_TOOLS},{COMMAND_TOOL_NAME}",
    ),  # fmt: skip
    "read_tools": ("--tools", READ_TOOLS, "--allowedTools", READ_TOOLS),
    "command_tools": ("--tools", READ_TOOLS, "--allowedTools", f"{READ_TOOLS},{COMMAND_TOOL_NAME}"),
    "no_tools": ("--tools", ""),
}
# --json-schema를 주면 CLI가 답을 받는 도구 하나를 스스로 더한다. 파일·웹·실행 도구가 아니다
STRUCTURED_OUTPUT_TOOL: Final = "StructuredOutput"
# 모양마다 system/init의 도구 목록이 정확히 이것이어야 한다. 다르면 호출을 중단한다
_SHAPE_TOOLS: Final[Mapping[str, frozenset[str]]] = {
    "file_tools": frozenset(FILE_TOOLS.split(",")),
    "fix_tools": frozenset(FILE_TOOLS.split(",")) | frozenset(TOOL_NAMES),
    "fix_command_tools": (
        frozenset(FILE_TOOLS.split(",")) | frozenset(TOOL_NAMES) | {COMMAND_TOOL_NAME}
    ),
    "read_tools": frozenset(READ_TOOLS.split(",")) | {STRUCTURED_OUTPUT_TOOL},
    "command_tools": (
        frozenset(READ_TOOLS.split(",")) | {COMMAND_TOOL_NAME, STRUCTURED_OUTPUT_TOOL}
    ),
    "no_tools": frozenset({STRUCTURED_OUTPUT_TOOL}),
}
# 읽기 도구 중 경로를 받는 입력 키. Grep·Glob에 경로가 없으면 cwd 전체를 본 것이다
_READ_PATH_KEYS: Final[Mapping[str, str]] = {"Read": "file_path", "Grep": "path", "Glob": "path"}
# 파이프라인 도구가 든 호출의 시간 상한 FIX_TOOLS_TIMEOUT_S는 `model_backend`에 있다
# 테스트 도구 한 번은 샌드박스의 pytest 시간 상한(600초)까지 걸린다. CLI의 MCP 도구 대기 시간(ms)
MCP_TOOL_TIMEOUT_MS: Final = "660000"

# claude가 로컬 로그인을 찾는 데 필요한 변수만 넘긴다.
# HOME: ~/.claude(설정·세션), Linux에서는 ~/.claude/.credentials.json
# USER: macOS 키체인 항목의 계정 이름. 없으면 "Not logged in"이 된다 (2.1.327에서 확인)
# PATH: claude가 부르는 보조 명령(git 등)을 찾는다
# CLAUDE_CONFIG_DIR: 설정 폴더를 옮긴 경우에만 있다
# ANTHROPIC_API_KEY 같은 토큰과 파이프라인의 다른 환경 변수는 넘기지 않는다
_ENV_PASSTHROUGH: Final = ("HOME", "USER", "PATH", "CLAUDE_CONFIG_DIR")
# 실제 입력 토큰은 셋의 합이다. input_tokens만 보면 캐시를 쓴 호출에서 2 같은 값이 나온다
_INPUT_TOKEN_KEYS: Final = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


log = logging.getLogger(__name__)


# 결과 타입의 옛 이름. 구현에 묶이지 않은 이름(`model_backend.EditResult`)으로 옮겼다
ClaudeResult = EditResult


def environment_problem(result: EditResult) -> str | None:
    """PR과 관계없이 claude를 쓸 수 없는 상태면 그 이유."""
    if result.error == AIErrorKind.LAUNCH:
        return f"claude를 실행하지 못함: {result.detail}"
    if result.error == AIErrorKind.TOOLS:
        return f"claude 호출을 중단함: {result.detail}"
    if NOT_LOGGED_IN in result.text or NOT_LOGGED_IN in result.detail:
        return "claude 로그인이 풀림"
    return None


# 표준 출력 한 줄 → 호출을 중단할 이유. 계속해도 되면 None
Watch = Callable[[str], str | None]
# (args, 표준 입력, cwd, env, timeout, watch) → 완료된 프로세스. 시간 초과는 TimeoutExpired로,
# watch가 이유를 내면 프로세스를 죽이고 ToolListMismatch로 올린다
Runner = Callable[
    [list[str], str, Path, dict[str, str], float, Watch], subprocess.CompletedProcess[str]
]


class ToolListMismatch(Exception):
    """system/init의 도구 목록이 기대와 달라 호출을 중단했다."""


class ToolCapReached(Exception):
    """읽기 도구를 부른 횟수가 호출 하나의 상한을 넘어 호출을 중단했다."""


@dataclass(frozen=True)
class ReadFolder:
    """읽기 도구를 주는 호출의 폴더 (`app/worker/model/claude/workdir.py`의 모델 폴더)."""

    work: Path  # cwd. worktree의 일반 파일만 복사한 폴더
    settings: Path  # 경로 감시 훅을 건 설정 파일. work 밖에 있다
    mcp_config: str = ""  # 명령 실행 도구의 서버 (`tool_server`). 없으면 읽기 도구만 준다


def claude_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """claude가 로그인을 찾는 데 필요한 변수만 고른다."""
    source = os.environ if environ is None else environ
    return {k: source[k] for k in _ENV_PASSTHROUGH if k in source}


def build_args(
    shape: CallShape, model: str, max_budget_usd: float, extra: tuple[str, ...] = ()
) -> list[str]:
    """claude 명령 인자. 프롬프트는 인자가 아니라 표준 입력으로 넘긴다."""
    if not model or model.startswith("-"):
        raise ValueError(f"잘못된 모델 이름: {model!r}")
    if not max_budget_usd >= MIN_BUDGET_USD:
        raise ValueError(f"호출당 예산은 {MIN_BUDGET_USD} 이상이어야 한다: {max_budget_usd}")
    return [
        "claude",
        *_COMMON_ARGS,
        *_SHAPE_ARGS[shape],
        *extra,
        "--model",
        model,
        "--max-budget-usd",
        f"{max_budget_usd:.4f}",
    ]


def tool_list_problem(event: Mapping[str, object], shape: CallShape) -> str | None:
    """system/init 메시지의 도구 목록이 이 모양의 기대와 정확히 같지 않으면 그 이유."""
    tools = event.get("tools")
    if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
        return "system/init에 도구 목록이 없음"
    expected, seen = _SHAPE_TOOLS[shape], set(tools)
    if seen == expected:
        return None
    extra, missing = sorted(seen - expected), sorted(expected - seen)
    version = event.get("claude_code_version")
    return (
        f"도구 목록이 기대와 다름: 더 있음 {extra}, 없음 {missing} "
        f"(claude CLI {version if isinstance(version, str) else '버전 모름'})"
    )


def _init_event(line: str) -> dict | None:
    event = _json_object(line)
    if event is not None and event.get("type") == "system" and event.get("subtype") == "init":
        return event
    return None


def _watch_for(shape: CallShape, max_tool_uses: int | None = None) -> Watch:
    """init의 도구 목록을 확인한다. max_tool_uses가 있으면 모델이 부른 도구(구조화 출력을 내는
    도구는 빼고)가 그보다 많아지는 순간 ToolCapReached로 멈춘다."""
    used = 0

    def watch(line: str) -> str | None:
        nonlocal used
        event = _json_object(line)
        if event is not None and event.get("type") == "system" and event.get("subtype") == "init":
            return tool_list_problem(event, shape)
        if max_tool_uses is not None:
            used += sum(1 for n in _tool_names(event) if n != STRUCTURED_OUTPUT_TOOL)
            if used > max_tool_uses:
                raise ToolCapReached(f"도구 호출이 상한 {max_tool_uses}회를 넘음")
        return None

    return watch


def _run(
    args: list[str], stdin: str, cwd: Path, env: dict[str, str], timeout: float, watch: Watch
) -> subprocess.CompletedProcess[str]:
    """출력을 줄 단위로 읽으며 watch에 보인다. init은 모델을 부르기 전에 나와 거기서 멈춘다."""
    timed_out = threading.Event()
    with (
        tempfile.TemporaryFile("w+") as stderr,
        subprocess.Popen(
            args, cwd=cwd, env=env, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
        ) as proc,
    ):  # fmt: skip
        assert proc.stdin is not None and proc.stdout is not None

        def expire() -> None:
            timed_out.set()
            proc.kill()

        def feed() -> None:
            try:
                proc.stdin.write(stdin)
                proc.stdin.close()
            except OSError:  # 프로세스가 입력을 다 읽기 전에 끝남
                pass

        timer = threading.Timer(timeout, expire)
        feeder = threading.Thread(target=feed, daemon=True)
        timer.start()
        feeder.start()
        lines: list[str] = []
        try:
            for line in proc.stdout:
                lines.append(line)
                reason = watch(line)
                if reason is not None:
                    proc.kill()
                    raise ToolListMismatch(reason)
            proc.wait()
        finally:
            timer.cancel()
            proc.kill()
            feeder.join()
        if timed_out.is_set():
            raise subprocess.TimeoutExpired(args, timeout)
        stderr.seek(0)
        return subprocess.CompletedProcess(args, proc.returncode, "".join(lines), stderr.read())


def run_claude(
    worktree: Path,
    prompt: str,
    *,
    model: str,
    max_budget_usd: float,
    timeout: float = DEFAULT_TIMEOUT_S,
    runner: Runner = _run,
    environ: Mapping[str, str] | None = None,
    settings: Path | None = None,
    system_prompt: str | None = None,
    mcp_config: str | None = None,
    command: bool = False,
) -> EditResult:
    """worktree를 cwd로 파일 도구(와 파이프라인 도구)를 준 claude를 한 번 실행한다. 셸을 거치지
    않는다.

    settings는 파이프라인이 쓴 설정 파일(경로 감시 훅)이다. `--restricted`는 사용자·저장소의 설정을
    읽지 않지만 `--settings`로 넘긴 파일은 읽는다 (2.1.328에서 확인).
    system_prompt는 파이프라인의 지시다(`--append-system-prompt`, 8.4). prompt에는 자료만 넣는다.
    mcp_config가 있으면 파이프라인 도구 서버 하나를 붙인 `fix_tools` 모양이고, 그 서버에 명령 실행
    도구도 있으면(command) `fix_command_tools` 모양이다.
    """
    shape: CallShape = "file_tools"
    if mcp_config is not None:
        shape = "fix_command_tools" if command else "fix_tools"
    extra: tuple[str, ...] = () if settings is None else ("--settings", str(settings))
    if system_prompt is not None:
        _check_system_prompt(system_prompt)
        extra += ("--append-system-prompt", system_prompt)
    if mcp_config is not None:
        extra += ("--mcp-config", mcp_config)
    env = claude_env(environ)
    if mcp_config is not None:
        env["MCP_TOOL_TIMEOUT"] = MCP_TOOL_TIMEOUT_MS
    args = build_args(shape, model, max_budget_usd, extra)
    try:
        watch = _watch_for(shape)
        proc = runner(args, prompt, worktree, env, timeout, watch)
    except subprocess.TimeoutExpired:
        return _failure(AIErrorKind.TIMEOUT, f"{timeout:g}초 안에 끝나지 않음")
    except ToolListMismatch as e:
        log.error("claude 수정 호출을 중단함: %s", e)
        return _failure(AIErrorKind.TOOLS, str(e))
    except OSError as e:
        return _failure(AIErrorKind.LAUNCH, str(e))
    result = parse_output(proc.stdout, proc.returncode, proc.stderr, shape)
    if result.error == AIErrorKind.TOOLS:
        log.error("claude 수정 호출의 도구 목록 확인 실패: %s", result.detail)
    return result


def run_structured(
    prompt: str,
    *,
    system_prompt: str,
    schema: Mapping[str, object],
    model: str,
    max_budget_usd: float,
    timeout: float = DEFAULT_TIMEOUT_S,
    runner: Runner = _run,
    environ: Mapping[str, str] | None = None,
    read_in: ReadFolder | None = None,
    max_tool_uses: int | None = None,
) -> StructuredResult:
    """claude를 한 번 실행하고 스키마에 맞춘 JSON 객체를 받는다 (8.4).

    파이프라인의 지시는 system_prompt(--append-system-prompt)로만, 믿지 않는 자료는 prompt(표준
    입력)로만 넘긴다. read_in이 없으면 도구 없이(`no_tools`) 부르고, cwd는 이 호출만의 빈 임시
    폴더라 저장소의 파일·설정이 보이지 않는다. read_in이 있으면 그 폴더를 cwd로 읽기 도구 셋만
    주고(`read_tools`, `mcp_config`가 있으면 명령 실행 도구를 더한 `command_tools`) 경로 감시 훅의
    설정을 `--settings`로 넘긴다. 훅이 돌았는지는 폴더를 연 쪽
    (`workdir.reading_folder`)이 확인한다. max_tool_uses는 읽기 도구를 부를 수 있는 횟수이고,
    넘으면 프로세스를 멈추고 TOOL_CAP으로 돌려준다.
    """
    _check_system_prompt(system_prompt)
    shape: CallShape = "no_tools" if read_in is None else "read_tools"
    extra: tuple[str, ...] = () if read_in is None else ("--settings", str(read_in.settings))
    env = claude_env(environ)
    if read_in is not None and read_in.mcp_config:
        shape = "command_tools"
        extra += ("--mcp-config", read_in.mcp_config)
        env["MCP_TOOL_TIMEOUT"] = MCP_TOOL_TIMEOUT_MS
    extra += ("--append-system-prompt", system_prompt, "--json-schema", json.dumps(schema))
    args = build_args(shape, model, max_budget_usd, extra)
    watch = _watch_for(shape, None if read_in is None else max_tool_uses)
    try:
        if read_in is None:
            with tempfile.TemporaryDirectory(prefix="claude-no-tools-") as empty:
                proc = runner(args, prompt, Path(empty), env, timeout, watch)
        else:
            proc = runner(args, prompt, read_in.work, env, timeout, watch)
    except subprocess.TimeoutExpired:
        return _structured_failure(AIErrorKind.TIMEOUT, f"{timeout:g}초 안에 끝나지 않음")
    except ToolListMismatch as e:
        log.error("claude 구조화 출력 호출(%s)을 중단함: %s", shape, e)
        return _structured_failure(AIErrorKind.TOOLS, str(e))
    except ToolCapReached as e:
        log.warning("claude 읽기 호출을 중단함: %s", e)
        return _structured_failure(AIErrorKind.TOOL_CAP, str(e))
    except OSError as e:
        return _structured_failure(AIErrorKind.LAUNCH, str(e))
    cwd = None if read_in is None else read_in.work
    result = parse_structured_output(proc.stdout, proc.returncode, proc.stderr, shape, cwd)
    if result.unexpected_tools:
        log.warning("claude가 목록 밖 도구를 부르려 함: %s", result.unexpected_tools)
    return result


def _check_system_prompt(system_prompt: str) -> None:
    if not system_prompt or system_prompt.startswith("-"):
        raise ValueError("시스템 프롬프트가 비었거나 '-'로 시작한다")


def parse_output(
    stdout: str, returncode: int, stderr: str = "", shape: CallShape = "file_tools"
) -> EditResult:
    """stream-json 출력을 읽는다. 실패해도 결과 줄에 있는 비용과 거부 목록은 남긴다."""
    init, data = _events(stdout)
    if data is None:
        error, detail, resets_at = _usage_limit(
            stdout, AIErrorKind.BAD_JSON, _tail(stderr or stdout)
        )
        failed = _failure(error or AIErrorKind.BAD_JSON, detail, returncode=returncode)
        return replace(failed, limit_resets_at=resets_at)
    error, detail = _checked_status(init, shape, data, returncode)
    error, detail, resets_at = _usage_limit(stdout, error, detail)
    text = data.get("result")
    input_tokens, output_tokens = _usage(data.get("usage"))
    return EditResult(
        ok=error is None,
        error=error,
        limit_resets_at=resets_at,
        cost_usd=_cost(data),
        num_turns=_turns(data),
        permission_denials=_denials(data.get("permission_denials")),
        text=text if isinstance(text, str) else "",
        detail=detail,
        unexpected_tools=_unexpected_tools(stdout, shape),
        tool_uses=_expected_tool_uses(stdout, shape),
        model_id=_model_id(data.get("modelUsage")),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )


def parse_structured_output(
    stdout: str,
    returncode: int,
    stderr: str = "",
    shape: CallShape = "no_tools",
    cwd: Path | None = None,
) -> StructuredResult:
    """`--json-schema`를 준 호출의 출력. `structured_output`, 없으면 `result`를 JSON으로 읽는다.

    cwd가 있으면(읽기 도구를 준 호출) 모델이 읽은 경로를 cwd 기준으로 모은다."""
    init, data = _events(stdout)
    if data is None:
        error, detail, resets_at = _usage_limit(
            stdout, AIErrorKind.BAD_JSON, f"종료 코드 {returncode}: {_tail(stderr or stdout)}"
        )
        failed = _structured_failure(error or AIErrorKind.BAD_JSON, detail)
        return replace(failed, limit_resets_at=resets_at)
    error, detail = _checked_status(init, shape, data, returncode)
    error, detail, resets_at = _usage_limit(stdout, error, detail)
    answer = None
    if error is None:
        answer = _answer(data)
        if answer is None:
            error, detail = AIErrorKind.BAD_JSON, "구조화 출력이 없거나 JSON 객체가 아님"
    input_tokens, output_tokens = _usage(data.get("usage"))
    return StructuredResult(
        ok=error is None,
        error=error,
        data=answer,
        model_id=_model_id(data.get("modelUsage")),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=_cost(data),
        permission_denials=len(_denials(data.get("permission_denials"))),
        detail=detail,
        tool_uses=_expected_tool_uses(stdout, shape, skip=STRUCTURED_OUTPUT_TOOL),
        reads=() if cwd is None else read_paths(stdout, cwd),
        unexpected_tools=_unexpected_tools(stdout, shape),
        num_turns=_turns(data),
        limit_resets_at=resets_at,
    )


def _usage_limit(
    stdout: str, error: AIErrorKind | None, detail: str
) -> tuple[AIErrorKind | None, str, float | None]:
    """claude가 오류로 끝났거나 답을 내지 못한 호출의 출력이 사용량 한도에 닿았다고 하면 오류를
    USAGE_LIMIT로 바꾼다. 성공한 호출은 그대로 둔다(한도를 넘겨 쓰는 설정이면 한도에 닿았다는 줄이
    있어도 답이 온다). 도구 목록이 어긋난 호출과 예산을 넘긴 호출도 그 오류 그대로 둔다."""
    if error not in (AIErrorKind.EXIT, AIErrorKind.BAD_JSON):
        return error, detail, None
    limit = usage_limit_pure.limited(stdout)
    if limit is None:
        return error, detail, None
    return AIErrorKind.USAGE_LIMIT, f"claude 사용량 한도에 닿음 ({detail})", limit.resets_at


def _turns(data: dict) -> int:
    turns = data.get("num_turns")
    return turns if isinstance(turns, int) else 0


def _json_object(text: str) -> dict | None:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _events(stdout: str) -> tuple[dict | None, dict | None]:
    """줄마다 JSON 하나인 출력에서 (system/init, 마지막 result)를 찾는다."""
    init, result = None, None
    for line in stdout.splitlines():
        event = _json_object(line)
        if event is None:
            continue
        if init is None and _init_event(line) is not None:
            init = event
        elif event.get("type") == "result":
            result = event
    return init, result


def _tool_blocks(event: dict | None) -> list[dict]:
    """assistant 메시지 한 줄의 tool_use 블록들."""
    message = event.get("message") if event and event.get("type") == "assistant" else None
    content = message.get("content") if isinstance(message, dict) else None
    return [
        b for b in (content if isinstance(content, list) else ())
        if isinstance(b, dict) and b.get("type") == "tool_use"
    ]  # fmt: skip


def _tool_names(event: dict | None) -> list[str]:
    return [str(b.get("name", "")) for b in _tool_blocks(event)]


def _tool_counts(stdout: str) -> dict[str, int]:
    """assistant 메시지의 tool_use를 도구 이름별로 센다."""
    counts: dict[str, int] = {}
    for line in stdout.splitlines():
        for name in _tool_names(_json_object(line)):
            counts[name] = counts.get(name, 0) + 1
    return counts


def folder_relative(path: str, cwd: Path) -> str | None:
    """도구 입력의 경로를 cwd 기준 경로로. 링크를 푼 실제 위치가 cwd 밖이면 None, cwd 자체는 "."."""
    if not path or "\0" in path:
        return None
    root = os.path.realpath(cwd)
    real = os.path.realpath(os.path.join(root, path))
    if real != root and not real.startswith(root + os.sep):
        return None
    return Path(os.path.relpath(real, root)).as_posix()


def read_paths(stdout: str, cwd: Path) -> tuple[str, ...]:
    """모델이 Read·Grep·Glob에 준 경로 (cwd 기준, 이름순, 겹침 없음). 경로가 없는 Grep·Glob은
    cwd 전체(".")다. 샌드박스의 명령은 무엇을 읽었는지 알 수 없어 역시 "."이다.
    cwd 밖의 경로는 훅이 거부했으므로 넣지 않는다."""
    found: set[str] = set()
    for line in stdout.splitlines():
        for block in _tool_blocks(_json_object(line)):
            if block.get("name") == COMMAND_TOOL_NAME:
                found.add(".")
                continue
            key = _READ_PATH_KEYS.get(str(block.get("name", "")))
            tool_input = block.get("input")
            if key is None or not isinstance(tool_input, dict):
                continue
            value = tool_input.get(key)
            if value is None and key == "path":
                value = "."
            rel = folder_relative(value, cwd) if isinstance(value, str) else None
            if rel is not None:
                found.add(rel)
    return tuple(sorted(found))


def _unexpected_tools(stdout: str, shape: CallShape) -> tuple[tuple[str, int], ...]:
    """assistant 메시지의 tool_use 중 이 모양의 목록에 없는 이름과 횟수 (이름순)."""
    counts = _tool_counts(stdout)
    return tuple(sorted((n, c) for n, c in counts.items() if n not in _SHAPE_TOOLS[shape]))


def _expected_tool_uses(stdout: str, shape: CallShape, skip: str = "") -> int:
    counts = _tool_counts(stdout)
    return sum(c for n, c in counts.items() if n in _SHAPE_TOOLS[shape] and n != skip)


def _checked_status(
    init: dict | None, shape: CallShape, data: dict, returncode: int
) -> tuple[AIErrorKind | None, str]:
    """호출의 상태에 도구 목록 확인을 더한다. 실행 중 확인(watch)을 거치지 않은 출력도 걸린다.

    init이 없는 실패(로그인 풀림 등)는 원래 오류를 남긴다. 성공인데 init이 없으면 확인하지 못한
    것이므로 오류다.
    """
    error, detail = _status(data, returncode)
    if init is not None:
        problem = tool_list_problem(init, shape)
    else:
        problem = None if error is not None else "system/init이 없어 도구 목록을 확인하지 못함"
    return (AIErrorKind.TOOLS, problem) if problem is not None else (error, detail)


def _status(data: dict, returncode: int) -> tuple[AIErrorKind | None, str]:
    """종료 코드와 is_error를 같이 본다. 없는 모델 이름도 subtype은 "success"로 끝난다."""
    subtype = str(data.get("subtype", ""))
    if "budget" in subtype:
        error = AIErrorKind.BUDGET
    elif returncode != 0 or data.get("is_error") is True:
        error = AIErrorKind.EXIT
    else:
        return None, ""
    return error, f"종료 코드 {returncode}, subtype {subtype}"


def _cost(data: dict) -> float | None:
    cost = data.get("total_cost_usd")
    return float(cost) if isinstance(cost, int | float) else None


def _answer(data: dict) -> dict | None:
    structured = data.get("structured_output")
    if isinstance(structured, dict):
        return structured
    text = data.get("result")
    return _json_object(text) if isinstance(text, str) else None


def _usage(raw: object) -> tuple[int | None, int | None]:
    if not isinstance(raw, dict):
        return None, None
    parts = [raw.get(k) for k in _INPUT_TOKEN_KEYS]
    numbers = [p for p in parts if isinstance(p, int)]
    output = raw.get("output_tokens")
    return (sum(numbers) if numbers else None), (output if isinstance(output, int) else None)


def _model_id(raw: object) -> str:
    """`modelUsage`의 키 중 출력이 가장 많은 모델. 같으면 이름순으로 앞의 것."""
    if not isinstance(raw, dict) or not raw:
        return ""

    def output(name: str) -> int:
        entry = raw[name]
        tokens = entry.get("outputTokens") if isinstance(entry, dict) else None
        return tokens if isinstance(tokens, int) else 0

    return min(raw, key=lambda name: (-output(name), name))


def _denials(raw: object) -> tuple[PermissionDenial, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(
        PermissionDenial(
            tool_name=str(d.get("tool_name", "")),
            tool_input=d["tool_input"] if isinstance(d.get("tool_input"), dict) else {},
        )
        for d in raw
        if isinstance(d, dict)
    )


def _failure(kind: AIErrorKind, detail: str, returncode: int | None = None) -> EditResult:
    if returncode is not None:
        detail = f"종료 코드 {returncode}: {detail}"
    return EditResult(
        ok=False,
        error=kind,
        cost_usd=None,
        num_turns=0,
        permission_denials=(),
        text="",
        detail=detail,
    )


def _structured_failure(kind: AIErrorKind, detail: str) -> StructuredResult:
    return StructuredResult(
        ok=False, error=kind, data=None, model_id="", input_tokens=None, output_tokens=None,
        cost_usd=None, permission_denials=0, detail=detail,
    )  # fmt: skip


def _tail(text: str, limit: int = 500) -> str:
    return text.strip()[-limit:]
