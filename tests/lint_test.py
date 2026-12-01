#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for the lint command."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

_TESTS_DATA = os.path.join(os.path.dirname(__file__), 'data')


class TestLint(unittest.TestCase):
    """Runs the lint command in a temporary git repository."""

    def setUp(self) -> None:
        self.repo = tempfile.mkdtemp(prefix='lint_test_')
        self.addCleanup(shutil.rmtree, self.repo)
        subprocess.run(['/usr/bin/git', 'init', '-q', self.repo], check=True)
        shutil.copy(os.path.join(_TESTS_DATA, 'recording_linter.py'),
                    self.repo)
        self.log = os.path.join(self.repo, 'calls.log')
        with open(os.path.join(self.repo, '.lint.config.json'),
                  'w', encoding='utf-8') as config:
            json.dump({
                'custom_linters': [{
                    'name': 'recording',
                    'path': 'recording_linter.py',
                    'class_name': 'RecordingLinter',
                }],
                'lint': {
                    'recording': {
                        'allowlist': [r'.*\.py$'],
                        'log': self.log,
                    },
                },
            }, config)
        for filename in ('notes.txt', 'main.py'):
            with open(os.path.join(self.repo, filename),
                      'w', encoding='utf-8') as source:
                source.write('hello\n')

    def _validate(self, *filenames: str) -> None:
        subprocess.run(
            [sys.executable, '-m', 'omegaup_hook_tools', 'validate', '--',
             *filenames],
            check=True,
            cwd=self.repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT)

    def _calls(self) -> str:
        if not os.path.exists(self.log):
            return ''
        with open(self.log, encoding='utf-8') as log:
            return log.read()

    def test_runs_linter_on_allowlisted_files(self) -> None:
        """A linter runs when a file matches its allowlist."""
        self._validate('notes.txt', 'main.py')
        self.assertEqual(self._calls(), 'main.py\n')

    def test_skips_linter_without_allowlisted_files(self) -> None:
        """A linter does not run when no file matches its allowlist."""
        self._validate('notes.txt')
        self.assertEqual(self._calls(), '')


if __name__ == '__main__':
    unittest.main()
