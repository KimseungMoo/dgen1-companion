# dgen1-companion

dGEN1(ethOS, Android 15) 실기기를 맥북 옆 Orca 미니 대시보드 겸 물리 하드웨어 컨트롤러로 쓰기 위한 컴패니언 앱과 Mac 로컬 HUD 서버입니다.

## 주요 기능

- **720x720 풀스크린 HUD (`hud.html`, `MainActivity.kt`)**: 화면 꺼짐 방지(`FLAG_KEEP_SCREEN_ON`)와 몰입형 전체 화면으로 Orca 상태, 최근 세션 요약, 활성 워크트리, Codex 쿼터를 표시합니다.
- **멀티 네트워크 자동 연결**: `Tailscale` -> `LAN` -> `ADB reverse` 순으로 `/health`를 탐색해 집 Wi-Fi와 외부 네트워크에서 모두 자동 연결됩니다.
- **3x3 RGB LED · 428x142 보조화면 제어 (`StatusController.kt`)**: 작업 상태 알림, 보조화면 좌/우 터치(LED 소등 · Mac Orca 창 호출), 9칸 LED 집중 타이머를 지원합니다.
- **빨간 물리 버튼 음성 메모 + Mac 로컬 STT (`dashboard_server.py`)**: 빨간 버튼 1회 입력으로 녹음 시작/정지(빠른 2회 입력은 기본 레이저 유지), `whisper-cli`로 한국어 변환 후 `bot:dGEN1`에 전달하며 `dGEN1` 탭에서 대화 내역을 바로 확인합니다.
- **도구 탭 (`Tools`)**: 핸즈프리 자동 전송/TTS 낭독, Mac `agent-voice` 음소거 토글, 9칸 LED 집중 타이머, 공식 `dev.orca.app` 바로 열기 기능을 제공합니다.

## 구성 파일

- `dashboard_server.py`: Mac 로컬 HTTP 서버(`0.0.0.0:8765`, 표준 라이브러리 전용)
- `hud.html`: 720x720 정사각형 · 모바일 · 데스크톱 반응형 대시보드 UI
- `dgen1_status.py`: `agent-voice` 훅에서 호출하는 ADB 상태 전송 및 `.last_status.json` 기록 스크립트
- `start_dashboard.sh`: 수동 실행 및 `adb reverse` 연결 스크립트
- `test_dashboard_server.py`: 서버 파서 및 HTTP API 단위 테스트
- `app/`: Kotlin Android 컴패니언 앱 (`TerminalSDK` 연동)

## 실행 및 빌드

### Mac 서버 실행 및 테스트

```bash
python3 -m unittest test_dashboard_server.py
python3 dashboard_server.py --host 0.0.0.0 --port 8765
```

상시 실행은 `~/Library/LaunchAgents/dev.sunmoo.dgen1-hud.plist`로 관리합니다. 서버 코드나 `hud.html`을 수정한 뒤에는 아래 스크립트로 런타임 디렉토리(`~/.local/share/dgen1-companion`)에 반영하고 서비스를 재로드합니다.

```bash
bash deploy_local.sh
```

### 로컬 STT 모델 준비

```bash
brew install whisper-cpp
mkdir -p models
curl -fL "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin" -o models/ggml-base.bin
```

### Android APK 빌드 및 설치

```bash
export ANDROID_HOME=/opt/homebrew/share/android-commandlinetools
~/.cache/gradle-dist/gradle-8.11.1/bin/gradle :app:assembleDebug
adb install -r app/build/outputs/apk/debug/app-debug.apk
adb shell pm grant dev.sunmoo.dgen1companion android.permission.RECORD_AUDIO
```
