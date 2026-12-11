#!/usr/bin/env python3
"""Generate a reference file describing Nipoppy string substitutions."""

import argparse
import json
import re
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

try:
    from nipoppy.env import PROGRAM_VERSION
except ImportError:
    PROGRAM_VERSION = None

DOCS_VERSION = PROGRAM_VERSION or "stable"

FALLBACK_DOCS_URL = (
    "https://nipoppy.readthedocs.io/en/stable/reference/substitutions.html"
)

DEFAULT_DOCS_URL = (
    f"https://nipoppy.readthedocs.io/en/{DOCS_VERSION}/reference/substitutions.html"
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = (
    REPO_ROOT
    / "src"
    / "nipoppy_pipeline_tools"
    / "data"
    / "substitutions_reference.json"
)


class SubstitutionsParser(HTMLParser):
    """Parse substitution sections from a rendered reference page."""

    MAIN_CONTENT_ROLE = "main"

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.sections = {}
        self.current_heading = None
        self.section_ids = []
        self.in_main_content = False
        self.in_list_item = False
        self.list_item_depth = 0
        self.list_item_text = []

    def handle_starttag(self, tag, attrs):
        """Handle an opening HTML tag."""
        attributes = dict(attrs)
        if tag == "article":
            if attributes.get("role") == self.MAIN_CONTENT_ROLE:
                self.in_main_content = True
            return
        if not self.in_main_content:
            return
        if tag == "section":
            section_id = attributes.get("id")
            if section_id is not None:
                self.section_ids.append(section_id)
        elif tag == "h3":
            self._start_heading()
        elif tag == "li":
            self.list_item_depth += 1
            if self.list_item_depth == 1:
                self.in_list_item = True
                self.list_item_text = []

    def handle_endtag(self, tag):
        """Handle a closing HTML tag."""
        if tag == "article":
            self.in_main_content = False
            self.section_ids = []
            self._reset_list_item()
            return
        if not self.in_main_content:
            return
        if tag == "section":
            if self.section_ids:
                self.section_ids.pop()
        elif tag == "li":
            self.list_item_depth -= 1
            if self.list_item_depth == 0:
                self._finish_list_item()

    def handle_data(self, data):
        """Accumulate text content for the current list item."""
        if self.in_list_item:
            self.list_item_text.append(data)

    def _start_heading(self):
        if self.section_ids:
            self.current_heading = self.section_ids[-1]
            self.sections.setdefault(self.current_heading, [])

    def _finish_list_item(self):
        self.in_list_item = False
        if self.current_heading is None:
            return
        text = re.sub(r"\s+", " ", "".join(self.list_item_text)).strip()
        if text:
            self.sections[self.current_heading].append(text)

    def _reset_list_item(self):
        self.in_list_item = False
        self.list_item_depth = 0
        self.list_item_text = []


def fetch_page(url):
    """Fetch the rendered HTML page at url and return its text."""
    request = urllib.request.Request(
        url, headers={"User-Agent": "python-NipoppyPipelineTools"}
    )
    with urllib.request.urlopen(request) as response:
        return response.read().decode("utf-8")


def fetch_page_with_fallback(url):
    """Fetch a page, falling back to the stable docs, and return the used URL."""
    try:
        return fetch_page(url), url
    except urllib.error.HTTPError as error:
        if error.code != 404 or url == FALLBACK_DOCS_URL:
            raise
        print(f"Page not found at {url}, using {FALLBACK_DOCS_URL}")
        return fetch_page(FALLBACK_DOCS_URL), FALLBACK_DOCS_URL


def parse_substitutions(html_text):
    """Parse substitution sections from the rendered reference page."""
    parser = SubstitutionsParser()
    parser.feed(html_text)
    parser.close()
    return parser.sections


def write_reference(output_path, url, sections):
    """Write substitution sections to a JSON reference file."""
    reference = {
        "substitutions_doc_url": url,
        "sections": sections,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(reference, indent=4) + "\n")


def generate_substitutions_reference(url=DEFAULT_DOCS_URL, output_path=DEFAULT_OUTPUT):
    """Generate the substitution reference file."""
    print(f"Fetching substitutions documentation from {url}")
    html_text, used_url = fetch_page_with_fallback(url)
    sections = parse_substitutions(html_text)
    if not sections:
        raise RuntimeError("No substitutions found in the fetched documentation.")
    write_reference(output_path, used_url, sections)
    print(f"Wrote {len(sections)} sections to {output_path}")


def _build_parser():
    """Build the command-line argument parser."""
    parser = argparse.ArgumentParser(
        description=(
            "Fetch the Nipoppy string substitution documentation and write the "
            "available substitutions to a JSON reference file."
        )
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_DOCS_URL,
        help="URL of the rendered substitutions documentation page.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="Path to write the reference JSON file.",
    )
    return parser


def main():
    """Write the reference file given on the command line."""
    parser = _build_parser()
    args = parser.parse_args()
    generate_substitutions_reference(url=args.url, output_path=args.output)


if __name__ == "__main__":
    main()
