"""Tests for the review notes of curated files."""

import json

import pytest

from nipoppy_pipeline_tools.pipeline_updates.curate.review import compare, review_notes


@pytest.mark.parametrize(
    "reference,curated,expected",
    [
        ({"a": 1, "b": "x"}, {"a": 2, "b": "y", "c": 3}, []),
        ({"a": 1, "b": 2}, {"a": 1}, ["`b` removed"]),
        (
            {"subjs": ["01"], "session": "1"},
            {"subjects": ["01"], "ses": "1", "other": "1"},
            # two new keys have the value of session, so no hint
            [
                "`subjs` removed (new `subjects` has the same value)",
                "`session` removed",
            ],
        ),
        (
            {"n": {"threads": 8}},
            {"n": {"threads": "8"}},
            ['`n.threads` changed from int 8 to str "8"'],
        ),
        ({"x": None}, {"x": 1}, ["`x` changed from null null to int 1"]),
        (
            {"x": "a" * 50},
            {"x": [1]},
            [f'`x` changed from str "{"a" * 36}... to list [1]'],
        ),
        (
            {"paths": ["a", "b", "c"]},
            {"paths": ["a", "d"]},
            ["2 of 3 entries removed from `paths`"],
        ),
        # lists of objects are left to the diff
        ({"steps": [{"a": 1}]}, {"steps": []}, []),
        ({"a": 1}, [1], ['`the top level` changed from dict {"a": 1} to list [1]']),
    ],
)
def test_compare(reference, curated, expected):
    assert compare(reference, curated) == expected


def test_review_notes_reads_json5(tmp_path):
    reference = tmp_path / "reference.json"
    reference.write_text(json.dumps({"a": 1, "b": 2}))
    curated = tmp_path / "curated.json5"
    curated.write_text("// comment\n{a: 1}")

    assert review_notes(curated, reference) == ["`b` removed"]


def test_review_notes_invalid_file(tmp_path):
    reference = tmp_path / "reference.json"
    reference.write_text("{}")
    curated = tmp_path / "curated.json"
    curated.write_text("{bad")

    assert review_notes(curated, reference) == []
