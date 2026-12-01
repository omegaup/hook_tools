#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Unit tests for the Linters."""

from __future__ import print_function

import os
import tempfile
import unittest

from omegaup_hook_tools import linters


class TestLinters(unittest.TestCase):
    """Tests the linters."""

    def test_whitespace(self) -> None:
        """Tests WhitespaceLinter."""

        linter = linters.WhitespaceLinter()

        self.assertEqual(
            linter.run_one('test.txt', b'Hello\r\nWorld!\n'),
            linters.SingleResult(b'Hello\nWorld!\n', ['Windows-style EOF']))

        self.assertEqual(
            linter.run_one('test.txt', b'Hello\n\n\nWorld!\n'),
            linters.SingleResult(b'Hello\n\nWorld!\n',
                                 ['consecutive empty lines']))

        self.assertEqual(
            linter.run_one('test.txt', b'function() {\n\n}\n'),
            linters.SingleResult(b'function() {\n}\n',
                                 ['empty lines after an opening brace']))

        self.assertEqual(
            linter.run_one('test.txt', b'function() {\n//\n\n}\n'),
            linters.SingleResult(b'function() {\n//\n}\n',
                                 ['empty lines before a closing brace']))

        self.assertEqual(
            linter.run_one('test.txt', 'hello \u200b\n'.encode('utf-8')),
            linters.SingleResult(b'hello\n', [
                'trailing whitespace',
            ]))

        self.assertEqual(
            linter.run_one('test.txt', b'function() {\r\n\n\n// \n\n}\n'),
            linters.SingleResult(b'function() {\n//\n}\n', [
                'Windows-style EOF',
                'trailing whitespace',
                'consecutive empty lines',
                'empty lines after an opening brace',
                'empty lines before a closing brace',
            ]))

    def test_command(self) -> None:
        """Tests CommandLinter."""

        linter = linters.CommandLinter({
            'commands': ['python3 tests/data/uppercase_linter.py'],
        })

        self.assertEqual(linter.run_one('test.txt', b'Hello, World!\n'),
                         linters.SingleResult(b'HELLO, WORLD!\n', ['command']))

    def test_javascript(self) -> None:
        """Tests JavaScriptLinter."""

        linter = linters.JavaScriptLinter()

        self.assertEqual(
            linter.run_one('test.js', b'  function x ( ){a;b;c;};\n'),
            linters.SingleResult(b'function x() {\n  a;\n  b;\n  c;\n}\n',
                                 ['javascript']))

        self.assertEqual(
            linter.run_one('test.js', b'#!/usr/bin/node\nreturn;\n'),
            linters.SingleResult(b'#!/usr/bin/node\nreturn;\n',
                                 ['javascript']))

    def test_oxfmt_backed_linters(self) -> None:
        """Tests the linters that format with Oxfmt."""

        self.assertEqual(
            linters.TypeScriptLinter().run_one('a.ts', b'let x:number=1\n'),
            linters.SingleResult(b'let x: number = 1;\n', ['typescript']))
        self.assertEqual(
            linters.JsonLinter().run_one('a.json', b'{"a":1,\n"b":[1,2]}\n'),
            linters.SingleResult(b'{ "a": 1, "b": [1, 2] }\n', ['json']))
        self.assertEqual(
            linters.MarkdownLinter().run_one('a.md', b'# T\n*  x\n'),
            linters.SingleResult(b'# T\n\n- x\n', ['markdown']))
        with self.assertRaisesRegex(linters.LinterException,
                                    'lint errors') as lex:
            linters.TypeScriptLinter().run_one('bad.ts', b'const = ;\n')
        self.assertEqual([(d.filename, d.lineno, d.col)
                          for d in lex.exception.diagnostics],
                         [('bad.ts', 1, 7)])
        with self.assertRaisesRegex(linters.LinterException,
                                    'Oxfmt errors'):
            linters.VueLinter().run_one(
                'a.vue', (b'<template>\n  <div></div>\n</template>\n\n'
                          b'<style lang="scss" scoped>\n'
                          b'.a >>> .b {\n  color: red;\n}\n</style>\n'))

    def test_vue(self) -> None:
        """Tests VueLinter."""

        linter = linters.VueLinter()

        with self.assertRaisesRegex(linters.LinterException,
                                    r'Found Vue errors') as lex:
            linter.run_one('test.vue',
                           b'<template>\n<b></span>\n</template>\n')
        self.assertEqual(lex.exception.diagnostics, [
            linters.Diagnostic(message='Unclosed tag',
                               filename='test.vue',
                               line='<b></span>',
                               lineno=2,
                               col=4),
            linters.Diagnostic('Unclosed tag',
                               filename='test.vue',
                               line='</template>',
                               lineno=3,
                               col=1),
        ])

        self.assertEqual(
            linter.run_one('test.vue', b'<template>\n<b></b>\n</template>\n'),
            linters.SingleResult(b'<template>\n  <b></b>\n</template>\n',
                                 ['vue']))

    def test_html(self) -> None:
        """Tests HTMLLinter."""

        linter = linters.HTMLLinter()

        self.assertEqual(
            linter.run_one(
                'test.html', b'<!DOCTYPE html>\n<html><head><title /></head>'
                b'<body>\n<input/></body></html>\n'),
            linters.SingleResult(
                b'<!doctype html>\n<html>\n  <head>\n    <title></title>\n'
                b'  </head>\n  <body>\n    <input />\n  </body>\n</html>\n',
                ['html']))

    def test_php(self) -> None:
        """Tests PHPLinter."""

        linter = linters.PHPLinter()

        self.assertEqual(
            linter.run_one('test.php', b'<?php\necho array("foo");'),
            linters.SingleResult(b'<?php\necho [\'foo\'];\n', ['php']))

        clean = b'<?php\necho [\'foo\'];\n'
        unfixable = b'<?php\neval(\'return 1;\');\n'
        results = linter.run_batch({
            'clean.php': clean,
            'src/fixable.php': b'<?php\necho array("foo");',
            'unfixable.php': unfixable,
        })
        self.assertEqual(results['clean.php'],
                         linters.SingleResult(clean, ['php']))
        self.assertEqual(results['src/fixable.php'],
                         linters.SingleResult(clean, ['php']))
        error = results['unfixable.php']
        assert isinstance(error, linters.LinterException)
        self.assertFalse(error.fixable)
        self.assertEqual(
            [(d.filename, d.lineno, d.line) for d in error.diagnostics],
            [('unfixable.php', 2, 'eval(\'return 1;\');')])

    def test_python(self) -> None:
        """Tests PythonLinter."""

        linter = linters.PythonLinter()

        with self.assertRaisesRegex(linters.LinterException,
                                    'Python lint errors') as lex:
            linter.run_one('test.py', b'def main():\n  pass\n')
        self.assertEqual(lex.exception.diagnostics, [
            linters.Diagnostic(
                message=('[pylint] C0114(missing-module-docstring) '
                         'Missing module docstring'),
                filename='test.py',
                line='def main():',
                lineno=1,
            ),
            linters.Diagnostic(
                message=('[pylint] C0116(missing-function-docstring) '
                         'Missing function or method docstring'),
                filename='test.py',
                line='def main():',
                lineno=1,
            ),
            linters.Diagnostic(
                message=('[pycodestyle] E111 indentation is not a '
                         'multiple of 4'),
                filename='test.py',
                line='  pass',
                lineno=2,
                col=3,
            ),
            linters.Diagnostic(
                message=('[pylint] W0311(bad-indentation) '
                         'Bad indentation. Found 2 spaces, expected 4'),
                filename='test.py',
                line='  pass',
                lineno=2,
            ),
        ])


    def test_python_mypy(self) -> None:
        """Tests that PythonLinter checks all files with mypy."""

        linter = linters.PythonLinter({'mypy': True})

        with tempfile.TemporaryDirectory() as tmpdir:
            files = {
                os.path.join(tmpdir, 'a', 'utils.py'): b'X: int = 1\n',
                os.path.join(tmpdir, 'b', 'utils.py'): b'Y: int = "y"\n',
                os.path.join(tmpdir, 'main.py'): b'Z: str = "z"\n',
            }
            for filename, contents in files.items():
                os.makedirs(os.path.dirname(filename), exist_ok=True)
                with open(filename, 'wb') as pyfile:
                    pyfile.write(contents)

            with self.assertRaisesRegex(linters.LinterException,
                                        'Python lint errors') as lex:
                linter.run_all(list(files), files.__getitem__)
            self.assertEqual(
                [(d.filename, d.lineno, d.line)
                 for d in lex.exception.diagnostics],
                [(os.path.join(tmpdir, 'b', 'utils.py'), 1, 'Y: int = "y"')])

    def test_oxfmt(self) -> None:
        """Tests OxfmtLinter."""

        linter = linters.OxfmtLinter()

        results = linter.run_batch({
            'a.js': b'const a = {b:"c"}\n',
            'src/b.ts': b'let x:number=1\n',
            'c.vue': (b'<template>\n<div  :a="b">hi</div>\n</template>\n'),
            'd.css': b'a{color:red}\n',
            'bad.js': b'const = ;\n',
            'deep.scss': b'.a >>> .b {\n  color: red;\n}\n',
            'deep.css': b'.a >>> .b {\n  color: red;\n}\n',
        })
        css = results['deep.css']
        assert isinstance(css, linters.LinterException)
        self.assertEqual([(d.filename, d.lineno, d.col)
                          for d in css.diagnostics], [('deep.css', 1, 5)])
        deep = results['deep.scss']
        assert isinstance(deep, linters.LinterException)
        self.assertEqual([(d.filename, d.lineno, d.col)
                          for d in deep.diagnostics], [('deep.scss', 1, 4)])
        self.assertEqual(results['a.js'],
                         linters.SingleResult(b"const a = { b: 'c' };\n",
                                              ['oxfmt']))
        self.assertEqual(results['src/b.ts'],
                         linters.SingleResult(b'let x: number = 1;\n',
                                              ['oxfmt']))
        self.assertEqual(
            results['c.vue'],
            linters.SingleResult(
                b'<template>\n  <div :a="b">hi</div>\n</template>\n',
                ['oxfmt']))
        self.assertEqual(
            results['d.css'],
            linters.SingleResult(b'a {\n  color: red;\n}\n', ['oxfmt']))
        error = results['bad.js']
        assert isinstance(error, linters.LinterException)
        self.assertEqual(
            [(d.filename, d.lineno, d.col, d.message)
             for d in error.diagnostics],
            [('bad.js', 1, 7, 'Unexpected token')])

    def test_oxlint(self) -> None:
        """Tests OxlintLinter."""

        linter = linters.OxlintLinter(
            {'config': os.path.join(os.path.dirname(__file__),
                                    'data/oxlintrc.json')})

        clean = b'const x = 1;\nexport default x;\n'
        results = linter.run_batch({
            'clean.js': clean,
            'src/fixable.ts': b'var x = 1;\nexport default x;\n',
            'error.js': b'debugger;\n',
        })
        self.assertEqual(results['clean.js'],
                         linters.SingleResult(clean, ['oxlint']))
        self.assertEqual(results['src/fixable.ts'],
                         linters.SingleResult(clean, ['oxlint']))
        error = results['error.js']
        assert isinstance(error, linters.LinterException)
        self.assertFalse(error.fixable)
        self.assertEqual(
            [(d.filename, d.lineno, d.line) for d in error.diagnostics],
            [('error.js', 1, 'debugger;')])

if __name__ == '__main__':
    unittest.main()

# vim: tabstop=4 expandtab shiftwidth=4 softtabstop=4
