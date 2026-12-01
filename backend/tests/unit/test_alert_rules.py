"""The alert rules only name series the backend exports.

A rule on a series that does not exist never fires and never errors, which is
the failure mode of alerting. ``promtool check rules`` cannot see it; this does.
Run ``promtool`` too (ops/monitoring/synthiq-alerts.rules.yml, header).
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from app.monitoring.metrics import REGISTRY

RULES = Path(__file__).resolve().parents[3] / "ops" / "monitoring" / "synthiq-alerts.rules.yml"
TESTS = RULES.with_name("synthiq-alerts.test.yml")


def _exported_series() -> set[str]:
    names: set[str] = set()
    for family in REGISTRY.collect():
        if family.type == "counter":
            names.add(f"{family.name}_total")
        elif family.type == "histogram":
            names.update(f"{family.name}{suffix}" for suffix in ("_bucket", "_count", "_sum"))
        else:
            names.add(family.name)
    return names


def _rules() -> list[dict[str, str]]:
    document = yaml.safe_load(RULES.read_text(encoding="utf-8"))
    return [rule for group in document["groups"] for rule in group["rules"]]


def test_every_synthiq_series_a_rule_names_is_exported() -> None:
    exported = _exported_series()
    used = {name for rule in _rules() for name in re.findall(r"\bsynthiq_[a-z_]+\b", rule["expr"])}
    assert used, "no synthiq_* series found in the rules: the pattern or the file moved"
    assert sorted(used - exported) == []


def test_every_rule_has_a_severity_and_a_summary() -> None:
    for rule in _rules():
        assert rule["labels"]["severity"] in {"page", "warn"}, rule["alert"]
        assert rule["annotations"]["summary"], rule["alert"]


def test_every_rule_has_a_promtool_unit_test() -> None:
    tested = {
        case["alertname"]
        for group in yaml.safe_load(TESTS.read_text(encoding="utf-8"))["tests"]
        for case in group["alert_rule_test"]
    }
    # These need histograms or windows promtool tests would only repeat.
    untested_by_design = {
        "SynthiqRealtimeProviderErrorsRising",
        "SynthiqRealtimeConnectFailing",
        "SynthiqFirstAudioSlow",
        "SynthiqToolEventsDropped",
        "SynthiqCampaignTerminalStatusMissing",
        "SynthiqDrainCutCalls",
    }
    missing = {rule["alert"] for rule in _rules()} - tested - untested_by_design
    assert missing == set()
