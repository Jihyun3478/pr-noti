# pr-noti

팀 PR 이벤트를 슬랙으로 알리고, AI 리뷰를 붙이고, 리뷰 병목을 주간으로 측정하는 파이프라인.

## 실행법
1. `python3 -m venv .venv && source .venv/bin/activate` (Python 3.11 이상)
2. `pip install -r requirements.txt`
3. `cp .env.example .env` 후 값을 채운다 (`.env`는 커밋하지 않는다)
4. 테스트: `pytest` (외부 호출은 모두 mock)
5. 스크립트: `python -m tools.<기능> --repo OWNER/NAME --pr N --dry-run`
