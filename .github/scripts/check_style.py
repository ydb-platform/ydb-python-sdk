"""Supplement Ruff with pycodestyle and Pyflakes' unused-name checks."""

import re
from pathlib import Path

import pycodestyle
from pyflakes import checker, messages


class StyleReport(pycodestyle.StandardReport):
    """Apply blanket and code-specific noqa comments to both sets of checks."""

    noqa = re.compile(r"# noqa\b(?::\s*([A-Z]+\d+(?:[,\s]+[A-Z]+\d+)*))?", re.IGNORECASE)

    def error(self, line_number, offset, text, check):
        if 1 <= line_number <= len(self.lines):
            directive = self.noqa.search(self.lines[line_number - 1])
            if directive:
                codes = directive.group(1)
                if not codes or text[:4].startswith(tuple(re.split(r"[,\s]+", codes))):
                    return
        return super().error(line_number, offset, text, check)


@pycodestyle.register_check
class UnusedNames:
    """Ruff permits redundant aliases and treats _ as a dummy in more contexts."""

    codes = {
        messages.UnusedImport: "F401",
        messages.UnusedVariable: "F841",
        messages.UnusedAnnotation: "F842",
    }

    def __init__(self, tree, filename):
        self.tree = tree
        self.filename = filename

    def run(self):
        for message in checker.Checker(self.tree, self.filename, builtins={"_"}).messages:
            code = self.codes.get(type(message))
            if not code or (code == "F401" and Path(self.filename) == Path("ydb/table.py")):
                continue
            text = message.message % message.message_args
            yield message.lineno, message.col, f"{code} {text}", type(self)


if __name__ == "__main__":
    # pycodestyle 2.11 suppresses all findings before their codes reach the reporter.
    pycodestyle.noqa = lambda line: False
    report = pycodestyle.StyleGuide(parse_argv=True, reporter=StyleReport).check_files()
    raise SystemExit(bool(report.total_errors))
