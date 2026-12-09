"""Exit codes and the setup error of the command-line interface."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import click

EXIT_OK, EXIT_BLOCKING, EXIT_USAGE = 0, 1, 2


class SetupError(click.ClickException):
    """A problem with the inputs that stops the run before any check."""

    exit_code = EXIT_USAGE


@contextmanager
def internal_errors() -> Iterator[None]:
    """Turn unexpected exceptions into a SetupError: "Internal error: ..."."""
    try:
        yield
    except click.ClickException:
        raise
    except Exception as error:
        raise SetupError(f"Internal error: {error!r}") from error
