# dgen1-companion

dGEN1(ethOS, Android 15) 실기기를 맥북 옆에서는 **Orca 세션 진행상황·결과 모니터**로, 외부에서는 **봇·세션 최신 메시지에 추천 답변을 원탭으로 골라 답장하는 컨트롤러**로 쓰기 위한 컴패니언 앱과 Mac 로컬 서버입니다.

## 주요 기능 (v2)

- **2탭 720x720 풀스크린 UI (`hud.html`, `MainActivity.kt`)**: `세션`(대기 -> 진행 -> 미확인 완료 순 정렬)과 `봇`(로컬 Orca 봇 최신 대화) 두 화면에 집중합니다.
- **상세 확인 + 2단계 하이브리드 추천 답변 (`dashboard_server.py`)**: 카드를 열면 `orca agent read`로 최신 응답과 진행 중인 도구 단계를 보여주고, 1단계 즉시 규칙 파서 + 2단계 온디맨드 경량 추론 캐시로 맥락에 맞는 추천 답변을 제공합니다.
- **오터치 방지 원탭 전송 + 예외 직접 입력**: 추천 답변 탭 시 1.5초 취소 가능 전송 배너 후 `orca agent send`(터미널 세션은 `orchestration send`)로 전달하며, 필요할 때만 `직접 입력` 창을 펼쳐 짧게 답장할 수 있습니다.
- **3x3 RGB LED · 428x142 보조화면 · 빨간 버튼 연동 (`StatusController.kt`)**:
  - LED: 응답 대기(전체 주황) > 진행 중(진행 세션 수만큼 파랑 점등) > 방금 완료(초록 점멸 후 중앙 1칸 유지)
  - 보조화면: 최우선 1건 상태 요약, 좌측 터치 알림 소등, 우측 터치 Mac Orca 포커스
  - 빨간 버튼: 1회 입력 시 최우선 대기/새 결과 카드 바로 열기·닫기 (빠른 2회 입력은 기본 레이저 유지)
- **멀티 네트워크 자동 연결**: `Tailscale` -> `LAN` -> `ADB reverse` 순으로 `/health`를 탐색해 집 Wi-Fi와 외부 네트워크에서 모두 자동 연결됩니다.

## 구성 파일

- `dashboard_server.py`: Mac 로컬 HTTP 서버(`0.0.0.0:8765`, 표준 라이브러리 전용)
- `hud.html`: 720x720 정사각형 · 모바일 반응형 2탭 UI 및 상세/추천 답변 시트
- `dgen1_status.py`: ADB 상태 브로드캐스트 및 `.last_status.json` 기록 스크립트
- `deploy_local.sh`: `~/.local/share/dgen1-companion` 런타임 동기화 및 LaunchAgent 재로드 스크립트
- `test_dashboard_server.py`: 서버 파서, 추천 답변 엔진, HTTP API 단위 테스트
- `app/`: Kotlin Android 컴패니언 앱 (`TerminalSDK` 연동)
- `docs/intent/companion-purpose.md`: 확정된 제품 의도 문서
- `docs/spec/companion-v2-spec.md`: v2 상세 설계 스펙

## 실행 및 빌드

### Mac 서버 실행 및 테스트

```bash
python3 -m unittest test_dashboard_server.py
python3 dashboard_server.py --host 0.0.0.0 --port 8765
```

상시 실행은 `~/Library/LaunchAgents/dev.sunmoo.dgen1-hud.plist`로 관리합니다. 서버 코드나 `hud.html`을 수정한 뒤에는 아래 스크립트로 반영하고 서비스를 재로드합니다.

```bash
bash deploy_local.sh
```

### Android APK 빌드 및 설치

```bash
export ANDROID_HOME=/opt/homebrew/share/android-commandlinetools
~/.cache/gradle-dist/gradle-8.11.1/bin/gradle :app:assembleDebug
adb install -r app/build/outputs/apk/debug/app-debug.apk
```
