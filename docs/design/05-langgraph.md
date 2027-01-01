## 5. LangGraph 설계

### 5.1 메인 그래프

```mermaid
flowchart TD
    S([START]) --> checkout["checkout<br/>worktree, merge-base, base 설정,<br/>지난 검사 뒤로 바뀐 것"]
    checkout --> findc{"find_conflict<br/>대상 브랜치와 충돌?"}
    findc -->|"있음"| conf[["fix_conflict<br/>충돌한 파일만 고침 (모델)"]]
    findc -->|"없음 · 승인 필요"| load_rules
    conf -->|"푼 코드"| build
    conf -->|"풀지 못함"| load_rules
    test -->|"푼 코드가 통과"| dconf["deliver_conflict<br/>커밋을 올림"]
    dconf --> E
    load_rules["load_rules<br/>규칙 읽기 (모델, 캐시)"]
    load_rules --> plan{"plan_checks<br/>규칙마다 확인 방법"}
    plan -->|"기존 도구<br/>(예시 통과)"| detect
    plan -->|"도구 없음 · 예시 실패"| author[["author_checker<br/>검사기 작성 서브그래프"]]
    author -->|"채택"| detect
    author -->|"끝내 실패: 방법 = model"| detect
    plan -->|"코드로 표현할 수 없음: 방법 = model"| detect
    plan -->|"확인 대상이 pr·run: 방법 = none<br/>(PR 단위 확인, 실행 결과의 규칙이 봄)"| detect
    detect["detect<br/>도구·검사기 (샌드박스)"] --> plan_env["plan_env<br/>환경 처방 또는 Python 실행 방법 (모델이 정함)"]
    plan_env --> judge["judge<br/>모델 판단 (읽기, 샌드박스의 명령)"]
    judge --> build["build<br/>빌드 단계 전부 (샌드박스)"]
    build -->|"설치되지 않은 것이 있음"| plan_env
    test -->|"설치되지 않은 것이 있음"| plan_env
    plan_env -->|"환경을 다시 만듦"| build
    build -->|"처음 검사"| test["test<br/>빌드한 컨테이너에서 테스트, 커버리지"]
    test -->|"처음 검사"| decide["decide<br/>수정 판단: 파이프라인 먼저, 나머지는 모델"]
    decide --> report["report<br/>결과 코멘트 갱신"]
    report --> gate{"route_fix"}
    gate -->|"fix 없음"| final
    gate -->|"require_approval: true"| wait[/"await_approval<br/>interrupt"/]
    gate -->|"기본: 바로"| fixt
    wait -->|"/fix"| fixt
    fixt{"테스트 실패?"} -->|"있음"| tfix["fix_tests<br/>원인 찾고 한 번 고치기 (모델), 기록"]
    fixt -->|"없음"| fixm
    tfix -->|"고친 코드"| build
    build -->|"고친 코드의 빌드 실패"| tfix
    build -->|"고친 코드의 빌드 통과"| test
    test -->|"고친 코드의 테스트 실패"| tfix
    test -->|"고친 코드가 통과"| dtests["deliver_tests<br/>커밋을 올림"]
    dtests --> E
    tfix -->|"횟수를 다 씀: 원인을 적음"| fixm
    fixm{"기계적 수정 대상?"} -->|"있음"| mech["fix_mechanical<br/>적용, 검증"]
    fixm -->|"없음"| fixa
    mech --> fixa{"모델 수정 대상?<br/>테스트 상태 충족, 호출 상한 남음"}
    fixa -->|"있음"| model[["fix_model<br/>수정 서브그래프<br/>(모델 + 도구: 규칙 검사, 테스트)"]]
    fixa -->|"없음 · 호출 상한"| deliver
    model --> deliver["deliver<br/>push, 수정안 PR, 줄 리뷰 코멘트"]
    deliver --> final["final_report<br/>결과 코멘트 최종"]
    final --> record["record<br/>실패 기록"]
    record --> E([END])
```

- 모든 노드 뒤에는 "이 커밋이 아직 최신인가" 분기가 있다. 낡았으면 END로 간다(그림에서는 뺐다).
- `plan_checks`와 `author_checker`는 규칙 묶음이 캐시에 있으면 통째로 건너뛴다.
- `detect`(지금 코드의 `detect`, `judge`, `pr_check`) 다음, 테스트 전에 `pr_description` node가 돈다(4.5 끝 "PR 설명과 diff 견주기", 2026-11-22). 규칙이 없어 규칙 경로가 일찍 끝나도 이 node를 지나 테스트로 간다. `.pipeline.yaml`의 `pr_description.enabled: false`면 아무것도 하지 않는다. 결과는 상태의 `pr_description`에만 넣고, 수정 판단과 수정 묶음은 읽지 않는다.
- `pr_description` 다음, 테스트 전에 `linked_issues` node가 돈다(4.5 끝 "연결된 이슈 확인", 2026-11-23). 규칙이 없어도 지난다. 연결된 이슈를 GitHub에서 읽고, 있으면 진행 글을 "이슈 확인"으로 고치고 모델이 견준다(없으면 진행 글도 고치지 않는다). `.pipeline.yaml`의 `linked_issues.enabled: false`면 아무것도 하지 않는다. 결과는 상태의 `linked_issues`에만 넣고(의존성 설치가 실패해도 코멘트에 보이게 `FlowContext`에도 둔다), 수정 판단과 수정 묶음은 읽지 않는다. `/fix`가 앞 node부터 다시 돌 때 이미 견준 결과가 있으면(호출 상한으로 남은 것이 아니면) 그대로 둔다.
- `detect` 다음, `judge` 전에 `plan_env` node가 돈다. 판단하는 모델이 그 환경에서 명령을 돌리기 때문이다(2026-12-22. 그 전에는 `linked_issues` 다음이었다). 규칙이 없어 규칙 경로가 일찍 끝나도 지나고, `linked_issues` 다음은 바로 테스트다(4.5 "환경 처방으로 돌리는 테스트", 2026-11-29). 모든 저장소에서 진행 글을 "환경 준비"로 고치고 base 커밋의 환경 처방을 정하거나 저장한 것을 쓴다(`env/plan.py`). 상태에는 처방의 참조(`env`)만 넣고 처방 본문은 `env_plans`에서 다시 읽는다. 처방은 base에만 의존하므로 새 커밋이 와도 멈추지 않고(구운 층은 다음 커밋에도 쓴다), 낡은 커밋이면 다음 분기가 END로 간다. 처방 정하기는 테스트처럼 낡았는지를 폴링하지 않아 그동안 생존 확인을 60초마다 따로 남긴다(`flow_state.keep_alive`). 답이 `python_builtin`이면 처방 자리에 그 사실을 저장한다. 테스트 node는 `env`를 `pr_tests`에 넘기고, `run_pr_tests`가 저장한 답에 따라 처방의 층이나 Python 프로필로 돌린다.
- 부수 효과가 있는 노드는 `report`, `deliver`, `final_report`, `record`다. `report`와 `final_report`는 같은 코멘트를 덮어쓴다(3.1의 C5).

### 5.2 조건 분기

| 분기 | 보는 값 | 갈래 |
| --- | --- | --- |
| 낡은 커밋 | Redis의 최신 head | 계속 / END |
| 규칙의 확인 방법 | 확인 대상(4.3), 4.4의 순서와 예시 확인 결과 | 도구 / 검사기(작성 서브그래프) / 모델 판단 / PR 단위 확인(pr) / 실행 결과의 규칙(run) |
| 승인 | `fix.require_approval` | `true`일 때만 `await_approval`에서 interrupt. 기본은 바로 진행 |
| 수정 방법 | 수정 판단의 `method` | 기계적 / 모델 |
| 테스트 상태 | 테스트 상태, 불안정 여부 | 충족한 위반만 모델 수정으로. 하나도 없으면 `fix_model`을 건너뛴다. 위반 줄의 커버 여부는 보지 않는다(2026-11-21) |
| 호출 상한 | `ai_calls`로 센 호출 수와 PR 상한·저장소 하루 상한 (9.2) | 남음 / 걸림(남은 위반을 `skip`으로 바꾸고 전달로. `/fix`로 다시 돌릴 수 있다) |
| 서브그래프 안 | 출구 검사 결과, 회차, 모델 단계 | 통과 / 같은 모델로 재시도 / 무거운 모델로 / 재시도 없이 버림 / 실패 |

interrupt는 `await_approval` 한 곳뿐이다. 멈추면 상태가 체크포인트에 남고 워커는 다른 작업을 처리한다. `/fix`가 오면 `command` 작업이 `Command(resume=...)`으로 같은 thread를 이어 간다.

### 5.3 서브그래프: 같은 틀 하나, 쓰는 곳 둘

작성, 프로그램의 확인(검사기 작성은 예시 확인, 수정은 출구 검사), 이유를 넘겨 재시도, 실패 시 다음 단계. 이 틀을 한 번 만들고 프롬프트와 확인 함수만 바꿔 쓴다. 수정은 2026-11-22부터 대부분의 되풀이가 `write`의 호출 하나 안에서 모델과 도구 사이에 일어나고, 회차는 그 호출이 출구 검사에 떨어졌을 때의 뒷받침이다.

```mermaid
flowchart LR
    S([시작]) --> route{"route<br/>회차·호출 상한·모델 단계"}
    route -->|"가벼운 모델 / 무거운 모델"| write["write<br/>모델 호출 (캐시 확인 먼저)"]
    route -->|"회차 소진 · 호출 상한"| fail([실패: 다음 단계로])
    write --> verify["verify<br/>프로그램의 확인 (수정은 출구 검사)"]
    verify -->|"통과"| ok([성공])
    verify -->|"실패: 오류를 feedback에"| route
    verify -->|"범위 밖 · 비밀값"| drop([재시도 없이 버림])
```

```python
def build_loop(
    name: str,
    write: Callable[[LoopState], WriteResult],     # 프롬프트 만들기 + 모델 호출
    verify: Callable[[LoopState], Verdict],        # 프로그램의 확인. 통과 / 재시도(feedback) / 버림
    policy: LoopPolicy,                            # 회차 상한, 가벼운→무거운 규칙, 호출 상한
) -> CompiledStateGraph: ...
```

| | (a) 검사기 작성 `author_checker` | (b) 수정 `fix_model` |
| --- | --- | --- |
| 입력 | 규칙 하나와 예시 | 대상 위반 묶음 |
| `write` | 검사기(ast-grep 규칙. Python 저장소는 안 되면 AST 스크립트)와 모자란 예시 작성. 도구 없이 호출 | 모델 폴더에서 테스트를 쓰고, 도구(규칙 검사, 샌드박스 테스트)로 돌려 보며 파일을 고침 + 설명 JSON. Read, Grep, Glob, Write, Edit와 파이프라인 도구 둘 (4.7) |
| `verify` | 모델이 검사기의 몫을 `part`·`none`으로 답했으면 돌리지 않고 버림(모델 판단으로). 아니면 샌드박스에서 예시를 맞게 가리는지 (4.4) | 출구 검사: 범위, 파이프라인 파일, 비밀값, 설명 JSON, 규칙 재검사, 만든 테스트, 테스트, 크기 (4.8) |
| 재시도에 넘기는 것 | 틀리게 가린 예시와 엔진의 오류 출력 | 남은 위반, 새 위반, 실패한 테스트, 고친 뒤 실패한 만든 테스트 |
| 형식 바꾸기 | Python 저장소만: ast-grep으로 2회 실패하거나, 모델이 ast-grep으로 가릴 수 없다고 답하면 그다음 회차부터 AST 스크립트로 (4.4) | 없음 |
| 실패 시 다음 단계 | 내용 규칙은 예시 확인 두 번 실패(세 번째 회차 없음)나 세 회차 소진에 확인 방법을 `model`로. 경로 규칙은 세 회차 뒤 "검사하지 못한 규칙" (4.4) | 실패 기록, 위반은 "수정안을 만들지 못함" |
| 호출 상한 | 규칙 묶음 상한 (9.2) | PR 상한 |

- v1은 수정 루프 전체가 노드 하나 안에서 돌았다. 회차 사이의 상태가 worktree에만 있어서 중간에 이어 갈 지점이 없었기 때문이다. 이제 `write`의 결과(패치)를 캐시에 저장하므로 `verify`부터 이어 갈 수 있다. worktree를 다시 만들고 저장한 패치를 적용한 뒤 검증한다.
- (a)는 worktree가 필요 없다. 상태가 전부 데이터라 어느 노드에서든 이어 간다.

**큰 변경의 묶음 읽기 (pr-proof#207, `app/worker/rules/diff_batches.py`의 `read_batches`).** 위의 틀과 따로 된 작은 서브그래프다. 위의 틀은 결과물 하나를 고쳐 가고, 이것은 묶음 여러 개 중 읽지 못한 것만 다시 읽는다. PR 설명 확인과 이슈 확인이 쓴다(4.5 끝 "큰 변경").

```mermaid
flowchart LR
    S([시작]) --> read["read<br/>기다리는 묶음을 4개까지 같이 읽고<br/>답이 오는 대로 저장"]
    read --> check{"check<br/>읽지 못한 묶음"}
    check -->|"토큰 한도: 둘로 나눔<br/>시간 초과 등: 한 번 더"| read
    check -->|"다시 읽을 묶음이 없음"| E([끝])
```

묶음의 결과는 `model_cache`에 있으므로 체크포인트를 쓰지 않는다(`checkpointer=False`). 다음에 무엇을 할지는 순수 함수 `diff_batches_pure.after_read`가 정한다.

### 5.4 Send 팬아웃

규칙이나 파일이 많을 때 `Send`로 나눠 돌릴 수 있게 설계하되, **처음 구현은 순차로 한다.**

| 나누는 곳 | 단위 | 합치는 방법 |
| --- | --- | --- |
| `plan_checks` → `author_checker` | 규칙 하나 | 규칙 id를 키로 한 dict에 합친다 |
| `detect`의 모델 판단 | 파일 하나 (그 파일의 hunk와 해당 규칙들) | 위반 id를 키로 합친다 |
| `fix_model` | 파일 하나 (그 파일의 위반들, 허용 범위도 그 파일 하나) | 단위별 패치를 한 worktree에 모아 4.8의 5·6을 한 번 더 한다 |

- 팬아웃을 나중에 켤 수 있게 지금부터 지키는 것: 여러 갈래가 쓰는 상태 키는 처음부터 합치는 함수(reducer)를 단다. 단위의 입력은 데이터만으로 만든다. 단위마다 자기 worktree와 자기 컨테이너 이름을 쓴다.
- 순차로 시작하는 이유: 워커의 동시 작업이 1개이고, 샌드박스 메모리 한도가 컨테이너마다 걸리고, 호출 상한을 여러 갈래가 동시에 쓰면 합계 확인이 경쟁한다. 팬아웃을 켤 때는 호출 수를 SQLite 트랜잭션으로 미리 잡는 방식이 먼저 필요하다.
- 파일별 수정 단위는 서로 다른 파일만 바꾸므로 패치가 글자로는 충돌하지 않는다. 합친 결과가 검증에 떨어지면 단위를 하나씩 쌓으며 검증하고, 떨어뜨린 단위는 실패로 기록한다.

### 5.5 그래프 상태

상태에는 경로가 아니라 데이터만 넣는다. worktree, 컨테이너, DB 연결은 실행 컨텍스트(`FlowContext`)가 들고, 재개하면 worktree를 다시 만든다.

```python
class FlowState(TypedDict, total=False):
    job: PRJob
    ruleset_key: str                                    # 규칙 묶음의 캐시 키
    rules: list[Rule]                                   # 규칙 목록 (확인·수정 방법 포함)
    unchecked: Annotated[dict[str, str], merge]         # 규칙 id → 검사하지 못한 이유
    violations: Annotated[dict[str, Violation], merge]  # 위반 id → 위반 (커버 여부 포함)
    test_run: TestRun                                   # 처방으로 돌렸으면 env(EnvUse: 처방 id, 층마다 다시 썼는지, 의존성 입력의 커밋)가 붙는다
    decisions: Annotated[dict[str, FixDecision], merge] # 위반 id → 수정 판단
    fixes: Annotated[dict[str, FixOutcome], merge]      # 묶음(mechanical | model) → 결과. 패치는 fix_attempts의 id
    proposals: dict[str, ProposalResult]
    carried: CarriedFrom                                # 수정안의 머지 커밋에 옮겨 적은 결과의 출처 (수정안 PR 번호, 묶음, 검증한 커밋)
    pr_description: PrDescription                       # PR 설명 확인의 결과 (4.5 끝). 알리기만 한다. 체크포인트 타입으로 등록
    linked_issues: LinkedIssues                         # 이슈 확인의 결과 (4.5 끝). 알리기만 한다. 체크포인트 타입으로 등록 (LinkedIssues, IssueGap)
    env: EnvPlanned | EnvSkipped                        # 환경 준비의 결과 (4.5). 처방 id 또는 처방이 없는 까닭의 글. 체크포인트 타입으로 등록 (env/use_pure.py)
    commented: bool
    test_work: TestWork                                 # 고치는 중인 실패: 지금 실패하는 것, 고친 내용, 회차, 다음 node (4.13)
    test_fix: TestFix                                   # 실패한 테스트와 회차마다의 원인·결과 (4.13)
    stopped: Literal["stale", "cancelled", "pushed"]
```

- 패치 본문, 모델의 응답, 검사기 본문은 상태에 넣지 않는다. 테이블에 두고 id나 키만 넣는다.
- 체크포인트에서 되살릴 수 있는 타입을 목록으로 제한한다(지금 구현의 `allowed_msgpack_modules`).

### 5.6 체크포인트, 캐시, 부수 효과

**체크포인트**

- `SqliteSaver`, thread_id는 `repo#pr#head_sha`.
- 처음부터 하는 검사(새 커밋의 첫 검사, `/recheck`)는 같은 thread의 이전 체크포인트를 지우고 시작한다.
- **큐의 작업 하나가 한 묶음을 돈다 (2026-12-25).** 묶음은 충돌 풀기, 푼 코드의 확인과 올리기, 실패를 고치는 회차, 환경 준비, 검수(규칙·PR 설명·이슈)·테스트와 결과 코멘트, 수정 묶음마다 하나다(`flow_state.STAGE_ENDS`). 묶음이 끝나면 워커가 다음 묶음을 큐의 맨 앞에 넣고, 다음 작업은 저장된 상태에서 이어 간다. 한 PR이 끝난 뒤 다음 PR로 가고, 작업 시간 상한(30분)은 묶음마다 새로 센다. 검사 기록(`runs`)은 묶음이 여럿이어도 한 줄이다.
- 충돌이나 테스트를 고친 커밋을 올리면 워커가 그 커밋의 검사를 바로 큐에 넣는다. 동기화를 기다리지 않는다.
- 도중에 멈춘 검사(실패, 워커 종료)는 같은 커밋의 다음 작업이 멈춘 노드부터 이어 간다. 끝난 노드는 다시 돌지 않는다. 처음부터 하는 것은 새 커밋, `/recheck`, 끝난 검사를 다시 할 때, 파이프라인의 코드가 바뀌었을 때다.
- 새 커밋이 오면 SHA가 달라져, 멈춰 있던 그래프는 따로 지우지 않아도 쓰이지 않는다.
- 수정안의 머지 커밋에 검증한 결과를 옮겨 적을 때(4.9 "수정안 PR 상태 관리")는 검증한 커밋의 thread에서 끝난 상태를 읽어, 고친 위반을 빼고 남은 위반의 줄 번호를 머지 커밋에 맞춘 값으로 이 커밋의 thread를 채운다(`update_state`, 수정 판단이 끝난 것처럼). 그 뒤 코멘트 node부터 돌린다(`graph.carry_flow`). 그래서 이 커밋의 체크포인트와 위반 기록(`violations`)도 보통의 검사처럼 남고, 코멘트 수정(4.11)과 다음 커밋이 그것을 읽는다.

**모델 호출 결과는 그래프 상태가 아니라 해시 키 캐시 테이블에 둔다.**

- 노드는 모델을 부르기 전에 `model_cache`에서 키를 찾고, 있으면 그 결과를 쓴다. 노드가 중간에 죽어 처음부터 다시 돌아도 이미 끝난 호출은 다시 하지 않는다.
- 캐시는 thread와 무관하다. `/recheck`로 체크포인트를 지워도, 다른 PR이어도, 키가 같으면 같은 결과를 쓴다. 재현성이 여기서 나온다(9.1).

**부수 효과는 끝쪽 노드에만 두고, 다시 해도 중복되지 않게 한다.**

| 부수 효과 | 노드 | 다시 실행해도 중복되지 않는 이유 |
| --- | --- | --- |
| 결과 코멘트 | `report`, `final_report` (진행 표시 포함) | PR당 하나를 덮어쓴다. 저장한 ID, 없으면 마커와 작성자로 찾는다 |
| 브랜치 push | `deliver` | 같은 브랜치에 강제 푸시. 저장한 패치를 적용한 결과라 내용이 같다 |
| 수정안 PR 생성 | `deliver` | `proposals` 기록과 GitHub의 그 브랜치 열린 PR을 먼저 확인하고, 있으면 제목·본문만 고친다 |
| 줄 리뷰 코멘트 | `deliver` | 리뷰 본문에 `<!-- pr-proof:review <패치 해시> -->`를 넣고, 같은 마커의 리뷰가 있으면 건너뛴다 |
| 명령 답글 | `command` 작업 | 처리한 코멘트 ID 기록 |
| 과거 기록 | `record`, 수정안 PR 상태 확인 | 기록의 고유 키 (repo, 종류, 원천 id) |

저장해 둔 GitHub의 id는 사람이 지웠을 수 있다. 기록만 믿지 않고 GitHub에서 마커로 한 번 더 확인한다(`docs/JOURNAL.md` 2026-11-17).

