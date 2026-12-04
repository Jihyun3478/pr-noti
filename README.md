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
