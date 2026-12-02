"""플랫폼 경계, 실제 클립보드, 300,000개 초과 및 링크 순환 회귀 검사."""
from __future__ import annotations

import contextlib
import itertools
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import build_exe
from hallucheck import desktop
from hallucheck.citations import parse_citations_regex
from hallucheck.claude_setup import find_claude_config_paths
from hallucheck.clipboard_watch import ClipboardTracker
from hallucheck.config import resolve_data_root
from hallucheck.permissions import PermissionManager, PromptDecision, run_permission_dialog
from hallucheck.resolver import FileResolver, _build_subfolder_index
from hallucheck.ui_scale import get_work_area


class PlatformTests(unittest.TestCase):
    def test_native_data_and_claude_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with patch('pathlib.Path.home', return_value=home), patch.object(sys, 'frozen', True, create=True), patch.object(sys, 'executable', str(home / 'bin' / 'hallucheck')):
                for platform, base, config in [
                    ('darwin', home / 'Library' / 'Application Support', home / 'Library' / 'Application Support' / 'Claude'),
                    ('linux', home / 'data', home / 'config' / 'Claude'),
                ]:
                    with self.subTest(platform=platform), patch.object(sys, 'platform', platform), patch.dict(os.environ, {'XDG_DATA_HOME': str(home / 'data'), 'XDG_CONFIG_HOME': str(home / 'config'), 'APPDATA': 'ignored', 'LOCALAPPDATA': 'ignored'}):
                        self.assertEqual(resolve_data_root(), base / 'hallucheck')
                        self.assertEqual(find_claude_config_paths(), [config / 'claude_desktop_config.json'])
                with patch.object(sys, 'platform', 'linux'), patch.dict(os.environ, {'XDG_DATA_HOME': 'relative', 'XDG_CONFIG_HOME': 'relative'}):
                    self.assertEqual(resolve_data_root(), home / '.local' / 'share' / 'hallucheck')
                    self.assertEqual(find_claude_config_paths(), [home / '.config' / 'Claude' / 'claude_desktop_config.json'])

    def test_absolute_path_citations_keep_full_path(self):
        for ref in ['/home/user/spec.md', '/Users/user/My Docs/spec.md', r'C:\Users\openai.codex\AC\#!sandbox.{id}\Temp\outside.md']:
            with self.subTest(ref=ref):
                citations = parse_citations_regex(f'문서 내용입니다 (근거: {ref}, 1행).', include_uncited=False)
                self.assertEqual([c.file_ref for c in citations], [ref])

    def test_linux_clipboard_selection_and_wayland_hotkey_error(self):
        with patch.object(sys, 'platform', 'linux'), patch.dict(os.environ, {'WAYLAND_DISPLAY': 'wayland-0'}), patch('shutil.which', side_effect=lambda cmd: cmd):
            self.assertEqual(desktop._clipboard_command(False), ['wl-paste', '--no-newline', '--type', 'text'])
            self.assertEqual(desktop._clipboard_command(True), ['wl-copy'])
            with self.assertRaisesRegex(RuntimeError, 'Wayland'):
                desktop.listen_hotkeys({'ctrl+alt+h': lambda: None})
        with patch.object(sys, 'platform', 'linux'), patch.dict(os.environ, {'WAYLAND_DISPLAY': ''}), patch('shutil.which', side_effect=lambda cmd: cmd if cmd == 'xclip' else None):
            self.assertEqual(desktop._clipboard_command(False), ['xclip', '-selection', 'clipboard', '-out'])

    def test_real_clipboard_and_change_detection(self):
        old = desktop.get_clipboard_text()
        try:
            desktop.set_clipboard_text('hallucheck baseline 한글')
            tracker = ClipboardTracker(debounce_sec=0)
            self.assertIsNone(tracker.poll(now=1))
            desktop.set_clipboard_text('hallucheck new clipboard 한글 🔎')
            self.assertIsNone(tracker.poll(now=2))
            self.assertEqual(tracker.poll(now=3), 'hallucheck new clipboard 한글 🔎')
        finally:
            desktop.set_clipboard_text(old)

    def test_clipboard_unavailable_does_not_crash_overlay_tracker(self):
        tracker = ClipboardTracker(seq_fn=Mock(side_effect=RuntimeError('unavailable')))
        self.assertIsNone(tracker.poll())

    def test_permission_child_protocol_and_native_screen_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            request, response = Path(tmp) / 'in.json', Path(tmp) / 'out.json'
            request.write_text('{"file_refs": ["a.md"], "candidate_folder": null, "reason": "test"}', encoding='utf-8')
            with patch('hallucheck.permissions.windows_permission_dialog', return_value=PromptDecision([Path(tmp)], 'once')):
                self.assertEqual(run_permission_dialog(request, response), 0)
            self.assertIn('once', response.read_text(encoding='utf-8'))
        with patch.object(sys, 'platform', 'linux'):
            root = Mock(winfo_screenwidth=lambda: 2560, winfo_screenheight=lambda: 1440)
            self.assertEqual(get_work_area(root), (0, 0, 2560, 1440))

    def test_native_build_paths(self):
        for platform, tail, option in [('win32', 'hallucheck.exe', '--onefile'), ('darwin', 'hallucheck.app/Contents/MacOS/hallucheck', '--onedir'), ('linux', 'hallucheck', '--console')]:
            with self.subTest(platform=platform), patch.object(sys, 'platform', platform):
                self.assertTrue(build_exe.executable_path().as_posix().endswith(tail))
                self.assertIn(option, build_exe.build_options())


class UnlimitedIndexTests(unittest.TestCase):
    def test_all_entries_and_later_subfolders_after_300000(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sub = root / 'later'
            sub.mkdir()
            # 가상 scandir 스트림으로 실제 디스크에 30만 파일을 생성하지 않고 경계 검사.
            def entry(name, parent=root, directory=False):
                return types.SimpleNamespace(name=name, path=str(parent / name), is_dir=lambda **_: directory, is_file=lambda **_: not directory)
            bulk, tail, folder = entry('bulk.md'), entry('after_limit.md'), entry('later', directory=True)
            deep = entry('deep.md', sub)
            def scan(path):
                items = itertools.chain(itertools.repeat(bulk, 300000), [tail, folder]) if Path(path) == root else iter([deep])
                return contextlib.nullcontext(items)
            perms = PermissionManager(allow_prompt=False)
            perms.grant(root, scope='session')
            with patch('hallucheck.resolver.os.scandir', side_effect=scan):
                index = _build_subfolder_index((root,), perms)
            self.assertEqual(len(index.files), 300002)
            self.assertEqual(index.by_exact['after_limit.md'], [root / 'after_limit.md'])
            self.assertEqual(index.by_exact['deep.md'], [sub / 'deep.md'])

    def test_symlink_cycle_escape_overlapping_roots_and_sensitive_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, outside = Path(tmp) / 'allowed', Path(tmp) / 'outside'
            child = root / 'child'
            child.mkdir(parents=True)
            outside.mkdir()
            (child / 'safe.md').write_text('safe', encoding='utf-8')
            (child / '.env').write_text('secret', encoding='utf-8')
            (outside / 'outside.md').write_text('outside', encoding='utf-8')
            try:
                (child / 'loop').symlink_to(root, target_is_directory=True)
                (root / 'escape').symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest('이 Windows 환경은 심볼릭 링크 생성 권한이 없습니다.')
            perms = PermissionManager(allow_prompt=False)
            perms.grant(root, scope='session')
            perms.grant(child, scope='session')
            index = FileResolver(perms)._get_index(force_refresh=True)
            self.assertEqual([p.name for p in index.files], ['safe.md'])


if __name__ == '__main__':
    unittest.main()
