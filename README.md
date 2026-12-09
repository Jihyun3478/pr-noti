# pr-noti

팀 PR 이벤트를 슬랙으로 알리고, AI 리뷰를 붙이고, 리뷰 병목을 주간으로 측정하는 파이프라인.

## 실행법
1. `python3 -m venv .venv && source .venv/bin/activate` (Python 3.11 이상)
2. `pip install -r requirements.txt`
3. `cp .env.example .env` 후 값을 채운다 (`.env`는 커밋하지 않는다)
4. 테스트: `pytest` (외부 호출은 모두 mock)
5. 스크립트: `python -m tools.<기능> --repo OWNER/NAME --pr N --dry-run`

## GitHub 설정 (Actions)
모든 워크플로 job은 저장소 변수 `TARGET_BASE_BRANCH`가 가리키는 브랜치에만 동작한다. 변수가 비어 있거나 없으면 **모든 job이 건너뛰어져** 아무 데도 알림이 가지 않는다.

1. Settings → Secrets and variables → Actions
2. **Variables**: `TARGET_BASE_BRANCH`, `SLACK_CHANNEL_ID`, `LLM_MODEL`
3. **Secrets**: `SLACK_BOT_TOKEN`, `LLM_API_KEY`
4. `TARGET_BASE_BRANCH` 값
   - 샌드박스(pr-noti 레포): `main`
   - 팀 레포(시범 적용): `backend-dev` (`frontend-dev`는 대상이 아니므로 그 브랜치 PR과 push는 건너뛴다)

무엇이 어떻게 걸러지나:
- `pr-noti.yml`(요약, 커밋, 리뷰 반영, AI 리뷰): PR의 **base 브랜치**가 변수와 같을 때만 실행.
- `notify-push.yml`: push된 브랜치(`refs/heads/<변수값>`)가 변수와 같을 때만 실행. 태그 push는 실행되지 않는다.
- `weekly-metrics.yml`: 변수가 비어 있지 않을 때만 실행하고, 그 브랜치로 머지된 PR을 집계한다.

**워크플로 파일이 대상 브랜치에 있어야 한다.**
- `pull_request` 이벤트는 PR이 머지된 결과 기준의 워크플로 파일을 쓴다. `backend-dev` 대상 PR에 알림이 가려면 `.github/workflows/*.yml`이 `backend-dev`에 있어야 한다.
- `push` 이벤트는 push된 브랜치의 워크플로 파일을 쓴다. 이 파일들이 `backend-dev`에 있어야 한다.
- `schedule`(주간 리포트)과 수동 실행은 저장소의 **기본 브랜치**에 있는 파일만 쓴다. 기본 브랜치가 `backend-dev`가 아니면 그 브랜치에도 `weekly-metrics.yml`이 있어야 주간 리포트가 돈다.
- 변수 값을 바꾸면 다음 이벤트부터 바로 적용된다(워크플로 파일 수정 불필요).

## AI 리뷰 (`tools.ai_review`)
- `python -m tools.ai_review --repo OWNER/NAME --pr N --dry-run`: 올릴 리뷰 payload만 출력한다. GitHub에는 GET만 보낸다(LLM 호출은 한다).
- `--force`: 이미 `[AI P1]` 리뷰가 있어도 다시 실행한다. `skip-ai` 라벨, 멤버 여부, draft 검사는 `--force`로도 건너뛰지 않는다.
- 멤버 여부: 작성자가 OWNER, MEMBER, COLLABORATOR이거나, PR 브랜치가 같은 레포에 있으면 리뷰한다. 조직 멤버십이 비공개인 사람은 Actions 토큰에 CONTRIBUTOR로 보이기 때문이다. 외부 fork PR은 건너뛴다.
- P1 기준은 `review_rules/p1.md`(템플릿)를 채워서 조정한다.
- 로컬에서 개인 토큰으로 중복 실행 방지를 시험하려면 `PR_NOTI_STATE_AUTHOR`를 본인 로그인으로 설정한다.

## 보호 경로 검사 (`tools.protected_paths`)
- `config/llm.yml`의 `protected_path_globs`에 맞는 기존 파일을 PR이 삭제·수정·이름 변경하면, 파일마다 한 줄씩 PR 코멘트를 남긴다. 새 파일 추가는 대상이 아니다. 예: 적용된 DB 마이그레이션 `*/db/migration/V*.sql`.
- LLM 없이 GitHub 변경 파일 상태(`removed`, `modified`, `changed`, `renamed`의 이전 경로)만 본다. 그래서 AI 리뷰가 못 보는 "파일 전체 삭제"(추가된 줄이 없음)도 잡는다.
- draft가 아닌 PR의 생성, ready 전환, 새 푸시마다 돌고, 같은 파일은 PR당 한 번만 알린다. 목록이 비어 있으면 아무것도 하지 않는다.
- `python -m tools.protected_paths --repo OWNER/NAME --pr N --dry-run`: 남길 코멘트만 출력한다(GitHub에는 GET만 보낸다).

## LLM 비용 관리

모든 LLM 호출은 `tools/common/llm.py`를 거치고, 아래 규칙으로 토큰을 아낍니다.

| 규칙 | 내용 |
| --- | --- |
| 호출 전 건너뛰기 | draft PR, 봇이 만든 PR(`user.type == "Bot"` 또는 `[bot]`), 문서/설정 파일만 바뀐 PR, 같은 head SHA로 이미 처리한 PR |
| 입력 제외 | 락 파일, 생성 파일, 바이너리, 이미지, 스냅샷(`__snapshots__`, `.snap`), minified/sourcemap. 제외한 파일 수만 로그에 남기고 경로는 남기지 않습니다 |
| 요약 재시도 | 요약이 없거나(폴백) 마지막 요약 시점 대비 변경 줄 수(추가+삭제)가 N% 이상 달라졌을 때만. N은 `config/llm.yml`의 `resummary_change_percent`(기본 30) |
| diff 예산 순서 | PR이 커서 diff를 다 못 보낼 때 `config/llm.yml`의 `diff_priority_tiers`(소스 > 설정 > 테스트 > 문서/기타, fnmatch 글롭) 순으로 채웁니다. 같은 티어 안에서는 변경 줄 수가 많은 파일이 먼저이고 동률은 경로순입니다. 프롬프트 맨 앞에는 모든 변경 파일(경로, +/- 줄 수, 포함/일부 잘림/생략)이 200개까지 예산과 별도로 들어가고, 생략이 있으면 안내 문구가 붙습니다. 로그에는 포함·생략 개수만 남습니다 |
| 호출 상한 | 모든 호출에 `max_tokens`가 필수입니다. 리뷰 코멘트 수와 글자 수(제목 60·이유 200·근거 120자)는 `config/llm.yml`의 `ai_review`에서 정하고 프롬프트에도 같은 값이 들어갑니다(기본 최대 3개). 요약 길이도 상한이 있습니다 |
| 재시도 | 429와 5xx만 최대 1회. 400(크레딧 부족 등)·401·타임아웃·JSON 파싱 실패는 다시 묻지 않습니다 |
| 사용량 기록 | 응답의 `usage`(입력/출력 토큰)를 호출마다 stderr에 남기고, 도구가 끝날 때 PR 코멘트(`<!-- gh-noti:usage:도구 -->`, 도구별 1개)에 누적합니다. 건너뛴 횟수와 사유도 함께 저장합니다 |

- 레포마다 다른 경로 규칙은 코드 수정 없이 `config/llm.yml`에서 정합니다(fnmatch 글롭, 기본값은 빈 목록이라 동작이 그대로입니다): `diff_exclude_extra_globs`는 LLM 입력에서 더 빼 줄 경로(제외 파일 수 로그에 합산, 경로는 로그에 남기지 않음), `skip_exempt_globs`는 "문서/설정만 바뀐 PR 건너뛰기"에서 문서/설정으로 보지 않을 경로(예: `*application*.yaml`)입니다. 목록이 아니거나 잘못된 값은 경고 후 무시합니다.
- 문서/설정 판정은 `.md .txt .rst .yml .yaml .json .toml .properties` 등과 `docs/`, `.github/`입니다. `.xml`, `.sql`은 코드로 봅니다.
- 문서/설정만 바뀐 PR은 AI 리뷰를 하지 않습니다. 설정 파일의 비밀값 노출 같은 문제는 AI 리뷰가 잡지 못합니다.
- 사용량 코멘트 쓰기에 실패해도 도구는 실패하지 않습니다(로그만 남김). `--dry-run`은 아무것도 쓰지 않습니다.
- 주간 리포트의 "PR당 평균 토큰"은 그 주에 머지된 모든 PR로 나눕니다(LLM을 쓰지 않은 PR은 0). 누적값은 PR 생애 전체이므로, 그 주 이전에 쓴 토큰도 머지 시점에 합산됩니다.

## 주간 측정 리포트 (`tools.weekly_metrics`)
- `python -m tools.weekly_metrics --repo OWNER/NAME --dry-run`: 지난 7일간 `--base`(기본 `backend-dev`)로 머지된 PR의 지표를 계산해 Slack payload만 출력한다. GitHub에는 GET만 보낸다.
- `--since/--until YYYY-MM-DD`: KST 기준, 둘 다 해당 날짜를 포함한다.
- `--compare-baseline`: 기준선 기간(2026-07-30 ~ 2026-12-04, `backend-dev`)을 재현해 기준선과의 차이를 표로 출력한다(Slack 전송 없음). 재현되지 않으면 차이를 그대로 보여 주고 정의 차이 후보만 알려 준다. 정의는 값에 맞춰 바꾸지 않는다.
  - 기대값: 머지 PR 52, 사람 리뷰 받은 PR 44, 첫 리뷰 중앙값 약 1.5시간, 24시간 초과 6개, 2회 이상 수정 16개(36%), 평균 1.2라운드, 수정 후 재리뷰 중앙값 0.95시간(표본 42).
- 기준선 값과 `definitions_verified`는 `config/metrics.yml`에 있다. 실제 레포에서 위 기대값이 재현되기 전까지 `false`이고, 그동안 Slack 메시지에 TODO 경고가 붙는다.

### 지표 정의
- **시작**: PR 생성과 마지막 draft 해제(`ready_for_review`) 중 늦은 시점.
- **사람 리뷰**: 봇(type Bot, `[bot]` 접미사, CodeRabbit, github-actions 등)과 PR 작성자 본인을 뺀, 제출된 리뷰(상태 무관).
- **첫 리뷰 시간 / 24시간 초과**: 시작 이후 첫 사람 리뷰까지의 중앙값, 그리고 24시간을 넘긴(초과) PR 수.
- **2회 이상 수정(수정 라운드)**: 사람 리뷰를 시간순으로 놓고, 리뷰 i의 시각 초과 ~ 다음 사람 리뷰 시각 이하 사이에 커밋(머지 커밋 포함, committer date)이 1개 이상이면 라운드 1회. 마지막 리뷰의 구간은 머지 시각까지. 라운드가 2회 이상인 PR 수와 비율, PR당 평균 라운드를 보고한다. 분모는 사람 리뷰를 1개 이상 받은 PR.
- **수정 후 재리뷰 시간**: 라운드마다 (리뷰 i 이후 첫 커밋 시각 → 다음 사람 리뷰 시각)을 한 샘플로 하고, 전체 샘플의 중앙값과 표본 수를 보고한다. 마지막 리뷰 뒤의 라운드는 다음 리뷰가 없어 샘플이 없다.
- **재요청 응답 시간(보조, 기준선과 비교 안 함)**: 이미 리뷰한 사람에게 리뷰를 재요청한 시점부터 그 사람의 다음 리뷰까지의 중앙값과 표본 수.
- 표본이 5개 미만인 지표는 "표본 부족"으로 표시하고 강조하지 않는다.

## 푸시 알림 (`tools.notify_push`)
- `python -m tools.notify_push --repo OWNER/NAME --ref refs/heads/main --before SHA --after SHA --pusher NAME --dry-run`: 기본 브랜치 push의 Slack payload만 출력한다(GET만 사용).
- `--before`가 `0000…`이면 새 브랜치로 보고 최근 커밋 최대 10개만 보여 준다.
- 어떤 브랜치에서 실행할지는 `.github/workflows/notify-push.yml`의 `branches:`가 정한다. TODO: 기본 브랜치 이름으로 바꿔야 한다(지금은 `main`).
