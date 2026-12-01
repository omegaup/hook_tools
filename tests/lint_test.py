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
                    'php': {
                        'allowlist': [r'.*\.php$'],
                    },
                },
            }, config)
        for filename in ('notes.txt', 'main.py'):
            self._write(filename, 'hello\n')

    def _lint(self, tool: str,
              *filenames: str) -> 'subprocess.CompletedProcess[str]':
        return subprocess.run(
            [sys.executable, '-m', 'omegaup_hook_tools', tool, '--',
             *filenames],
            check=False,
            cwd=self.repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True)

    def _validate(self, *filenames: str) -> None:
        result = self._lint('validate', *filenames)
        self.assertEqual(result.returncode, 0, result.stdout)

    def _write(self, filename: str, contents: str) -> None:
        with open(os.path.join(self.repo, filename),
                  'w', encoding='utf-8') as source:
            source.write(contents)

    def _read(self, filename: str) -> str:
        with open(os.path.join(self.repo, filename),
                  encoding='utf-8') as source:
            return source.read()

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

    def test_php_fix_with_unfixable_file(self) -> None:
        """Fixes one PHP file even when another one cannot be fixed."""
        self._write('fixable.php', '<?php\necho array("foo");\n')
        self._write('unfixable.php', "<?php\neval('return 1;');\n")
        result = self._lint('fix', 'fixable.php', 'unfixable.php')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertRegex(result.stdout,
                         r'unfixable\.php\S*:2:1: .*Squiz\.PHP\.Eval')
        self.assertEqual(self._read('fixable.php'),
                         "<?php\necho ['foo'];\n")
        self.assertEqual(self._read('unfixable.php'),
                         "<?php\neval('return 1;');\n")


if __name__ == '__main__':
    unittest.main()
