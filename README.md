# 🔎 hallucheck — LLM 답변 환각 검사기

ChatGPT·Gemini·Claude 등 **아무 AI의 답변을 복사하고 단축키를 누르면**, 답변을 사실 단위로 쪼개 웹에서 근거를 찾고, 문장별 판정과 출처 링크가 달린 리포트를 띄워줍니다.

```
답변 복사 → Ctrl+Alt+H
  ① 주장 분해   (gpt-5.4-mini)  "에펠탑은 1889년에 완공" / "높이 약 450m" ...
  ② 근거 검색   (web_search)    주장마다 찬·반 근거 + 원문 인용 + URL
  ③ 판정        (gpt-5.4)       ✅ 근거 있음 / 🟡 일부만 맞음 / ❌ 근거와 충돌 / ❓ 근거 부족
  → HTML 리포트: 원문에 색 하이라이트, 클릭하면 근거 카드로 이동
```

## 설치

```powershell
pip install -r requirements.txt
copy .env.example .env   # OPENAI_API_KEY 입력 (이미 환경변수에 있으면 생략 가능)
```

## 사용법

```powershell
python -m hallucheck --hotkey             # ⭐ 상주 모드: 답변 복사 후 Ctrl+Alt+H
python -m hallucheck --clipboard          # 지금 클립보드 내용 한 번 검증
python -m hallucheck "검증할 텍스트"
python -m hallucheck --file answer.txt
python -m hallucheck --clipboard --mock   # API 호출 없이 리포트 화면만 미리보기
```

리포트는 `reports/`에 HTML + JSON으로 저장됩니다.

> 팁: 질문까지 같이 복사하면 문맥을 반영해 주장을 더 정확하게 뽑습니다.

### 윈도우 시작 시 자동 실행
`Win+R` → `shell:startup` → 바로가기 생성, 대상:
```
pythonw -m hallucheck --hotkey
```
(시작 위치: 이 폴더)

## 설계 메모

- **검색과 판정을 분리**: 검색 모델은 "찬반 근거를 모두 찾아라, 판정은 하지 마라", 판정 모델은 "근거에 없으면 사전지식으로 맞다고 하지 마라"로 역할을 나눠 확증 편향을 줄임
- **교차 검증**: 판정 모델을 원 답변을 만든 모델과 다르게 두는 게 좋음 (`HC_JUDGE_MODEL`, 또는 `HC_SEARCH_PROVIDER=gemini`)
- 주장별로 병렬 처리, 하나가 실패해도 나머지는 계속

## 한계

- 검증기도 틀립니다. **판정보다 인용문과 링크를 직접 확인**하는 용도로 쓰세요.
- "근거 부족" ≠ "거짓". 최신 정보·비공개 정보·니치한 사실일 수 있습니다.
- 의견·추천·코드는 검증 대상에서 제외됩니다.

## 비용 감

답변 1개(주장 ~8개) 기준 API 호출 약 17회(분해 1 + 검색 8 + 판정 8). 웹 검색 도구 호출 비용이 대부분이며 대략 수십 원~백원대.

## 테스트

```powershell
python -m unittest discover tests   # API 호출 없음
```

## 다음 단계 아이디어

- [ ] 단축키 누르면 선택 영역 자동 복사 (Ctrl+C 시뮬레이션)
- [ ] 트레이 아이콘 + 토스트 알림
- [ ] 같은 주장 캐시 (SQLite)
- [ ] 세컨드 브레인 연동: 근거 출처에 "내 파일" 추가
- [ ] MCP 서버로 노출해서 에이전트가 직접 호출
- [ ] (Modal) 판정 로그로 소형 한국어 검증 모델 증류
