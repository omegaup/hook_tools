"""A custom linter that records each run_all call in a log file."""

from typing import Optional, Sequence

from omegaup_hook_tools import linters


class RecordingLinter(linters.Linter):
    """Appends the files of each run_all call to the `log` option path."""

    def __init__(self, options: Optional[linters.Options] = None) -> None:
        super().__init__()
        self.__log = (options or {})['log']

    def run_all(self, filenames: Sequence[str],
                contents_callback: linters.ContentsCallback
                ) -> linters.MultipleResults:
        del contents_callback  # unused
        with open(self.__log, 'a', encoding='utf-8') as log:
            log.write(' '.join(filenames) + '\n')
        return linters.MultipleResults(new_contents={}, original_contents={})

    @property
    def name(self) -> str:
        return 'recording'
