# dgen1-companion

[English](README.md) | 한국어

dGEN1(ethOS, Android 15) 실기기를 맥북 옆에서는 **Orca 세션 진행상황·결과 모니터**로, 외부에서는 **봇·세션 최신 메시지에 추천 답변을 원탭으로 골라 답장하는 컨트롤러**로 쓰기 위한 컴패니언 앱과 Mac 로컬 서버입니다.

## 주요 기능 (v2)

- **2탭 720x720 풀스크린 HUD (`hud.html`, `MainActivity.kt`)**: **세션**(`세션`: 대기 -> 진행 -> 미확인 완료 -> 최근 완료 순 정렬)과 **봇**(`봇`: 로컬 Orca 봇 최신 대화) 두 화면에 집중합니다.
- **상세 확인 + 2단계 하이브리드 추천 답변 (`dashboard_server.py`)**: 카드를 열면 `orca agent read`로 전체 응답과 진행 중인 도구 단계를 불러오고, 1단계 즉시 규칙 파서와 2단계 온디맨드 경량 추론 캐시로 맥락에 맞는 추천 답변을 제공합니다.
- **오터치 방지 원탭 전송 + 예외 직접 입력**: 추천 답변을 탭하면 1.5초 취소 가능 전송 배너 후 `orca agent send`(터미널 세션은 `orca orchestration send`)로 전달합니다. 필요할 때만 직접 입력 창을 펼쳐 짧게 답장할 수 있습니다.
- **3x3 RGB LED · 428x142 보조화면 · 빨간 버튼 연동 (`StatusController.kt`)**:
  - **LED**: 응답 대기(전체 주황) > 진행 중(진행 세션 수만큼 파랑 점등, 최대 9칸) > 방금 완료(초록 점멸 후 중앙 1칸 유지)
  - **보조화면**: 최우선 1건 상태 요약 표시, 좌측 터치 시 알림 소등, 우측 터치 시 Mac Orca 창 포커스
  - **빨간 물리 버튼**: 1회 입력 시 최우선 대기/미확인 카드 바로 열기·닫기 (빠른 2회 입력은 dGEN1 기본 레이저 유지)
- **멀티 네트워크 자동 연결**: 저장된 사용자 주소, Tailscale, LAN, `127.0.0.1:8765`(`adb reverse`) 순으로 `/health`를 탐색해 자동 연결됩니다.

## 간편 설치 및 실행 가이드

### 사전 요구사항

- **macOS** 및 [Orca](https://dev.orca.app) 설치 (`PATH` 또는 `/Applications/Orca.app/Contents/Resources/bin/orca`에 `orca` CLI 존재)
- **Python 3** (표준 라이브러리만 사용하며 별도 `pip install` 불필요)
- **선택 사항**:
  - `adb` (Android Platform Tools): USB 디버깅 및 APK 설치용
  - Android SDK + Gradle 8.11.1 (또는 Android Studio): Android 앱 빌드용
  - [Tailscale](https://tailscale.com): 외부 네트워크 원격 접속용
  - `agy` CLI: 2단계 AI 추천 답변 생성용

### 1. Mac 서버 설치 및 실행

#### 방법 A: Homebrew 설치 (권장)

```bash
brew install KimseungMoo/tap/dgen1-companion

# 백그라운드 상시 실행 (macOS LaunchAgent 자동 등록)
brew services start dgen1-companion
```

포그라운드로 직접 실행하려면 아래 명령을 사용합니다.

```bash
dgen1-companion --host 0.0.0.0 --port 8765
```

#### 방법 B: 저장소 클론 후 직접 실행

```bash
git clone https://github.com/KimseungMoo/dgen1-companion.git
cd dgen1-companion

# 단위 테스트 실행
python3 -m unittest test_dashboard_server.py

# 서버 실행 (0.0.0.0:8765)
python3 dashboard_server.py --host 0.0.0.0 --port 8765
```

브라우저에서 `http://127.0.0.1:8765` (또는 `http://127.0.0.1:8765/health`)를 열어 Orca 상태가 정상 조회되는지 확인합니다.

### 2. dGEN1에 Android 앱 설치

- **방법 A: 사전 빌드된 APK 설치 (가장 빠름)**: [GitHub Releases](https://github.com/KimseungMoo/dgen1-companion/releases/latest)에서 최신 APK를 내려받아 ADB로 설치합니다.

```bash
gh release download -R KimseungMoo/dgen1-companion -p "*.apk"
adb install -r dgen1-companion-*.apk
```

- **방법 B: 소스에서 직접 빌드 (Android Studio 또는 CLI)**:
  - Android Studio에서 저장소 폴더를 열어 Gradle 동기화 후 `:app`을 실행하거나, CLI로 빌드합니다.

```bash
export ANDROID_HOME=/opt/homebrew/share/android-commandlinetools
gradle :app:assembleDebug
# 로컬에 Gradle 8.11.1 배포본이 있는 경우:
# ~/.cache/gradle-dist/gradle-8.11.1/bin/gradle :app:assembleDebug

adb install -r app/build/outputs/apk/debug/app-debug.apk
```

> **참고**: 코드를 수정하지 않아도 Mac 주소를 연결할 수 있습니다. 앱의 **Orca Offline** 화면 입력창에 Mac의 `<IP>:8765`를 입력하고 **Connect**를 누르면 기기에 저장됩니다. (빌드 시 기본 주소를 바꾸고 싶다면 [`MainActivity.kt`](app/src/main/java/dev/sunmoo/dgen1companion/MainActivity.kt)의 `DEFAULT_ENDPOINTS`를 수정하세요.)

### 3. dGEN1과 Mac 연결

- **USB 연결 (`adb reverse`, 가장 빠른 로컬 테스트)**:

```bash
adb reverse tcp:8765 tcp:8765
adb shell am start -n dev.sunmoo.dgen1companion/.MainActivity
```

또는 [`start_dashboard.sh`](start_dashboard.sh)를 실행하면 서버 기동, `adb reverse`, 앱 실행을 한 번에 처리합니다(필요 시 `DGEN1_SERIAL`, `DGEN1_WIFI` 환경 변수 지정).

- **Wi-Fi (LAN) 또는 Tailscale 연결 (무선 / 외출 시)**:
  1. Mac 서버를 `--host 0.0.0.0`으로 실행합니다.
  2. Mac과 dGEN1이 같은 Wi-Fi 또는 Tailscale 네트워크에 연결되어 있는지 확인합니다.
  3. dGEN1 앱의 **Orca Offline** 입력창에 `<Mac IP>:8765`를 입력하고 **Connect**를 누릅니다.

> **보안 안내**: 모든 `/api/*` 경로는 루프백, 사설 LAN, Tailscale CGNAT(`100.64.0.0/10`) IP만 허용합니다. `DGEN1_HUD_TOKEN`을 설정하면 `X-HUD-Token` 헤더 또는 `?token=` 쿼리 토큰 인증을 추가로 요구합니다.

### 4. macOS 상시 백그라운드 실행 (LaunchAgent, 선택)

macOS TCC 정책으로 인해 백그라운드 `LaunchAgent`는 `~/Documents` 폴더를 직접 읽지 못할 수 있습니다. [`deploy_local.sh`](deploy_local.sh)를 사용하면 런타임 파일(`dashboard_server.py`, `hud.html`, `dgen1_status.py`)을 `~/.local/share/dgen1-companion`으로 동기화하고 LaunchAgent를 재로드합니다.

아래 명령으로 `~/Library/LaunchAgents/dev.sunmoo.dgen1-hud.plist`를 생성한 뒤 배포 스크립트를 실행합니다.

```bash
mkdir -p ~/Library/LaunchAgents
cat <<EOF > ~/Library/LaunchAgents/dev.sunmoo.dgen1-hud.plist
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>dev.sunmoo.dgen1-hud</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>${HOME}/.local/share/dgen1-companion/dashboard_server.py</string>
    <string>--host</string>
    <string>0.0.0.0</string>
    <string>--port</string>
    <string>8765</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${HOME}/.local/share/dgen1-companion</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>${HOME}</string>
    <key>PATH</key>
    <string>${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/Applications/Orca.app/Contents/Resources/bin</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/tmp/dgen1-dashboard.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/dgen1-dashboard.log</string>
</dict>
</plist>
EOF

bash deploy_local.sh
```

동작 로그는 `/tmp/dgen1-dashboard.log`에서 확인할 수 있습니다.

## 환경 변수

| 변수명 | 기본값 | 설명 |
| :--- | :--- | :--- |
| `DGEN1_DASH_HOST` | `0.0.0.0` | 서버 바인딩 호스트 |
| `DGEN1_DASH_PORT` | `8765` | 서버 바인딩 포트 |
| `DGEN1_HUD_TOKEN` | _(비어 있음)_ | 설정 시 `X-HUD-Token` 또는 `?token=` 인증 활성화 |
| `DGEN1_LAST_STATUS_PATH` | 스크립트 옆 `.last_status.json` | LED·보조화면 상태 JSON 저장 경로 오버라이드 |
| `ORCA_CLI_COMMAND` | 자동 탐색 | `orca` CLI 실행 파일 경로 |
| `DGEN1_AGY_BIN` | 자동 탐색 | 2단계 추천 답변용 `agy` CLI 경로 |
| `DGEN1_SUGGEST_MODEL` | 기본 경량 모델 | 2단계 추천 답변 생성에 사용할 모델 오버라이드 |
| `DGEN1_SERIAL` | `dG1408294YZL` | 보조 스크립트용 USB ADB 기기 시리얼 |
| `DGEN1_WIFI` | `192.168.0.228:5555` | 보조 스크립트용 무선 ADB 주소 |

## 구성 파일

- `dashboard_server.py`: Mac 로컬 HTTP 서버(`0.0.0.0:8765`, 표준 라이브러리 전용)
- `hud.html`: 720x720 정사각형 및 모바일 반응형 2탭 웹 UI
- `dgen1_status.py`: ADB 상태 브로드캐스트 및 `.last_status.json` 기록 스크립트
- `deploy_local.sh`: `~/.local/share/dgen1-companion` 런타임 동기화 및 LaunchAgent 재로드 스크립트
- `start_dashboard.sh`: 서버 실행, `adb reverse`, 앱 실행 일괄 스크립트
- `test_dashboard_server.py`: 서버 파서, 추천 답변 엔진, HTTP API 단위 테스트
- `app/`: Kotlin Android 컴패니언 앱 (`TerminalSDK` 연동)
- `docs/intent/companion-purpose.md`: 확정된 제품 의도 문서
- `docs/spec/companion-v2-spec.md`: v2 상세 설계 스펙
