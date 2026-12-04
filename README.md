# pr-noti

팀 PR 이벤트를 슬랙으로 알리고, AI 리뷰를 붙이고, 리뷰 병목을 주간으로 측정하는 파이프라인.

## 실행법
1. `python3 -m venv .venv && source .venv/bin/activate` (Python 3.11 이상)
2. `pip install -r requirements.txt`
3. `cp .env.example .env` 후 값을 채운다 (`.env`는 커밋하지 않는다)
4. 테스트: `pytest` (외부 호출은 모두 mock)
5. 스크립트: `python -m tools.<기능> --repo OWNER/NAME --pr N --dry-run`

## AI 리뷰 (`tools.ai_review`)
- `python -m tools.ai_review --repo OWNER/NAME --pr N --dry-run`: 올릴 리뷰 payload만 출력한다. GitHub에는 GET만 보낸다(LLM 호출은 한다).
- `--force`: 이미 `[AI P1]` 리뷰가 있어도 다시 실행한다. `skip-ai` 라벨, 멤버 여부, draft 검사는 `--force`로도 건너뛰지 않는다.
- P1 기준은 `review_rules/p1.md`(템플릿)를 채워서 조정한다.
- 로컬에서 개인 토큰으로 중복 실행 방지를 시험하려면 `PR_NOTI_STATE_AUTHOR`를 본인 로그인으로 설정한다.

## 주간 측정 리포트 (`tools.weekly_metrics`)
- `python -m tools.weekly_metrics --repo OWNER/NAME --dry-run`: 지난 7일간 `--base`(기본 `backend-dev`)로 머지된 PR의 지표를 계산해 Slack payload만 출력한다. GitHub에는 GET만 보낸다.
- `--since/--until YYYY-MM-DD`: KST 기준, 둘 다 해당 날짜를 포함한다.
- `--compare-baseline`: 기준선 기간(2026-08-05 ~ 2026-11-23, `backend-dev`)을 재현해 기준선과의 차이를 표로 출력한다(Slack 전송 없음). 재현되지 않으면 정의 차이 후보만 보여 주며 정의는 자동으로 바뀌지 않는다.
- 기준선 값과 `definitions_verified`는 `config/metrics.yml`에 있다. 정의가 기준선과 같다고 확인되기 전까지 Slack 메시지에 TODO 경고가 붙는다.

## 푸시 알림 (`tools.notify_push`)
- `python -m tools.notify_push --repo OWNER/NAME --ref refs/heads/main --before SHA --after SHA --pusher NAME --dry-run`: 기본 브랜치 push의 Slack payload만 출력한다(GET만 사용).
- `--before`가 `0000…`이면 새 브랜치로 보고 최근 커밋 최대 10개만 보여 준다.
- 어떤 브랜치에서 실행할지는 `.github/workflows/notify-push.yml`의 `branches:`가 정한다. TODO: 기본 브랜치 이름으로 바꿔야 한다(지금은 `main`).
