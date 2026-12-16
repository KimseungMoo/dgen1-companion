# dgen1-companion v2 용도 재정의 및 전면 재설계

- **날짜**: 2026-12-12
- **유형**: `feat` (제품 용도 재정의 및 v2 구현)

## 변경 요약

기존 v1(맥북 옆 일반 HUD, 쿼터 위젯, 집중 타이머, `bot:dGEN1` 고정 음성 메모)을 걷어내고, dGEN1을 **책상 옆 세션 진행·결과 모니터**이자 **외부 봇·세션 추천 답변 원탭 컨트롤러**로 전면 재설계했다.

- **문서화**:
  - `docs/intent/companion-purpose.md`: 인터뷰 기반으로 확정된 의도 문서 작성
  - `docs/spec/companion-v2-spec.md`: 공식 Orca CLI 실측 기반 v2 상세 스펙 및 4가지 확정 결정 기록
- **Mac 로컬 서버 (`dashboard_server.py`)**:
  - `orca agent list`, `orca worktree ps`, `orca bot list`, `orca bot chats`, `orca agent read`, `orca agent send` 등 공식 CLI 기반 읽기/쓰기 경로로 전환
  - `GET /api/overview`, `GET /api/item/<id>`, `GET /api/item/<id>/suggestions`, `POST /api/reply` 신설 및 모든 `/api/*` 경로에 사설/Tailscale IP 및 선택 토큰 접근 제어 적용
  - 2단계 하이브리드 추천 답변 엔진 구현: 1단계 즉시 규칙 파서(번호·알파벳 선택지, 권장안, 승인 질문) + 2단계 온디맨드 경량 추론 및 메시지 해시 캐시
  - 기존 부가 기능(집중 타이머, 쿼터 수집, `whisper-cli` 음성 전사, `agent-voice` 음소거 토글, `bot:dGEN1` 고정 채팅) 제거
- **프론트엔드 UI (`hud.html`)**:
  - 720x720 정사각형·모바일 반응형 2탭(`세션` / `봇`) + 공용 상세/추천 답변 시트로 재작성
  - 오터치 방지 1.5초 취소 가능 전송 배너, 진행 중 도구 단계 표시, 예외용 접이식 직접 입력창 구현
  - 빨간 물리 버튼 단일 입력(`window.onRedKeyPress`)으로 최우선 대기·새 결과 카드 바로 열기/닫기 연결
- **Android 앱 (`MainActivity.kt`, `StatusController.kt`, `AndroidManifest.xml`)**:
  - `AudioRecord`, PCM/WAV 업로드, `TextToSpeech`, `RECORD_AUDIO` 권한 제거
  - 3x3 LED 세대 카운터(`AtomicLong`)를 도입해 완료 점멸 지연 중 최신 상태가 덮어쓰이지 않도록 보완하고, 진행 세션 수 파랑 N칸 표시·미확인 완료 중앙 1칸 표시·보조화면 좌측 소등 서버 동기화 추가

## 핵심 판단 및 기각 대안

1. **추천 답변 생성 (1A 채택)**: 1단계 규칙 파서 + 2단계 온디맨드 경량 추론 캐시 채택.
   - 기각: 규칙 파서 전용(자유형 봇 메시지 대응력 부족), 폴링마다 사전 생성(지연 및 쿼터 낭비).
2. **오터치 방지 (2A 채택)**: 추천 답변 탭 시 1.5초 취소 가능 배너 후 전송 채택.
   - 기각: 1탭 즉시 전송(작은 화면 스크롤 중 오터치 위험).
3. **빨간 버튼 역할 (3A 채택)**: 최우선 대기·새 결과 카드 바로 열기/닫기 채택(더블탭 기본 레이저 유지).
   - 기각: 탭 전환 전용 또는 단순 새로고침.
4. **대상 범위 (4A 채택)**: v2.0은 로컬 세션 및 로컬 봇에 집중하고 원격 페어링 서버(`onj-macbook-pro`)는 v2.1로 분리.

## 검증 근거

- **단위 테스트**: `python3 -m unittest -v test_dashboard_server.py` 10건 전부 통과 (파서, 봇 대화 병합, 추천 답변 추출·캐시, 채팅/터미널 답변 전송 및 중복 방지, GET 토큰 접근 제어, LED 우선순위·동기화 키 변경).
- **실서버 검증**: `bash deploy_local.sh`로 `~/.local/share/dgen1-companion` 배포 및 `dev.sunmoo.dgen1-hud` LaunchAgent 재로드 후 `GET /health` (`2.0`) 및 `GET /api/overview` 실데이터 응답 확인.
- **교차 리뷰 반영**: 독립 diff 리뷰에서 지적된 6건(P1 3건: `/api/item/` 접근 제어 누락, `StatusController` 완료 애니메이션 경합, `orca bot chats` 누락 / P2 3건: 소등 후 동기화 키 처리, 미확인 대기 항목 우선 선택, 동기화 키 내용 해시 포함) 전부 수정 후 재검증.
- **Android APK 빌드 및 실기기 설치 (2026-12-15 추가 검증)**: `StatusController.clearAll` `suspend` 보완 및 `versionCode=2` / `versionName=2.0.0` 갱신 후 Gradle 8.11.1로 `:app:assembleDebug` 빌드 성공, USB 연결된 dGEN1(`dG1408294YZL`)에 설치·`adb reverse tcp:8765`·`MainActivity` 실행 확인.
