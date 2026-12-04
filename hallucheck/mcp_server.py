"""Claude Desktop 연동용 MCP(Model Context Protocol) 서버.

실행:
  python -m hallucheck.mcp_server

특징:
- 폴더 접근 권한은 미리 열어두지 않고, 필요할 때마다 Windows 최상위 팝업 창을 통해
  사용자가 직접 '이번 1회만 허용' 또는 '이번 세션 동안 허용'으로 부여한다.
- PDF, Markdown, 코드, HWPX, DOCX 문서를 위치 표지와 함께 읽고(`read_local_document`),
  AI 답변의 로컬 파일 인용을 결정적+의미적으로 검증(`verify_local_citations`)하며,
  일반 웹 팩트체크(`verify_web_claims`)도 함께 제공한다.
"""
from __future__ import annotations

import webbrowser
from pathlib import Path

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # mcp 1.x 호환 폴백
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]

from .config import Settings
from .documents import format_document_with_markers, load_document, resolve_locator
from .citations import parse_locator_text
from .local_report import local_console_summary, save_local_report
from .local_verifier import run_local_check, run_mixed_check
from .document_verifier import run_document_check
from .document_report import save_document_report, document_console_summary
from .overlay import is_overlay_alive, publish_report_event
from .permissions import PermissionManager, default_permissions_file
from .pipeline import run_check
from .report import console_summary, save_report
from .resolver import FileResolver

SERVER_INSTRUCTIONS = """hallucheck는 AI 답변의 환각(hallucination) 및 로컬 파일 인용 진위를 검증하는 도구다.

사용 지침:
1. 로컬 파일(PDF, Markdown, 코드, HWPX, DOCX)을 읽어야 할 때는 `read_local_document` 또는 `list_allowed_files`를 호출하라.
   허용된 폴더가 없으면 사용자 화면에 폴더 선택/승인 창이 자동으로 뜬다.
2. 로컬 문서 내용을 바탕으로 사용자에게 답변할 때는 반드시 문장마다 정확한 출처와 위치를 표기하라.
   예: `(근거: 계약서_최종.pdf, 3페이지)`, `(근거: 예산안.hwpx, 표 1)`, `(근거: spec.md, 12~20행)`, `(근거: winutil.py, parse_hotkey 함수)`
3. 사용자가 "방금 답변 검증해줘", "로컬 파일이랑 맞는지 확인해줘", "근거 확인해줘"라고 요청하면:
   - 로컬 파일 또는 웹 URL 인용이 포함된 답변은 `verify_citations`에 직전 답변 원문을 요약·수정하지 말고 그대로 넘겨라. 로컬 파일은 승인된 폴더에서, 웹 URL은 해당 페이지·파일을 직접 가져와 병렬 대조한다.
   - 로컬 파일 인용과 웹 URL이 모두 없는 일반 지식 답변은 `verify_web_claims`에 직전 답변 원문을 그대로 넘겨라.
4. PDF·DOCX·HWPX 문서 자체의 내용을 검증하려면 `verify_document`를 호출하라. 본문을 읽고 문서 내 인용 대조와 출처 없는 사실의 웹 검증을 진행한다.
5. 폴더 권한 확인·추가는 `grant_folder_access`, 권한 목록 조회나 회수는 `manage_folder_permissions`를 사용하라."""

mcp = MCPServer(
    name="hallucheck",
    instructions=SERVER_INSTRUCTIONS,
)

# 온디맨드 권한 매니저 ('session' 허용 폴더는 다음 실행에서도 유지됨)
SESSION_PERMISSIONS = PermissionManager(
    allow_prompt=True,
    state_file=default_permissions_file(Settings.from_env().report_dir),
)


@mcp.tool()
def verify_document(document_ref: str, mode: str = "auto", candidate_folder: str = "",
                    deterministic_only: bool = False, open_report: bool = True) -> str:
    """승인된 PDF·DOCX·HWPX의 본문을 읽어 검증한다. mode: auto 통합, local 인용, web 웹 사실 검증."""
    SESSION_PERMISSIONS.ensure_roots_for_verification([document_ref], candidate_folder=candidate_folder.strip() or None)
    try:
        resolution = FileResolver(SESSION_PERMISSIONS).resolve(document_ref)
        if resolution.status != "found" or resolution.resolved_path is None:
            return f"NOT RUN: 입력 문서를 확정할 수 없습니다 ({resolution.status}). 정확한 경로와 폴더 승인을 확인하세요."
        settings = Settings.from_env()
        report = run_document_check(resolution.resolved_path, settings, SESSION_PERMISSIONS,
                                     mode=mode, use_llm=not deterministic_only, progress=lambda _: None)
        html_path = save_document_report(report, settings.report_dir)
        publish_report_event(settings.report_dir, "document", html_path)
        if open_report and not is_overlay_alive(settings.report_dir):
            webbrowser.open(html_path.as_uri())
        return document_console_summary(report) + f"\n\n📄 문서 검증 리포트: {html_path}"
    finally:
        SESSION_PERMISSIONS.consume_once_grants()


@mcp.tool()
def verify_citations(answer_text: str, candidate_folder: str = "", deterministic_only: bool = False,
                     open_report: bool = True) -> str:
    """로컬 파일·웹 URL 인용을 한 번에 원문 대조. 접근 실패는 웹 확인 불가로 남긴다."""
    settings = Settings.from_env()
    report = run_mixed_check(answer_text, settings, SESSION_PERMISSIONS,
                            candidate_folder=candidate_folder.strip() or None,
                            use_llm=not deterministic_only, progress=lambda _: None)
    html_path = save_local_report(report, settings.report_dir)
    publish_report_event(settings.report_dir, "mixed", html_path)
    if open_report and not is_overlay_alive(settings.report_dir):
        webbrowser.open(html_path.as_uri())
    return f"{local_console_summary(report)}\n\n📄 통합 검증 리포트: {html_path}"


@mcp.tool()
def verify_local_citations(
    answer_text: str,
    candidate_folder: str = "",
    deterministic_only: bool = False,
    open_report: bool = True,
) -> str:
    """AI 답변 속 로컬 파일 인용('근거: 파일명, 위치')이 실제 파일·위치·내용과 일치하는지 검증합니다.
    PDF, Markdown, 코드, HWPX, DOCX를 모두 지원하며, 허용된 폴더가 없으면 사용자에게 폴더 선택 창을 띄웁니다.

    Args:
        answer_text: 검증할 직전 AI 답변 원문 전체 (인용 표기 포함, 수정·요약 금지)
        candidate_folder: 사용자가 대화에서 언급한 폴더 경로가 있을 때만 전달 (사용자 승인 창을 거침)
        deterministic_only: True이면 외부 LLM 호출 없이 100% 로컬 결정적 검증만 수행
        open_report: 검증 완료 후 브라우저에 상세 HTML 하이라이트 리포트를 띄울지 여부
    """
    settings = Settings.from_env()
    cand = candidate_folder.strip() or None
    report = run_local_check(
        text=answer_text,
        settings=settings,
        permissions=SESSION_PERMISSIONS,
        candidate_folder=cand,
        use_llm=not deterministic_only,
        progress=lambda _: None,
    )
    html_path = save_local_report(report, settings.report_dir)
    publish_report_event(settings.report_dir, "local", html_path)
    if open_report and not is_overlay_alive(settings.report_dir):
        try:
            webbrowser.open(html_path.as_uri())
        except Exception:
            pass
    summary = local_console_summary(report)
    return f"{summary}\n\n📄 HTML 상세 리포트: {html_path}"


@mcp.tool()
def grant_folder_access(
    candidate_folder: str = "",
    reason: str = "",
) -> str:
    """사용자에게 Windows 폴더 선택/승인 창을 띄워 로컬 폴더 읽기 권한(1회 또는 이번 세션)을 그때그때 부여받습니다.

    Args:
        candidate_folder: 제안할 폴더 경로 (비워 두면 사용자가 탐색기에서 직접 선택)
        reason: 권한이 필요한 이유 안내 문구
    """
    decision = SESSION_PERMISSIONS.request_access(
        file_refs=[],
        candidate_folder=candidate_folder.strip() or None,
        reason=reason.strip(),
    )
    if decision.scope == "deny" or not decision.approved_folders:
        return "❌ 사용자가 폴더 접근 권한 요청을 거부했거나 취소했습니다."
    scope_kr = "이번 1회만" if decision.scope == "once" else "이번 세션 동안"
    folders = "\n".join(f"- {p}" for p in decision.approved_folders)
    return f"✅ 폴더 접근 권한이 부여되었습니다 ({scope_kr}):\n{folders}"


@mcp.tool()
def manage_folder_permissions(
    action: str = "list",
    folder_path: str = "",
) -> str:
    """현재 부여된 로컬 폴더 읽기 권한을 조회하거나 즉시 회수합니다.

    Args:
        action: 'list'(목록 조회), 'revoke'(특정 폴더 회수), 'revoke_all'(전체 권한 즉시 해제)
        folder_path: action='revoke'일 때 회수할 폴더 경로
    """
    act = action.strip().lower()
    if act == "revoke_all":
        n = SESSION_PERMISSIONS.revoke_all()
        return f"🔒 허용되었던 폴더 권한 {n}개를 모두 회수했습니다."
    if act == "revoke":
        if not folder_path.strip():
            return "회수할 folder_path를 지정해 주세요."
        ok = SESSION_PERMISSIONS.revoke(folder_path.strip())
        return f"🔒 권한 회수 완료: {folder_path}" if ok else f"현재 허용 목록에 없는 폴더입니다: {folder_path}"

    grants = SESSION_PERMISSIONS.list_grants()
    if not grants:
        return "현재 허용된 로컬 폴더가 없습니다. 필요할 때 `grant_folder_access`나 검증 도구를 호출하면 승인 창이 뜹니다."
    lines = ["🔓 현재 허용된 폴더 목록:"]
    for g in grants:
        sc = "세션 유지" if g.scope == "session" else "1회용"
        lines.append(f"- {g.path} ({sc})")
    return "\n".join(lines)


@mcp.tool()
def list_allowed_files(candidate_folder: str = "") -> str:
    """허용된 폴더 안의 검증·열람 가능 문서(PDF, Markdown, 코드, HWPX, DOCX) 목록을 보여줍니다."""
    if not SESSION_PERMISSIONS.allowed_roots():
        SESSION_PERMISSIONS.request_access(
            candidate_folder=candidate_folder.strip() or None,
            reason="문서 목록을 조회할 폴더를 선택해 주세요.",
        )
    if not SESSION_PERMISSIONS.allowed_roots():
        return "❌ 허용된 폴더가 없어 파일 목록을 조회할 수 없습니다."
    try:
        resolver = FileResolver(SESSION_PERMISSIONS)
        files = resolver.list_supported_files()
        if not files:
            return "허용된 폴더 안에 지원되는 문서(PDF, MD, 코드, HWPX, DOCX)가 없습니다."
        shown = files[:150]
        body = "\n".join(f"- {p.name}  ({p})" for p in shown)
        more = f"\n... 외 {len(files) - 150}개" if len(files) > 150 else ""
        return f"📂 조회 가능한 문서 ({len(files)}개):\n{body}{more}"
    finally:
        SESSION_PERMISSIONS.consume_once_grants()


@mcp.tool()
def read_local_document(
    file_ref: str,
    locator: str = "",
    candidate_folder: str = "",
) -> str:
    """로컬 문서(PDF, Markdown, 코드, HWPX, DOCX)를 페이지·줄·문단·표 위치 표지와 함께 읽어옵니다.
    이 도구로 읽은 내용을 바탕으로 답변할 때는 반드시 `(근거: 파일명, 위치)` 형식으로 인용을 남기세요.

    Args:
        file_ref: 읽을 파일명 또는 경로 (예: '계약서.hwpx', '보고서.pdf', 'winutil.py')
        locator: 특정 위치만 읽을 때 지정 (예: '3페이지', '10~30행', "'2. 예산'", '표 1', 비워 두면 전체)
        candidate_folder: 아직 허용된 폴더가 없을 때 제안할 폴더 경로
    """
    SESSION_PERMISSIONS.ensure_roots_for_verification(
        [file_ref],
        candidate_folder=candidate_folder.strip() or None,
    )
    try:
        resolver = FileResolver(SESSION_PERMISSIONS)
        fr = resolver.resolve(file_ref)
        if fr.status != "found" and fr.status != "ambiguous":
            return f"❌ 파일 열기 실패 ({fr.status}): {fr.note}"
        assert fr.resolved_path is not None
        doc = load_document(fr.resolved_path)
        if locator.strip():
            spec = parse_locator_text(locator.strip())
            loc_res = resolve_locator(doc, spec)
            if loc_res.status == "out_of_range":
                return f"❌ 위치 범위 초과: {loc_res.note}"
            return f"# {fr.resolved_path.name} — {loc_res.resolved_label}\n\n{loc_res.primary_text or loc_res.window_text}"
        return format_document_with_markers(doc)
    finally:
        SESSION_PERMISSIONS.consume_once_grants()


@mcp.tool()
def verify_web_claims(
    answer_text: str,
    open_report: bool = True,
) -> str:
    """로컬 문서가 아닌 일반 지식 답변의 사실 주장을 웹 검색 근거로 팩트체크합니다 (OPENAI_API_KEY 필요)."""
    settings = Settings.from_env()
    report = run_check(answer_text, settings, progress=lambda _: None)
    html_path = save_report(report, settings.report_dir)
    publish_report_event(settings.report_dir, "web", html_path)
    if open_report and not is_overlay_alive(settings.report_dir):
        try:
            webbrowser.open(html_path.as_uri())
        except Exception:
            pass
    return f"{console_summary(report)}\n\n📄 HTML 리포트: {html_path}"


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
