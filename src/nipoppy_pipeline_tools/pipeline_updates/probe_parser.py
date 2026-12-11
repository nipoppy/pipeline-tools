"""Check that a pipeline's parser entry point can be imported.

Run as a script with the pipeline's own Python, so it only uses the standard
library: ``python probe_parser.py MODULE:ATTRIBUTE``.

Exit codes:

- 0: the module was imported and has the attribute.
- 1: importing the module failed in one of its dependencies. Another Python
  version may work.
- 2: invalid usage.
- 3: the module or the attribute doesn't exist. No Python version will help.
"""

import importlib
import os
import sys

EXIT_OK, EXIT_IMPORT_FAILED, EXIT_USAGE, EXIT_MISSING = 0, 1, 2, 3


def _is_own_module(missing: str | None, module_name: str) -> bool:
    """Whether ``missing`` is ``module_name`` or one of its parent packages."""
    return missing is not None and (
        module_name == missing or module_name.startswith(missing + ".")
    )


def probe(location: str) -> tuple[int, str]:
    """Import the ``module:attribute`` at ``location``.

    Returns the exit code and a message for it.
    """
    module_name, _, attribute = location.partition(":")
    if not module_name or not attribute:
        return EXIT_USAGE, f"Expected MODULE:ATTRIBUTE, got {location!r}."
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as error:
        if _is_own_module(error.name, module_name):
            return EXIT_MISSING, f"Module {module_name} not found: {error}"
        return EXIT_IMPORT_FAILED, f"Importing {module_name} failed: {error!r}"
    except Exception as error:
        return EXIT_IMPORT_FAILED, f"Importing {module_name} failed: {error!r}"
    # Looked up only after the import succeeded: an AttributeError raised while
    # importing comes from a dependency.
    if not hasattr(module, attribute):
        return EXIT_MISSING, f"{module_name} has no attribute {attribute!r}."
    return EXIT_OK, f"Imported {location}."


def main() -> None:
    """Probe the location given on the command line and exit with its code."""
    if len(sys.argv) != 2:
        print("Usage: probe_parser.py MODULE:ATTRIBUTE", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    # Python puts this script's directory first on the path; its sibling modules
    # must not shadow the pipeline's imports.
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != here]
    code, message = probe(sys.argv[1])
    print(message, file=sys.stderr if code else sys.stdout)
    sys.exit(code)


if __name__ == "__main__":
    main()
