# 🧠 로컬 세컨드 브레인 설계안

> 목표: **PC가 한가할 때 파일을 미리 읽어 색인해두고**, 단축키 한 번으로 "그 파일 뭐였지?"를 1초 안에 찾고 답을 받는 것.

## 1. 핵심 아이디어

말씀하신 방향이 정답에 가까워요. 핵심은 **"무거운 일(읽기/임베딩)은 한가할 때 미리, 가벼운 일(검색)은 즉시"** 로 분리하는 것.

| 단계 | 언제 | 어디서 | 속도 |
|---|---|---|---|
| 파일 스캔 · 텍스트 추출 | PC 유휴 시 | 로컬 | 느려도 됨 |
| 대량 임베딩 (최초 1회) | 한 번에 몰아서 | **Modal GPU** | 수십 분 |
| 증분 임베딩 (바뀐 파일) | 유휴 시 | 로컬 CPU | 파일당 수백 ms |
| 검색 | 즉시 | 로컬 (DB) | **< 100ms** |
| 답변 생성 | 질문 시 | **Gemini** (Flash) | 1~3초, 스트리밍 |

## 2. 전체 구조

```mermaid
flowchart LR
    subgraph PC["내 PC (항상 실행되는 백그라운드 데몬)"]
        W["파일 감시자<br/>watchdog"] --> Q[("작업 큐<br/>SQLite")]
        S["초기 전체 스캔"] --> Q
        I{"유휴 판정<br/>디스크/CPU/입력"} -->|한가함| X["텍스트 추출기<br/>PDF·DOCX·HWP·MD·코드"]
        Q --> X
        X --> C["청킹"]
        C --> E["로컬 임베딩<br/>증분용"]
        E --> DB[("인덱스<br/>FTS5 + LanceDB")]
    end
    C -.->|"최초 대량 처리"| M["Modal GPU<br/>bge-m3 / VLM / Whisper"]
    M -.-> DB
    U["단축키 런처 / 웹 UI / MCP"] --> H["하이브리드 검색"]
    DB --> H
    H --> G["Gemini<br/>출처 포함 답변"]
    G --> U
```

## 3. 구성 요소별 구현 방법

### 3-1. 유휴 시간 판정 (말씀하신 "SSD 사용량 적을 때")

세 가지 조건이 모두 맞을 때만 작업하고, 하나라도 깨지면 즉시 일시정지.

1. **디스크 I/O**: 최근 5초간 전체 디스크 처리량이 낮을 것 (예: < 5 MB/s)
   - ⚠️ 함정: 내 인덱서가 읽는 양도 집계되니 **내 프로세스 I/O는 빼고** 계산해야 함
2. **CPU**: 전체 사용률 < 30%
3. **사용자 입력**: 마지막 키보드/마우스 입력 후 N분 경과 (게임·영상 중 방해 방지)
   - (선택) 노트북이면 전원 연결 시에만

```python
import psutil, ctypes, time

class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

def user_idle_seconds() -> float:
    lii = LASTINPUTINFO(cbSize=ctypes.sizeof(LASTINPUTINFO))
    ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii))
    return (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) / 1000

def system_is_idle(window=5, disk_mb=5, cpu_pct=30, input_idle=180) -> bool:
    me = psutil.Process()
    d0, m0 = psutil.disk_io_counters(), me.io_counters()
    cpu = psutil.cpu_percent(interval=window)
    d1, m1 = psutil.disk_io_counters(), me.io_counters()
    total = (d1.read_bytes - d0.read_bytes) + (d1.write_bytes - d0.write_bytes)
    mine  = (m1.read_bytes - m0.read_bytes) + (m1.write_bytes - m0.write_bytes)
    others_mbps = max(total - mine, 0) / window / 1e6
    return others_mbps < disk_mb and cpu < cpu_pct and user_idle_seconds() > input_idle
```

추가로 인덱서 프로세스 자체를 **낮은 우선순위**로 돌리면 체감 영향이 거의 없어요.

```python
p = psutil.Process()
p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
p.ionice(psutil.IOPRIO_VERYLOW)   # Windows I/O 우선순위 '매우 낮음'
```

### 3-2. 변경 감지

- **최초**: 지정 폴더 전체 스캔 → `files` 테이블에 (경로, 크기, mtime, 해시, 상태) 기록
- **이후**: `watchdog`(내부적으로 Windows `ReadDirectoryChangesW`)로 변경 이벤트를 큐에 쌓기만 하고, 실제 처리는 유휴 시에
- **보정**: 하루 1회 mtime/크기 비교 재스캔 (감시자가 놓친 것 복구)
- 크기+mtime이 같으면 건너뛰고, 다르면 `xxhash`로 내용 해시 비교 → 진짜 바뀐 것만 재색인

### 3-3. 텍스트 추출

| 형식 | 라이브러리 |
|---|---|
| PDF | `pymupdf` (빠름) |
| DOCX / PPTX / XLSX | `python-docx`, `python-pptx`, `openpyxl` |
| **HWP / HWPX** | `pyhwp`(hwp5txt) 또는 `olefile` 직접 파싱, HWPX는 zip+XML |
| MD / TXT / 코드 | 그대로 (인코딩은 `charset-normalizer`로 판별 — cp949 대비) |
| 이미지 (스크린샷 등) | Phase 3: Modal에서 VLM 캡션 + OCR |
| 음성 메모 / 녹음 | Phase 3: Modal에서 Whisper 전사 |

**기본 제외**: `node_modules`, `.git`, `AppData`, `Windows`, `Program Files`, 1GB 이상 파일, 바이너리. 폴더별 `.brainignore` 지원.

### 3-4. 청킹

- 500~800 토큰 단위, 100 토큰 겹침
- 각 청크에 **파일명 · 폴더 경로 · 수정일**을 머리말로 붙여 임베딩 → "작년 회사 폴더의 견적서" 같은 질의에 강해짐

### 3-5. 임베딩 — 여기서 Modal 활용

- **모델**: `BAAI/bge-m3` (한국어 강함, 1024차원, 로컬·Modal 동일 모델 사용 가능)
- **최초 대량 색인 → Modal**: 수만 개 문서를 A10G로 몰아서 처리
- **이후 증분 → 로컬 CPU**: 하루 바뀌는 파일은 몇십 개 수준이라 CPU로 충분 (같은 모델이라 벡터 호환)

```python
# modal_embed.py — `modal deploy modal_embed.py`
import modal

app = modal.App("brain-embed")
image = modal.Image.debian_slim().pip_install("sentence-transformers", "torch")

@app.cls(gpu="A10G", image=image, scaledown_window=120)
class Embedder:
    @modal.enter()
    def load(self):
        from sentence_transformers import SentenceTransformer
        self.model = SentenceTransformer("BAAI/bge-m3", device="cuda")

    @modal.method()
    def embed(self, texts: list[str]) -> list[list[float]]:
        return self.model.encode(texts, batch_size=64, normalize_embeddings=True).tolist()

# 로컬에서 호출:
#   Embedder = modal.Cls.from_name("brain-embed", "Embedder")
#   for vecs in Embedder().embed.map(batches): save(vecs)
```

> [!NOTE]
> 솔직히 텍스트 임베딩만 보면 OpenAI `text-embedding-3-small`도 아주 저렴해요. Modal의 진짜 가치는 **① 로컬과 같은 오픈 모델을 쓸 수 있다는 것, ② 이미지 캡션(VLM)·음성 전사(Whisper)·리랭커처럼 GPU가 필요한 확장**이에요. 100달러는 이쪽에서 의미 있게 쓰입니다.

### 3-6. 저장소와 검색

- **SQLite** (단일 파일): 파일 메타데이터, 작업 큐, **FTS5(trigram 토크나이저)** 키워드 검색 — 한국어 부분일치에 유리
- **LanceDB** (로컬 임베디드): 벡터 검색, 별도 서버 불필요
- **하이브리드 검색**: 키워드 상위 50 + 벡터 상위 50 → **RRF**(Reciprocal Rank Fusion)로 합치기
  - 키워드: 파일명·고유명사·숫자에 강함 / 벡터: "그 고양이 사진 관련 메모" 같은 의미 검색에 강함
- 필터: 확장자, 기간, 폴더 (`type:pdf after:2025-06` 같은 문법)

### 3-7. 답변 생성

- 상위 10~20개 청크를 **Gemini Flash**에 넘기고 "출처 파일 경로를 반드시 인용"하도록 지시
- Gemini의 긴 컨텍스트 덕에 필요하면 **파일 전체**를 통째로 넣는 "깊게 읽기" 모드도 가능
- GPT는 대체 경로 또는 "두 모델 답 비교" 용도로

### 3-8. 인터페이스 (단계별)

1. **CLI**: `brain "작년 여름 제주 여행 숙소 예약 내역"` — 가장 먼저
2. **로컬 웹 UI**: FastAPI + 간단한 프론트, 결과 클릭 시 파일 열기/탐색기에서 위치 보기
3. **전역 단축키 런처**: `Alt+Space` 같은 키로 Spotlight식 창 (PowerToys Run 플러그인 또는 Tauri)
4. **MCP 서버**: Antigravity 같은 에이전트가 내 파일을 직접 검색 → 에이전트 작업이 훨씬 똑똑해짐 ⭐

## 4. 프로젝트 구조

```
second-brain/
├─ brain/
│  ├─ config.py          # 감시 폴더, 제외 규칙, 유휴 임계값
│  ├─ idle.py            # 유휴 판정 (3-1)
│  ├─ watcher.py         # 변경 감지 + 큐 적재 (3-2)
│  ├─ extractors/        # pdf.py, office.py, hwp.py, text.py ...
│  ├─ chunker.py
│  ├─ embedder.py        # local / modal 백엔드 전환
│  ├─ store.py           # SQLite(FTS5) + LanceDB
│  ├─ search.py          # 하이브리드 + RRF
│  ├─ answer.py          # Gemini / GPT
│  └─ daemon.py          # 유휴 루프: 큐 → 추출 → 임베딩 → 저장
├─ modal_jobs/
│  ├─ embed.py           # 대량 임베딩
│  ├─ caption.py         # 이미지 VLM 캡션 (Phase 3)
│  └─ transcribe.py      # Whisper (Phase 3)
├─ ui/                   # FastAPI 웹 UI
├─ mcp_server.py
└─ cli.py
```

데몬은 **작업 스케줄러**에 "로그온 시 실행"으로 등록하면 끝.

## 5. 로드맵

| 단계 | 내용 | 결과물 | 예상 기간 |
|---|---|---|---|
| **1. MVP** | 폴더 1~2개, PDF/DOCX/MD/TXT, 로컬 임베딩, CLI 검색 + Gemini 답변 | 일단 쓸 수 있음 | 주말 1번 |
| **2. 백그라운드화** | 유휴 판정 데몬, watchdog 증분 색인, HWP 지원 | 신경 안 써도 최신 상태 유지 | 2~3일 |
| **3. Modal 확장** | 전체 드라이브 대량 색인, 이미지 캡션/OCR, 음성 전사 | 사진·녹음까지 검색 | 2~3일 |
| **4. UX** | 웹 UI → 단축키 런처, MCP 서버 | 매일 쓰는 도구 | 취향껏 |

## 6. 비용 감 (대략)

| 항목 | 규모 가정 | 비용 |
|---|---|---|
| 최초 텍스트 임베딩 (Modal A10G) | 문서 2만 개 ≈ 청크 20만 개 | 수 달러 |
| 사진 캡션 (Modal, 소형 VLM) | 사진 1만 장 | 10~20달러 내외 |
| 음성 전사 (Modal Whisper) | 녹음 50시간 | 수 달러 |
| 일상 질의 (Gemini Flash) | 하루 수십 회 | 사실상 무시 가능 |

→ 100달러 크레딧이면 **넉넉하게 남아요.**

## 7. ⚠️ 주의할 점

> [!WARNING]
> **프라이버시**: Modal 대량 처리와 Gemini 답변 단계에서는 파일 내용 일부가 클라우드로 전송됩니다.
> - 민감 폴더(금융, 신분증 스캔, 비밀번호 파일 등)는 **로컬 전용** 또는 **제외** 등급으로 분리
> - `.env`, 키 파일, 인증서 등은 패턴으로 자동 제외 + 청크 내 API 키/주민번호 패턴 마스킹

- 인덱스 DB 자체도 내 문서의 사본이므로 BitLocker 등 디스크 암호화 권장
- 클라우드 동기화 폴더(OneDrive 등)의 "온라인 전용" 파일은 읽는 순간 다운로드되니 제외하거나 별도 처리
