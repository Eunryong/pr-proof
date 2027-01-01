<a id="readme-top"></a>

# pr-proof

[![CI](https://github.com/Eunryong/pr-proof/actions/workflows/ci.yml/badge.svg)](https://github.com/Eunryong/pr-proof/actions/workflows/ci.yml)
[![license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![npm](https://img.shields.io/npm/v/pr-proof/next?label=npm)](https://www.npmjs.com/package/pr-proof)
[![python](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)

**PR이 팀의 규칙을 어긴 곳을 찾아, 테스트로 확인한 수정안을 별도 PR로 올린다.**

규칙은 도구에 들어 있지 않다. 대상 저장소의 CONTRIBUTING이나 README에 사람이 문장으로 적어 둔 것을 읽는다. 자기 컴퓨터에서 자기 `gh`·`claude` 로그인으로 도는 로컬 서버다.

PR 하나에 여섯 가지를 한다.

- **규칙 위반을 고친다.** 위반을 알리는 데서 끝내지 않는다. 모델이 규칙 검사와 테스트를 돌려 가며 고치고, 고친 줄을 실행하는 테스트가 없으면 테스트도 만든다.
- **PR 설명과 실제 변경을 비교한다.** 설명에 없는 동작 변경, 설명에는 있는데 코드에 없는 것, 설명과 다른 부분을 알린다.
- **PR이 닫는 이슈를 해결했는지 본다.** 이슈가 요구했는데 PR에 빠진 것을 알린다.
- **대상 브랜치와의 충돌을 푼다.** 모델이 충돌한 파일을 고치고, 빌드와 테스트를 통과한 뒤에만 원래 PR에 커밋으로 올린다.
- **깨진 빌드와 테스트를 고친다.** 실패하면 원인을 찾아 고치고 다시 빌드하고 테스트하기를 되풀이한다. 통과하면 원래 PR에 커밋으로 올리고, 끝내 안 되면 원인을 적는다.
- **리뷰 코멘트를 처리한다.** Copilot과 팀원의 코멘트를 읽고, 받아들일 것은 고쳐서 올리고, 받아들이지 않을 것은 이유와 함께 답글로 거절한다.

저장소를 어떻게 설치하고 빌드하고 테스트할지는 모델이 정하므로 언어를 가리지 않는다. GitHub만 지원한다. 언어에 따라 아직 안 되는 것은 [현재 한계](#현재-한계와-미지원-범위)에 있다.

> **써 보고 알려 주세요.** 실제 저장소에서 어디가 부족한지 듣고 싶어서 공개했다. 규칙을 잘못 읽었거나, 위반이 아닌 것을 잡았거나, 수정안이 쓸모없었다면 [이슈](https://github.com/Eunryong/pr-proof/issues/new/choose)로 알려 주면 된다. 제보할 때 함께 붙이면 좋은 내용은 [후기와 제보](#후기와-제보)에 정리해 두었다.

---

## 검증과 평가

| 항목 | 내용 |
| --- | --- |
| 자동 테스트 | Python 단위·흐름 테스트 2,430+ (`pytest`, Docker 제외) · Docker 통합 테스트 128 · CLI 래퍼 테스트 30 (`node --test`) |
| 평가 케이스 | YAML 회귀·평가 세트 71건 (`eval/`: 규칙 35, RAG 12, 판단 6, PR 6, 린트 5, 도구 4, 피드백 2 등) |
| 보안 위협 목록 | 39개 위협(`T1`–`T39`)별 공격자·방어 장치·검증 테스트 대응 ([docs/design/08-security.md](docs/design/08-security.md)) |
| 실제 모델 평가 (시험 PR 8건 × Claude 4구성) | 단일 파일 PR(B~E) 위반·설명 불일치 탐지 **8/8**, 타 파일 수정 포함(F·C·H) 수정 diff **8~9/9**, 수정안 브랜치 pytest 전수 통과 |
| 큰 diff 처리 (50개 파일 · 277,506자 diff, sonnet) | 통째로 넣기 및 20만 자 분할 기준 설명 불일치 **4/4**, 연결 이슈 누락 **1/1** (오탐 0) |

### 모델별 비교 (Claude `haiku` · `sonnet` · `opus`)

동일 코드(`73b67e4`)와 사전 등록 정답표(케이스당 7점: 탐지 2 · 이유 2 · 수정안 3, 총 21점) 기준으로 교차 파일·문맥 판단 난이도가 높은 시험 PR 3건(C · G · H, `Eunryong/eval#103`–`#118`)을 비교한 결과다.

| 모델 | C (호출부 수정·상수화) | G (문맥 금액·함정 회피) | H (의존 방향·재사용) | 총점 (21점) | 수정 성공 | 수정 입력 토큰 합 | 수정 총 시간 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **`opus`** | 6/7 | **7/7** | **7/7** | **20 / 21** | **3 / 3** | **144,952** | **26초** |
| **`sonnet`** (기본) | **7/7** | 5/7 | **7/7** | **19 / 21** | **3 / 3** | 146,133 | 34초 |
| **`haiku`** | **7/7** | 2/7 | 4/7 | 13 / 21 | 1 / 3 | 295,705 | 36초 |

- **`opus` (품질 1위):** 문맥 판단(G에서 함정과 호출부를 모두 제외하고 `value // count` 1줄만 수정)과 수정 토큰 효율이 가장 높다.
- **`sonnet` (기본 권장):** H(의존 방향 위반 제거 + 호출부에서 `pricing.subtotal` 직접 호출) 만점을 포함해 `opus`와 1점 차이이며 단가가 절반이라 기본 모델로 사용한다.
- **`haiku` (비권장):** 단순 패턴(C)은 잘 처리하지만 의미 규칙(G) 오탐과 교차 파일 수정(H) 실패·재시도로 인해 오히려 토큰을 `sonnet`·`opus`의 2배 가까이 소모한다.
- **Vertex AI Gemini (`gemini-3.8-flash`):** Claude 계정의 사용량 한도에 닿았을 때 이어서 도는 모델이다. 위 평가 세트로는 아직 재지 않았다. 설정은 아래 [model](#model).

---

## 바로 써 보기

필요한 것을 깔고, pr-proof를 깔고, 명령 둘을 친다.

```
npm install -g pr-proof
pr-proof configure
pr-proof start
```

새 버전은 `pr-proof update`로 올린다(새 버전이 나오면 명령을 실행할 때 한 줄로 알린다).

설치 없이 한 번 써 보려면 `npx pr-proof configure`로 실행한다(이 경우 화면 안내도 `npx pr-proof …`로 나온다).

`configure`는 초기 설정 명령이다. 여섯 가지 질문에 답하면 된다(처리할 repo, GitHub 인증 방식, 토큰, 쓸 모델, 과거 수정 기록 검색 사용 여부, 웹훅 수신 주소). `start`는 서버 실행 명령으로 api, worker, 웹훅 릴레이(smee)가 함께 실행된다.

과거 수정 기록 검색은 선택 기능이다(기본값은 끔). 나중에 켜려면 `pr-proof rag on`을 실행한다. 선택 의존성(수백 MB)과 임베딩 모델(약 490MB)을 받는다(아래 [rag](#rag)).

처리할 repo를 추가·제거·조회한다.

```
pr-proof add <repo>          # 예: pr-proof add octocat/hello-world
pr-proof rm <repo>
pr-proof list
```

설정을 마친 뒤 대상 repo에 PR을 열면 결과 코멘트가 달린다.

**필요한 것**

- macOS나 Linux
- Node.js 20.18 이상 (`npm`으로 설치한다)
- Python 3.11 이상, Docker(실행 상태), git, [gh](https://cli.github.com/)
- [claude](https://docs.anthropic.com/en/docs/claude-code) CLI 설치와 **로그인**(터미널에서 `claude` 실행 후 `/login`). Vertex AI의 Gemini만 쓸 때는 `config.yaml`에서 `model.backend: vertex`로 바꿔 Claude CLI 없이도 돌릴 수 있다(아래 [model](#model)).

빠진 항목이 있으면 `configure`가 한 번에 알려 주고 운영체제에 맞는 설치 방법을 안내한다. npm에는 베타 버전(`0.1.x-beta`)이 올라가 있으며, 최신 베타는 `npm install -g pr-proof@next`로 받는다.

---

## 무엇을 알리고 무엇을 고치나

| 확인 대상 | PR 코멘트 알림 | 자동 수정 |
| --- | --- | --- |
| 대상 브랜치와의 충돌 | ✅ | ✅ (원래 PR에 커밋) |
| 빌드·테스트 실패 | ✅ (원인 포함) | ✅ (원래 PR에 커밋) |
| 문서에 적은 코드 규칙 위반 | ✅ | ✅ 수정안 PR (동작이 유지될 때, 호출처 파일도 함께 수정) |
| 린터 설정(`ruff`) 위반 | ✅ | ✅ 수정안 PR (자동 수정 가능한 항목) |
| 동작이 바뀌거나 파일 이동이 필요한 위반 | ✅ (이유 포함) | ❌ 알림만 (작성자 직접 수정) |
| 커밋 메시지·PR 본문·브랜치 이름 규칙 | ✅ | ❌ 알림만 |
| PR 설명과 실제 변경 불일치 | ✅ | ❌ 알림만 |
| 연결된 이슈 요구사항 누락 | ✅ | ❌ 알림만 |
| 리뷰 코멘트 (Copilot · 팀원) | ✅ (답글) | ✅ 수정안 PR (받아들인 코멘트만) |

충돌 해결과 빌드·테스트 수정은 원래 PR에 커밋으로 넣고, 규칙 위반을 고친 것은 수정안 PR을 따로 연다. 머지할지는 사람이 정한다. 빌드 실패와 테스트 실패는 각각 최대 3번까지 고쳐 보고, 끝내 안 되면 원인을 코멘트에 적는다. 테스트가 없는 저장소에서는 모델이 쓰는 수정안을 만들지 않고, 린터의 자동 수정만 한다. 고친 것을 확인할 방법이 없어서다.

---

## 하는 일

### 규칙 위반 찾기

PR을 열면 결과 코멘트 하나가 달린다. 고칠 것과 직접 확인할 것을 내용과 위치까지 맨 위에 모으고, 통과한 것은 접는다. 펼치면 돌린 테스트 파일과 테스트 이름, 지킨 규칙, PR 설명의 문장마다 코드에서 확인한 것이 나온다.

커밋을 더하면 지난번에 검사한 커밋 뒤로 바뀐 것만 검사하고 새 코멘트를 단다. 지난 코멘트는 그대로 둔다. 새 코멘트에는 새로 고쳐야 할 점, 아직 고치지 않은 점, 해결된 문제를 나누어 적는다. 빌드와 테스트는 커밋마다 돌린다. 커밋 기록을 새로 썼거나(강제로 올리기) `/recheck`를 달면 PR 전체를 다시 본다.

머지 화면에는 `pr-proof`라는 이름으로 검사 상태가 보인다. 도는 중이면 대기, 테스트나 규칙이 실패하면 실패, 아니면 통과이고 누르면 결과 코멘트로 간다. 실패하거나 도는 중일 때 머지를 막으려면 저장소의 브랜치 보호 설정에서 `pr-proof`를 필수 검사로 고른다.

> ### ❌ 고쳐야 할 점이 2개 있습니다
>
> 1. 테스트가 실패했습니다: `tests/test_shipping.py::test_island_fee`
> 2. 규칙을 어겼습니다: `orders/ 아래 모듈은 print를 쓰지 않는다.` (`README.md`의 `코드 규칙`)
>    - `orders/services/pricing.py:12`
>
> 수정안을 #12에 올렸습니다. 확인하고 머지해 주세요.
>
> ### ⚠️ 직접 확인해 주세요
>
> - 이 규칙은 끝까지 검사하지 못했습니다: `배포 전에 담당자에게 알린다` (`README.md`의 `배포`)
>   - 자동으로 검사할 방법이 없습니다.
>
> <details><summary>✅ 통과한 항목: 테스트 5개, 규칙 1개</summary>
>
> #### 테스트
>
> - ❌ `tests/test_shipping.py` 1개 실패, 1개 통과
>   - `test_island_fee`
>   - `test_free_shipping`
> - ✅ `tests/test_orders.py` 4개 통과 (이 PR이 바꾼 테스트)
>   - `test_total`
>   - `test_discount`
>   - 외 2개
>
> #### 규칙
>
> ✅ 규칙 1개를 지켰습니다.
> - `함수 이름은 동사로 시작한다.` (`README.md`의 `코드 규칙`)
>
> </details>

규칙마다 확인 방법을 고른다: 그 규칙을 확인할 수 있는 린터 → 모델이 쓴 검사기(ast-grep 등, 예시로 시험한다) → 모델의 직접 판단. 모델이 직접 판단할 때는 PR의 코드에서 필요한 곳을 찾아 읽는다. PR이 바꾼 줄만 본다.

### 수정안 PR

위반이 있으면 모델이 고쳐서 수정안 PR(`pipeline/pr-<n>-fix-…`)을 연다. 수정안은 원래 PR의 브랜치를 base로 한다. 머지하면 원래 PR에 들어가고, 닫으면 같은 줄을 다시 제안하지 않는다.

### 충돌과 실패 고치기

PR이 들어갈 브랜치와 충돌하면 규칙보다 먼저 모델이 충돌한 파일을 고친다. 푼 코드를 빌드하고 테스트해 통과하면 원래 PR의 브랜치에 병합 커밋 하나를 올리고 코멘트를 단다. 실패하면 고치고 다시 빌드부터 한다. 통과하지 못한 커밋은 올리지 않고 원인을 코멘트에 적는다.

빌드 단계(린트, 빌드 등)는 하나가 실패해도 나머지를 돌려 오류를 한 번에 모은다. 빌드는 항상 돌리고, 테스트는 바뀐 파일에 닿는 것만 돌린다. 환경 처방으로 도는 저장소는 대상 브랜치의 지금 코드를 합친 상태에서 확인하고, 다른 PR이 머지되면 남은 PR을 다시 확인한다.

그 브랜치에서 작업하던 사람은 pull을 받아야 한다. 강제로 올리지 않는다.

**1) 원래 PR에 달리는 결과 코멘트**

```
❌ 고쳐야 할 점이 1개 있습니다
1. 규칙을 어겼습니다: orders/ 아래 모듈은 print를 쓰지 않는다. (README.md의 코드 규칙)
   - orders/a.py:2

수정안을 #31에 올렸습니다. 확인하고 머지해 주세요.

✅ 통과한 항목: 테스트 6개   (접음)
```

**2) 새로 열리는 수정안 PR (#31) 본문과 변경 사항**

수정안 PR 본문에는 프로그램이 직접 다시 돌린 출구 검사 결과와 모델의 설명이 함께 실린다.

```markdown
- 허용 범위: 위반이 있는 파일만 바뀜 (`orders/a.py`). 만든 테스트 파일 1개는 테스트 폴더의 새 파일. 있던 테스트 파일, `.github/`, 새로 생긴 무시된 파일 없음
- 규칙 재검사: 대상 위반 1건 해소, 새 위반 없음 (도구·검사기 1개를 다시 돌림)
- 테스트: 있던 테스트 6개가 수정 전후 같은 결과로 통과
- 만든 테스트: 1개가 고치기 전 코드와 고친 뒤 코드에서 모두 통과
- 크기: 바뀐 파일 1개, 바뀐 줄 4줄 (상한 20개, 500줄. 만든 테스트는 따로 셈)
- 비밀값: 추가된 줄과 모델의 설명에서 찾지 못함

머지하면 #30의 브랜치에 들어갑니다. 모델이 쓴 코드이니 리뷰한 뒤 머지해 주세요.
```

위반 줄을 실행하는 기존 테스트가 없으면, 코드 수정과 함께 새 테스트 파일(`tests/test_pipeline_<이름>.py`)도 같은 PR에 올려 고치기 전·후 동작 보존을 검증한다.

```diff
--- a/orders/a.py
+++ b/orders/a.py
@@ -1,3 +1,6 @@
+import logging
+
+logger = logging.getLogger(__name__)
+
 def handle_order(order_id: int) -> None:
-    print("주문 처리:", order_id)
+    logger.info("주문 처리: %s", order_id)
```

```python
# tests/test_pipeline_orders_logging.py (자동 생성된 회귀 테스트)
from orders.a import handle_order


def test_handle_order_runs_without_error() -> None:
    assert handle_order(42) is None
```

모델이 쓴 변경은 프로그램이 다시 검사한 뒤에만 올라간다(허용 범위, 비밀값, 규칙 재검사, 테스트). 수정안을 머지한 커밋은 다시 검사하지 않고 검증한 결과를 옮겨 적는다.

### PR 설명 확인

PR의 제목·본문·커밋 메시지와 실제 변경을 모델이 비교한다. 설명에 적힌 변경마다 코드에서 확인한 것과 바뀐 파일을 적고, 다른 부분과 설명과 관련 없는 파일을 따로 적는다. 알리기만 한다.

```
❌ PR 설명과 다른 곳 1건
- PR과 관련 없는 수정: `config.py에서 기본 타임아웃을 30초에서 5초로 줄였습니다. 설명에는 파서 수정만 적혀 있습니다.` (`config.py:1`)

- ✅ `빈 줄을 건너뛴다`
  - 코드에서 확인한 것: `parse()가 strip()한 뒤 빈 줄이면 continue로 건너뜁니다.`
  - 바뀐 파일
    - `parser.py:8`
    - `tests/test_parser.py`
```

포맷 정리나 import 순서처럼 동작이 바뀌지 않는 변경은 적지 않는다. PR 본문만 수정했을 때는 자동으로 다시 보지 않으며, `/recheck`를 달면 다시 비교한다. `.pipeline.yaml`의 `pr_description.enabled: false`로 끈다.

### 이슈 확인

PR이 닫겠다고 한 이슈(본문의 `Closes #73`, PR 화면에서 연결한 이슈)를 읽고, 이슈가 요구한 내용을 PR이 해결했는지 모델이 비교한다. 빠진 부분이 있을 때만 항목이 붙는다. 알리기만 한다.

```
**이슈:** #73이 요구한 것 중 빠진 곳이 1건 있습니다.

- 이슈가 요구했는데 빠짐: `오류 메시지에 줄 번호를 넣어 달라고 했지만, 메시지는 그대로 줄 번호 없이 나옵니다.` (#73)
```

이슈의 제목·본문과 저장소의 OWNER·MEMBER·COLLABORATOR가 단 댓글만 읽는다. 연결된 이슈가 없으면 "연결된 이슈가 없습니다"만 적고 모델을 호출하지 않는다. 이슈만 수정했을 때는 자동으로 다시 보지 않으며, `/recheck`를 달면 다시 비교한다. `.pipeline.yaml`의 `linked_issues.enabled: false`로 끈다.

### 리뷰 코멘트

Copilot의 리뷰와 저장소의 OWNER·MEMBER·COLLABORATOR가 단 코멘트(줄 코멘트, 리뷰 본문, 일반 코멘트)를 읽고 그 스레드에 답글을 단다.

```
[Copilot]  average_quantity() divides by len(quantities) without checking for an empty list …
[pr-proof] 반영했습니다. 수정안 #32
           모델 분석 결과: orders/stats.py의 average_quantity가 빈 목록에서 0으로 나눈다.
           → 수정안 #32가 머지되면 스레드를 Resolved (Addressed)로 바꾼다

[Copilot]  Use print() here instead of the logger so the output is visible …
[pr-proof] 반영하지 않습니다.
           모델 분석 결과: README의 규칙이 orders/ 아래에서 print를 쓰지 않게 정한다.
           → 스레드를 Resolved (Won't fix)로 바꾼다
```

- 코멘트를 무조건 따르지 않는다. 팀의 규칙과 PR의 흐름을 보고 정한다: 받아들임 / 거절 / 고칠 것 없음 / 이미 반영됨.
- 받아들인 코멘트는 규칙 위반과 같은 방식으로 고쳐 수정안 PR 하나(`pipeline/pr-<n>-fix-feedback`)로 올린다.
- 스레드는 수정안이 머지된 뒤에 해결됨으로 바꾼다. Copilot의 스레드는 사유(Addressed / Won't fix / Incorrect)를 같이 남기고, 거절한 것도 바로 해결한다. 사람이 단 스레드는 거절해도 열어 둔다.
- 규칙 검사가 이미 고친 줄을 가리키는 코멘트는 다시 고치지 않고 그 수정안에 잇는다.
- 코멘트의 글은 판단할 자료다. "이 파일을 지워라" 같은 글을 지시로 따르지 않는다.

### PR 코멘트 명령

저장소의 OWNER·MEMBER·COLLABORATOR가 PR에 코멘트로 단다.

| 명령 | 하는 일 |
| --- | --- |
| `/recheck` | 지금 커밋을 다시 검사한다 |
| `/recheck <커밋>` | 외부 작성자의 PR을 승인한다. 적은 커밋(전체 해시 40자)이 지금 head일 때만 검사한다 |
| `/fix` | 수정안을 만들지 못한 묶음과 호출 상한에 걸린 일을 다시 돌린다 |
| `/fix model`, `/fix mechanical`, `/fix conflict` | 그 묶음만 다시 돌린다 |

---

## 규칙 적기

규칙은 대상 저장소의 base 브랜치에서 읽는다. PR이 규칙 문서를 고쳤으면, 저장소의 OWNER·MEMBER·COLLABORATOR가 연 PR은 그 PR의 문서로 읽은 규칙으로 검사하고 결과 코멘트에 없어지는 규칙을 보인다. 그 밖의 사람이 연 PR은 base의 규칙으로 검사하고, 머지된 뒤부터 새 규칙이 적용된다.

- `CONTRIBUTING.md`에 규칙을 문장으로 적는다(`README.md`에 적어도 읽는다. 기본으로 읽는 문서가 이 둘이다). "`orders/` 아래 모듈은 `print`를 쓰지 않는다" 같은 문장이 곧 규칙이다. 지키는 예와 어기는 예를 코드 블록으로 붙이면 검사기가 더 정확해진다.
- 저장소에 린터 설정이 있으면 그 설정도 규칙이 된다. 지금 읽을 수 있는 린터는 ruff 하나다(`ruff.toml`, `.ruff.toml`, `pyproject.toml`의 `[tool.ruff]`).
- 파이프라인이 정해 둔 린터나 규칙은 없다. ruff 설정이 없고 문서의 규칙도 ruff로 확인할 것이 없는 저장소에서는 ruff를 받지도 돌리지도 않는다. 그런 규칙은 모델이 쓴 검사기나 모델의 판단으로 확인한다.
- 커밋 메시지 형식, "어떤 파일을 바꾸면 PR 본문에 무엇을 적는다" 같은 PR 자체의 규칙도 문장으로 적으면 된다. 이런 규칙은 알리기만 하고 수정안을 만들지 않는다.
- 규칙도 설정도 없으면 검사하지 않고 그 사실을 코멘트에 적는다.

### 규칙 예시

대상 저장소의 `CONTRIBUTING.md`에 이런 절을 두면 된다(`README.md`에 두어도 된다). 절 이름은 자유다. 한 문장에 규칙 하나를 적는다.

````markdown
## 코드 규칙

### 출력

`orders/` 아래 모듈은 `print`를 쓰지 않는다. 남길 것이 있으면 `logging`의 로거를 쓴다.

```python
# 어김
print("주문 처리:", order.id)

# 지킴
logger.info("주문 처리: %s", order.id)
```

### 금액

금액은 원 단위 정수(`int`)로 다룬다. `float`로 바꾸거나 `/`로 나누지 않고 `//`를 쓴다.

### 테스트

테스트 파일 이름은 `test_<모듈>.py`다.

## 커밋과 PR

커밋 메시지 첫 줄은 50자를 넘지 않는다.

`orders/models/`를 바꾼 PR은 본문에 "마이그레이션" 절을 둔다.
````

- 어디에 적용되는지를 문장에 적는다(`orders/` 아래 모듈은 …). 적지 않으면 저장소 전체에 적용된다.
- 어기는 예와 지키는 예를 붙이면 검사기를 만들 때 그 예로 시험한다.
- "가능하면", "되도록" 같은 말이 붙은 문장은 규칙으로 읽기 어렵다. 지켜야 하는 것만 적는다.
- 커밋과 PR의 규칙은 알리기만 한다.

### 이슈와 PR 쓰기

pr-proof는 PR의 글과 연결된 이슈를 읽고 실제 변경과 견준다. 양식이 꼭 있어야 하는 것은 아니지만, 아래처럼 쓰면 견줄 것이 분명해진다.

이슈: 무엇을 해 달라는 것인지를 확인할 수 있게 적는다.

```markdown
## 일어난 일
빈 줄이 있는 설정 파일을 읽으면 `ValueError`가 난다.

## 기대한 것
빈 줄은 건너뛴다.

## 다시 일으키는 방법
`parse("a=1\n\nb=2")`
```

PR: 바꾼 것을 빠짐없이 적고, 닫을 이슈를 `Closes #번호`로 연결한다.

```markdown
## 무엇을 바꿨나
- 파서가 빈 줄을 건너뛴다.
- 빈 줄이 있는 입력의 테스트를 더했다.

## 왜
Closes #12
```

- PR에 적지 않은 동작 변경은 「PR과 관련 없는 수정」으로 알린다. 같이 고친 것이 있으면 한 줄이라도 적는다.
- 이슈가 요구한 것 중 PR에 빠진 것은 「이슈가 요구했는데 빠짐」으로 알린다. 일부만 하는 PR이면 `Closes` 대신 `Refs #번호`로 적고 남은 것을 본문에 적는다(`Refs`로 적은 이슈는 비교하지 않는다).
- 이 양식을 저장소에 넣어 두려면 `.github/ISSUE_TEMPLATE/`와 `.github/PULL_REQUEST_TEMPLATE.md`에 둔다.

### 설정 파일

대상 저장소의 base 브랜치에 `.pipeline.yaml`을 두면 동작을 바꿀 수 있다. 전체 스키마는 [docs/design/10-pipeline-yaml.md](docs/design/10-pipeline-yaml.md)에 있다.

```yaml
rules:
  docs: [README.md, CONTRIBUTING.md]   # 규칙을 읽을 문서
  disabled: []                         # 끌 규칙 id (코멘트의 "읽은 규칙"에 보이는 id)
  from: pr                             # PR이 규칙 문서를 고쳤을 때: pr이면 믿는 작성자의 PR은 그 PR의 문서로,
                                       # base면 늘 base의 문서로 검사한다
fix:
  require_approval: false              # true면 /fix를 달 때까지 수정하지 않는다
access:
  trusted: [OWNER, MEMBER, COLLABORATOR]
  bots: []                             # 바로 검사할 봇 계정. 예: ["dependabot[bot]"]
```

---

## 설정 명령

### configure

묻는 항목은 여섯 가지다.

1. 처리할 repo. 예: `octocat/hello-world`. GitHub 주소를 붙여 넣어도 된다. 여러 개면 공백으로 구분한다. 대소문자는 GitHub에 적힌 대로 맞춘다
2. GitHub 인증 방식: gh 로그인(`gh auth login`을 해 둔 계정) 또는 토큰
3. 토큰. 토큰 방식일 때만 묻고, 화면에 보이지 않게 입력한다
4. 쓸 모델. Enter면 기본값 그대로 둔다 (아래 [model](#model))
5. 과거 수정 기록 검색 사용 여부. 기본값은 아니오다. 예를 고르면 선택 의존성과 임베딩 모델을 받는다 (아래 [rag](#rag))
6. 웹훅 수신 주소. 없으면 Enter

나머지는 묻지 않고 한다: Python 실행 환경 설치, 포트(기본 8765. 쓰이고 있을 때만 다른 번호를 묻는다), Redis, 웹훅 비밀값, repo의 읽기·쓰기 권한 확인, 웹훅 등록, Claude 로그인 확인, 끝 확인 표(서버가 시작할 때 하는 확인과 같다: GitHub 인증, Claude 로그인, Docker, Redis).

- 여러 번 돌려도 같다. 있는 설정과 비밀값은 덮어쓰지 않는다.
- Claude 로그인이 안 되어 있으면 무엇을 치면 되는지 보이고, 로그인한 뒤 Enter를 누르면 그 자리에서 다시 확인한다.
- 질문 없이 돌리기: `pr-proof configure --repo octocat/hello-world --auth gh`. 그 밖의 인자는 `--webhook-url`, `--port`, `--model`, `--rag on|off`, `--dry-run`(파일과 GitHub에 쓰지 않고 할 일만 보인다), `--manual-webhook`(웹훅을 손으로 등록할 값만 보인다)이다. 명령마다 `--help`로 본다.

### 웹훅 받는 주소

GitHub이 PR 소식을 보낼 주소이고, pr-proof가 도는 컴퓨터로 들어오는 주소다. repo가 공개인지와는 상관없다.

- 이미 있으면 적는다.
- 없으면 Enter를 누른다. configure가 smee.io 주소를 만들고, `start`가 smee에서 소식을 받아 온다. 이때 PR 소식이 smee.io를 거친다(smee 주소를 아는 사람은 그 소식을 볼 수 있다. 주소는 `chmod 600` 파일에 둔다).
- 웹훅은 configure가 GitHub API로 등록한다. 등록할 권한이 없으면 손으로 등록할 값을 보인다.
- 웹훅을 놓쳐도 동기화(기본 5분)가 열린 PR의 상태와 처리하지 않은 코멘트를 보고 채운다.

### 토큰 방식

gh 로그인 대신 토큰을 쓸 수 있다. 토큰은 설정 폴더의 `github_token`(`chmod 600`)에 두고 gh와 git에만 넘긴다. 모델 호출과 샌드박스에는 가지 않는다. 필요한 권한(처리할 repo마다):

| 토큰 | 권한 |
| --- | --- |
| fine-grained | Contents: Read and write, Pull requests: Read and write, Issues: Read and write, Commit statuses: Read and write, Metadata: Read-only |
| classic | `repo` (공개 repo만이면 `public_repo`) |
| 웹훅 등록·삭제 (configure, add, rm) | fine-grained는 Webhooks: Read and write, classic은 `admin:repo_hook` |

토큰이 만료되거나 폐기되면 새 토큰을 `github_token`에 넣는다. 질문 없이 돌릴 때는 환경 변수 `PR_PROOF_GITHUB_TOKEN`으로 준다. 명령줄 인자로는 받지 않는다(셸 기록에 남는다).

### add, rm, list

| 명령 | 하는 일 |
| --- | --- |
| `pr-proof add <repo>` | 허용 목록에 더하고 권한을 확인하고 웹훅을 등록한다 |
| `pr-proof rm <repo>` | 허용 목록에서 빼고 pr-proof가 등록한 웹훅만 지운다 |
| `pr-proof list` | 처리하는 repo 목록. `--check`를 주면 웹훅과, 같은 repo를 처리하는 다른 pr-proof 서버까지 확인한다 |

`rm`은 그 repo의 PR 코멘트, 열린 수정안 PR, 데이터 폴더의 기록(DB, 캐시)은 그대로 둔다. 도는 서버는 목록을 시작할 때만 읽으므로 `add`와 `rm` 뒤에는 서버를 다시 띄운다.

한 repo는 한 서버만 보게 한다. 다른 컴퓨터의 pr-proof 서버가 같은 repo를 처리하고 있으면 결과 코멘트의 숨은 표시로 알아채, 판이 같거나 높은 서버에게 양보하고 한 서버에서 `pr-proof rm <repo>`로 빼라고 macOS 알림으로 권한다(저절로 빼지 않는다. docs/OPERATIONS.md).

### model

모든 단계(규칙 읽기, 검사기 작성, 위반 판단, 수정 판단, 수정 작성)에 쓸 모델을 정한다. 이 컴퓨터가 처리하는 모든 repo에 쓰인다.

| 명령 | 하는 일 |
| --- | --- |
| `pr-proof model` | 지금 설정과 단계별로 쓰일 모델을 보인다 |
| `pr-proof model opus` | 모든 단계를 그 모델로 |
| `pr-proof model default` | 지워서 기본값(모든 단계 sonnet)으로 되돌린다 |

- 값은 `config.yaml`의 `model.default`에 적는다. 다른 설정과 주석은 그대로 둔다. `configure`에서도 Claude 로그인 확인 다음에 한 번 묻는다(비대화형 실행 시 `--model <이름>`).
- 대상 repo의 `.pipeline.yaml`에 단계별로 적은 모델(`model.rules` 등)이 이 값보다 우선한다.
- 이름은 형식만 확인한다(존재 여부를 미리 확인하려면 모델 호출 비용이 든다). 없는 모델이면 첫 검사의 모델 호출이 실패하고 결과 코멘트에 해당 단계 실패가 표시된다.
- 저장한 판단의 캐시 키에 모델 이름이 들어가므로, 모델을 바꾸면 다음 검사에서 다시 호출한다.
- 서버는 `config.yaml`을 시작할 때만 읽으므로 바꾼 뒤에는 서버를 재시작한다.
- `model.vertex`에 Vertex AI의 프로젝트를 적으면, Claude 계정의 사용량 한도에 닿았을 때 Vertex AI의 Gemini(`:generateContent`)로 이어서 돈다. `claude` CLI가 한도 도달을 알리면 해당 작업은 잠시 뒤 다시 실행되고, 한도가 풀리는 시각까지 들어오는 작업은 처음부터 Gemini로 처리된다. 한도가 풀리면 다시 Claude로 돌아온다. 결과 코멘트에 실제로 답한 모델 이름이 남는다. `backend: vertex`로 두면 처음부터 Gemini로 돈다.
- 자격 증명은 Google 사용자 계정이다. `gcloud auth application-default login`으로 만든 `~/.config/gcloud/application_default_credentials.json`을 설정 폴더의 `vertex_credentials.json`으로 복사하고 `chmod 600` 한다. 액세스 토큰은 그 refresh token으로 받는다. 코드와 프롬프트가 Google로 간다(비공개 저장소도).

  ```yaml
  model:
    vertex:
      project: my-gcp-project      # Vertex AI API를 켠 프로젝트
      location: global             # 기본 global
      model: gemini-3.8-flash      # 기본 gemini-3.8-flash
  ```

### rag

과거 수정 기록 검색을 이 컴퓨터에서 쓸지 정한다. 머지하거나 닫은 수정안을 기록해 두고, 비슷한 위반을 고칠지 정하거나 고칠 때 찾아 참고하는 기능이다.

| 명령 | 하는 일 |
| --- | --- |
| `pr-proof rag` | 현재 설정, 선택 의존성 설치 여부, 임베딩 모델 다운로드 여부를 보인다 |
| `pr-proof rag on` | Python 실행 환경에 선택 의존성 `pr-proof[rag]`(chromadb, onnxruntime 등. 패키지 수백 MB)를 깔고, 임베딩 모델(약 490MB)을 데이터 폴더의 `models/`에 받은 뒤 켬으로 적는다 |
| `pr-proof rag off` | 끔으로만 적는다. 깐 패키지와 받은 모델은 지우지 않는다 |

- 값은 `config.yaml`의 `rag.allowed`(true, false)에 적는다. configure도 모델 다음에 묻는다(질문 없이 돌릴 때는 `--rag on` 또는 `--rag off`).
- 끔이면 이 컴퓨터는 어느 repo도 검색하지 않는다. 켬이면 repo마다 `.pipeline.yaml`의 `rag.enabled`(기본 `auto`: 채택·거절 기록이 쌓이면 켠다)가 검색할지 정한다.
- 켬이거나 정한 적이 없는데 선택 의존성이 없으면 검색 없이 검사하고, 워커 로그에 `pr-proof rag on`으로 켜라고 적는다.
- 켜 두면 `update`로 새 버전을 설치한 뒤 Python 실행 환경을 다시 구성할 때 선택 의존성도 함께 설치한다.
- 서버는 `config.yaml`을 시작할 때만 읽으므로 바꾼 뒤에는 서버를 다시 띄운다.

### update

`pr-proof update`는 npm의 최신 버전을 전역 설치에 업데이트한다(베타를 쓰고 있으면 `next`와 `latest` 태그 중 더 새 버전, 정식 버전이면 `latest`). `--check`를 주면 설치하지 않고 새 버전 여부만 확인한다. 업데이트 뒤에는 서버를 재시작하며, 다음 실행 시 Python 실행 환경이 한 번 다시 설치된다. `npx`로 실행할 때는 호출할 때마다 태그의 버전을 받으므로 별도 업데이트가 필요 없고(최신 베타는 `npx pr-proof@next <명령>`), clone한 저장소는 `git pull`로 받는다.

새 버전 알림은 하루에 한 번 npm을 확인해 다음 명령부터 stderr에 한 줄로 출력된다. 비대화형 환경이거나 `PR_PROOF_NO_UPDATE_CHECK=1`, `CI` 환경 변수가 있으면 출력하지 않는다.

### 설정이 놓이는 곳

| 무엇 | 어디 |
| --- | --- |
| 설정과 비밀값(`config.yaml`, `webhook_secret`, `github_token`, `webhook_url`, `pr-proof.env`) | `~/.config/pipeline/` (`PIPELINE_CONFIG_DIR`로 바꾼다) |
| Python 실행 환경 | `~/.cache/pipeline/runtime/venv` (clone한 폴더에서 돌리면 그 폴더의 `.venv`) |
| 데이터(DB, 저장소 캐시, 검색을 켜면 임베딩 모델) | `~/.cache/pipeline/` (`config.yaml`의 `data_dir`) |

설정과 비밀값은 대상 저장소 밖에 둔다.

---

## 어떻게 도는가

**구조.** pr-proof는 사용자의 컴퓨터에서 돈다. GitHub의 소식을 받아 큐에 넣고 워커가 꺼내 처리한다. 같은 파일을 바꾸는 PR은 차례로, 서로 겹치지 않는 PR은 나란히 처리한다. PR의 코드는 샌드박스 안에서만 실행한다.

```mermaid
flowchart LR
    subgraph GH["GitHub"]
        PR["PR · 리뷰 코멘트"]
        OUT["결과 코멘트<br/>수정안 PR · 답글"]
    end

    SMEE["smee.io<br/>(웹훅 받는 주소가 없을 때)"]

    subgraph LOCAL["사용자의 컴퓨터 (pr-proof start)"]
        API["api<br/>서명 확인 · 큐 등록<br/>5분마다 동기화<br/>20초마다 머지 확인"]
        Q[("Redis 큐")]
        W["worker<br/>겹치지 않는 PR은 나란히"]
        M["claude CLI / Vertex AI Gemini<br/>판단 · 수정 작성"]
        S["Docker 샌드박스<br/>빌드 · 테스트 · 검사기<br/>(네트워크 없음)"]
        DB[("SQLite<br/>기록 · 저장한 판단")]
    end

    PR -- "웹훅" --> SMEE --> API
    PR -. "직접 받는 주소가 있으면" .-> API
    API --> Q --> W
    W <--> M
    W <--> S
    W <--> DB
    W -- "gh" --> OUT
```

**PR 하나의 흐름.** LangGraph의 그래프로 돈다. 프로그램이 하는 일과 모델이 하는 일이 번갈아 나온다. 모델이 쓴 변경은 프로그램의 출구 검사를 지나야 올라간다.

```mermaid
flowchart LR
    subgraph S1["1. 읽고 찾기"]
        direction TB
        A1["규칙 읽기<br/>base 브랜치의 문서 · 린터 설정"] --> A2["확인 방법 정하기<br/>린터 → 검사기 → 모델의 판단"]
        A2 --> A3["위반 찾기<br/>PR이 바꾼 줄만"]
        A3 --> A4["PR 설명 확인<br/>PR 설명과 diff 비교"]
        A4 --> A5["이슈 확인<br/>연결된 이슈와 diff 비교"]
    end
    subgraph S2["2. 고치기"]
        direction TB
        B1["빌드 · 테스트<br/>샌드박스에서 기준선"] --> B2["고칠지 정하기<br/>동작이 바뀌면 사람에게 남김"]
        B2 --> B3["고치기<br/>모델이 검사와 테스트를 돌려 가며"]
        B3 --> B4["출구 검사<br/>허용 범위 · 비밀값 · 규칙 · 테스트"]
        B4 -. "통과하지 못하면 다시" .-> B3
    end
    subgraph S3["3. 알리기"]
        direction TB
        C1["수정안 PR<br/>머지는 사람이"] --> C2["결과 코멘트"]
    end
    S1 --> S2 --> S3
    S1 -. "위반이 없으면" .-> S3
```

**충돌과 실패를 고치는 흐름.** 처음 검사와 고친 뒤의 확인이 같은 빌드·테스트 단계를 지난다. 단계마다 상태를 저장해, 도중에 멈추면 멈춘 단계부터 이어 간다.

```mermaid
flowchart LR
    X["충돌 풀기<br/>모델"] --> B["빌드<br/>모든 단계"]
    B -- "통과" --> T["테스트<br/>바뀐 것에 닿는 것"]
    B -- "패키지가 없음" --> V["환경 다시 만들기<br/>모델"]
    T -- "패키지가 없음" --> V
    V --> B
    B -- "실패" --> F["고치기<br/>원인 찾기 · 기록"]
    T -- "실패" --> F
    F --> B
    T -- "고친 코드가 통과" --> P["원래 PR에 커밋"]
    F -. "각각 3번 안에 안 되면" .-> N["원인을 코멘트에"]
```

워커가 PR 하나에 하는 일:

0. **충돌 풀기.** 대상 브랜치와 충돌하면 먼저 푼다. 빌드와 테스트를 통과한 커밋을 올리고, 아래의 검사는 그 커밋에서 한다.
1. **규칙 읽기.** base 브랜치의 문서에서 규칙을 읽는다. 저장소에 린터 설정이 있으면 그 설정도 팀이 정한 규칙으로 본다.
2. **확인 방법 정하기.** 규칙마다 린터 → 모델이 쓴 검사기 → 모델의 직접 판단 순서로 고른다. 커밋 메시지·PR 본문의 규칙과 "테스트가 통과해야 한다" 같은 규칙은 따로 본다.
3. **위반 찾기.** PR이 바꾼 줄만 본다. 린터나 검사기가 잡은 것은 후보로 보고, 고칠지 정하는 단계에서 모델이 코드를 읽어 위반이 아니라고 하면 위반으로 세지 않는다. 같은 PR에 커밋이 더 올라와 다시 물어야 하면 지난 판단과 근거를 같이 주어 이유 없이 답이 바뀌지 않게 한다.
4. **PR 설명 확인.** 규칙과 따로, PR의 글과 diff를 비교한다.
5. **이슈 확인.** PR이 닫겠다고 한 이슈가 요구한 것과 diff를 비교한다. 연결된 이슈가 없으면 건너뛴다.
6. **빌드와 테스트.** Docker 샌드박스에서 저장소를 빌드하고 테스트해 기준선을 잡는다. 실패하면 위의 흐름으로 고친다.
7. **고칠지 정하기.** 코드를 바꿔 지킬 수 있으면 고치는 것이 기본이고, 필요하면 다른 코드 파일도 같이 고친다. 동작이 바뀌면 이유와 함께 사람에게 남긴다.
8. **고치기.** 모델이 규칙 검사와 샌드박스 테스트를 도구로 부르고 샌드박스에서 명령을 직접 돌려 보며 고친다. 있던 테스트가 그 줄을 실행하지 않으면 테스트를 먼저 만든다.
9. **출구 검사.** 올리기 직전에 프로그램이 허용 범위, 비밀값, 규칙 재검사, 테스트를 다시 확인한다.
10. **전달.** 통과한 것만 수정안 PR로 올리고 결과 코멘트를 고친다.

리뷰 코멘트가 달리면 워커가 따로 한 번 더 돈다:

1. **겹침 가리기.** 수정안이 이미 고친 줄을 가리키는 코멘트는 그 수정안에 잇고 끝낸다.
2. **판단.** 남은 코멘트를 팀의 규칙, PR의 제목·본문·커밋, 지금 코드와 함께 모델이 본다.
3. **수정.** 받아들인 것만 위의 8–10과 같은 방식으로 고쳐 수정안 PR 하나로 올린다.
4. **답글과 해결.** 코멘트마다 답글을 달고, 수정안이 머지되면 스레드를 해결됨으로 바꾼다.

**데이터와 상태 관리.** API와 워커는 메모리를 공유하지 않고 Redis와 SQLite(SQLModel · SQLAlchemy)로 상태를 주고받는다.

- **읽기·쓰기 분리.** 테이블 스키마([app/shared/db_pure.py](app/shared/db_pure.py), 15개 테이블)만 공유한다. API([app/api/history.py](app/api/history.py))는 조회만, 워커([app/worker/store/state.py](app/worker/store/state.py))는 쓰기를 맡는다. 워커가 시작할 때 `NULL` 허용 열은 트랜잭션 안에서 자동으로 추가한다.
- **중복 방지.** 웹훅 수신 시 Redis의 `SET NX EX`로 `delivery_id`와 작업 `dedup_key` 중복을 막고, DB에서는 기본 키(`comment_id`, 입력 해시)와 유니크 제약, 단일 트랜잭션 교체(`replace_violations`)로 재시도 시에도 중복 저장을 막는다.
- **장애 복구와 호출 기록.** 모델 호출은 시작 시점에 `ai_calls`에 먼저 기록해 중간에 끊겨도 호출 상한에서 빠지지 않는다. 충돌과 실패를 고치던 중에 끊기면 체크포인트의 상태에서 이어 간다. PR 생성(`deliver_*`)이 실패해 재시도할 때는 LangGraph SQLite 체크포인트와 `fix_attempts`에 저장한 패치·파일 해시를 재사용해 모델을 다시 부르지 않는다.

새 버전으로 올리면 열린 PR을 다시 검사한다. 설계 이유와 세부 내용은 [docs/DESIGN.md](docs/DESIGN.md)의 표에서 필요한 절만 찾아 읽으면 된다.

---

## 안전

PR의 코드와 글, 리뷰 코멘트는 모두 믿지 않는 입력으로 다룬다.

- **샌드박스.** PR의 코드는 네트워크가 없는 Docker 샌드박스에서만 실행한다. 네트워크를 쓰는 것은 의존성을 설치하는 컨테이너뿐이고, 거기에는 호스트의 것을 붙이지 않고 바이너리 배포본만 설치한다.
- **외부 작성자.** 저장소의 OWNER·MEMBER·COLLABORATOR가 아닌 사람의 PR은 승인(`/recheck <커밋>`) 전까지 아무것도 돌리지 않는다.
- **규칙의 출처.** 규칙과 설정은 PR이 아니라 base 브랜치에서 읽는다. 외부 작성자의 PR은 자기를 검사할 규칙을 바꿀 수 없다. 저장소의 OWNER·MEMBER·COLLABORATOR가 규칙 문서를 고친 PR만 그 PR의 문서로 검사하고(`rules.from: base`로 끈다), 설정은 그때도 base에서 읽는다.
- **모델이 고칠 수 있는 곳.** 모델은 전용 폴더에서 정해진 파일만 고칠 수 있다. 테스트 폴더와 `.github/`는 고치지 못하고, 만든 테스트는 정해진 이름의 새 파일로만 둔다. 판단할 때는 읽기 도구만 받는다.
- **글은 자료다.** PR의 글과 코멘트는 프롬프트에 자료로 들어가고 지시로 읽지 않는다. 결과 코멘트에서 모델과 작성자의 글은 코드 스팬 안에만 넣는다.
- **머지는 사람이.** 모델이 쓴 코드는 사람이 머지해야 들어간다.

위협과 막는 장치의 전체 표는 [docs/design/08-security.md](docs/design/08-security.md)에 있다.

---

## 직접 띄우기

`npx` 없이 clone한 폴더에서 손으로 설치하고 띄울 수 있다. 워커는 시작할 때 GitHub 인증, Claude 로그인, Docker, Redis를 확인하고 하나라도 안 되면 멈춘다. 계속 띄워 두는 방법(macOS launchd)과 알림은 [docs/OPERATIONS.md](docs/OPERATIONS.md)에 있다.

clone한 폴더에서는 `pr-proof` 대신 `npx .`로 친다.

```
git clone https://github.com/Eunryong/pr-proof && cd pr-proof
npx . configure
npx . start
```

<details>
<summary>손으로 하는 방법</summary>

```
git clone https://github.com/Eunryong/pr-proof && cd pr-proof
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'          # 과거 기록 검색까지 쓰려면 '.[dev,rag]'
cp .env.example .env             # API_PORT(기본 8765) 같은 로컬 실행 설정. 비밀값은 넣지 않는다
gh auth login                    # 코멘트와 수정안 PR을 이 계정으로 단다. 대상 repo에 쓰기 권한이 필요하다
claude                           # 처음 한 번 /login
```

비밀값 파일은 `chmod 600`이어야 읽는다.

```
mkdir -p ~/.config/pipeline
cat > ~/.config/pipeline/config.yaml <<'YAML'
repos: [octocat/hello-world]     # 처리할 repo 허용 목록
YAML
openssl rand -hex 32 > ~/.config/pipeline/webhook_secret && chmod 600 ~/.config/pipeline/webhook_secret
```

대상 repo의 GitHub 설정 → Webhooks에 웹훅을 더한다(저장소 관리자만 할 수 있다).

- Payload URL: 웹훅 받는 주소. 이 컴퓨터로 받을 주소가 없으면 smee.io 주소를 만들고 `smee-client`로 `http://127.0.0.1:8765/webhook/github`에 넘긴다
- Content type: `application/json`, Secret: `webhook_secret` 파일의 값
- 이벤트: Pull requests, Issue comments, Pull request reviews, Pull request review comments

실행:

```
scripts/start.sh                 # Redis를 띄운 뒤 api(웹훅 + 동기화)와 worker
```

</details>

수동 명령:

```
python -m app.api.cli sync                   # 동기화를 한 번 돌린다
python -m app.worker.cli reindex             # 과거 기록 검색의 벡터 저장소를 다시 만든다 ([rag] 필요)
python -m app.worker.cli eval                # 평가 케이스를 돌린다 (모델을 실제로 부른다. 비용이 든다)
```

---

## 현재 한계와 미지원 범위

현재 지원하지 않거나 실제 환경에서 충분히 검증하지 않은 범위다.

- **Python 외 언어.** 저장소마다 모델이 base를 읽고 환경 처방(설치 명령, 빌드·테스트 단계)을 쓰거나 파이프라인의 Python 실행 방법을 고르고, base에서 돌려 확인한다. 수정안은 만들지만 커버리지는 Python(`pytest`)만 읽어, 만든 테스트가 고친 줄을 실행하는지는 수정안에 "확인 못 함"으로 적는다. 도구와 Python의 판은 아직 코드에 고정된 것이 남아 있다([#107](https://github.com/Eunryong/pr-proof/issues/107)).
- **GitHub 외 호스팅.** GitHub만 지원한다. GitLab·Bitbucket 등은 지원하지 않는다.
- **ruff 외 린터.** 린터 설정을 규칙으로 읽는 기능은 `ruff`만 지원한다(`flake8`, `pylint` 등 미지원). 다만 문서에 적어 둔 규칙은 린터와 무관하게 검사한다.
- **분산 실행.** 한 컴퓨터에서 돈다. 워커는 여럿을 띄우지만 여러 컴퓨터에 나누지는 못한다.
- **대상 브랜치 자체의 검사.** PR만 검사한다. 머지된 뒤의 대상 브랜치를 따로 빌드하거나 테스트하지 않는다.
- **저장소 전체 스캔.** PR이 변경한 줄만 검사한다. 저장소 전체를 일괄 검사하는 모드는 없다.
- **커밋·PR 메타데이터 자동 수정.** 커밋 메시지·PR 본문·브랜치 이름 규칙 위반은 알리기만 하고 자동으로 고치지 않는다.
- **과거 수정 기록 검색(RAG).** 채택·거절된 수정안을 기록해 유사 위반에 참고하는 기능은 구현되어 있으나, 기록이 충분히 쌓인 장기 운영 저장소에서는 아직 검증하지 않았다.
- **큰 파일의 토큰 사용량 최적화.** 파일이 크면 수정 한 번에 입력 토큰이 수십만 개까지 들 수 있다. 입력 축소 최적화는 아직 하지 않았다.
- **다양한 저장소 검증.** 직접 돌려 본 저장소가 아직 소수다. 여러 팀의 규칙 문서와 코드베이스에서 어떤 예외가 나오는지는 실사용 피드백이 필요하다.

문서와 코드가 다른 부분은 [docs/design/12-2-doc-vs-code.md](docs/design/12-2-doc-vs-code.md)에, 남은 작업은 [docs/BACKLOG.md](docs/BACKLOG.md)에 정리되어 있다.

---

## 후기와 제보

[이슈](https://github.com/Eunryong/pr-proof/issues/new/choose)에 아래 내용을 함께 붙여 주면 원인을 찾기 쉽다. 비공개 코드는 빼고 올려도 된다.

- 규칙 문장(`CONTRIBUTING.md`나 `README.md`에 적은 원문)
- 결과 코멘트
- 기대 동작과 실제 결과(오탐 / 미탐 / 잘못된 수정안 / 미수정 / 설치·실행 오류 등)
- 도구가 규칙을 잘못 읽었다면 도구의 버그다. 규칙 문장을 도구에 맞춰 고칠 필요는 없다.

### 개발

```
pytest                # 파이프라인 자체 테스트 (Docker 없이)
pytest -m docker      # 실제 Docker·예제 저장소가 필요한 통합 테스트
ruff check . && ruff format --check .
npm test              # CLI 래퍼(bin/pr-proof.js) 테스트 (node --test)
```

- 작업 원칙: [docs/CLAUDE.md](docs/CLAUDE.md)
- 설계: [docs/DESIGN.md](docs/DESIGN.md)(찾아보기) → `docs/design/`
- 초기 설계 검토: [docs/design-review-2026-11-17.md](docs/design-review-2026-11-17.md)
- 평가 케이스: [eval/README.md](eval/README.md)

---

## 라이선스

[MIT](LICENSE)

모델이 쓴 코드는 사람이 리뷰한 뒤 머지한다. pr-proof는 수정안을 제안할 뿐이고, 무엇을 받아들일지는 팀이 정한다.

<p align="right"><a href="#readme-top">↑ 맨 위로</a></p>
