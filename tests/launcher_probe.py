import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hallucheck.app_runtime import install_linux_launcher

with tempfile.TemporaryDirectory() as tmp:
    for number, name in enumerate(['plain', '한글 space app', 'percent%app', 'dollar$app', 'tick`app', 'quote"app', 'slash\\app', '한글 space % $ ` " \\ app']):
        root = Path(tmp) / str(number)
        root.mkdir()
        program = root / name
        program.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$HC_LAUNCHER_CAPTURE"\n', encoding='utf-8')
        program.chmod(0o755)
        launcher = install_linux_launcher(program, root / 'data')
        capture = root / 'args.txt'
        validated = subprocess.run(['desktop-file-validate', str(launcher)], capture_output=True, text=True)
        result = subprocess.run(['gio', 'launch', str(launcher)], capture_output=True, text=True, timeout=10,
                                env={**os.environ, 'HC_LAUNCHER_CAPTURE': str(capture)})
        deadline = time.monotonic() + 2
        while result.returncode == 0 and not capture.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        print({'case': name, 'validate': validated.returncode, 'launch': result.returncode,
               'stderr': result.stderr.strip(), 'args': capture.read_text() if capture.exists() else None}, flush=True)
        print(launcher.read_text(), flush=True)
