"""Tests for meeting-debt."""

from __future__ import annotations

import json

import pytest

import meeting_debt as md
from scoutkit.io import EvidenceError

TODAY = "2026-07-28"


def analyze(actions, tmp_path, as_of=TODAY):
    path = tmp_path / "a.json"
    path.write_text(json.dumps({"actions": actions}), encoding="utf-8")
    return md.analyze(md.argparse.Namespace(input=str(path), as_of=as_of))


def item(**overrides):
    record = {"id": "A-1", "what": "Do the thing", "owner": "Alex Chen",
              "due": "2026-08-30", "status": "open"}
    record.update(overrides)
    return record


def codes(report) -> set[str]:
    return {f.code for f in report.findings}


def row(report, item_id):
    return next(r for r in report.sections["actions"] if r["id"] == item_id)


class TestOverdue:
    def test_a_future_item_is_not_overdue(self, tmp_path):
        report = analyze([item()], tmp_path)
        assert report.summary["overdue"] == 0
        assert not codes(report)

    def test_a_past_item_is_overdue(self, tmp_path):
        report = analyze([item(due="2026-07-01")], tmp_path)
        assert "MD002" in codes(report)
        assert row(report, "A-1")["days_late"] == 27

    def test_a_completed_past_item_is_not_overdue(self, tmp_path):
        report = analyze([item(due="2026-07-01", status="done")], tmp_path)
        assert report.summary["overdue"] == 0

    def test_an_unowned_open_item_is_flagged(self, tmp_path):
        report = analyze([item(owner="")], tmp_path)
        assert "MD005" in codes(report)

    def test_an_undated_open_item_is_flagged(self, tmp_path):
        report = analyze([item(due="")], tmp_path)
        assert "MD006" in codes(report)

    def test_an_undated_done_item_is_not_flagged(self, tmp_path):
        report = analyze([item(due="", status="done")], tmp_path)
        assert "MD006" not in codes(report)


class TestBlastRadius:
    def test_direct_blocks_count(self, tmp_path):
        report = analyze([item(id="A-1", blocks=["A-2"]), item(id="A-2")], tmp_path)
        assert row(report, "A-1")["blocks_directly"] == 1

    def test_blocks_are_counted_transitively(self, tmp_path):
        report = analyze([item(id="A-1", blocks=["A-2"]), item(id="A-2", blocks=["A-3"]),
                          item(id="A-3")], tmp_path)
        assert row(report, "A-1")["blocks_transitively"] == 2

    def test_waiting_on_is_normalized_into_a_block(self, tmp_path):
        report = analyze([item(id="A-1"), item(id="A-2", waiting_on=["A-1"])], tmp_path)
        assert row(report, "A-1")["blocks_transitively"] == 1

    def test_people_waiting_add_to_the_radius(self, tmp_path):
        report = analyze([item(id="A-1", attendees_waiting=3)], tmp_path)
        assert row(report, "A-1")["blast_radius"] == 3

    def test_an_overdue_blocking_item_is_high(self, tmp_path):
        report = analyze([item(id="A-1", due="2026-07-01", blocks=["A-2", "A-3"]),
                          item(id="A-2"), item(id="A-3")], tmp_path)
        assert "MD001" in codes(report)
        assert any(f.severity == "high" for f in report.findings if f.code == "MD001")

    def test_an_overdue_item_with_nothing_behind_it_is_medium(self, tmp_path):
        report = analyze([item(due="2026-07-01")], tmp_path)
        assert "MD001" not in codes(report)
        assert "MD002" in codes(report)

    def test_the_worst_chain_sorts_first(self, tmp_path):
        report = analyze([item(id="A-1", due="2026-07-26"),
                          item(id="A-2", due="2026-07-01", blocks=["A-3", "A-4"]),
                          item(id="A-3"), item(id="A-4")], tmp_path)
        assert report.sections["actions"][0]["id"] == "A-2"

    def test_a_reference_to_a_missing_id_does_not_inflate_the_radius(self, tmp_path):
        report = analyze([item(id="A-1", blocks=["A-99"])], tmp_path)
        assert row(report, "A-1")["blocks_transitively"] == 0


class TestDependencies:
    def test_a_cycle_is_detected(self, tmp_path):
        report = analyze([item(id="A-1", blocks=["A-2"]), item(id="A-2", blocks=["A-1"])], tmp_path)
        assert "MD003" in codes(report)
        assert report.summary["in_cycle"] == 2

    def test_a_cycle_does_not_hang_the_traversal(self, tmp_path):
        report = analyze([item(id="A-1", blocks=["A-2"]), item(id="A-2", blocks=["A-3"]),
                          item(id="A-3", blocks=["A-1"])], tmp_path)
        assert report.summary["in_cycle"] == 3

    def test_a_dangling_blocker_is_flagged(self, tmp_path):
        report = analyze([item(id="A-1", waiting_on=["A-99"])], tmp_path)
        assert "MD004" in codes(report)

    def test_an_item_waiting_on_an_overdue_blocker_is_predicted_to_slip(self, tmp_path):
        report = analyze([item(id="A-1", due="2026-07-01"),
                          item(id="A-2", due="2026-08-30", waiting_on=["A-1"])], tmp_path)
        assert "MD007" in codes(report)

    def test_an_item_waiting_on_a_healthy_blocker_is_not_flagged(self, tmp_path):
        report = analyze([item(id="A-1", due="2026-08-01"),
                          item(id="A-2", due="2026-08-30", waiting_on=["A-1"])], tmp_path)
        assert "MD007" not in codes(report)

    def test_closing_ahead_of_a_blocker_is_informational(self, tmp_path):
        report = analyze([item(id="A-1", status="open"),
                          item(id="A-2", status="done", waiting_on=["A-1"])], tmp_path)
        assert "MD010" in codes(report)
        assert all(f.severity == "info" for f in report.findings if f.code == "MD010")


class TestPatterns:
    def test_repeated_rollover_is_flagged(self, tmp_path):
        report = analyze([item(carried_over=4)], tmp_path)
        assert "MD008" in codes(report)

    def test_two_rollovers_are_not_yet_a_pattern(self, tmp_path):
        report = analyze([item(carried_over=2)], tmp_path)
        assert "MD008" not in codes(report)

    def test_an_overloaded_owner_is_flagged(self, tmp_path):
        actions = [item(id=f"A-{i}", due="2026-07-01") for i in range(1, 5)]
        report = analyze(actions, tmp_path)
        assert "MD009" in codes(report)

    def test_three_overdue_items_is_not_yet_overload(self, tmp_path):
        actions = [item(id=f"A-{i}", due="2026-07-01") for i in range(1, 4)]
        report = analyze(actions, tmp_path)
        assert "MD009" not in codes(report)

    def test_overload_counts_per_owner(self, tmp_path):
        actions = [item(id=f"A-{i}", due="2026-07-01", owner="Alex") for i in range(1, 3)]
        actions += [item(id=f"B-{i}", due="2026-07-01", owner="Dana") for i in range(1, 3)]
        report = analyze(actions, tmp_path)
        assert "MD009" not in codes(report)


class TestLoading:
    def test_a_bare_list_is_accepted(self, tmp_path):
        path = tmp_path / "a.json"
        path.write_text(json.dumps([item()]), encoding="utf-8")
        report = md.analyze(md.argparse.Namespace(input=str(path), as_of=TODAY))
        assert report.summary["actions"] == 1

    def test_an_action_with_no_description_is_an_evidence_error(self, tmp_path):
        with pytest.raises(EvidenceError):
            analyze([{"id": "A-1", "owner": "Alex"}], tmp_path)

    def test_an_empty_list_is_an_evidence_error(self, tmp_path):
        with pytest.raises(EvidenceError):
            analyze([], tmp_path)

    def test_a_non_numeric_waiting_count_is_an_evidence_error(self, tmp_path):
        with pytest.raises(EvidenceError):
            analyze([item(attendees_waiting="lots")], tmp_path)

    def test_a_bad_dependency_shape_is_an_evidence_error(self, tmp_path):
        with pytest.raises(EvidenceError):
            analyze([item(blocks={"a": 1})], tmp_path)

    def test_a_single_dependency_string_is_accepted(self, tmp_path):
        report = analyze([item(id="A-1", blocks="A-2"), item(id="A-2")], tmp_path)
        assert row(report, "A-1")["blocks_directly"] == 1

    def test_a_bad_as_of_is_an_evidence_error(self, tmp_path):
        with pytest.raises(EvidenceError):
            analyze([item()], tmp_path, as_of="nope")


class TestReportContract:
    def test_it_admits_the_radius_depends_on_declared_dependencies(self, tmp_path):
        report = analyze([item()], tmp_path)
        assert any("bothered to write down" in n for n in report.notes)

    def test_it_never_claims_to_change_anything(self, tmp_path):
        report = analyze([item()], tmp_path)
        assert any("Nothing is re-dated" in n for n in report.notes)

    def test_a_clean_list_passes(self, tmp_path):
        assert analyze([item()], tmp_path).verdict == "pass"


class TestBundledExample:
    def test_the_example_surfaces_its_planted_defects(self, template):
        path = template("meeting-debt", "actions.example.json")
        report = md.analyze(md.argparse.Namespace(input=str(path), as_of=TODAY))
        assert {"MD001", "MD002", "MD003", "MD004", "MD005",
                "MD006", "MD007", "MD008", "MD009", "MD010"} <= codes(report)

    def test_the_example_puts_the_widest_chain_first(self, template):
        path = template("meeting-debt", "actions.example.json")
        report = md.analyze(md.argparse.Namespace(input=str(path), as_of=TODAY))
        assert report.sections["actions"][0]["id"] == "A-1"
        assert report.summary["widest_blast_radius"] == 6

    def test_the_example_detects_the_telemetry_cycle(self, template):
        path = template("meeting-debt", "actions.example.json")
        report = md.analyze(md.argparse.Namespace(input=str(path), as_of=TODAY))
        assert {r["id"] for r in report.sections["actions"] if r["in_cycle"]} == {"A-9", "A-10"}
