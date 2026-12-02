import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import screen_readiness


class ScreenReadinessTests(unittest.TestCase):
    def test_old_and_new_title_bytes_have_separate_evidence(self):
        with tempfile.TemporaryDirectory() as fixture:
            home = Path(fixture)
            directory = home / '.shared_cache/screen-log'
            directory.mkdir(parents=True)
            (home / 'work').mkdir()
            (home / 'work/invocations').write_text('run\n')
            log = directory / 'screen.log'
            log.write_bytes(screen_readiness.TITLE)
            diagnostics = home / 'diagnostics'
            record = dict(pair=1, boot=2, layout='default')
            with patch.object(screen_readiness, 'runtime_phases', return_value=[]):
                name = screen_readiness.observations('/usr/bin/false', 'unused', {'HOME': str(home), 'PATH': '/usr/bin:/bin'},
                                                     home, {log: len(screen_readiness.TITLE)}, Mock(poll=Mock(return_value=None)), 'initial',
                                                     record, b'synthetic output', diagnostics, 'resize')
            detail = json.loads((diagnostics / name).read_text())
            self.assertTrue(detail['hostLogs'][0]['tailContainsTitle'])
            self.assertFalse(detail['hostLogs'][0]['appendedTitle'])
            self.assertFalse(detail['containerPresent'])
            self.assertEqual(detail['commandInvocations'], 1)
            self.assertNotIn('vimCommandReachedHost', detail)
            self.assertEqual(next(diagnostics.glob('*.pty')).read_bytes(), b'synthetic output')

    def test_startup_banner_and_blank_window_do_not_verify_vim(self):
        rendered = dict(nonemptyLines=22, containsScreenStart=False, containsVim=True, containsEmptyBuffer=True)
        self.assertTrue(screen_readiness.vim_pane_visible(rendered))
        self.assertFalse(screen_readiness.vim_pane_visible(None))
        self.assertFalse(screen_readiness.vim_pane_visible(dict(rendered, nonemptyLines=0)))
        self.assertFalse(screen_readiness.vim_pane_visible(dict(rendered, containsScreenStart=True)))
        self.assertFalse(screen_readiness.vim_pane_visible(dict(rendered, containsVim=False, containsEmptyBuffer=False)))

    def test_unsuccessful_hardcopy_removes_only_its_temporary_file(self):
        screen = Mock(return_value=subprocess.CompletedProcess([], 1, '', ''))
        guest = Mock()
        self.assertIsNone(screen_readiness.initial_display(guest, screen))
        name = screen.call_args.args[-1]
        self.assertRegex(name, r'^/tmp/screen-probe-[a-f0-9]{32}$')
        guest.assert_called_once_with('rm', '-f', name)
