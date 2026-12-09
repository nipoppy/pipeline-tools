"""Tests for the compatibility tier."""

import json
import logging
import warnings
from pathlib import Path

import pytest
import yaml
from helpers import DATA
from packaging.version import Version

from nipoppy_pipeline_tools.bundle import Bundle
from nipoppy_pipeline_tools.catalog import CHECK_CATALOG
from nipoppy_pipeline_tools.config import ChecksConfig
from nipoppy_pipeline_tools.findings import Severity, Tier, TierStatus
from nipoppy_pipeline_tools.tiers import compatibility as compat
from nipoppy_pipeline_tools.tiers.base import REGISTRY, CheckContext
from nipoppy_pipeline_tools.tiers.compatibility import checks as compat_checks
from nipoppy_pipeline_tools.tiers.runner import run_tier

TOOL_DATA = DATA / "tool-1.0.0"

COMPAT_IDS = {i for i, (t, _, _) in CHECK_CATALOG.items() if t == Tier.COMPATIBILITY}


def make_bundle(tmp_path: Path, name: str = "tool-1.0.0", extra_files=()) -> Bundle:
    path = tmp_path / "pipelines" / "processing" / name
    path.mkdir(parents=True)
    for source in TOOL_DATA.iterdir():
        (path / source.name).write_bytes(source.read_bytes())
    for extra in extra_files:
        (path / extra).write_text("{}")
    return Bundle.from_dir(path)


def make_ctx(tmp_path: Path, *bundles: Bundle) -> CheckContext:
    return CheckContext(
        repo_root=tmp_path, config=ChecksConfig(), bundles=list(bundles)
    )


def fake_validation(error=None, warning=None, log=None):
    """Return a ``check_pipeline_bundle`` stand-in with the given problems."""

    def check(path, strict=False):
        if warning:
            warnings.warn(warning, DeprecationWarning, stacklevel=2)
        if log:
            logging.getLogger("nipoppy").warning(log)
        if strict and error:
            raise ValueError(error)

    return check


class TestRegistration:
    def test_complete(self):
        assert compat.COMPLETE is True

    def test_ids_registered_as_info(self):
        assert COMPAT_IDS <= set(REGISTRY)
        assert all(CHECK_CATALOG[i][1] == Severity.INFO for i in COMPAT_IDS)


class TestNipoppyWarnings:
    def test_clean_bundle(self, tmp_path, monkeypatch):
        monkeypatch.setattr(compat_checks, "check_pipeline_bundle", fake_validation())
        bundle = make_bundle(tmp_path)
        assert compat_checks.check_nipoppy_warnings(bundle, make_ctx(tmp_path)) == []

    def test_warning_becomes_error_in_strict_pass(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            compat_checks,
            "check_pipeline_bundle",
            fake_validation(warning="SCHEMA_VERSION 1 is deprecated"),
        )
        bundle = make_bundle(tmp_path)
        findings = compat_checks.check_nipoppy_warnings(bundle, make_ctx(tmp_path))
        messages = [f.message for f in findings]
        assert len(messages) == 1
        assert " error: SCHEMA_VERSION 1 is deprecated" in messages[0]
        assert messages[0].startswith("Nipoppy ")

    def test_error_and_log_warning(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            compat_checks,
            "check_pipeline_bundle",
            fake_validation(error="bad descriptor", log="field X is deprecated"),
        )
        bundle = make_bundle(tmp_path)
        findings = compat_checks.check_nipoppy_warnings(bundle, make_ctx(tmp_path))
        kinds = sorted(f.message.split(":")[0].split()[-1] for f in findings)
        assert kinds == ["error", "warning"]

    def test_bundle_path_is_shortened(self, tmp_path, monkeypatch):
        bundle = make_bundle(tmp_path)
        monkeypatch.setattr(
            compat_checks,
            "check_pipeline_bundle",
            fake_validation(error=f"{bundle.path.resolve()}/config.json is invalid"),
        )
        findings = compat_checks.check_nipoppy_warnings(bundle, make_ctx(tmp_path))
        assert findings[0].message.endswith("error: config.json is invalid")

    def test_tier_is_report_only(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            compat_checks, "check_pipeline_bundle", fake_validation(error="bad")
        )
        bundle = make_bundle(tmp_path)
        result = run_tier(Tier.COMPATIBILITY, bundle, make_ctx(tmp_path, bundle))
        assert result.status == TierStatus.PASSED
        assert all(
            f.severity == Severity.INFO and not f.blocking for f in result.findings
        )


class TestDeprecatedFields:
    def findings(self, tmp_path, monkeypatch, rules, **kwargs):
        original = compat_checks.load_rules
        path = tmp_path / "rules.yml"
        path.write_text(json.dumps({"rules": rules}))
        monkeypatch.setattr(compat_checks, "load_rules", lambda: original(path))
        bundle = make_bundle(tmp_path, **kwargs)
        monkeypatch.setattr(compat_checks, "check_pipeline_bundle", fake_validation())
        result = run_tier(Tier.COMPATIBILITY, bundle, make_ctx(tmp_path, bundle))
        return [
            f
            for f in result.findings
            if f.check_id == compat_checks.DEPRECATED_FIELDS_ID
        ]

    def test_shipped_rules_are_valid(self):
        # A misspelled "rules" key would load as no rules at all.
        data = yaml.safe_load(compat_checks.RULES_PATH.read_text())
        assert set(data) == {"rules"}
        for rule in compat_checks.load_rules():
            Version(rule.removed_in)

    def test_no_hit(self, tmp_path, monkeypatch):
        rule = dict(kind="config_field", name="GONE", removed_in="1.0", message="m")
        assert self.findings(tmp_path, monkeypatch, [rule]) == []

    def test_config_field_in_step(self, tmp_path, monkeypatch):
        rule = dict(
            kind="config_field", name="ANALYSIS_LEVEL", removed_in="1.0", message="m"
        )
        (finding,) = self.findings(tmp_path, monkeypatch, [rule])
        assert finding.subject == "ANALYSIS_LEVEL"
        assert finding.file == "config.json"
        assert "1.0" in finding.message

    def test_file(self, tmp_path, monkeypatch):
        rule = dict(kind="file", name="old.json", removed_in="1.0", message="m")
        (finding,) = self.findings(
            tmp_path, monkeypatch, [rule], extra_files=["old.json"]
        )
        assert (finding.subject, finding.file) == ("old.json", "old.json")

    def test_schema_version(self, tmp_path, monkeypatch):
        rule = dict(kind="schema_version", name="1", removed_in="2.0", message="m")
        (finding,) = self.findings(tmp_path, monkeypatch, [rule])
        assert finding.subject == "1"

    def test_invalid_rule_file(self, tmp_path):
        path = tmp_path / "rules.yml"
        path.write_text("rules: [{kind: nope, name: x, removed_in: '1', message: m}]")
        with pytest.raises(ValueError):
            compat_checks.load_rules(path)
