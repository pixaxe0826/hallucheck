"""검증 결과 → 구현 세션 전달용 피드백 프롬프트 합성기.

검증된 내용(내용 충돌, 파일/위치 오류, 위치 착오, 불확실 파일, 근거 미표기, 웹 팩트체크 반박 등)을
내부적으로 깔끔하게 구조화하여, 사용자가 복사(Ctrl+C / 버튼 클릭)한 뒤 원래의 AI 구현·대화 세션에
그대로 붙여넣어 재검토·수정을 지시할 수 있는 단일 프롬프트를 생성한다.
"""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from .clipboard_watch import FEEDBACK_PROMPT_MARKER
from .local_verifier import LOCAL_LABEL, LocalCheckReport
from .models import LABEL as WEB_LABEL, CheckReport
from .resolver import _rel_display

# 즉시 수정·재확인이 필요한 로컬 판정 순서 (심각도 순)
ISSUE_PRIORITY = (
    "conflict",
    "file_not_found",
    "location_not_found",
    "unsupported_in_doc",
    "file_uncertain",
    "source_unavailable",
    "wrong_location",
    "partial",
)


def _indent_block(text: str, prefix: str = "     > ") -> str:
    lines = [ln.rstrip() for ln in text.strip().splitlines() if ln.strip()][:8]
    return "\n".join(f"{prefix}{ln}" for ln in lines)


def build_local_feedback_prompt(report: LocalCheckReport) -> str:
    """LocalCheckReport 객체를 구현 세션 재투입용 프롬프트 문자열로 변환한다."""
    return build_local_feedback_prompt_from_dict(asdict(report))


def build_local_feedback_prompt_from_dict(data: dict) -> str:
    """직렬화된 로컬 리포트 dict에서도 동일하게 피드백 프롬프트를 생성한다."""
    items = data.get("items") or []
    roots = data.get("allowed_roots") or []
    mixed = data.get("source_mode") == "mixed"

    if not items:
        if mixed:
            return f"{FEEDBACK_PROMPT_MARKER}\n직전 답변에서 로컬 파일·웹 URL 인용을 찾지 못했습니다. 주장마다 실제 파일 경로나 웹 URL과 정확한 위치를 제시해 주세요."
        return (
            f"{FEEDBACK_PROMPT_MARKER}\n"
            "직전 답변에서 로컬 파일 인용 표기(예: `(근거: 파일경로, 줄/페이지/섹션)`)가 감지되지 않았습니다.\n"
            "주장하신 설계·코드·문서 내용의 실제 로컬 파일 경로와 정확한 위치(줄 번호, 함수명, 섹션, 페이지)를 명시해 다시 답변해 주세요."
        )

    issues = [it for it in items if it.get("verdict") in ISSUE_PRIORITY]
    # 심각도 순으로 정렬하되 동일 심각도 내에서는 원래 등장 순서 유지
    rank = {v: idx for idx, v in enumerate(ISSUE_PRIORITY)}
    issues.sort(key=lambda it: rank.get(it.get("verdict", ""), 99))

    uncited = [it for it in items if it.get("verdict") == "uncited"]
    matched = [it for it in items if it.get("verdict") == "matched"]

    # 모든 항목이 완벽히 일치하고 미표기 주장도 없는 경우
    if not issues and not uncited:
        lines = [
            FEEDBACK_PROMPT_MARKER,
            f"직전 답변의 {'로컬·웹' if mixed else '로컬 파일'} 인용 {len(matched)}건을 실제 원문과 대조한 결과 **모두 일치(✅)** 하는 것으로 확인되었습니다.",
            "",
            "### ✅ 검증 통과된 근거 목록",
        ]
        for it in matched:
            cit = it.get("citation") or {}
            l_res = it.get("loc_res") or {}
            loc_txt = l_res.get("resolved_label") or (cit.get("locator") or {}).get("raw") or "전체"
            lines.append(f"- `{cit.get('file_ref', '')}` ({loc_txt}): {cit.get('claim', '')}")
        lines.append("\n위 검증된 사실관계를 바탕으로 다음 단계 작업을 그대로 진행해 주세요.")
        return "\n".join(lines)

    roots_note = f" (검사 기준 폴더: `{', '.join(str(r) for r in roots)}`)" if roots else ""
    out: list[str] = [
        FEEDBACK_PROMPT_MARKER,
        f"직전 답변을 {'로컬 파일·웹 원문' if mixed else '로컬 실제 파일들'}과 대조 검증한 결과{roots_note}, 아래 항목에 **불일치 또는 재확인이 필요한 부분**이 있습니다. 접근 실패·근거 부족만으로 주장이 거짓이라고 판단하지 마세요.",
        "아래 검증 지적 사항과 실제 파일 원문을 확인하여 잘못된 전제를 바로잡고 답변(또는 설계·코드)을 수정해 주세요.",
    ]

    if issues:
        out.append("")
        out.append(f"### 🚨 수정 및 재확인이 필요한 항목 ({len(issues)}건)")
        for idx, it in enumerate(issues, 1):
            v = it.get("verdict", "")
            v_label = LOCAL_LABEL.get(v, v)
            cit = it.get("citation") or {}
            f_res = it.get("file_res") or {}
            l_res = it.get("loc_res") or {}
            f_ref = cit.get("file_ref") or "(파일 미지정)"
            loc_raw = (cit.get("locator") or {}).get("raw") or l_res.get("resolved_label") or ""
            loc_part = f" (인용 위치: `{loc_raw}`)" if loc_raw else ""

            out.append(f"\n{idx}. **[{v_label}]** `{f_ref}`{loc_part}")
            out.append(f"   - **기존 답변 내용**: {cit.get('claim', '')}")
            out.append(f"   - **검증 판정**: {it.get('explanation', '')}")

            if it.get("diff_note"):
                out.append(f"   - **원문과의 구체적 차이**: {it['diff_note']}")

            if it.get("actual_location"):
                out.append(f"   - **실제 발견 위치**: `{it['actual_location']}` (인용 위치를 이 경로/구간으로 정정 필요)")

            cands = f_res.get("candidates") or []
            if cands and v in ("file_uncertain", "file_not_found"):
                root_paths = [Path(str(r)) for r in roots]
                cand_str = ", ".join(f"`{_rel_display(Path(str(c)), root_paths)}`" for c in cands[:4])
                out.append(f"   - **실제 존재하는 유사 파일 후보**: {cand_str}")

            excerpt = (it.get("excerpt") or "").strip()
            if excerpt and v in ("conflict", "partial", "wrong_location", "unsupported_in_doc"):
                out.append("   - **실제 파일 원문 발췌**:")
                out.append(_indent_block(excerpt))

    if uncited:
        out.append("")
        out.append(f"### ⬜ 근거 파일 표기가 누락된 사실 주장 ({len(uncited)}건)")
        for it in uncited:
            cit = it.get("citation") or {}
            out.append(f"- \"{cit.get('claim', '')}\" → 실제 파일 경로와 정확한 위치(줄/섹션/페이지) 근거를 제시하거나, 확인되지 않은 추측이면 제외해 주세요.")

    if matched:
        out.append("")
        out.append(f"### ✅ 실제 원문과 일치 확인된 항목 ({len(matched)}건 — 유지 가능)")
        for it in matched[:8]:
            cit = it.get("citation") or {}
            l_res = it.get("loc_res") or {}
            loc_txt = l_res.get("resolved_label") or (cit.get("locator") or {}).get("raw") or ""
            loc_suffix = f" ({loc_txt})" if loc_txt else ""
            out.append(f"- `{cit.get('file_ref', '')}`{loc_suffix}: {cit.get('claim', '')}")
        if len(matched) > 8:
            out.append(f"- ... 외 {len(matched) - 8}건 일치 확인됨")

    out.extend([
        "",
        "---",
        "### 🛠️ 요청 사항",
        "1. **[파일 없음] · [위치 없음] · [파일 불확실]** 항목은 워크스페이스의 실제 파일 트리와 정확한 줄/섹션/페이지를 먼저 다시 조회해 실재하는 근거로 교체하세요.",
        "2. **[내용 충돌] · [일부 일치]** 항목은 위에 발췌된 **실제 파일 원문** 기준으로 수치·조건·결론 및 관련 코드를 수정하세요.",
        "3. 수정된 답변에서도 핵심 사실·설계 근거마다 `(근거: 정확한_파일경로, 줄/함수/섹션/페이지)`를 빠짐없이 표기해 주세요.",
    ])
    return "\n".join(out)


def build_web_feedback_prompt(report: CheckReport) -> str:
    """웹 팩트체크 CheckReport를 구현/대화 세션 전달용 프롬프트로 변환한다."""
    return build_web_feedback_prompt_from_dict(asdict(report))


def build_web_feedback_prompt_from_dict(data: dict) -> str:
    results = data.get("results") or []
    if not results:
        return f"{FEEDBACK_PROMPT_MARKER}\n직전 답변에서 검증 가능한 사실 주장이 추출되지 않았습니다."

    flagged = [r for r in results if (r.get("verdict") or {}).get("verdict") in ("refuted", "partially_supported", "insufficient")]
    supported = [r for r in results if (r.get("verdict") or {}).get("verdict") == "supported"]

    if not flagged:
        return (
            f"{FEEDBACK_PROMPT_MARKER}\n"
            f"직전 답변의 주요 사실 주장 {len(supported)}건을 외부 출처와 대조한 결과 모두 근거가 확인되었습니다(✅).\n"
            "현재 내용을 유지해 다음 작업을 진행해 주세요."
        )

    out: list[str] = [
        FEEDBACK_PROMPT_MARKER,
        "직전 답변의 사실 주장을 외부 출처와 교차 검증한 결과, 아래 항목에서 **사실 오류·과장 또는 근거 부족**이 확인되었습니다.",
        "아래 근거와 정정 내용을 반영해 답변을 수정해 주세요.",
        "",
        f"### 🚨 재검토 및 수정이 필요한 주장 ({len(flagged)}건)",
    ]

    for idx, r in enumerate(flagged, 1):
        c = (r.get("claim") or {}).get("claim", "")
        v = r.get("verdict") or {}
        vk = v.get("verdict", "insufficient")
        v_label = WEB_LABEL.get(vk, vk)
        srcs = (r.get("evidence") or {}).get("sources") or []
        used = v.get("used_sources") or []

        out.append(f"\n{idx}. **[{v_label}]** {c}")
        out.append(f"   - **판정 사유**: {v.get('explanation', '')}")
        if v.get("correction"):
            out.append(f"   - **올바른 내용(정정)**: {v['correction']}")
        chosen_srcs = [srcs[n - 1] for n in used if 1 <= n <= len(srcs)] or srcs[:2]
        for s in chosen_srcs[:2]:
            q_part = f" — \"{s.get('quote', '')}\"" if s.get("quote") else ""
            out.append(f"   - **참고 출처**: [{s.get('title', s.get('url', ''))}]({s.get('url', '')}){q_part}")

    if supported:
        out.append("")
        out.append(f"### ✅ 근거가 확인된 주장 ({len(supported)}건 — 유지 가능)")
        for r in supported[:6]:
            out.append(f"- {(r.get('claim') or {}).get('claim', '')}")

    out.extend([
        "",
        "---",
        "위 정정 사항과 출처를 반영해 오류가 있는 부분을 바로잡고, 확인되지 않은 내용은 단정하지 않도록 수정해 주세요.",
    ])
    return "\n".join(out)
