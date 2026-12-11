"""Small argparse parsers, one per pattern that styx may turn into a sub-command.

The JSON files next to this module are the styx output for these parsers.
To regenerate one, e.g. ``count.json``::

    python -c "import argdump, parsers; print(argdump.dumps(parsers.count()))" > d.json
    npx -y --package @styx-api/cli styx build d.json --out out --backend boutiques

then set ``"tool-version": "1.0.0"`` in ``out/boutiques/descriptor.json``,
as the ``updates-str`` of the add_new_versions.yml workflow does.
"""

import argparse


def nargs_optional():
    """Build a parser with options that take an optional value (nargs="?")."""
    p = argparse.ArgumentParser(prog="tool", description="A test tool.")
    p.add_argument("bids_dir")
    p.add_argument(
        "--cifti-output", nargs="?", const="91k", default=False, choices=("91k", "170k")
    )
    p.add_argument("--hmc-init-frame", nargs="?", const="auto", default=None)
    p.add_argument("--nprocs", nargs="?", const=1, type=int)
    return p


def count():
    """Build a parser with a counted flag (action="count")."""
    p = argparse.ArgumentParser(prog="tool", description="A test tool.")
    p.add_argument("-v", "--verbose", dest="verbose_count", action="count", default=0)
    return p


def mutex_valued():
    """Build a parser with mutually exclusive groups that include a valued option."""
    p = argparse.ArgumentParser(prog="tool", description="A test tool.")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--fs-subjects-dir", type=str)
    g.add_argument("--fs-no-reconall", action="store_false", dest="run_reconall")
    g2 = p.add_mutually_exclusive_group(required=True)
    g2.add_argument("-d", "--dicom_dir_template")
    g2.add_argument("--files", nargs="*")
    g3 = p.add_mutually_exclusive_group()
    g3.add_argument("--atlases", nargs="+")
    g3.add_argument("--skip-parcellation", action="store_true")
    return p


def mutex_flags():
    """Build a parser with a mutually exclusive group of flags only."""
    p = argparse.ArgumentParser(prog="tool", description="A test tool.")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--submm-recon", action="store_true", dest="hires")
    g.add_argument("--no-submm-recon", action="store_false", dest="hires")
    return p


def boolean_optional():
    """Build a parser with a --flag/--no-flag pair (BooleanOptionalAction)."""
    p = argparse.ArgumentParser(prog="tool", description="A test tool.")
    p.add_argument("--msm", action=argparse.BooleanOptionalAction, default=True)
    return p
