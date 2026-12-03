"""GUI 시작이 터미널/MCP 통신에 간섭하지 않고 런처가 같은 앱을 여는지 검사."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import build_exe
from hallucheck.app_runtime import APP_ID, detach_gui_from_terminal, install_linux_launcher, is_gui_launch


class BackgroundStartupTests(unittest.TestCase):
    def test_gui_launch_detaches_but_cli_and_mcp_preserve_pipes(self):
        tty = SimpleNamespace(isatty=lambda: True)
        with patch.object(sys, 'platform', 'linux'), patch.object(sys, 'frozen', True, create=True), patch.object(sys, 'stdin', tty), patch('subprocess.Popen') as launch:
            self.assertTrue(detach_gui_from_terminal([]))
            self.assertTrue(launch.call_args.kwargs['start_new_session'])
            self.assertEqual(launch.call_args.kwargs['env']['PYINSTALLER_RESET_ENVIRONMENT'], '1')
            launch.reset_mock()
            for args in [['--mcp'], ['--clipboard'], ['--local', '--clipboard'], ['--self-test'], ['--hotkey']]:
                self.assertFalse(detach_gui_from_terminal(args), args)
            launch.assert_not_called()
        for args in [[], ['--overlay', '--mock'], ['--settings']]:
            self.assertTrue(is_gui_launch(args))

    def test_desktop_and_pipe_launch_do_not_respawn(self):
        pipe = SimpleNamespace(isatty=lambda: False)
        with patch.object(sys, 'platform', 'linux'), patch.object(sys, 'frozen', True, create=True), patch.object(sys, 'stdin', pipe), patch.object(sys, 'stdout', pipe), patch.object(sys, 'stderr', pipe), patch('subprocess.Popen') as launch:
            self.assertFalse(detach_gui_from_terminal([]))
            launch.assert_not_called()

    def test_windows_packaging_is_windowed(self):
        with patch.object(sys, 'platform', 'win32'):
            options = build_exe.build_options()
        self.assertIn('--windowed', options)
        self.assertNotIn('--console', options)
        self.assertFalse(any(option.startswith('--hide-console') for option in options))

    @unittest.skipUnless(sys.platform == 'win32', 'Windows 작업 표시줄 검사')
    def test_windows_window_has_pin_and_relaunch_identity(self):
        import tkinter as tk
        from hallucheck.winapp import configure_taskbar, relaunch_command, taskbar_state
        root = tk.Tk()
        root.overrideredirect(True)
        try:
            root.update_idletasks()
            configure_taskbar(root)
            state = taskbar_state(root)
            self.assertTrue(state['app_window'])
            self.assertFalse(state['tool_window'])
            self.assertEqual(state['app_id'], APP_ID)
            self.assertEqual(state['relaunch_command'], relaunch_command())
            self.assertEqual(state['display_name'], 'hallucheck')
        finally:
            root.destroy()

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux 데스크톱 런처 검사')
    def test_desktop_launcher_runs_paths_with_spaces_and_special_characters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            program = root / '한글 space % $ ` " \\ app'
            program.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$HC_LAUNCHER_CAPTURE"\n', encoding='utf-8')
            program.chmod(0o755)
            launcher = install_linux_launcher(program, root / 'data')
            capture = root / 'args.txt'
            subprocess.run(['desktop-file-validate', str(launcher)], check=True, timeout=10)
            subprocess.run(['gio', 'launch', str(launcher)], check=True, timeout=10,
                           env={**os.environ, 'HC_LAUNCHER_CAPTURE': str(capture)})
            deadline = time.monotonic() + 5
            while not capture.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(capture.read_text(encoding='utf-8').strip(), '--overlay')
            self.assertIn('Terminal=false\n', launcher.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
