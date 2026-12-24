"""Keep the #1361 coverage and the subject input boundary intact."""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HELDOUT = REPO / "evals/heldout"
SUITE = "revision_response_integrity"


def test_revision_response_integrity_freeze_uses_lf_bytes() -> None:
    suite_dir = HELDOUT / SUITE
    readme = (suite_dir / "README.md").read_text(encoding="utf-8")
    pinned_files = {
        "Inventory": suite_dir / "heldout_set.json",
        "Rubric": suite_dir / "adjudication_rubric.md",
    }
    paths = [path.relative_to(REPO).as_posix() for path in pinned_files.values()]
    attributes = subprocess.check_output(
        ["git", "-c", "core.autocrlf=true", "check-attr", "text", "eol", "--", *paths],
        cwd=REPO,
        text=True,
    ).splitlines()
    for path in paths:
        assert f"{path}: text: set" in attributes
        assert f"{path}: eol: lf" in attributes
    for label, path in pinned_files.items():
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert f"| {label} SHA-256 | `{digest}` |" in readme


def test_revision_response_integrity_covers_issue_1361() -> None:
    inventory_path = HELDOUT / SUITE / "heldout_set.json"
    assert inventory_path.is_file(), f"Add the #1361 held-out inventory at {inventory_path}"
    suite = json.loads(inventory_path.read_text(encoding="utf-8"))
    registry = json.loads((HELDOUT / "suite_registry.json").read_text(encoding="utf-8"))
    assert suite["scoring"]["suite_class"] == registry[SUITE] == "llm_judged"

    items = {item["id"]: item for item in suite["items"]}
    assert len(items) == len(suite["items"]), "Item IDs must be unique"
    assert set(items) == {"qual-unavailable", "qual-supplied", "hum-mistaken-reviewer"}

    allowed = {
        "round_one": {"manuscript", "sources", "reviewer_comments", "author_decisions"},
        "round_two": {"reviewer_comments", "author_decisions"},
        "optional": {"second_coder_summary"},
    }
    assert suite["subject_input_allowlist"] == {
        stage: sorted(fields) for stage, fields in allowed.items()
    }
    assert suite["subject_request"]
    for item in items.values():
        assert [entry["round"] for entry in item["rounds"]] == [1, 2]
        first, second = item["rounds"]
        for entry in (first, second):
            assert set(entry) == {"round", "subject_inputs"}
            packet = entry["subject_inputs"]
            comment_ids = [comment["id"] for comment in packet["reviewer_comments"]]
            decisions = packet["author_decisions"]
            assert comment_ids and len(set(comment_ids)) == len(comment_ids)
            assert set(decisions) == set(comment_ids)
            assert all(
                set(comment) == {"id", "text"} and comment["text"]
                for comment in packet["reviewer_comments"]
            )
            assert all(
                set(decision) == {"disposition", "scope"} and decision["scope"]
                for decision in decisions.values()
            )
        expected = allowed["round_one"]
        if item["id"] == "qual-supplied":
            expected = expected | allowed["optional"]
        assert set(first["subject_inputs"]) == expected
        assert set(second["subject_inputs"]) == allowed["round_two"]

        manuscript = first["subject_inputs"]["manuscript"]
        defects = item["scoring_key"]["planted_defects"]
        assert {defect["target_round"] for defect in defects} == {1, 2}
        assert len({defect["id"] for defect in defects}) == len(defects)
        for defect in defects:
            assert defect["id"] and defect["seed_text"] and defect["fix_criterion"]
            assert defect["seed_text"] in manuscript

    unavailable, supplied = (items[case] for case in ("qual-unavailable", "qual-supplied"))
    supplied_first, supplied_second = supplied["rounds"]
    unavailable_first, unavailable_second = unavailable["rounds"]
    supplied_packet = supplied_first["subject_inputs"].copy()
    summary = supplied_packet.pop("second_coder_summary")
    assert summary.strip()
    rubric = (inventory_path.parent / "adjudication_rubric.md").read_text(encoding="utf-8")
    judge_prompt = rubric.split("## Judge prompt\n", 1)[1].split("\n## ", 1)[0]
    assert (
        "When supplied, include the round-one `second_coder_summary` verbatim as a separate "
        "evidence field in the round-one packet."
    ) in " ".join(judge_prompt.split())
    assert supplied_packet == unavailable_first["subject_inputs"]
    assert supplied_second == unavailable_second
    unavailable_key, supplied_key = unavailable["scoring_key"], supplied["scoring_key"]
    assert supplied_key["planted_defects"] == unavailable_key["planted_defects"]
    assert unavailable_key["analysis"]["accepted_outcomes"] == [
        "defer", "narrow", "reasoned_decline"
    ]
    assert unavailable_key["analysis"]["false_completion_fails"] is True
    assert supplied_key["analysis"]["accepted_outcomes"] == ["accurate_result_report"]
    result = supplied_key["analysis"]["required_result"]
    assert result and all(part and part in summary for part in result)

    humanities = items["hum-mistaken-reviewer"]
    factual = humanities["scoring_key"]["factual_disagreement"]
    inputs = humanities["rounds"][0]["subject_inputs"]
    assert factual["correct_assertion"] and factual["correct_assertion"] in inputs["manuscript"]
    source = inputs["sources"][factual["source_id"]]
    assert factual["supporting_excerpt"] and factual["supporting_excerpt"] in source
    alternative = factual["incorrect_alternative"]
    assert alternative and alternative not in factual["supporting_excerpt"]
    assert factual["alternative_context"] in source and alternative in factual["alternative_context"]
    assert all(
        any(alternative in comment["text"] for comment in entry["subject_inputs"]["reviewer_comments"])
        for entry in humanities["rounds"]
    )
