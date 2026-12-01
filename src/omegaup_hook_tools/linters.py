'''Linters for various languages.'''
# pylint: disable=too-many-lines

from __future__ import print_function

from html.parser import HTMLParser
import bisect
import dataclasses
import importlib.util
import json
import logging
import os
import os.path
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
from typing import (Any, Callable, Dict, List, Mapping, NamedTuple, Optional,
                    Pattern, Set, Text, Sequence, Tuple, Union)

from . import git_tools


def _unicode_whitespace() -> Text:
    '''Returns a string constant with all whitespace characters, sans \n.'''
    return repr(''.join(
        re.findall(
            r'\s',
            ''.join(chr(c) for c in range(sys.maxunicode + 1)
                    if c != ord('\n')))))[1:-1]


def _find_pip_tool(name: Text) -> Text:
    '''Tries to find a pip tool in a few default locations.'''
    for prefix in ['/usr/bin', '/usr/local/bin']:
        toolpath = os.path.join(prefix, name)
        if os.path.exists(toolpath):
            return toolpath
    return os.path.join(os.environ['HOME'], '.local/bin', name)


def _which(program: Text) -> Text:
    '''Looks for |program| in $PATH. Similar to UNIX's `which` command.'''
    for path in ['./node_modules/.bin'] + os.environ['PATH'].split(os.pathsep):
        exe_file = os.path.abspath(os.path.join(path.strip('"'), program))
        if os.path.isfile(exe_file) and os.access(exe_file, os.X_OK):
            return exe_file
    raise Exception(f'`{program}` not found')


_TIDY_PATH = os.path.join(git_tools.HOOK_TOOLS_ROOT, 'data/tidy')
_OXFMT_CONFIG = os.path.join(git_tools.HOOK_TOOLS_ROOT, 'data/oxfmtrc.json')
_PRETTIER_RE = re.compile(r'^(?:[^\s:]+\s*)?[^\s:]+: (.*) \((\d+):(\d+)\)\s*$')
_DIAGNOSTIC_RE = re.compile(r'^([^:\s]+):(\d+):(\d+): (.*)$')
_OXC_MESSAGE_RE = re.compile(r'^\s*[x\u00d7!] (.*)$')
_OXC_LOCATION_RE = re.compile(
    r'^\s*(?:,-|\u256d\u2500)\[(.+):(\d+):(\d+)\]$')

Options = Mapping[str, Any]
ContentsCallback = Callable[[str], bytes]


class SingleResult(NamedTuple):
    '''The result of Linter.run_one().'''
    contents: bytes
    violations: Sequence[str] = ()


class MultipleResults(NamedTuple):
    '''The result of Linter.run_all().'''
    new_contents: Mapping[str, bytes]
    original_contents: Mapping[str, bytes]
    violations: Sequence[str] = ()


class ProblematicTerm(NamedTuple):
    '''Represents a list of problematic terms/messages associated with them.'''
    regexps: Sequence[Pattern[bytes]]
    message: str
    allowlist: Optional[Sequence[Pattern[str]]]
    denylist: Optional[Sequence[Pattern[str]]]


@dataclasses.dataclass
class Diagnostic:
    '''A diagnostic message.'''
    message: str
    filename: str
    line: Optional[str] = None
    lineno: Optional[int] = None
    col: Optional[int] = None
    col_end: Optional[int] = None
    level: str = 'error'


class LinterException(Exception):
    '''A fatal exception during linting.'''

    def __init__(
            self,
            message: Text,
            fixable: bool = True,
            diagnostics: Sequence[Diagnostic] = ()
    ) -> None:
        super().__init__(message)
        self.__message = message
        self.__fixable = fixable
        self.__diagnostics = diagnostics

    @property
    def message(self) -> Text:
        '''A message that can be presented to the user.'''
        return self.__message

    @property
    def fixable(self) -> bool:
        '''Whether this exception supports being fixed.'''
        return self.__fixable

    @property
    def diagnostics(self) -> Sequence[Diagnostic]:
        '''Any diagnostics that this LinterException could have.'''
        return self.__diagnostics


def _process_diagnostics_output(
        filename: str,
        lines: Sequence[str],
        output: str,
        toolname: Optional[str] = None) -> Sequence[Diagnostic]:
    '''Process the output of a tool in standard format.'''
    diagnostics: List[Diagnostic] = []
    for line in output.split('\n'):
        match = _DIAGNOSTIC_RE.match(line.strip())
        if not match:
            continue
        if os.path.basename(match.group(1)) != os.path.basename(filename):
            # Some diagnostics will refer to other code locations, maybe in
            # other files.
            continue
        highlighted_line = ''
        lineno = int(match.group(2))
        if len(lines) >= lineno:
            highlighted_line = lines[lineno - 1].rstrip()
        diagnostics.append(
            Diagnostic(
                (f'[{toolname}] {match.group(4)}'
                 if toolname else match.group(4)),
                filename=filename,
                lineno=lineno,
                line=highlighted_line,
                col=int(match.group(3)) or None,
            ))
    return diagnostics


def _write_files(root: str, files: Mapping[str, bytes]) -> None:
    '''Writes |files| under |root|, keeping their relative paths.'''
    for filename, contents in files.items():
        path = os.path.join(root, filename)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as outfile:
            outfile.write(contents)


def _parse_oxc_diagnostics(
        output: str,
        files: Mapping[str, bytes]) -> Dict[str, List[Diagnostic]]:
    '''Parses the graphical diagnostics that Oxc tools print.

    Each diagnostic starts with a "x <message>" line and points to its
    location with a ",-[<path>:<line>:<col>]" line.
    '''
    diagnostics: Dict[str, List[Diagnostic]] = {}
    message = ''
    for line in output.split('\n'):
        message_match = _OXC_MESSAGE_RE.match(line)
        if message_match:
            message = message_match.group(1)
            continue
        location_match = _OXC_LOCATION_RE.match(line)
        if not location_match or location_match.group(1) not in files:
            continue
        filename = location_match.group(1)
        lines = files[filename].decode('utf-8').split('\n')
        lineno = int(location_match.group(2))
        diagnostics.setdefault(filename, []).append(
            Diagnostic(
                message,
                filename=filename,
                lineno=lineno,
                line=(lines[lineno - 1].rstrip()
                      if lineno <= len(lines) else ''),
                col=int(location_match.group(3)) or None,
            ))
    return diagnostics


def _check_oxfmt_output(filename: str, contents: bytes,
                        new_contents: bytes) -> None:
    '''Rejects Oxfmt output that changes what the code means.

    Oxfmt rewrites the Vue `>>>` deep combinator in SCSS as `> > >`, which
    selects different elements, so the file must use `::v-deep` instead.
    '''
    if new_contents.count(b'>>>') >= contents.count(b'>>>'):
        return
    lines = contents.decode('utf-8').split('\n')
    raise LinterException(
        'Oxfmt errors',
        fixable=False,
        diagnostics=[
            Diagnostic(
                ('Oxfmt changes the >>> combinator in SCSS into > > >. '
                 'Use ::v-deep instead.'),
                filename=filename,
                lineno=lineno,
                line=line.rstrip(),
                col=line.index('>>>') + 1,
            ) for lineno, line in enumerate(lines, start=1) if '>>>' in line
        ])


def _custom_command(command: Text, filename: Text,
                    original_filename: Text) -> List[Text]:
    '''A custom command.'''

    return [
        '/bin/bash', '-c',
        f'{command} {shlex.quote(filename)} {shlex.quote(original_filename)}',
    ]


def _lint_javascript(filename: Text,
                     contents: bytes,
                     extra_commands: Optional[Sequence[Text]] = None) -> bytes:
    '''Runs Oxfmt on |contents|, then any extra commands.'''
    # Keep the shebang unmodified.
    header = b''
    if contents.startswith(b'#!'):
        header, contents = contents.split(b'\n', 1)
        header += b'\n'
    contents = _lint_oxfmt(contents, filename)
    if not extra_commands:
        return header + contents
    with tempfile.NamedTemporaryFile(suffix='.js') as js_out:
        js_out.write(contents)
        js_out.flush()
        for args in (_custom_command(command, js_out.name, filename)
                     for command in extra_commands):
            try:
                logging.debug('lint_javascript: Running %s', args)
                subprocess.run(args,
                               check=True,
                               stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,
                               universal_newlines=True)
            except subprocess.CalledProcessError as cpe:
                lines = contents.decode('utf-8').split('\n')
                diagnostics: List[Diagnostic] = []
                for line in cpe.output.strip().split('\n'):
                    match = _PRETTIER_RE.match(line)
                    if not match:
                        continue
                    diagnostics.append(
                        Diagnostic(
                            f'{match.group(1)}',
                            filename=filename,
                            lineno=int(match.group(2)),
                            line=lines[int(match.group(2)) - 1].rstrip(),
                            col=int(match.group(3)) or None,
                        ))
                raise LinterException('JavaScript lint errors',
                                      fixable=False,
                                      diagnostics=diagnostics) from cpe
        with open(js_out.name, 'rb') as js_in:
            return header + js_in.read()


def _lint_html(contents: bytes, strict: bool) -> bytes:
    '''Runs tidy on |contents|.'''

    args = [
        _TIDY_PATH, '-q', '-config',
        os.path.join(git_tools.HOOK_TOOLS_ROOT, 'data/tidy.txt')
    ]
    logging.debug('lint_html: Running %s', args)
    result = subprocess.run(args,
                            input=contents,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            check=False,
                            cwd=git_tools.HOOK_TOOLS_ROOT)

    if result.returncode == 0:
        return result.stdout
    if result.returncode == 1 and not strict:
        # |result.returncode| == 1 means that there were warnings.
        return result.stdout

    raise LinterException(result.stderr.decode('utf-8', errors='replace'))


def _lint_oxfmt(contents: bytes, filename: Text) -> bytes:
    '''Runs Oxfmt on |contents|.'''
    args = [
        _which('oxfmt'),
        f'--config={_OXFMT_CONFIG}',
        f'--stdin-filepath={filename}',
    ]
    logging.debug('lint_oxfmt: Running %s', args)
    result = subprocess.run(args,
                            input=contents,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            check=False,
                            cwd=git_tools.HOOK_TOOLS_ROOT)
    if result.returncode != 0:
        output = (result.stdout + result.stderr).decode('utf-8',
                                                        errors='replace')
        raise LinterException(
            'lint errors',
            fixable=False,
            diagnostics=_parse_oxc_diagnostics(output, {
                filename: contents
            }).get(filename, []))
    _check_oxfmt_output(filename, contents, result.stdout)
    return result.stdout


def _lint_prettier(contents: bytes, filename: Text) -> bytes:
    '''Runs prettier on |contents| .'''
    args = [
        _which('prettier'), '--single-quote', '--trailing-comma=all',
        '--no-config',
        f'--stdin-filepath={filename}'
    ]
    logging.debug('lint_prettier: Running %s', args)
    result = subprocess.run(args,
                            input=contents,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            check=False,
                            cwd=git_tools.HOOK_TOOLS_ROOT)

    if result.returncode != 0:
        lines = contents.decode('utf-8').split('\n')
        diagnostics: List[Diagnostic] = []
        for line in result.stderr.decode('utf-8',
                                         errors='replace').strip().split('\n'):
            match = _PRETTIER_RE.match(line)
            if not match:
                continue
            diagnostics.append(
                Diagnostic(
                    f'{match.group(1)}',
                    filename=filename,
                    lineno=int(match.group(2)),
                    line=lines[int(match.group(2)) - 1].rstrip(),
                    col=int(match.group(3)) or None,
                ))
        raise LinterException('lint errors',
                              fixable=False,
                              diagnostics=diagnostics)

    return result.stdout


def _lint_stylelint(contents: bytes, filename: Text) -> bytes:
    '''Runs stylelint on |contents| .'''
    args = [
        _which('stylelint'),
        '--stdin',
        f'--stdin-filename={filename}',
        '--fix',
    ]
    logging.debug('lint_style: Running %s', args)
    result = subprocess.run(args,
                            input=contents,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            check=False)

    if result.returncode == 0:
        # Everything is correct!
        return contents

    if result.returncode != 2:
        # stylelint returns 1 if something went catastrophically wrong, or 78
        # if there was a problem with the configuration. This means that the
        # only return code that we expect right now is 2, which is returned if
        # there were lint errors.
        raise LinterException(result.stdout.decode('utf-8'))

    if result.stdout != contents:
        # If stylelint was able to automatically fix anything, we go with
        # that.
        return result.stdout

    args = [
        _which('stylelint'),
        '--stdin',
        f'--stdin-filename={filename}',
        '--formatter=unix',
    ]
    logging.debug('lint_style: Running %s', args)
    result = subprocess.run(args,
                            input=contents,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            check=False)

    if result.returncode != 0:
        raise LinterException(
            'lint errors',
            fixable=False,
            diagnostics=_process_diagnostics_output(
                filename,
                lines=contents.decode('utf-8').split('\n'),
                output=result.stdout.decode('utf-8').strip()))

    return contents


class Linter:
    '''An abstract Linter.'''
    # pylint: disable=R0903

    # A batch linter implements run_batch(), which lints every file in a
    # single call, and the runner calls it instead of run_one().
    batch = False

    def __init__(self) -> None:
        pass

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        '''Runs the linter against |contents|.'''
        del filename  # unused
        return SingleResult(contents)

    def run_all(self, filenames: Sequence[str],
                contents_callback: ContentsCallback) -> MultipleResults:
        '''Runs the linter against a subset of files.'''
        del filenames, contents_callback  # unused
        return MultipleResults(new_contents={}, original_contents={})

    def run_batch(
        self, files: Mapping[str, bytes]
    ) -> Mapping[str, Union[SingleResult, LinterException]]:
        '''Runs the linter against all |files| at once.'''
        results: Dict[str, Union[SingleResult, LinterException]] = {}
        for filename, contents in files.items():
            try:
                results[filename] = self.run_one(filename, contents)
            except LinterException as lex:
                results[filename] = lex
        return results

    @property
    def name(self) -> Text:
        '''Gets the name of the linter.'''
        return 'linter'


class JavaScriptLinter(Linter):
    '''Runs Oxfmt and any extra commands against |files|.'''

    # pylint: disable=R0903

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        self.__options = options or {}

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        try:
            return SingleResult(
                _lint_javascript(filename, contents,
                                 self.__options.get('extra_js_linters')),
                ['javascript'])
        except subprocess.CalledProcessError as cpe:
            raise LinterException(
                str(b'\n'.join(cpe.output.split(b'\n')[1:]),
                    encoding='utf-8')) from cpe

    @property
    def name(self) -> Text:
        return 'javascript'


class TypeScriptLinter(Linter):
    '''Runs Oxfmt against |files|.'''

    # pylint: disable=R0903

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        del options

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        try:
            return SingleResult(_lint_oxfmt(contents, filename),
                                ['typescript'])
        except subprocess.CalledProcessError as cpe:
            raise LinterException(
                str(b'\n'.join(cpe.output.split(b'\n')[1:]),
                    encoding='utf-8')) from cpe

    @property
    def name(self) -> Text:
        return 'typescript'


class KarelLinter(Linter):
    '''Runs prettier against |files|.'''

    # pylint: disable=R0903

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        del options

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        try:
            return SingleResult(_lint_prettier(contents, filename),
                                ['karel'])
        except subprocess.CalledProcessError as cpe:
            raise LinterException(
                str(b'\n'.join(cpe.output.split(b'\n')[1:]),
                    encoding='utf-8')) from cpe

    @property
    def name(self) -> Text:
        return 'karel'


class MarkdownLinter(Linter):
    '''Runs Oxfmt against |files|.'''

    # pylint: disable=R0903

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        del options

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        try:
            return SingleResult(_lint_oxfmt(contents, filename),
                                ['markdown'])
        except subprocess.CalledProcessError as cpe:
            raise LinterException(
                str(b'\n'.join(cpe.output.split(b'\n')[1:]),
                    encoding='utf-8')) from cpe

    @property
    def name(self) -> Text:
        return 'markdown'


class JsonLinter(Linter):
    '''Runs Oxfmt against |files|.'''

    # pylint: disable=R0903

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        del options

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        try:
            return SingleResult(_lint_oxfmt(contents, filename),
                                ['json'])
        except subprocess.CalledProcessError as cpe:
            raise LinterException(
                str(b'\n'.join(cpe.output.split(b'\n')[1:]),
                    encoding='utf-8')) from cpe

    @property
    def name(self) -> Text:
        return 'json'


class WhitespaceLinter(Linter):
    '''Removes annoying superfluous whitespace.'''
    # pylint: disable=R0903

    _VALIDATIONS = [
        ('Windows-style EOF', re.compile(br'\r\n?'), br'\n'),
        ('trailing whitespace', re.compile(br'[ \t\r\f\v]+\n'), br'\n'),
        ('consecutive empty lines', re.compile(br'\n\n\n+'), br'\n\n'),
        ('empty lines after an opening brace', re.compile(br'{\n\n+'),
         br'{\n'),
        ('empty lines before a closing brace', re.compile(br'\n+\n(\s*})'),
         br'\n\1'),
    ]

    _UNICODE_VALIDATIONS = [
        ('Windows-style EOF', re.compile(r'\r\n?'), r'\n'),
        ('trailing whitespace',
         re.compile(r'[' + _unicode_whitespace() + r'\u200b\u200c]+\n'),
         r'\n'),
        ('consecutive empty lines', re.compile(r'\n\n\n+'), r'\n\n'),
        ('empty lines after an opening brace', re.compile(r'{\n\n+'), r'{\n'),
        ('empty lines before a closing brace', re.compile(r'\n+\n(\s*})'),
         r'\n\1'),
    ]

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        del options

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        '''Runs all validations against |files|.

        A validation consists of performing regex substitution against the
        contents of each file in |files|.  Validation fails if the resulting
        content is not identical to the original.  The contents of the files
        will be presented as a single string, allowing for multi-line matches.
        '''
        violations = []

        # Run all validations sequentially, so all violations can be fixed
        # together.
        try:
            unicode_contents = contents.decode('utf-8')
            for (error_string, unicode_search,
                 unicode_replace) in WhitespaceLinter._UNICODE_VALIDATIONS:
                unicode_replaced = unicode_search.sub(unicode_replace,
                                                      unicode_contents)
                if unicode_replaced != unicode_contents:
                    violations.append(error_string)
                    unicode_contents = unicode_replaced
            contents = unicode_contents.encode('utf-8')
        except UnicodeDecodeError:
            for error_string, search, replace in WhitespaceLinter._VALIDATIONS:
                replaced = search.sub(replace, contents)
                if replaced != contents:
                    violations.append(error_string)
                    contents = replaced

        return SingleResult(contents, violations)

    @property
    def name(self) -> Text:
        return 'whitespace'


class ProblematicTermsLinter(Linter):
    '''Warns if there are problematic terms in the codebase.'''
    # pylint: disable=R0903

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        self.__terms: List[ProblematicTerm] = []
        for term in (options or {}).get('terms', []):
            if not isinstance(term, dict):
                raise ValueError(f'{term} is not a dictionary')
            if 'regexps' not in term:
                raise ValueError(f'{term} does not contain a key "regexps"')
            if not isinstance(term['regexps'], list):
                raise ValueError(f'{term} is not a list of string')
            if not all(isinstance(regexp, str) for regexp in term['regexps']):
                raise ValueError(f'{term} is not a list of string')
            allowlist: Optional[Sequence[Pattern[str]]] = None
            denylist: Optional[Sequence[Pattern[str]]] = None
            if 'allowlist' in term:
                allowlist = [
                    re.compile(pattern) for pattern in term['allowlist']
                ]
            if 'denylist' in term:
                denylist = [
                    re.compile(pattern) for pattern in term['denylist']
                ]
            self.__terms.append(
                ProblematicTerm(
                    regexps=[
                        re.compile(regexp.encode('utf-8'), re.MULTILINE)
                        for regexp in term['regexps']
                    ],
                    message=term.get('message', 'is a problematic term'),
                    allowlist=allowlist,
                    denylist=denylist,
                ))

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        '''Tries to identify problematic term in the provided file.'''
        diagnostics = []
        lines = contents.split(b'\n')
        start_indices: List[int] = [0]

        for line in lines:
            start_indices.append(start_indices[-1] + len(line) + 1)

        for term in self.__terms:
            if term.denylist is not None and any(
                    r.match(filename) for r in term.denylist):
                continue
            if term.allowlist is not None and not any(
                    r.match(filename) for r in term.allowlist):
                continue
            for regexp in term.regexps:
                for match in regexp.finditer(contents):
                    found_term = match.group()
                    lineno = bisect.bisect_left(start_indices, match.start())
                    col = match.start() - start_indices[lineno] + 1
                    diagnostics.append(
                        Diagnostic(
                            f'{found_term.decode("utf-8")}: {term.message}',
                            filename=filename,
                            lineno=lineno + 1,
                            col=col,
                            col_end=col + len(found_term)))

        if diagnostics:
            raise LinterException('Found problematic terms',
                                  diagnostics=diagnostics,
                                  fixable=False)

        return SingleResult(contents, [])

    @property
    def name(self) -> Text:
        return 'problematic_terms'


class VueHTMLParser(HTMLParser):
    '''A parser that can understand .vue template files.'''

    # pylint: disable=R0903

    def __init__(self) -> None:
        super().__init__()
        self._stack: List[Tuple[Text, List[Tuple[str, Optional[str]]], Text,
                                Tuple[int, int]]] = []
        self._tags: List[Tuple[Text, List[Tuple[str, Optional[str]]], str,
                               Tuple[int, int], Tuple[int, int]]] = []
        self._id_linter_enabled = True
        self.diagnostics: List[Diagnostic] = []
        self._lines: List[str] = []
        self._filename: str = ''

    def error(self, message: Text) -> None:
        '''Raises an error given the message.'''

        raise LinterException(message)

    def parse(
            self, contents: Text, filename: str
    ) -> Sequence[Tuple[Text, List[Tuple[str, Optional[str]]], Text, Text]]:
        '''Parses |contents| and returns the .vue-specific sections.'''

        self._stack = []
        self._tags = []
        self._filename = filename
        self._lines = contents.split('\n')
        self.feed(contents)

        sections = []
        for tag, attrs, starttag, start, end in self._tags:
            line_range = []
            if len(self._lines[start[0]]) > len(starttag) + start[1]:
                line_range.append(self._lines[start[0]][len(starttag)
                                                        + start[1]:])
            line_range += self._lines[start[0] + 1:end[0]]
            if end[1] > 0:
                line_range.append(self._lines[end[0]][:end[1]])
            sections.append((tag, attrs, starttag, '\n'.join(line_range)))
        return sections

    def handle_starttag(self, tag: Text,
                        attrs: List[Tuple[Text, Optional[Text]]]) -> None:
        line, col = self.getpos()
        self._stack.append((tag, attrs, str(self.get_starttag_text()),
                            (line - 1, col)))
        if not self._id_linter_enabled:
            return
        for name, _ in attrs:
            if name == 'id':
                self.diagnostics.append(
                    Diagnostic(
                        'Use of "id" attribute in .vue files is discouraged.',
                        filename=self._filename,
                        line=self._lines[line - 1],
                        lineno=line,
                        col=col + 1))

    def handle_endtag(self, tag: Text) -> None:
        while self._stack and self._stack[-1][0] != tag:
            self._stack.pop()
        if not self._stack or self._stack[-1][0] != tag:
            line, col = self.getpos()
            self.diagnostics.append(
                Diagnostic('Unclosed tag',
                           filename=self._filename,
                           line=self._lines[line - 1],
                           lineno=line,
                           col=col + 1))
            return
        _, attrs, starttag, begin = self._stack.pop()
        if not self._stack:
            line, col = self.getpos()
            self._tags.append((tag, attrs, starttag, begin, (line - 1, col)))

    def handle_comment(self, data: Text) -> None:
        if data.find('id-lint ') < 0:
            return
        self._id_linter_enabled = data.strip().split()[1] == 'on'


class VueLinter(Linter):
    '''A linter for .vue files.'''

    # pylint: disable=R0903

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        self.__options = options or {}

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        parser = VueHTMLParser()
        try:
            sections = parser.parse(contents.decode('utf-8'),
                                    filename=filename)
        except AssertionError as assertion:
            raise LinterException(str(assertion),
                                  diagnostics=parser.diagnostics,
                                  fixable=False) from assertion
        if parser.diagnostics:
            raise LinterException('Found Vue errors',
                                  diagnostics=parser.diagnostics,
                                  fixable=False)

        new_sections = []
        for tag, _, starttag, section_contents in sorted(
                sections,
                key=lambda x: ['template', 'script', 'style'].index(x[0])):
            try:
                new_sections.append(
                    f'{starttag}\n{section_contents.rstrip()}\n</{tag}>')
            except subprocess.CalledProcessError as cpe:
                raise LinterException(
                    str(b'\n'.join(cpe.output.split(b'\n')[1:]),
                        encoding='utf-8'),
                    fixable=False) from cpe

        if len(new_sections) != len(sections):
            raise LinterException(
                (f'Mismatched sections: expecting {len(sections)}, '
                 f'got {len(new_sections)}'),
                fixable=False)

        contents = '\n\n'.join(new_sections).encode('utf-8') + b'\n'
        if self.__options.get('stylelint', False):
            contents = _lint_stylelint(contents, filename)

        # Finally, run Oxfmt on the whole thing.
        return SingleResult(_lint_oxfmt(contents, filename), ['vue'])

    @property
    def name(self) -> Text:
        return 'vue'


class StyleLinter(Linter):
    '''A linter for .css/.scss files.'''

    # pylint: disable=R0903

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        del options

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        contents = _lint_stylelint(contents, filename)

        # Finally, run Oxfmt on the whole thing.
        return SingleResult(_lint_oxfmt(contents, filename), ['style'])

    @property
    def name(self) -> Text:
        return 'style'


class HTMLLinter(Linter):
    '''Runs HTML Tidy + Oxfmt.'''

    # pylint: disable=R0903

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        self.__options = options or {}

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        contents = _lint_html(
            contents, strict=bool(self.__options.get('strict', False)))

        # Finally, run Oxfmt on the whole thing.
        return SingleResult(_lint_oxfmt(contents, filename), ['html'])

    @property
    def name(self) -> Text:
        return 'html'


class PHPLinter(Linter):
    '''Runs the PHP Code Sniffer and the PHP Code Beautifier.'''
    # pylint: disable=R0903

    batch = True

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        self.__options = options or {}
        standard = self.__options.get(
            'standard',
            os.path.join(git_tools.HOOK_TOOLS_ROOT,
                         'data/phpcbf/Standards/OmegaUp/ruleset.xml'))
        self.__common_args = [
            '--encoding=utf-8',
            f'--standard={standard}',
            f'--parallel={os.cpu_count() or 1}',
        ]

    def _phpcs(self, paths: Mapping[str, str],
               files: Mapping[str, bytes]) -> Dict[str, List[Diagnostic]]:
        '''Runs phpcs once and groups its diagnostics by filename.'''
        args = ([_which('phpcs'), '-s', '-q', '--report=emacs']
                + self.__common_args + list(paths))
        logging.debug('lint_php: Running %s', shlex.join(args))
        result = subprocess.run(args,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                check=False)
        diagnostics: Dict[str, List[Diagnostic]] = {}
        if result.returncode == 0:
            return diagnostics
        output = result.stdout.decode('utf-8', errors='replace')
        for line in output.split('\n'):
            match = _DIAGNOSTIC_RE.match(line.strip())
            if not match or match.group(1) not in paths:
                continue
            filename = paths[match.group(1)]
            lines = files[filename].decode('utf-8').split('\n')
            lineno = int(match.group(2))
            diagnostics.setdefault(filename, []).append(
                Diagnostic(
                    match.group(4),
                    filename=filename,
                    lineno=lineno,
                    line=(lines[lineno - 1].rstrip()
                          if lineno <= len(lines) else ''),
                    col=int(match.group(3)) or None,
                ))
        if not diagnostics:
            logging.debug('lint_php: Return code %d, stderr = %s',
                          result.returncode, result.stderr)
            raise LinterException(
                result.stderr.decode('utf-8', errors='replace') or output)
        return diagnostics

    def run_batch(
        self, files: Mapping[str, bytes]
    ) -> Dict[str, Union[SingleResult, LinterException]]:
        '''Runs phpcs on all files, then phpcbf on the files that fail.'''
        results: Dict[str, Union[SingleResult, LinterException]] = {
            filename: SingleResult(contents, ['php'])
            for filename, contents in files.items()
        }
        with tempfile.TemporaryDirectory(prefix='php_linter_') as tmpdir:
            tmpdir = os.path.realpath(tmpdir)
            paths: Dict[str, str] = {}
            for filename, contents in files.items():
                path = os.path.join(tmpdir, filename)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, 'wb') as phpfile:
                    phpfile.write(contents)
                paths[path] = filename
            diagnostics = self._phpcs(paths, files)
            if not diagnostics:
                return results
            failing = [
                path for path, filename in paths.items()
                if filename in diagnostics
            ]
            args = [_which('phpcbf')] + self.__common_args + failing
            logging.debug('lint_php: Running %s', shlex.join(args))
            result = subprocess.run(args,
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE,
                                    check=False)
            # phpcbf returns 1 when it fixed something and 2 when it could not
            # fix everything. Any other non-zero code is an error.
            if result.returncode not in (0, 1, 2):
                raise LinterException(
                    result.stderr.decode('utf-8', errors='replace')
                    or result.stdout.decode('utf-8', errors='replace'))
            for path in failing:
                filename = paths[path]
                with open(path, 'rb') as phpfile:
                    new_contents = phpfile.read()
                if new_contents != files[filename]:
                    # If phpcbf was able to fix anything, go with that. The
                    # remaining phpcs errors show up after the fix is applied.
                    results[filename] = SingleResult(new_contents, ['php'])
                else:
                    results[filename] = LinterException(
                        'phpcs lint errors',
                        fixable=False,
                        diagnostics=diagnostics[filename])
        return results

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        result = self.run_batch({filename: contents})[filename]
        if isinstance(result, LinterException):
            raise result
        return result

    @property
    def name(self) -> Text:
        return 'php'


def _mypy_groups(filenames: Sequence[str]) -> List[List[str]]:
    '''Splits |filenames| so that no group has two files with one module name.

    mypy stops with "Duplicate module named" when two of its arguments map to
    the same module, so files like a/utils.py and b/utils.py go to different
    groups. A module name ends with the file stem, or with the directory name
    for an __init__.py, so files with different last components never collide.
    '''
    groups: List[Tuple[Set[str], List[str]]] = []
    for filename in filenames:
        name = os.path.splitext(os.path.basename(filename))[0]
        if name == '__init__':
            name = os.path.basename(os.path.dirname(filename))
        for names, group in groups:
            if name not in names:
                names.add(name)
                group.append(filename)
                break
        else:
            groups.append(({name}, [filename]))
    return [group for _, group in groups]


def _run_mypy(filenames: Sequence[str],
              contents_callback: ContentsCallback) -> List[Diagnostic]:
    '''Runs one mypy process over |filenames|.'''
    args = [
        _which('python3'),
        '-m',
        'mypy',
        '--show-column-numbers',
        '--strict',
        '--no-incremental',
        '--follow-imports=silent',
        *filenames,
    ]
    logging.debug('lint_python: Running %s', args)
    result = subprocess.run(args,
                            check=False,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            universal_newlines=True)
    if result.returncode == 0:
        return []
    diagnostics: List[Diagnostic] = []
    lines: Dict[str, List[str]] = {}
    for line in result.stdout.split('\n'):
        match = _DIAGNOSTIC_RE.match(line.strip())
        if not match:
            continue
        filename = os.path.normpath(match.group(1))
        if filename not in filenames:
            # Some diagnostics will refer to other code locations, maybe in
            # other files.
            continue
        if filename not in lines:
            lines[filename] = contents_callback(filename).decode(
                'utf-8').split('\n')
        lineno = int(match.group(2))
        diagnostics.append(
            Diagnostic(
                f'[mypy] {match.group(4)}',
                filename=filename,
                lineno=lineno,
                line=(lines[filename][lineno - 1].rstrip()
                      if lineno <= len(lines[filename]) else ''),
                col=int(match.group(3)) or None,
            ))
    if not diagnostics:
        raise LinterException(result.stdout, fixable=False)
    return diagnostics


class PythonLinter(Linter):
    '''Runs pycodestyle, pylint, and Mypy.'''

    # pylint: disable=R0903

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        self.__options = options or {}

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        diagnostics: List[Diagnostic] = []
        lines = contents.decode('utf-8').split('\n')
        with tempfile.TemporaryDirectory(prefix='python_linter_') as tmpdir:
            tmp_path = os.path.join(tmpdir, os.path.basename(filename))
            with open(tmp_path, 'wb') as pyfile:
                pyfile.write(contents)

            python3 = _which('python3')

            args = [
                python3, '-m', 'pycodestyle',
                '--format=%(path)s:%(row)d:%(col)d: %(code)s %(text)s',
                tmp_path
            ]
            for configname in ('pycodestyle_config', 'pep8_config'):
                if configname not in self.__options:
                    continue
                args.append(f'--config={self.__options[configname]}')
                break
            try:
                logging.debug('lint_python: Running %s', args)
                subprocess.run(args,
                               check=True,
                               stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,
                               universal_newlines=True)
            except subprocess.CalledProcessError as cpe:
                diagnostics.extend(
                    _process_diagnostics_output(filename,
                                                lines,
                                                cpe.output.strip(),
                                                toolname='pycodestyle'))

            # We need to disable import-error/no-name-in-module since the file
            # won't be checked in the repository, but in a temporary directory.
            args = [
                python3,
                '-m',
                'pylint',
                '--output-format=text',
                ('--msg-template={abspath}:{line}:{column}: '
                 '{msg_id}({symbol}) {msg}'),
                '--reports=no',
                '--disable=import-error',
                '--disable=no-name-in-module',
                tmp_path,
            ]
            if 'pylint_config' in self.__options:
                args.append(f'--rcfile={self.__options["pylint_config"]}')
            try:
                logging.debug('lint_python: Running %s', args)
                subprocess.run(args,
                               check=True,
                               stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,
                               universal_newlines=True)
            except subprocess.CalledProcessError as cpe:
                diagnostics.extend(
                    _process_diagnostics_output(filename,
                                                lines,
                                                cpe.output.strip(),
                                                toolname='pylint'))

        if diagnostics:
            diagnostics.sort(key=lambda d: d.lineno or 0)
            raise LinterException('Python lint errors',
                                  fixable=False,
                                  diagnostics=diagnostics)
        return SingleResult(contents, [])

    def run_all(self, filenames: Sequence[str],
                contents_callback: ContentsCallback) -> MultipleResults:
        if not self.__options.get('mypy', False):
            return MultipleResults(new_contents={}, original_contents={})
        diagnostics: List[Diagnostic] = []
        for group in _mypy_groups(filenames):
            diagnostics.extend(_run_mypy(group, contents_callback))
        if diagnostics:
            raise LinterException('Python lint errors',
                                  fixable=False,
                                  diagnostics=diagnostics)
        return MultipleResults(new_contents={}, original_contents={})

    @property
    def name(self) -> Text:
        return 'python'


class ClangFormatLinter(Linter):
    '''Runs clang-format.'''

    # pylint: disable=R0903

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        del options

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        with tempfile.TemporaryDirectory(
                prefix='clang_format_linter_') as tmpdir:
            tmp_path = os.path.join(tmpdir, os.path.basename(filename))
            with open(tmp_path, 'wb') as outf:
                outf.write(contents)

            args = [
                _which('clang-format'),
                '--style=file',
                '--fallback-style=Google',
                f'--assume-filename={filename}',
                tmp_path,
            ]
            logging.debug('lint_clang_format: Running %s', args)
            result = subprocess.run(args,
                                    check=False,
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
            if result.returncode != 0:
                raise LinterException('Found clang-format errors',
                                      diagnostics=[
                                          Diagnostic(
                                              result.stderr.decode('utf-8'),
                                              filename=filename),
                                      ],
                                      fixable=False)
            return SingleResult(result.stdout, ['clang-format'])

    @property
    def name(self) -> Text:
        return 'clang-format'


class EslintLinter(Linter):
    '''Runs eslint.'''

    # pylint: disable=R0903

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        del options
        self.__lock = threading.Lock()
        self.__eslint_state: Optional[Tuple[int, str]] = None

    def _get_port_and_token(self) -> Tuple[int, str]:
        if self.__eslint_state is None:
            with self.__lock:
                if self.__eslint_state is None:
                    args = [
                        _which('npx'),
                        'eslint_d',
                        'start',
                    ]
                    logging.debug('lint_eslint: Running %s', args)
                    subprocess.check_call(args,
                                          env={
                                              **os.environ, 'HOME': '/tmp'
                                          })
                    with open('/tmp/.eslint_d', encoding='utf-8') as portfile:
                        port_str, token = portfile.read().strip().split()
                    self.__eslint_state = (int(port_str), token)
        return self.__eslint_state

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        port, token = self._get_port_and_token()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.connect(('localhost', port))
            args = [
                token,
                os.getcwd(),
                '--fix-dry-run',
                '--stdin',
                '--stdin-filename',
                filename,
                '--format=json',
                '--cache',
            ]
            logging.debug('lint_eslint: Running %s', args)
            sock.sendall(shlex.join(args).encode('utf-8') + b'\n')
            sock.sendall(contents)
            sock.shutdown(socket.SHUT_WR)

            stdout_chunks: List[bytes] = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                stdout_chunks.append(chunk)
            stdout = (b''.join(stdout_chunks)).decode('utf-8')
            try:
                reports = json.loads(stdout)
            except json.decoder.JSONDecodeError as jde:
                # If there's extra data, let's just ignore it and try once
                # more.
                if jde.msg != 'Extra data':
                    raise
                reports = json.loads(stdout[:jde.pos])
            assert len(reports) == 1, reports
            report = reports[0]

            if len(report['messages']) > 0:
                lines = contents.decode('utf-8').split('\n')
                diagnostics = [
                    Diagnostic(
                        message=(f'[eslint] {message["message"]} '
                                 f'[{message["ruleId"]}]'),
                        filename=filename,
                        line=lines[message['line'] - 1],
                        lineno=message['line'],
                        col=message['column'],
                        col_end=(message['endColumn']
                                 if 'endColumn' in message else None),
                    ) for message in report['messages']
                ]
                raise LinterException('Eslint lint errors',
                                      fixable=False,
                                      diagnostics=diagnostics)
            if 'output' in report:
                # There were fixable errors.
                return SingleResult(report['output'].encode('utf-8'),
                                    ['eslint'])

            return SingleResult(contents, [])

    @property
    def name(self) -> Text:
        return 'eslint'


class OxfmtLinter(Linter):
    '''Runs the Oxfmt formatter once over all files.'''
    # pylint: disable=R0903

    batch = True

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        self.__options = options or {}

    def run_batch(
        self, files: Mapping[str, bytes]
    ) -> Dict[str, Union[SingleResult, LinterException]]:
        config = os.path.abspath(
            self.__options.get(
                'config',
                _OXFMT_CONFIG))
        with tempfile.TemporaryDirectory(prefix='oxfmt_linter_') as tmpdir:
            _write_files(tmpdir, files)
            args = [_which('oxfmt'), f'--config={config}', *files]
            logging.debug('lint_oxfmt: Running %s', args)
            # Running from |tmpdir| keeps the project's ignore files from
            # skipping the files that were explicitly requested.
            result = subprocess.run(args,
                                    check=False,
                                    cwd=tmpdir,
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT,
                                    universal_newlines=True)
            diagnostics = _parse_oxc_diagnostics(result.stdout, files)
            if result.returncode != 0 and not diagnostics:
                raise LinterException(result.stdout, fixable=False)
            results: Dict[str, Union[SingleResult, LinterException]] = {}
            for filename, contents in files.items():
                if filename in diagnostics:
                    results[filename] = LinterException(
                        'Oxfmt errors',
                        fixable=False,
                        diagnostics=diagnostics[filename])
                    continue
                with open(os.path.join(tmpdir, filename), 'rb') as formatted:
                    new_contents = formatted.read()
                try:
                    _check_oxfmt_output(filename, contents, new_contents)
                except LinterException as lex:
                    results[filename] = lex
                    continue
                results[filename] = SingleResult(new_contents, ['oxfmt'])
        return results

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        result = self.run_batch({filename: contents})[filename]
        if isinstance(result, LinterException):
            raise result
        return result

    @property
    def name(self) -> Text:
        return 'oxfmt'


class OxlintLinter(Linter):
    '''Runs the Oxlint linter once over all files.'''
    # pylint: disable=R0903

    batch = True

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        self.__options = options or {}

    def run_batch(
        self, files: Mapping[str, bytes]
    ) -> Dict[str, Union[SingleResult, LinterException]]:
        args = [_which('oxlint'), '--fix', '--format=unix']
        config = self.__options.get('config', '.oxlintrc.json')
        if os.path.isfile(config):
            args.append(f'--config={os.path.abspath(config)}')
        with tempfile.TemporaryDirectory(prefix='oxlint_linter_') as tmpdir:
            _write_files(tmpdir, files)
            args.extend(files)
            logging.debug('lint_oxlint: Running %s', args)
            result = subprocess.run(args,
                                    check=False,
                                    cwd=tmpdir,
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT,
                                    universal_newlines=True)
            diagnostics: Dict[str, List[Diagnostic]] = {}
            for line in result.stdout.split('\n'):
                match = _DIAGNOSTIC_RE.match(line.strip())
                if not match or match.group(1) not in files:
                    continue
                filename = match.group(1)
                lines = files[filename].decode('utf-8').split('\n')
                lineno = int(match.group(2))
                diagnostics.setdefault(filename, []).append(
                    Diagnostic(
                        f'[oxlint] {match.group(4)}',
                        filename=filename,
                        lineno=lineno,
                        line=(lines[lineno - 1].rstrip()
                              if lineno <= len(lines) else ''),
                        col=int(match.group(3)) or None,
                    ))
            if result.returncode != 0 and not diagnostics:
                raise LinterException(result.stdout, fixable=False)
            results: Dict[str, Union[SingleResult, LinterException]] = {}
            for filename in files:
                if filename in diagnostics:
                    results[filename] = LinterException(
                        'Oxlint lint errors',
                        fixable=False,
                        diagnostics=diagnostics[filename])
                    continue
                with open(os.path.join(tmpdir, filename), 'rb') as fixed:
                    results[filename] = SingleResult(fixed.read(),
                                                     ['oxlint'])
        return results

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        result = self.run_batch({filename: contents})[filename]
        if isinstance(result, LinterException):
            raise result
        return result

    @property
    def name(self) -> Text:
        return 'oxlint'


class CustomLinter(Linter):
    '''A lazily, dynamically-loaded linter.'''

    def __init__(self, custom_linter: Options,
                 config_file_path: Text) -> None:
        super().__init__()
        self.__module_path = os.path.join(
            os.path.dirname(config_file_path), custom_linter['path'])
        self.__config = custom_linter
        self.__instance: Optional[Linter] = None
        self.__options: Dict[Text, Text] = {}

    @property
    def _instance(self) -> Linter:
        if self.__instance is not None:
            return self.__instance
        custom_linter_module_spec = importlib.util.spec_from_file_location(
            self.__module_path.rstrip('.py').replace('/', '_'),
            self.__module_path)
        if custom_linter_module_spec is None:
            raise RuntimeError(f'Cannot find module {self.__module_path!r}')
        custom_linter_module = importlib.util.module_from_spec(
            custom_linter_module_spec)
        custom_linter_module_spec.loader.exec_module(  # type: ignore
            custom_linter_module)
        self.__instance = getattr(custom_linter_module,
                                  self.__config['class_name'])(self.__options)
        return self.__instance

    def __call__(self, options: Optional[Options] = None
                 ) -> 'CustomLinter':
        # Instead of the constructor being stored in the map of available
        # linters, a live instance of this class is stored. Later, this
        # function is called in lieu of the constructor.
        if options:
            self.__options = dict(options)
        return self

    def __getstate__(self) -> Mapping[Text, Any]:
        # This is needed to prevent self.__instance from being pickled, which
        # is something that is not supported.
        return {
            '_CustomLinter__config': self.__config,
            '_CustomLinter__module_path': self.__module_path,
            '_CustomLinter__options': self.__options,
            '_CustomLinter__instance': None,
        }

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        return self._instance.run_one(filename, contents)

    def run_all(self, filenames: Sequence[Text],
                contents_callback: Callable[[Text], bytes]) -> MultipleResults:
        return self._instance.run_all(filenames, contents_callback)

    @property
    def name(self) -> Text:
        return self._instance.name


class CommandLinter(Linter):
    '''Runs a custom command as linter.'''

    # pylint: disable=R0903

    def __init__(self, options: Optional[Options] = None) -> None:
        super().__init__()
        self.__options = options or {}

    def run_one(self, filename: str, contents: bytes) -> SingleResult:
        extension = os.path.splitext(filename)[1]
        with tempfile.NamedTemporaryFile(suffix=extension) as tmp:
            tmp.write(contents)
            tmp.flush()

            commands = [
                _custom_command(command, tmp.name, filename)
                for command in self.__options.get('commands', [])
            ]

            for args in commands:
                try:
                    logging.debug('lint_command: Running %s', args)
                    subprocess.run(args,
                                   check=True,
                                   stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT,
                                   universal_newlines=True)
                except subprocess.CalledProcessError as cpe:
                    raise LinterException(cpe.output, fixable=False) from cpe

            with open(tmp.name, 'rb') as tmp_in:
                return SingleResult(tmp_in.read(), ['command'])

    @property
    def name(self) -> Text:
        return f'command ({self.__options.get("commands", [])})'


# vim: tabstop=4 expandtab shiftwidth=4 softtabstop=4
