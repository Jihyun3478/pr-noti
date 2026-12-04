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
- P1 기준은 `review_rules/p1.md`(템플릿)를 채워서 조정한다.
- 로컬에서 개인 토큰으로 중복 실행 방지를 시험하려면 `PR_NOTI_STATE_AUTHOR`를 본인 로그인으로 설정한다.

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
