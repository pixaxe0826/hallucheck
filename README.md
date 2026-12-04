# 🔎 hallucheck — LLM 답변 환각 및 로컬 파일 인용 검증기

Claude·ChatGPT 등 **AI의 답변이 실제 근거와 일치하는지** 검증하는 도구입니다.

> ### 📥 Windows 단일 실행파일 다운로드 (Python 설치 불필요!)
> - **[최신 버전 `hallucheck.exe` 바로 다운로드](https://github.com/pixaxe0826/hallucheck/releases/latest/download/hallucheck.exe)** · [전체 Releases 목록 보기](https://github.com/pixaxe0826/hallucheck/releases)
> - 다운로드한 **`hallucheck.exe` 하나만 더블클릭**하면 콘솔 창 없이 바로 우측 오버레이 사이드바가 실행됩니다.
> - 상단 **`⚙️ 설정`** 버튼에서 OpenAI / Gemini API 키 입력, 검증 모델 선택, **`🤖 Claude 앱 연동`** 등록까지 모두 클릭만으로 완료할 수 있습니다 (설정·검증 기록은 `%LOCALAPPDATA%\hallucheck`에 자동 보존되며, 실행파일 옆에 `.env`를 두면 포터블 모드로 동작합니다).

1. **📎 로컬 파일 인용 검증 (`--local` / `Ctrl+Alt+J` / Claude MCP 연동)**
   - 답변에 적힌 `(근거: 파일명, 위치)` 표기를 파싱해 **① 파일 존재 여부 → ② 위치(페이지·줄·섹션·문단·표·함수) 존재 여부 → ③ 원문 내용·인용문·수치·부정어 일치 여부**를 3단계로 대조합니다.
   - 지원 형식: **PDF** (인쇄 쪽 번호 + 실제 페이지 동시 확인), **Markdown**, **코드** (Python AST / 주요 언어 심볼·줄 번호), **HWPX** (한글 개방형 문서: 구역·개요·문단·표·쪽 나눔), **DOCX** (스타일 제목·문단·표·렌더링 쪽 나눔)
   - **그때그때 부여하는 폴더 권한**: 미리 전체 디스크를 열어두지 않고, 검증할 때마다 Windows 최상위 팝업 창에서 **`이번 1회만 허용`** 또는 **`이번 세션 동안 허용`** 으로 안전하게 권한을 부여·회수합니다.
2. **🌐 웹 검색 기반 팩트체크 (기본 모드 / `Ctrl+Alt+H`)**
   - 일반 지식 답변을 사실 주장 단위로 쪼개 웹 검색으로 찬·반 근거를 모으고 판정합니다.

---

## PDF·DOCX·HWPX 문서 내용 검증

앱의 **문서 열어 검증**에서 파일을 선택하면 본문을 파싱하고 검증합니다. 옆의 선택 상자에서 방식을 고를 수 있습니다.

- **통합 (로컬·웹)**: 문서에 적힌 로컬 파일·웹 URL 인용을 원문과 대조하고, 출처 없는 내용에서 사실 주장을 뽑아 웹 검색으로 검증합니다.
- **로컬 인용**: 문서의 로컬 파일 인용을 승인된 폴더에서 대조합니다.
- **웹 검증**: 인용 URL을 직접 가져오고 나머지 사실 주장은 웹 검색으로 검증합니다. 로컬 근거 폴더를 요청하지 않습니다.

원본 문서의 페이지·문단·표 위치, 원문 발췌, 웹 출처를 하나의 결과·기록·피드백 프롬프트로 저장합니다.
Word·한글 문서에 확정된 페이지 정보가 없으면 페이지 미확정으로 알리고 본문 구간·문단·표 기준으로 표시합니다.
긴 본문은 여러 묶음으로 처리하며, 분석한 묶음 수와 묶음당 주장 추출 한도(기존 `HC_MAX_CLAIMS`, 기본 12개)를 표시합니다.
한도에 도달하거나 일부 분석이 실패하면 미확인 범위를 경고합니다. 모든 문장의 정확성을 보장하는 검사는 아닙니다.

파일 선택은 입력 문서만 읽는 동작이며 주변 폴더의 접근 권한을 자동으로 추가하지 않습니다. 로컬 근거 파일은 기존 폴더 승인이 필요합니다.
웹 검색·의미 판정에는 기존 API 키·모델 설정을 사용합니다. API 키가 없거나 결정적 전용 모드이면 출처 없는 주장의 웹 검색을 **NOT RUN**으로 표시합니다.
스캔·암호 PDF 또는 이미지 속 글자는 OCR 없이 읽지 못할 수 있습니다. 일부 PDF 페이지에서 본문을 추출하지 못하면 해당 페이지를 별도 경고합니다.

CLI: `python -m hallucheck --document 보고서.pdf --document-mode auto`.
기존 `--file 보고서.docx`도 문서 형식을 자동 감지합니다. MCP에서는 승인된 파일을 `verify_document`에 전달합니다.

## 로컬·웹 인용 통합 검증

오버레이의 **통합 검증** 버튼은 답변의 로컬 파일과 웹 URL 인용을 한 번에 대조합니다.
복사 자동 감시를 켜면 기본 **인용 자동 (로컬 파일 + 웹 URL 원문)** 모드에서도 실행됩니다.

- 로컬 파일은 승인한 폴더 안에서 읽습니다. 웹 URL은 해당 페이지·파일을 직접 다운로드해 같은 답변의 주장과 병렬 대조합니다.
- 웹 HTML 본문과 PDF·Markdown·텍스트·코드·DOCX·HWPX 문서를 읽습니다. PDF 페이지, 줄 번호, 웹 제목 앵커를 해석하며, 해석할 수 없는 웹 부분 앵커는 전체 원문 확인으로 구분합니다.
- 결과·원문 발췌·출처 URL·수집 시각을 한 리포트와 기록에 저장합니다. 로컬 파일 내용으로 웹 검색을 수행하지 않습니다.
- 공개 HTTP(S) URL을 사용하며 파일당 16 MiB, 다운로드 25초 한도입니다. 로그인·접근 차단·지원하지 않는 형식·JavaScript 렌더링이 필요한 페이지는 **웹 확인 불가**로 남길 수 있습니다.
- 의미 판정은 기존 API 키·모델 설정을 사용합니다. 결정적 검사만 실행해도 웹 자료 다운로드는 수행합니다. URL이 없는 일반 사실의 검색 검증은 **웹 검색** 버튼을 사용합니다.

CLI: `python -m hallucheck --combined --clipboard` (API 호출 없이 대조: `--deterministic`).
MCP: `verify_citations`가 통합 인용 검사이며, 기존 `verify_local_citations`와 `verify_web_claims`도 유지합니다.

## macOS · Linux 설치와 실행

패키지의 일반 실행은 **별도 콘솔/터미널 창 없이** 오버레이를 시작합니다.
Windows는 실행 중인 hallucheck 아이콘을 작업 표시줄에 고정해 다시 실행할 수 있으며,
macOS는 `hallucheck.app`을 Dock에 유지하면 됩니다. Linux는 최초 GUI 실행 시 사용자 앱 메뉴에
`hallucheck` 실행 항목(`Terminal=false`)을 등록하므로 앱 메뉴/독에서 실행·고정할 수 있습니다.
Linux에서는 실행파일을 유지할 폴더에 먼저 압축을 푼 뒤 시작하세요.
macOS·Linux에서 터미널로 GUI를 실행해도 독립 백그라운드 프로세스로 전환됩니다.
macOS에서는 Retina의 논리 좌표를 사용하고 메뉴 막대·Dock을 제외한 영역에 창을 맞춥니다.
버튼 색상을 직접 렌더링하며, 상단 도구를 두 줄로 배치하고 설정 폼은 스크롤할 수 있습니다.
CLI·단축키 상주 모드와 MCP의 표준 입출력 연결은 유지됩니다.

Windows 외에 **macOS Apple Silicon(arm64) / Intel(x64), Linux x64**를 지원합니다.
배포 빌드 기준은 macOS 15, Ubuntu 24.04(glibc 2.39)이며 다른 OS 버전은 별도 검증하지 않습니다.
Ubuntu 22.04에서는 배율 변경 중 이모지 라벨 렌더링 충돌이 확인되어 배포 기준에서 제외합니다.
PyMuPDF·cryptography는 CPU에 맞는 공식 바이너리 휠 중 최신 호환 버전을 설치합니다.
현재 Intel Mac에서는 PyMuPDF 1.x가 선택되며, 소스 빌드된 cryptography와 번들 OpenSSL의 충돌도 방지합니다.
[Actions의 Build & Check Desktop Apps](https://github.com/pixaxe0826/hallucheck/actions/workflows/release.yml)에서
플랫폼별 테스트·GUI 통합 검사·네이티브 빌드·패키징 자체 검사·MCP stdio 초기화 검사 후 아티팩트를 생성합니다.
태그 릴리스에는 `hallucheck.exe`, `hallucheck-macos-arm64.tar.gz`,
`hallucheck-macos-x64.tar.gz`, `hallucheck-linux-x64.tar.gz`가 함께 첨부됩니다.

```bash
# macOS: 자신의 CPU에 맞는 압축 파일 해제 후 앱 실행
tar -xzf hallucheck-macos-arm64.tar.gz
open hallucheck.app
# CLI / MCP 등록은 앱 내부 실행파일 사용 (앱을 최종 설치 위치로 옮긴 뒤 등록)
./hallucheck.app/Contents/MacOS/hallucheck --install-claude

# Linux (Ubuntu/Debian): 클립보드 및 한글 글꼴
sudo apt-get install xclip fonts-noto-cjk
# Wayland를 사용한다면: sudo apt-get install wl-clipboard
tar -xzf hallucheck-linux-x64.tar.gz
./hallucheck --overlay
```

- macOS 앱은 **ad-hoc 서명**이며 Apple Developer ID 서명·공증은 포함하지 않습니다. 다운로드한 앱은 시스템의 실행 허용 절차가 필요할 수 있습니다.
- macOS `--hotkey`는 시스템 설정에서 앱/터미널의 **입력 모니터링·손쉬운 사용 권한**이 필요할 수 있습니다.
- Linux `--hotkey`는 X11에서 지원합니다. **Wayland**에서는 데스크톱의 사용자 지정 단축키에 `hallucheck --local --clipboard` 또는 `hallucheck --clipboard`를 등록하세요. 클립보드와 수동 검증은 Wayland에서도 지원합니다. 전역 단축키의 OS 제약은 [pynput 문서](https://pynput.readthedocs.io/en/stable/limitations.html)를 따릅니다.
- Linux에는 공식 Claude Desktop 배포를 전제하지 않습니다. `--install-claude`는 호환 클라이언트용 `$XDG_CONFIG_HOME/Claude/claude_desktop_config.json`(기본 `~/.config/Claude/`)을 생성합니다.
- 패키지의 설정·기록은 macOS `~/Library/Application Support/hallucheck`, Linux `$XDG_DATA_HOME/hallucheck`(기본 `~/.local/share/hallucheck`)에 저장됩니다. Windows의 기존 경로와 `.env` 인접 포터블 모드는 유지합니다.
- 소스 실행은 Python 3.12와 Tk가 필요합니다. Ubuntu/Debian은 `python3-tk`, macOS는 Tk가 포함된 Python 배포를 사용하세요. `python -m pip install -r requirements.txt` 후 `python -m hallucheck --overlay`로 실행합니다.

### 승인 폴더 전체 색인

승인된 세션/1회 폴더의 하위 파일 색인에서 **300,000개 상한을 제거**했습니다.
파일 개수와 깊이에 따른 중단 없이 탐색하고, 겹치는 승인 루트·심볼릭 링크·Windows 정션은
실제 경로로 중복 방문과 순환을 차단합니다. 색인은 메모리에 보관하므로 큰 트리는 시간과 메모리가 더 필요합니다.
기존 보안·대상 정책(민감 파일, `.git`·`node_modules`·가상환경 등 의존성/캐시 폴더,
바이너리/미디어 제외, 허용 폴더 밖 링크 차단, 클라우드 전용 파일 내용 읽기 차단)은 유지됩니다.

---

## 🧭 동적 모델 라우팅 & OpenAI · Gemini 멀티 백엔드

검증 건마다 무조건 무거운 모델을 부르지 않고, **표준/라우터 모델(`gpt-6.1-terra` 또는 `gemini-2.5-flash`)이 먼저 검증 대상의 복잡도와 원본 크기를 판단해** 최적의 모델을 호출합니다.
`OPENAI_API_KEY`와 `GEMINI_API_KEY` 중 **하나만 연결해도 전 과정이 동작**하며, 둘 다 연결해 **하이브리드(예: Google 검색 그라운딩 + GPT-6 판정)** 로 조합할 수도 있습니다.

| 단계 / 상황 | OpenAI 프리셋 | Gemini 프리셋 | 역할 |
|---|---|---|---|
| 주장 분해 · 웹 검색 수집 · 단순 사실 확인 | **`gpt-6-luna`** | **`gemini-2.5-flash-lite`** | 초경량·초고속 추출 및 직관적 단문 사실 대조 |
| **모델 라우팅 판단** + 일반 문서·표 판정 | **`gpt-6.1-terra`** | **`gemini-2.5-flash`** | 어떤 판정 모델을 부를지 결정하고, 표준 PDF·HWPX·DOCX·MD 문단/표를 판정 |
| 복잡한 **특정 코드 항목** · **대용량/고복잡도 문서** | **`gpt-6.1-sol`** | **`gemini-2.5-pro`** | 인용된 특정 함수·메서드·줄 구간 내부의 분기·수식·예외 로직 확인, 또는 수천~수만 자 규모의 다중 조건 원본 문서 판정 *(전체 코드베이스 리뷰·검증은 도구 영역 밖이므로 수행하지 않음)* |

---

## 설치 및 API 키 · 모델 GUI 설정

```powershell
pip install -r requirements.txt

# GUI 설정창 열기 (OpenAI / Gemini API 키 연결 확인, 사용 가능 모델 조회, 프리셋·화면 크기 배율 설정)
python -m hallucheck --settings
```

오버레이 실행 중에도 상단 헤더의 **`⚙️ 설정`** 버튼을 누르면 언제든 API 키·검증 모델·화면 글자 크기를 바꾸고 **재시작 없이 즉시 적용**할 수 있습니다.

---

## ⚡ Claude Desktop 앱에 바로 붙이기 (추천)

최초 1회 아래 명령만 실행하면 Claude Desktop 설정(`claude_desktop_config.json`, 일반 설치 및 Microsoft Store MSIX 경로 모두 자동 감지)에 `hallucheck` MCP 서버가 등록됩니다.

```powershell
python -m hallucheck --install-claude
```

그다음 **Claude Desktop을 완전히 종료(시스템 트레이 포함) 후 다시 실행**하세요.

### Claude 앱 안에서 쓰는 법
- **로컬 문서 읽고 인용 답변 받기**: *"내 문서 폴더의 `사업계획서.hwpx` 읽고 핵심 예산 요약해줘"* → 화면에 **폴더 권한 승인 창**이 뜨면 폴더를 골라 `이번 1회만 허용` 또는 `이번 세션 동안 허용` 클릭 → Claude가 문서를 읽고 `(근거: 사업계획서.hwpx, 표 1)` 형태로 답변
- **방금 답변 검증하기**: *"방금 답변 로컬 파일이랑 실제로 맞는지 검증해줘"* → `verify_citations` 도구가 실행되어 파일·위치·인용문·수치를 대조하고 브라우저에 상세 하이라이트 리포트를 띄움
- **권한 확인 / 즉시 회수**: *"지금 허용된 폴더 권한 다 회수해줘"* (`manage_folder_permissions`)

---

## 🖥️ 우측 오버레이 사이드바 실행 (추천 — 복사 한 번으로 자동 검증!)

화면 오른쪽 가장자리에 항상 위(Always-on-top)로 떠 있는 **슬림 오버레이 사이드바**를 띄웁니다.
Claude·ChatGPT 앱에서 답변 아래 **복사 아이콘(📋)** 을 누르는 순간 자동으로 감지해 검증 카드를 띄워줍니다.

```powershell
# 콘솔 창 없이 깔끔하게 오버레이만 띄우기 (탐색기에서 run_overlay.bat 더블클릭도 가능!)
.\run_overlay.bat

# 또는 터미널에서 직접 실행
python -m hallucheck --overlay
```

- **📋 구현 세션 전달용 피드백 프롬프트 원클릭 복사**:
  - 검증이 끝나면 오버레이 상단의 **`📋 구현 세션용 피드백 프롬프트 복사`** 버튼(및 **`🔍 보기/편집`** 모달, HTML 리포트 상단 복사 버튼)이 활성화됩니다.
  - 환각·수치 충돌·파일/위치 오류·누락 근거와 실제 원문 발췌를 **하나의 구조화된 재검토/수정 지시 프롬프트**로 자동 합성해 클립보드에 담아주므로, 원래 구현 세션에 그대로 `Ctrl+V`만 하면 됩니다 (오버레이 감시기가 자체 피드백 프롬프트는 다시 재검증하지 않도록 루프 방지 처리됨).
- **⚙️ API 키 · 모델 · 화면 배율 설정창 (`⚙️ 설정`)**:
  - OpenAI / Gemini API 키 입력 및 **실시간 연결 확인 & 모델 목록 불러오기**, 원클릭 프리셋(`GPT-6 믹스` / `Gemini 단독 믹스` / `하이브리드`), 화면 글자·창 배율 조절을 지원합니다.
- **🖥️ 4K / QHD / FHD 해상도 자동 스케일링**:
  - 모니터 물리 해상도와 Windows DPI 배율을 함께 감지해 4K(3840×2160) 고해상도 화면에서도 글씨와 사이드바 폭이 작아지지 않도록 자동 확대 렌더링합니다.
- **투명도 직접 선택 및 유지**:
  - 헤더의 `96% ▾` 메뉴에서 **100·96·90·80·70·60%** 중 원하는 불투명도를 선택합니다. 선택값은 다음 실행에도 유지됩니다.
- **접기/펼치기 (`» 접기`) 및 접힌 버튼 자유 이동**:
  - 평소엔 작은 플로팅 알약 버튼(`⠿ 🔎 대기 중  «`)으로 접어둘 수 있으며, **접힌 상태에서도 마우스로 드래그해 원하는 화면 위치로 자유롭게 옮길 수 있습니다** (위치는 다음 실행에도 자동 유지, 제자리 클릭 시 다시 펼쳐짐).
- **⏸️ 수동/자동 모드 선택 (기본값: 복사 자동 감시 꺼짐)**:
  - 평상시 클립보드 복사와 간섭하지 않도록 시작 시 `복사(📋) 자동 감시`는 **꺼진 상태**로 시작합니다 (`[📎 통합 검증]` / `[🌐 웹 검색]` 클릭 시 실행, 원할 때만 체크박스를 켜서 복사 즉시 자동 검증).
- **🕘 이전 검증 기록 열람 (`🕘 기록` 서랍 & `--history`)**:
  - 오버레이 상단의 **`🕘 기록 (N)`** 버튼을 누르면 과거 로컬·웹 검증 이력이 최신순으로 펼쳐지며, 클릭 한 번으로 당시 검증 카드와 피드백 프롬프트, 전체 리포트를 그대로 다시 불러오거나 삭제할 수 있습니다.
- **🔒 세션 허용 폴더 영구 유지 (회수 전까지)**:
  - **`+ 세션`** 으로 허용한 폴더는 다음 실행(오버레이 재실행, Claude MCP, CLI)에서도 자동으로 유지됩니다 (`+ 1회` 권한은 해당 검증 직후 자동 소멸, `회수` 클릭 시 영구 목록에서도 즉시 해제).
- **Claude MCP 자동 연동**: 오버레이가 켜져 있으면 Claude 앱 내부에서 MCP 검증 도구를 호출했을 때도 브라우저 새 탭을 여는 대신 이 오버레이 화면이 실시간으로 갱신됩니다.

---

## 💻 CLI 및 단축키 사용법

```powershell
# 상주 단축키 모드 (복사 후 Ctrl+Alt+H: 웹 검증 / Ctrl+Alt+J: 로컬 인용 검증)
python -m hallucheck --hotkey

# 로컬 파일 인용 검증 (클립보드) — 폴더 미지정 시 폴더 선택 창이 뜸
python -m hallucheck --local --clipboard

# 특정 폴더를 이번 1회만 허용해 검증 (API 호출 없이 100% 로컬 결정적 검증만 수행)
python -m hallucheck --local --deterministic --folder D:\업무문서 --file answer.txt

# 웹 검색 기반 일반 팩트체크
python -m hallucheck --clipboard
python -m hallucheck "검증할 답변 텍스트"
```

리포트는 `reports/` 폴더에 HTML + JSON으로 저장됩니다.

---

## 판정 체계 (로컬 인용 검증)

| 판정 | 의미 |
|---|---|
| ✅ **일치** | 파일·위치·원문 내용(인용문/수치/의미) 모두 확인됨 |
| 🟡 **일부 일치** | 핵심 주제는 맞지만 세부 표현·범위 확인 필요 |
| 🟠 **위치만 틀림** | 지정한 페이지/섹션에는 없으나 **같은 문서의 다른 위치**에서 확인됨 (실제 위치 안내) |
| ❌ **내용 충돌** | 금액·날짜·수치(`3,200만 원` ↔ `3,500만 원`) 또는 긍정/부정(`있다` ↔ `없다`)이 원문과 충돌 |
| ❌ **위치 없음** | 문서 전체 페이지·줄·섹션·문단·표 범위를 벗어난 환각 |
| ❌ **파일 없음** | 허용된 폴더 안에 해당 파일이 존재하지 않음 |
| ⚠️ **파일 불확실** | 유사한 파일명만 존재하거나 동명 파일 다수 / 스캔·암호 문서 / 권한 밖 경로 |
| ⬜ **근거 미표기** | 구체적 수치·사실 문장인데 근거 표기가 누락됨 |

---

## 보안 · 프라이버시

- 허용 목록 폴더 밖의 절대경로·상위 경로(`..`)·심볼릭 링크 탈출은 `Path.resolve()` 기준으로 차단됩니다.
- 허용된 폴더 안이라도 `.env`, `.ssh`, 개인키(`*.pem`, `*.key`, `*.pfx`) 등은 자동으로 접근이 거부됩니다.
- OneDrive 등의 '온라인 전용(미다운로드)' 클라우드 파일은 의도치 않은 자동 다운로드를 막기 위해 건너뜁니다.
- `--deterministic` 옵션을 쓰면 파일 내용이 외부 API로 전혀 전송되지 않고 100% 로컬에서만 검사합니다.

## 테스트 및 네이티브 실행파일 직접 빌드

```powershell
# 전체 단위·통합 테스트
python -m unittest discover tests -v

# 현재 OS용 빌드 + GUI 자체 검사(--self-test) + MCP stdio 검사
python -m pip install pyinstaller
python build_exe.py
```

빌드는 대상 OS에서 실행해야 합니다. Windows는 `dist/hallucheck.exe`, macOS는
`dist/hallucheck.app`와 CPU별 `.tar.gz`, Linux는 `dist/hallucheck`와 `.tar.gz`를 생성합니다.
화면 없는 Linux 빌드/테스트는 Xvfb와 xclip 설치 후 `xvfb-run -a python build_exe.py` /
`xvfb-run -a python -B -m unittest discover tests -v`를 사용하세요.
macOS 앱은 [PyInstaller 권장 방식](https://pyinstaller.org/en/stable/usage.html#building-macos-app-bundles)에 맞춰 onedir 번들로 만듭니다.
