# 프로젝트 목적
팀 PR 이벤트를 슬랙으로 알리고, AI 리뷰를 붙이고, 리뷰 병목을 주간으로 측정하는 파이프라인.
현재는 개인 샌드박스 레포에서 개발 중이다. 팀 레포에는 쓰기 작업을 하지 않는다.

# 기술 규칙
- Python 3.11 이상. 의존성은 requests, PyYAML, pytest 3개만 쓴다. 다른 패키지를 추가하려면 먼저 물어본다.
- 구조: tools/common/*.py (github.py, slack.py, llm.py, diffparse.py), tools/<기능>.py, .github/workflows/*.yml.
- 모든 실행 스크립트는 argparse CLI로 만들고 --dry-run을 지원한다. dry-run은 외부에 쓰지 않고 보낼 내용만 출력한다.
- 워크플로 yml은 얇게 유지한다. 로직은 전부 tools/ 안의 Python에 둔다. 이벤트 값은 환경 변수나 인자로 넘긴다.
- 환경 변수 이름: GITHUB_TOKEN, SLACK_BOT_TOKEN, SLACK_CHANNEL_ID, LLM_API_KEY, LLM_MODEL.
- TARGET_BASE_BRANCH: 저장소 변수. 알림 대상 base 브랜치(샌드박스 main, 팀 레포 backend-dev). 비어 있으면 모든 워크플로가 건너뛴다.
  모델 이름은 코드에 하드코딩하지 않고 LLM_MODEL에서 읽는다.
- 토큰과 키는 로그, 예외 메시지, 슬랙 본문에 절대 출력하지 않는다. .env는 .gitignore에 넣고 .env.example만 커밋한다.

# 역할 분리 원칙 (가장 중요)
- 코드가 하는 일: 데이터 수집, 숫자 계산, 개수 제한, 근거 검증, 전송.
- LLM이 하는 일: 요약, 후보 추출, 판정. 응답은 항상 JSON이고, 파싱이나 검증에 실패하면 폐기한다.
- LLM 호출은 tools/common/llm.py 한 곳만 거친다.

# PR 워크플로 구조
- PR 이벤트 로직은 .github/workflows/pr-noti.yml 한 파일에 job을 나눠 둔다(summary, commits, followup, ai-review).
  concurrency group은 pr-noti-${{ github.event.pull_request.number }}, cancel-in-progress: false.
- 같은 PR에서 빠르게 이벤트가 겹치면 중간 실행이 취소될 수 있다. 그래서 각 기능은 취소된 실행이 있어도 다음 실행이 놓친 것까지 처리하도록 상태(SHA)를 기준으로 동작해야 한다.

# 안전 규칙
- GitHub 리뷰는 event=COMMENT만 사용한다. APPROVE와 REQUEST_CHANGES 코드는 어디에도 두지 않는다.
- 워크플로 permissions는 필요한 최소만 쓴다.
- 테스트는 외부 호출을 mock으로 대체한다. 실제 GitHub나 슬랙 호출은 내가 직접 한다.
- 실제 레포를 대상으로 하는 실험은 GET 요청만 쓴다.
- git commit은 작은 단위로 하되, git push는 하지 않는다.

# 작업 방식
- 시작할 때 구현 계획을 5줄 이내로 먼저 말하고 바로 진행한다.
- 끝나면 만든 파일, 실행 방법, 내가 직접 확인해야 할 것을 정리한다.
- 요구사항에 없는 기능은 추가하지 않는다. 판단이 필요한 지점은 TODO로 남기고 마지막에 알려준다.
- 사용자 대상 문구(슬랙 메시지 등)는 한국어, 코드와 주석은 영어로 쓴다.
