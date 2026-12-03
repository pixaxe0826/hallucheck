"""PyInstaller 단일 실행파일(hallucheck.exe) 진입점."""
from __future__ import annotations

import sys
import traceback
from pathlib import Path


def _entry() -> int:
    from hallucheck.app_runtime import prepare_runtime
    if prepare_runtime(sys.argv[1:]):
        return 0
    # 자동 빌드 무결성 검증(--self-test [결과파일]) 시 runw.exe 오류 팝업 대기를 방지하고 결과를 파일로 기록
    if "--self-test" in sys.argv:
        idx = sys.argv.index("--self-test")
        out_path: Path | None = None
        if idx + 1 < len(sys.argv) and not sys.argv[idx + 1].startswith("-"):
            out_path = Path(sys.argv[idx + 1])
        try:
            from hallucheck.__main__ import _run_self_test

            rc = _run_self_test()
            if out_path is not None:
                out_path.write_text("SELF_TEST_OK\n", encoding="utf-8")
            return rc
        except BaseException:
            tb = traceback.format_exc()
            if out_path is not None:
                out_path.write_text(f"SELF_TEST_FAIL\n{tb}", encoding="utf-8")
            elif sys.stderr is not None:
                sys.stderr.write(tb)
            return 1

    from hallucheck.__main__ import main

    return main()


if __name__ == "__main__":
    raise SystemExit(_entry())
