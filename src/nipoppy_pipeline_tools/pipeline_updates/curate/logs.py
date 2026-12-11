"""Logging helpers, with GitHub Actions groups and annotations."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from nipoppy_pipeline_tools.report_text import escape

DEFAULT_LOG_LEVEL = "INFO"
LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def count(n: int, noun: str) -> str:
    """Format ``n`` with ``noun`` in the singular or plural, e.g. "2 attempts"."""
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def format_issues(issues: Sequence[str]) -> str:
    """Format ``issues`` as an indented list, one issue per line."""
    return "\n".join(f"  - {issue}" for issue in issues)


@contextmanager
def log_group(title: str) -> Iterator[None]:
    """Fold the log lines written inside this block in the GitHub Actions log."""
    in_actions = os.getenv("GITHUB_ACTIONS") == "true"
    if in_actions:
        # workflow commands must start the line, so they bypass the log format
        print(f"::group::{title}", file=sys.stderr, flush=True)
    try:
        yield
    finally:
        if in_actions:
            print("::endgroup::", file=sys.stderr, flush=True)


class GitHubActionsFormatter(logging.Formatter):
    """Format warning and error log records as GitHub Actions annotations."""

    def format(self, record: logging.LogRecord) -> str:
        """Return ``record`` as an annotation if it is a warning or error."""
        message = super().format(record)
        if record.levelno >= logging.ERROR:
            command = "error"
        elif record.levelno >= logging.WARNING:
            command = "warning"
        else:
            return message
        # the annotation shows the level and GitHub adds timestamps, so the
        # annotation only has the message and traceback
        annotation = record.getMessage()
        if record.exc_text:
            annotation += f"\n{record.exc_text}"
        return f"::{command}::{escape(annotation)}"
