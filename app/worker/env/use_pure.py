"""PR 흐름에서 환경 처방을 쓸 때의 결정: 상태에 두는 처방의 참조, 의존성 입력과 작성자 신뢰, 처방이
없거나 층을 굽지 못했을 때 보이는 까닭 (DESIGN 4.5 "환경 처방으로 돌리는 테스트").

까닭의 글은 프로그램이 쓴다. 그 안에 넣는 모델의 글(돌릴 것이 없다는 까닭, 호출 실패의 출력)과
처방의 값(단계 이름, 경로)은 코드 스팬 안에만 둔다.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final, assert_never

from app.worker.core.markdown_pure import inline_code
from app.worker.env.install_pure import BakeFailed
from app.worker.env.plan_pure import BaseRun, UnplannedKind
from app.worker.env.recipe_pure import EnvRecipe
from app.worker.testing.test_run_pure import EnvUse, InputsSource, StepRun, TestRun

MAX_REASON_CHARS: Final = 300
MAX_PATH_CHARS: Final = 200

# 체크포인트에서 되살릴 수 있게 flow_state.py가 등록하는 타입
STATE_TYPES: Final = (
    ("app.worker.env.use_pure", "EnvPlanned"),
    ("app.worker.env.use_pure", "EnvSkipped"),
)


@dataclass(frozen=True)
class EnvPlanned:
    """확인한 처방의 id. 처방 본문은 env_plans에서 다시 읽는다. gap은 이 처방을 PR이 바꾼 것에
    맞추지 못했을 때 결과 코멘트에 적는 글이다."""

    plan_id: int
    gap: str = ""


@dataclass(frozen=True)
class EnvSkipped:
    """처방이 없다. reason은 테스트 결과의 까닭(`TestRun.unplanned`)에 그대로 쓰는 글이다.
    nothing이면 환경을 정하지 못한 것이 아니라 저장소에 돌릴 것이 없다."""

    reason: str
    nothing: bool = False


EnvRef = EnvPlanned | EnvSkipped


@dataclass(frozen=True)
class InputsChoice:
    """의존성 층을 구울 입력의 커밋과, PR이 바꾼 deps.inputs."""

    source: InputsSource
    changed: tuple[str, ...]


@dataclass(frozen=True)
class EnvView:
    """결과 코멘트의 환경 블록이 그리는 값: 저장한 처방, 처방을 확인할 때의 base 실행과 그
    날짜, 이번 실행."""

    recipe: EnvRecipe
    base_run: BaseRun
    base_day: date
    use: EnvUse


def unplanned_reason(kind: UnplannedKind, reason: str, *, rounds: int, last_round: str) -> str:
    """처방 정하기가 처방을 내지 못한 까닭. reason은 `EnvUnplanned.reason`, last_round는 마지막
    회차의 요약(프로그램이 쓴 글이지만 단계 이름이 들어 있다)이다."""
    match kind:
        case "nothing_to_run":
            said = inline_code(reason, MAX_REASON_CHARS)
            return f"이 저장소에는 실행할 빌드나 테스트가 없습니다. 모델의 설명: {said}"
        case "unverified":
            last = inline_code(last_round, MAX_REASON_CHARS)
            last = f" 마지막 결과: {last}" if last_round else ""
            if not rounds:
                return f"테스트할 환경을 만들지 못했습니다.{last}"
            return f"테스트할 환경을 {rounds}번 만들어 봤지만 제대로 돌지 않았습니다.{last}"
        case "cap":
            return f"테스트할 환경을 정하다 모델 호출 한도를 넘었습니다 ({reason})."
        case "model_failed":
            said = inline_code(reason, MAX_REASON_CHARS)
            return f"테스트할 환경을 정하는 모델을 호출하다 오류가 났습니다: {said}"
        case _:
            assert_never(kind)


def not_fitted_reason(why: str) -> str:
    said = inline_code(why, MAX_REASON_CHARS)
    return f"이 PR이 바꾼 내용을 모두 테스트할 환경을 만들지 못했습니다: {said}"


def unreadable_reason(plan_id: int) -> str:
    return f"저장해 둔 테스트 환경(#{plan_id})을 읽지 못했습니다."


def choose_inputs(
    changed: Collection[str], inputs: Sequence[str], *, trusted: bool
) -> InputsChoice:
    """의존성 층을 구울 입력. 네트워크가 열린 곳에서 도는 입력은 base나 믿는 작성자가 고른 것뿐이다
    (위협 T40). PR이 deps.inputs 중 하나라도 바꿨고 작성자를 믿으면 head, 아니면 base다."""
    touched = tuple(path for path in inputs if path in changed)
    return InputsChoice("head" if touched and trusted else "base", touched)


def ignored_inputs_note(use: EnvUse) -> str | None:
    """PR이 바꿨지만 쓰지 않은 의존성 입력의 안내. 없으면 None."""
    if use.inputs == "head" or not use.changed_inputs:
        return None
    paths = ", ".join(inline_code(p, MAX_PATH_CHARS) for p in use.changed_inputs)
    return f"등록되지 않은 작성자의 PR이라, 바뀐 파일({paths}) 대신 원래 파일로 설치했습니다."


def bake_failed_run(failed: BakeFailed, use: EnvUse) -> TestRun:
    """층을 굽지 못한 실행. 실행 불가로 보이고, 굽던 단계와 출력의 끝을 테스트 단계 자리에 둔다.

    PR의 입력으로 굽다 실패했으면 PR이 바꾼 입력 탓이다. base의 입력으로 실패했으면 base에서 확인한
    처방을 지금 다시 굽지 못한 것이다(받는 곳이 바뀜 등).
    """
    if failed.timed_out:
        what = "제한 시간을 넘었습니다"
    elif failed.exit_code is None:
        what = "설치할 목록 파일을 읽지 못했습니다"
    else:
        what = f"종료 코드 {failed.exit_code}로 끝났습니다"
    if use.inputs == "head":
        source = "이 PR에서 바뀐 패키지 목록으로는 설치가 되지 않습니다"
    else:
        source = "테스트할 환경을 다시 만들지 못했습니다"
    why = f"{source}. {inline_code(failed.step, MAX_PATH_CHARS)} 단계가 {what}."
    step = StepRun(failed.step, failed.exit_code, output=failed.output_tail)
    return TestRun(test=step, verdict="unrunnable", unrunnable_why=why, env=use)
