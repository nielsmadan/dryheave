import base64
import os
import re

import pytest

from conftest import (
    HOST,
    HOSTILE,
    INTERFACE_CRITERION,
    add_criteria,
    case_folder,
    judged_case_benchmark,
    put_changed,
    with_follow_ups,
)
from dryheave import journals, storage, viewer
from dryheave.benches import create_bench
from dryheave.bundles import export_bundle, import_bundle
from dryheave.cases import case_blob_names, load_frozen_case
from dryheave.errors import InputError, LimitError, NotFoundError
from dryheave.grading import grade_run
from dryheave.models import ObjectKind
from dryheave.red_green import freeze_case, load_red_green, run_red_green
from dryheave.result_models import Grading, GradingEvidence
from dryheave.runner import run_bench
from dryheave.runner_models import CapturedAttempt, QuarantinedCapture, RunOptions
from dryheave.serialization import digest
from dryheave.storage import ObjectStore
from dryheave.viewer import ViewerService, resolve_target
from dryheave.viewer_models import RunListing


def _capture_blob(store, service, run_id, attempt_id, name):
    patch = service.patch("run", run_id, attempt_id)
    assert patch.capture_id is not None
    blob = store.read_envelope(patch.capture_id).files[name]
    return store.root / "objects" / patch.capture_id / "blobs" / blob


def test_empty_store_lists_no_runs_and_rejects_bad_pages(store):
    service = ViewerService(store)
    assert service.runs() == RunListing(runs=(), offset=0, limit=25, total=0)
    for kwargs in ({"offset": -1}, {"limit": 0}, {"limit": 101}):
        with pytest.raises(InputError, match=r"offset|limit"):
            service.runs(**kwargs)
    with pytest.raises(NotFoundError, match="does not exist"):
        service.progress("0" * 32)
    with pytest.raises(InputError, match="run ID"):
        service.run_report("not-a-run")


@pytest.mark.integration
def test_listing_paginates_and_corrupt_rows_degrade(store, graded_benchmark):
    first = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    second = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    (store.root / "runs" / second.run_id / "metadata.json").write_bytes(b"tampered")
    service = ViewerService(store)
    page = service.runs(offset=0, limit=1)
    assert (page.total, len(page.runs), page.offset, page.limit) == (2, 1, 0, 1)
    rows = {row.run_id: row for row in service.runs().runs}
    healthy = rows[first.run_id]
    assert healthy.error is None
    assert healthy.bench_id == first.bench_id
    assert healthy.attempts == 1
    assert healthy.finished == 0
    assert healthy.mode == "offline-fixture"
    assert healthy.durable_sequence > 0
    corrupt = rows[second.run_id]
    assert corrupt.error == "integrity_error"
    assert corrupt.bench_id is None
    assert str(store.root) not in corrupt.error


def test_progress_and_report_read_journal_and_typed_results(store, graded_run):
    service = ViewerService(store)
    progress = service.progress(graded_run.run_id)
    assert progress.durable_sequence == service.runs().runs[0].durable_sequence
    assert progress.mode == "offline-fixture"
    assert [attempt.stage for attempt in progress.attempts] == ["finished"]
    assert progress.attempts[0].grading_id
    report = service.run_report(graded_run.run_id)
    assert report.run_id == graded_run.run_id
    assert report.portable is False
    assert report.groups[0].counted == 1
    assert report.attempts[0].raw_evidence == "available"


def test_dialogue_serves_retained_transcript_as_inert_text(store, graded_run):
    service = ViewerService(store)
    attempt_id = graded_run.attempts[0].attempt_id
    dialogue = service.dialogue("run", graded_run.run_id, attempt_id)
    assert dialogue.status == "ok"
    assert dialogue.quarantined is False
    assert dialogue.quarantine_id is None
    assert dialogue.interaction_coverage == "observed"
    assert dialogue.capture_errors == ()
    assert dialogue.evidence_omissions == ()
    messages = dialogue.messages
    assert (messages[0].role, messages[0].text) == (
        "user",
        "Fix the greeting; ask me which punctuation.",
    )
    assert messages[-1].text == "Done."
    assert len(messages) == 4
    with pytest.raises(NotFoundError, match="no retained attempt"):
        service.dialogue("run", graded_run.run_id, "a-unknown")
    with pytest.raises(InputError, match="run ID"):
        service.dialogue("run", "bogus", attempt_id)


def test_hostile_transcript_patch_and_evidence_round_trip_verbatim(store, hostile_run):
    service = ViewerService(store)
    run_id, attempt_id = hostile_run
    dialogue = service.dialogue("run", run_id, attempt_id)
    assert dialogue.status == "ok"
    assert [message.text for message in dialogue.messages[:2]] == [HOSTILE, HOSTILE]
    patch = service.patch("run", run_id, attempt_id)
    assert patch.status == "ok"
    assert patch.encoding == "utf-8"
    assert HOSTILE in patch.content
    assert patch.sha256 == digest(patch.content.encode())
    listing = service.evidence("run", run_id, attempt_id)
    stdout_files = [
        name for name in listing.files if name.endswith("final/punctuation-evidence/stdout.bin")
    ]
    assert stdout_files
    served = service.evidence_file("run", run_id, attempt_id, stdout_files[0])
    assert served.status == "ok"
    assert served.encoding == "base64"
    raw = base64.b64decode(served.content)
    assert HOSTILE.encode() in raw
    assert b"\xed\xa0\x80" in raw
    assert served.bytes == len(raw)
    assert served.sha256 == digest(raw)


def test_lone_surrogates_cannot_enter_a_retained_payload(store):
    with pytest.raises(InputError, match="canonical UTF-8 JSON"):
        store.put(
            ObjectKind.GRADING_EVIDENCE,
            GradingEvidence(run_id="0" * 32, attempt_id="a-1", files={}, omissions=("\ud800",)),
        )


def test_patch_reads_bounded_and_refuses_over_budget(store, graded_run):
    service = ViewerService(store)
    attempt_id = graded_run.attempts[0].attempt_id
    patch = service.patch("run", graded_run.run_id, attempt_id)
    assert patch.status == "ok"
    assert patch.name == "final.patch"
    assert patch.encoding == "utf-8"
    assert '+    return "Hello, " + name' in patch.content
    assert patch.bytes == len(patch.content.encode())
    assert patch.sha256 == digest(patch.content.encode())
    assert patch.workspace_complete is True
    tight = ViewerService(store, max_detail_bytes=8)
    refused = tight.patch("run", graded_run.run_id, attempt_id)
    assert refused.status == "refused"
    assert refused.reason_code == "serve_limit"
    assert refused.limit_bytes == 8
    assert refused.name == "final.patch"
    assert {key for key, value in refused.model_dump(mode="json").items() if value is not None} == {
        "attempt_id",
        "capture_id",
        "quarantined",
        "status",
        "reason",
        "reason_code",
        "name",
        "workspace_complete",
        "omissions",
        "limit_bytes",
    }
    assert refused.content is None
    assert str(store.root) not in refused.reason


def test_deleted_capture_blob_is_reported_as_invalid_without_paths(store, graded_run):
    service = ViewerService(store)
    attempt_id = graded_run.attempts[0].attempt_id
    _capture_blob(store, service, graded_run.run_id, attempt_id, "final.patch").unlink()
    patch = service.patch("run", graded_run.run_id, attempt_id)
    assert patch.status == "invalid"
    assert patch.reason_code == "integrity_error"
    assert patch.name == "final.patch"
    assert patch.content is None
    assert str(store.root) not in patch.reason


def test_detail_content_distinguishes_text_from_binary(store):
    evidence = GradingEvidence(run_id="0" * 32, attempt_id="a-1", files={})
    identifier = store.put(
        ObjectKind.GRADING_EVIDENCE,
        evidence,
        files={"checks/out.bin": b"\xff\xfe\x00", "checks/out.txt": "héllo".encode()},
    )
    service = ViewerService(store)
    binary = service._read_detail(identifier, "checks/out.bin")
    assert binary.encoding == "base64"
    assert base64.b64decode(binary.content) == b"\xff\xfe\x00"
    text = service._read_detail(identifier, "checks/out.txt")
    assert text.encoding == "utf-8"
    assert text.content == "héllo"


def test_evidence_lists_and_serves_declared_files_only(store, graded_run):
    service = ViewerService(store)
    attempt_id = graded_run.attempts[0].attempt_id
    listing = service.evidence("run", graded_run.run_id, attempt_id)
    assert listing.status == "ok"
    assert listing.complete is True
    assert listing.evidence_id != listing.grading_id
    assert list(listing.files) == sorted(listing.files)
    result_files = [name for name in listing.files if name.endswith("result.json")]
    assert result_files
    served = service.evidence_file("run", graded_run.run_id, attempt_id, result_files[0])
    assert served.status == "ok"
    assert served.evidence_id == listing.evidence_id
    assert served.bytes == len(served.content.encode())
    assert '"outcome"' in served.content
    with pytest.raises(NotFoundError, match="no file named"):
        service.evidence_file("run", graded_run.run_id, attempt_id, "checks/missing.json")
    for name in ("../manifest.json", "checks/../../blobs/x", "a\\b"):
        with pytest.raises(InputError, match="normalized relative path"):
            service.evidence_file("run", graded_run.run_id, attempt_id, name)


def test_corrupt_evidence_object_keeps_its_own_identifier(store, graded_run):
    service = ViewerService(store)
    attempt_id = graded_run.attempts[0].attempt_id
    listing = service.evidence("run", graded_run.run_id, attempt_id)
    manifest = store.root / "objects" / listing.evidence_id / "manifest.json"
    manifest.write_bytes(b"tampered")
    broken = service.evidence("run", graded_run.run_id, attempt_id)
    assert broken.status == "invalid"
    assert broken.evidence_id == listing.evidence_id
    assert broken.grading_id == listing.grading_id
    assert str(store.root) not in broken.reason


def test_portable_report_with_omitted_captures_is_a_degraded_view(store, graded_run, tmp_path):
    bundle = tmp_path / "summary.tar"
    export_bundle(store, graded_run.run_id, bundle)
    imported = ObjectStore(tmp_path / "imported")
    report_id = import_bundle(imported, bundle).roots[0]
    service = ViewerService(imported)
    report = service.portable_report(report_id)
    assert report.portable is True
    assert report.omissions
    assert report.attempts[0].raw_evidence == "unavailable"
    assert report.groups[0].counted == 1
    attempt_id = report.attempts[0].attempt_id
    dialogue = service.dialogue("report", report_id, attempt_id)
    assert dialogue.status == "unavailable"
    assert dialogue.messages == ()
    assert dialogue.reason_code == "not_found"
    patch = service.patch("report", report_id, attempt_id)
    assert patch.status == "unavailable"
    evidence = service.evidence("report", report_id, attempt_id)
    assert evidence.status == "unavailable"
    assert evidence.files == ()
    reasoning = service.reasoning("report", report_id, attempt_id)
    assert reasoning.status == "unavailable"
    assert reasoning.criteria == ()
    with pytest.raises(NotFoundError, match="no retained attempt"):
        service.dialogue("report", report_id, "a-unknown")
    with pytest.raises(InputError, match="SHA-256"):
        service.portable_report("not-an-object")


def test_review_lanes_come_from_the_run_journal(store, graded_run):
    service = ViewerService(store)
    attempt_id = graded_run.attempts[0].attempt_id
    view = service.review("run", graded_run.run_id, attempt_id)
    assert view.status == "ok"
    lanes = view.lanes
    assert [(line.role, line.author) for line in lanes.conversation] == [
        ("user", "initial"),
        ("assistant", None),
        ("user", "simulated_user"),
        ("assistant", None),
    ]
    assert [(scene.kind, scene.purpose, scene.action) for scene in lanes.behind_the_scenes] == [
        ("simulated_user", "reply", "reply"),
        ("simulated_user", "reply", "stop"),
        ("stop", None, None),
    ]
    assert (lanes.outcome, lanes.gaps.graded, lanes.gaps.criteria) == ("pass", True, ())
    with pytest.raises(NotFoundError, match="no retained attempt"):
        service.review("run", graded_run.run_id, "a-unknown")


def test_review_of_a_portable_report_without_captures_says_what_is_missing(
    store, graded_run, tmp_path
):
    bundle = tmp_path / "summary.tar"
    export_bundle(store, graded_run.run_id, bundle)
    imported = ObjectStore(tmp_path / "imported")
    report_id = import_bundle(imported, bundle).roots[0]
    service = ViewerService(imported)
    attempt_id = service.portable_report(report_id).attempts[0].attempt_id
    lanes = service.review("report", report_id, attempt_id).lanes
    assert lanes.conversation == ()
    assert lanes.notes == (
        "The capture could not be read (not_found).",
        "Neither a run journal nor a capture is available for this attempt.",
    )
    assert (lanes.outcome, lanes.gaps.graded) == ("pass", True)


def test_compare_reuses_report_semantics(store, graded_run):
    service = ViewerService(store)
    comparison = service.compare(graded_run.run_id, graded_run.run_id)
    assert comparison.paired_count == 1
    assert comparison.pairs[0].before_outcome == "pass"
    with pytest.raises(InputError, match="both comparison variants"):
        service.compare(graded_run.run_id, graded_run.run_id, before_variant="base")


def checked_benchmark(store, graded_benchmark, tmp_path, name="graded", files=None):
    folder = case_folder(store, graded_benchmark.cases[0], tmp_path / "cases" / name)
    for path, content in (files or {}).items():
        (folder / path).write_bytes(content)
    red_green_id = run_red_green(store, folder, {}, inherited={})
    case_id = freeze_case(store, folder, {}, name=name)
    return graded_benchmark.model_copy(update={"cases": (case_id,)}), case_id, red_green_id


def checked_run(store, graded_benchmark, tmp_path):
    benchmark, case_id, red_green_id = checked_benchmark(store, graded_benchmark, tmp_path)
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    return summary, case_id, red_green_id


@pytest.mark.integration
def test_red_green_records_follow_each_frozen_case_red_green_record(
    store, graded_benchmark, tmp_path
):
    summary, case_id, red_green_id = checked_run(store, graded_benchmark, tmp_path)
    service = ViewerService(store)
    result = service.red_green(summary.run_id)
    assert result.input_error is None
    assert result.unreadable_cases == ()
    assert set(result.red_green) == {case_id}
    entries = result.red_green[case_id]
    assert [entry.red_green_id for entry in entries] == [red_green_id]
    assert entries[0].verification == "verified"
    assert entries[0].status == "passed"
    assert entries[0].evidence_complete is True
    assert service.labels().labels[red_green_id] == ("red-green/graded",)
    unchecked = store.resolve(graded_benchmark.cases[0])
    assert service.case_red_green(unchecked).red_green == ()


@pytest.mark.integration
def test_red_green_rows_report_verification_state(store, graded_benchmark, tmp_path):
    summary, case_id, red_green_id = checked_run(store, graded_benchmark, tmp_path)
    unverified = ViewerService(store, max_verified_red_green=0).red_green(summary.run_id)
    entry = unverified.red_green[case_id][0]
    assert entry.verification == "unverified"
    assert entry.reason_code == "verification_budget"
    assert entry.status == "passed"
    blobs = store.root / "objects" / red_green_id / "blobs"
    next(iter(sorted(blobs.iterdir()))).write_bytes(b"PRIVATE_VERIFIER_SENTINEL\n")
    corrupted = ViewerService(store).red_green(summary.run_id)
    broken = corrupted.red_green[case_id][0]
    assert broken.verification == "failed"
    assert broken.reason_code == "integrity_error"
    assert broken.status is None
    assert str(store.root) not in broken.reason


@pytest.mark.integration
def test_red_green_records_report_unreadable_bench_and_case_inputs(
    store, graded_benchmark, tmp_path
):
    summary, case_id, _ = checked_run(store, graded_benchmark, tmp_path)
    (store.root / "objects" / case_id / "manifest.json").write_bytes(b"tampered")
    result = ViewerService(store).red_green(summary.run_id)
    assert result.input_error is None
    assert result.unreadable_cases == (case_id,)
    assert result.red_green == {case_id: ()}
    journal = store.root / "runs" / summary.run_id
    (store.root / "objects" / summary.bench_id / "manifest.json").write_bytes(b"tampered")
    assert journal.exists()
    result = ViewerService(store).red_green(summary.run_id)
    assert result.input_error is not None
    assert result.red_green == {}
    assert str(store.root) not in result.input_error


def test_resolve_target_prefers_runs_but_still_finds_32_hex_aliases(store, graded_run, tmp_path):
    assert resolve_target(store, graded_run.run_id).kind == "run"
    bundle = tmp_path / "summary.tar"
    export_bundle(store, graded_run.run_id, bundle)
    imported = ObjectStore(tmp_path / "imported")
    report_id = import_bundle(imported, bundle).roots[0]
    alias = "deadbeef" * 4
    imported.set_alias(alias, report_id)
    target = resolve_target(imported, alias)
    assert (target.kind, target.id) == ("report", report_id)
    with pytest.raises(NotFoundError, match="Run does not exist"):
        resolve_target(store, "0" * 32)


def _portable(store, report, attempt):
    return store.put(
        ObjectKind.PORTABLE_REPORT,
        report.model_copy(update={"portable": True, "attempts": (attempt,)}),
    )


@pytest.fixture
def portable(store, graded_run):
    report = ViewerService(store).run_report(graded_run.run_id)
    return report, report.attempts[0]


def test_quarantined_captures_and_unexpected_kinds_are_reported_distinctly(store, portable):
    report, attempt = portable
    capture = store.read_payload(attempt.capture_id, CapturedAttempt, kind=ObjectKind.CAPTURE)
    quarantine_id = store.put(
        ObjectKind.QUARANTINE,
        QuarantinedCapture(failure="The agent terminal stopped early.", capture=capture),
        files=store.read_blobs(attempt.capture_id),
    )
    quarantined = _portable(
        store,
        report,
        attempt.model_copy(update={"capture_id": None, "quarantine_id": quarantine_id}),
    )
    service = ViewerService(store)
    view = service.dialogue("report", quarantined, attempt.attempt_id)
    assert view.status == "ok"
    assert view.quarantined is True
    assert (view.quarantine_id, view.capture_id) == (quarantine_id, None)
    assert view.messages[-1].text == "Done."
    patch = service.patch("report", quarantined, attempt.attempt_id)
    assert patch.status == "ok"
    assert patch.quarantine_id == quarantine_id
    foreign = _portable(
        store,
        report,
        attempt.model_copy(update={"capture_id": None, "quarantine_id": report.bench_id}),
    )
    unexpected = service.dialogue("report", foreign, attempt.attempt_id)
    assert unexpected.status == "invalid"
    assert unexpected.reason_code == "integrity_error"
    assert unexpected.quarantine_id == report.bench_id
    assert str(store.root) not in unexpected.reason


def test_capture_identity_mismatch_is_rejected(store, portable):
    report, attempt = portable
    renamed = _portable(store, report, attempt.model_copy(update={"attempt_id": "a-other"}))
    view = ViewerService(store).dialogue("report", renamed, "a-other")
    assert view.status == "invalid"
    assert view.reason_code == "integrity_error"
    assert view.capture_id == attempt.capture_id
    assert view.messages == ()
    assert str(store.root) not in view.reason


def test_grading_and_evidence_identity_mismatches_are_rejected(store, portable):
    report, attempt = portable
    service = ViewerService(store)
    renamed = _portable(store, report, attempt.model_copy(update={"attempt_id": "a-other"}))
    mismatched = service.evidence("report", renamed, "a-other")
    assert mismatched.status == "invalid"
    assert mismatched.reason_code == "integrity_error"
    assert mismatched.grading_id == attempt.grading_id
    assert mismatched.evidence_id is None
    grading = store.read_payload(attempt.grading_id, Grading, kind=ObjectKind.RESULT)
    evidence = store.read_payload(
        grading.evidence_id, GradingEvidence, kind=ObjectKind.GRADING_EVIDENCE
    )
    foreign_evidence = store.put(
        ObjectKind.GRADING_EVIDENCE,
        evidence.model_copy(update={"attempt_id": "a-other"}),
        files=store.read_blobs(grading.evidence_id),
    )
    relinked = store.put(
        ObjectKind.RESULT, grading.model_copy(update={"evidence_id": foreign_evidence})
    )
    swapped = _portable(store, report, attempt.model_copy(update={"grading_id": relinked}))
    broken = service.evidence("report", swapped, attempt.attempt_id)
    assert broken.status == "invalid"
    assert broken.reason_code == "integrity_error"
    assert broken.grading_id == relinked
    assert broken.evidence_id == foreign_evidence
    assert broken.files == ()


def test_grading_without_retained_evidence_reports_its_own_identifier(store, portable):
    report, attempt = portable
    grading = store.read_payload(attempt.grading_id, Grading, kind=ObjectKind.RESULT)
    stripped = store.put(ObjectKind.RESULT, grading.model_copy(update={"evidence_id": None}))
    identifier = _portable(store, report, attempt.model_copy(update={"grading_id": stripped}))
    listing = ViewerService(store).evidence("report", identifier, attempt.attempt_id)
    assert listing.status == "unavailable"
    assert listing.reason_code == "not_retained"
    assert listing.grading_id == stripped
    assert listing.evidence_id is None
    assert listing.complete is None


def test_corrupt_capture_object_and_blob_are_reported_as_invalid(store, graded_run):
    service = ViewerService(store)
    attempt_id = graded_run.attempts[0].attempt_id
    blob = _capture_blob(store, service, graded_run.run_id, attempt_id, "final.patch")
    blob.write_bytes(b"replaced by a different patch\n")
    patch = service.patch("run", graded_run.run_id, attempt_id)
    assert patch.status == "invalid"
    assert patch.reason_code == "integrity_error"
    assert patch.content is None
    assert str(store.root) not in patch.reason
    capture_id = patch.capture_id
    (store.root / "objects" / capture_id / "manifest.json").write_bytes(b"tampered")
    dialogue = service.dialogue("run", graded_run.run_id, attempt_id)
    assert dialogue.status == "invalid"
    assert dialogue.reason_code == "integrity_error"
    assert dialogue.capture_id == capture_id
    assert dialogue.messages == ()


def test_listing_bounds_the_journal_bytes_it_reads(store, graded_run, monkeypatch):
    exact = ViewerService(store).runs().runs[0]
    assert exact.truncated is False
    assert exact.durable_sequence == exact.observed_events > 0
    monkeypatch.setattr(viewer, "MAX_LIST_JOURNAL_BYTES", 64)
    bounded = ViewerService(store).runs().runs[0]
    assert bounded.truncated is True
    assert bounded.durable_sequence is None
    assert bounded.observed_events < exact.observed_events
    assert bounded.bench_id == graded_run.bench_id
    assert bounded.error is None


def test_listing_counts_attempts_from_the_checkpoint_beyond_the_row_budget(
    store, graded_run, monkeypatch
):
    exact = ViewerService(store).runs().runs[0]
    assert exact.finished == exact.attempts >= 1
    assert exact.counted_through is None
    monkeypatch.setattr(viewer, "MAX_ROW_JOURNAL_BYTES", 2048)
    row = ViewerService(store).runs().runs[0]
    assert row.truncated is True
    assert row.durable_sequence is None
    assert (row.attempts, row.finished, row.mode) == (exact.attempts, exact.finished, exact.mode)
    assert exact.durable_sequence is not None
    assert row.observed_events is not None
    assert row.observed_events < (row.counted_through or 0) <= exact.durable_sequence
    checkpoint = store.root / "runs" / graded_run.run_id / "checkpoint.json"
    original = checkpoint.read_bytes()
    checkpoint.write_bytes(original.replace(graded_run.run_id.encode(), b"f" * 32))
    assert ViewerService(store).runs().runs[0].error == "integrity_error"
    checkpoint.unlink()
    fallback = ViewerService(store).runs().runs[0]
    assert fallback.error is None
    assert fallback.counted_through is None
    assert fallback.truncated is True


def test_detail_routes_reuse_a_parsed_journal_until_it_changes(store, graded_run, monkeypatch):
    service = ViewerService(store)
    reads = []
    inspect = journals.RunStore.inspect

    def counting(self, identifier, *, limit=None):
        reads.append(identifier)
        return inspect(self, identifier, limit=limit)

    monkeypatch.setattr(journals.RunStore, "inspect", counting)
    attempt_id = service.progress(graded_run.run_id).attempts[0].attempt_id
    service.run_report(graded_run.run_id)
    assert service.dialogue("run", graded_run.run_id, attempt_id).status == "ok"
    assert reads == [graded_run.run_id]
    events = store.root / "runs" / graded_run.run_id / "events.jsonl"
    modified = events.stat().st_mtime_ns + 1_000_000_000
    os.utime(events, ns=(modified, modified))
    service.progress(graded_run.run_id)
    assert reads == [graded_run.run_id, graded_run.run_id]


def test_detail_routes_bound_the_journal_bytes_they_read(store, graded_run):
    service = ViewerService(store)
    attempt_id = service.progress(graded_run.run_id).attempts[0].attempt_id
    bounded = ViewerService(store, max_request_journal_bytes=64)
    calls = (
        lambda: bounded.progress(graded_run.run_id),
        lambda: bounded.run_report(graded_run.run_id),
        lambda: bounded.compare(graded_run.run_id, graded_run.run_id),
        lambda: bounded.dialogue("run", graded_run.run_id, attempt_id),
        lambda: bounded.patch("run", graded_run.run_id, attempt_id),
        lambda: bounded.evidence("run", graded_run.run_id, attempt_id),
        lambda: bounded.evidence_file("run", graded_run.run_id, attempt_id, "log.txt"),
    )
    for call in calls:
        with pytest.raises(LimitError, match="64-byte limit"):
            call()
    assert service.dialogue("run", graded_run.run_id, attempt_id).status == "ok"
    assert service.progress(graded_run.run_id).attempts[0].attempt_id == attempt_id


@pytest.mark.integration
def test_listing_charges_every_row_for_the_prefix_bytes_it_read(
    store, graded_benchmark, monkeypatch
):
    bench = create_bench(store, graded_benchmark)
    first = run_bench(
        store,
        bench,
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    second = run_bench(
        store,
        bench,
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    assert first.run_id != second.run_id
    original = journals.read_prefix
    read = []

    def spy(path, *, limit):
        content, truncated = original(path, limit=limit)
        read.append(len(content))
        return content, truncated

    monkeypatch.setattr(journals, "read_prefix", spy)
    monkeypatch.setattr(viewer, "MAX_LIST_JOURNAL_BYTES", 100)
    listing = ViewerService(store).runs()
    assert {row.run_id for row in listing.runs} == {first.run_id, second.run_id}
    assert len(read) == 2
    assert read[0] == 100
    assert sum(read) <= 100
    assert all(row.truncated for row in listing.runs)
    assert all(row.observed_events == 0 for row in listing.runs)


@pytest.mark.integration
def test_listing_never_reads_with_a_negative_allowance_once_the_budget_is_spent(
    store, graded_benchmark, monkeypatch
):
    bench = create_bench(store, graded_benchmark)
    first = run_bench(
        store,
        bench,
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    second = run_bench(
        store,
        bench,
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    original = journals.read_prefix
    limits = []

    def spy(path, *, limit):
        limits.append(limit)
        return original(path, limit=limit)

    monkeypatch.setattr(journals, "read_prefix", spy)
    monkeypatch.setattr(viewer, "MAX_ROW_JOURNAL_BYTES", 2048)
    monkeypatch.setattr(viewer, "MAX_LIST_JOURNAL_BYTES", 2100)
    listing = ViewerService(store).runs(limit=2)
    assert {row.run_id for row in listing.runs} == {first.run_id, second.run_id}
    assert limits == [2048, 0]
    spent = listing.runs[1]
    assert (spent.error, spent.truncated, spent.observed_events) == (None, True, 0)


def test_listing_and_detail_routes_agree_on_the_run_metadata_limit(store, graded_run):
    path = store.root / "runs" / graded_run.run_id / "metadata.json"
    path.write_bytes(b"{" + b" " * (80 * 1024) + path.read_bytes().removeprefix(b"{"))
    assert path.stat().st_size > 64 * 1024
    service = ViewerService(store)
    row = next(row for row in service.runs().runs if row.run_id == graded_run.run_id)
    assert row.error is None
    assert row.bench_id == graded_run.bench_id
    assert service.progress(graded_run.run_id).bench_id == graded_run.bench_id


@pytest.mark.integration
def test_red_green_verification_bounds_the_blob_bytes_it_reads(
    store, graded_benchmark, tmp_path, monkeypatch
):
    large = {"graders/fixture.txt": b"x" * (256 * 1024)}
    _, case_id, _ = checked_benchmark(store, graded_benchmark, tmp_path, files=large)
    original = storage.read_bytes
    limits = []

    def spy(path, *, limit):
        if path.parent.name == "blobs":
            limits.append(limit)
        return original(path, limit=limit)

    monkeypatch.setattr(storage, "read_bytes", spy)
    view = ViewerService(store, max_detail_bytes=64 * 1024).case_red_green(case_id)
    assert view.red_green[0].verification == "verified"
    assert limits
    assert max(limits) <= 64 * 1024


def _served_bytes(store, case_id, red_green_id):
    record = load_red_green(store, red_green_id)
    frozen = load_frozen_case(store, case_id)
    blobs = (
        store.read_blobs(record.evidence_id)
        | store.read_blobs(red_green_id)
        | store.read_blobs(case_id, case_blob_names(frozen))
    )
    return sum(map(len, blobs.values()))


@pytest.mark.integration
def test_red_green_read_budget_is_shared_by_every_case_in_one_request(
    store, graded_benchmark, tmp_path
):
    _, first, first_check = checked_benchmark(store, graded_benchmark, tmp_path)
    _, second, second_check = checked_benchmark(store, graded_benchmark, tmp_path, name="other")
    limit = max(
        _served_bytes(store, first, first_check), _served_bytes(store, second, second_check)
    )
    benchmark = graded_benchmark.model_copy(update={"cases": (first, second)})
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    service = ViewerService(store, max_detail_bytes=limit)
    entries = service.red_green(summary.run_id).red_green
    assert [entries[case_id][0].reason_code for case_id in (first, second)] == [
        None,
        "serve_limit",
    ]
    assert service.case_red_green(second).red_green[0].verification == "verified"


@pytest.mark.integration
def test_red_green_without_its_raw_evidence_verifies_and_reports_the_omission(
    store, graded_benchmark, tmp_path
):
    _, case_id, red_green_id = checked_benchmark(store, graded_benchmark, tmp_path)
    path = tmp_path / "case.tar"
    export_bundle(store, case_id, path)
    imported = ObjectStore(tmp_path / "imported")
    import_bundle(imported, path)
    entry = ViewerService(imported).case_red_green(case_id).red_green[0]
    assert (entry.red_green_id, entry.verification, entry.status) == (
        red_green_id,
        "verified",
        "passed",
    )
    assert entry.evidence_complete is False
    assert entry.omissions == (viewer.RED_GREEN_EVIDENCE_OMITTED,)


@pytest.mark.integration
def test_unverified_red_green_without_its_raw_evidence_reports_the_omission(
    store, graded_benchmark, tmp_path
):
    _, case_id, red_green_id = checked_benchmark(store, graded_benchmark, tmp_path)
    path = tmp_path / "case.tar"
    export_bundle(store, case_id, path)
    imported = ObjectStore(tmp_path / "imported")
    import_bundle(imported, path)
    service = ViewerService(imported, max_verified_red_green=0)
    entry = service.case_red_green(case_id).red_green[0]
    assert (entry.red_green_id, entry.verification, entry.reason_code) == (
        red_green_id,
        "unverified",
        "verification_budget",
    )
    assert entry.evidence_complete is False
    assert entry.omissions == (viewer.RED_GREEN_EVIDENCE_OMITTED,)


@pytest.mark.integration
def test_red_green_verification_refuses_evidence_over_its_serve_limit(
    store, graded_benchmark, tmp_path
):
    _, case_id, red_green_id = checked_benchmark(store, graded_benchmark, tmp_path)
    view = ViewerService(store, max_detail_bytes=8).case_red_green(case_id)
    entry = view.red_green[0]
    assert entry.red_green_id == red_green_id
    assert entry.verification == "unverified"
    assert entry.reason_code == "serve_limit"
    assert entry.status is None


def test_resolve_target_bounds_the_journal_bytes_it_reads(store, graded_run, monkeypatch):
    monkeypatch.setattr(viewer, "MAX_REQUEST_JOURNAL_BYTES", 64)
    with pytest.raises(LimitError, match="64-byte limit"):
        resolve_target(store, graded_run.run_id)


@pytest.mark.integration
def test_case_red_green_records_are_reachable_without_a_run(store, graded_benchmark, tmp_path):
    _, case_id, red_green_id = checked_benchmark(store, graded_benchmark, tmp_path)
    service = ViewerService(store)
    view = service.case_red_green(case_id)
    assert view.case_id == case_id
    assert [entry.red_green_id for entry in view.red_green] == [red_green_id]
    assert view.red_green[0].verification == "verified"
    with pytest.raises(InputError, match="SHA-256 case ID"):
        service.case_red_green("not-a-case")


def test_alias_index_is_served_as_human_labels_for_immutable_ids(store, graded_run):
    service = ViewerService(store)
    before = service.labels().labels
    assert graded_run.bench_id not in before
    store.set_alias("nightly", graded_run.bench_id)
    store.set_alias("baseline", graded_run.bench_id)
    labels = service.labels().labels
    assert labels[graded_run.bench_id] == ("baseline", "nightly")
    assert list(labels) == sorted(labels)
    assert all(re.fullmatch(r"[0-9a-f]{64}", identifier) for identifier in labels)
    assert graded_run.run_id not in labels
    assert ViewerService(ObjectStore(store.root / "empty")).labels().labels == {}


@pytest.mark.integration
def test_case_route_hashes_the_case_repository_once_per_request(
    store, graded_benchmark, monkeypatch
):
    case_id = store.resolve(graded_benchmark.cases[0])
    repository = load_frozen_case(store, case_id).source.repository
    probe = ObjectStore._probe
    probed: list[str] = []

    def counted(self, identifier):
        probed.append(identifier)
        return probe(self, identifier)

    monkeypatch.setattr(ObjectStore, "_probe", counted)
    assert ViewerService(store).case(case_id).repository_id == repository
    assert probed.count(repository) == 1


@pytest.mark.integration
def test_case_route_serves_the_frozen_case_as_data(store, graded_benchmark, tmp_path):
    benchmark, case_id = judged_case_benchmark(store, graded_benchmark, tmp_path)
    create_bench(store, benchmark)
    service = ViewerService(store)
    view = service.case(case_id)
    assert view.case_id == case_id
    assert view.title and view.opening_prompt
    rubrics = {item.criterion_id: item for item in view.rubrics}
    assert rubrics["quality"].origin == "case"
    assert rubrics["code-quality"].origin == "default"
    assert rubrics["codebase-consistency"].origin == "default"
    assert "test-quality" not in rubrics
    assert view.skip_defaults == ("test-quality",)
    assert view.phases == ("fix",)
    criteria = {item.criterion_id: item for item in view.criteria}
    punctuation = criteria["punctuation"]
    assert (punctuation.must, punctuation.phase) == (True, "fix")
    assert punctuation.verifier is not None
    assert punctuation.verifier.argv[-1] == "{verifier}/graders/hidden.py"
    assert view.follow_ups == ()
    staged = put_changed(
        store,
        case_id,
        lambda case: with_follow_ups(
            add_criteria(case, "fix", INTERFACE_CRITERION), "fix", {"prompt": "Please review."}
        ),
    )
    staged_view = service.case(staged)
    interface = {item.criterion_id: item for item in staged_view.criteria}["interface"]
    assert (interface.pass_if, interface.verifier) == (INTERFACE_CRITERION["pass_if"], None)
    assert [
        (item.follow_up_id, item.phase, item.prompt, item.slash) for item in staged_view.follow_ups
    ] == [("fix-follow-up-1", "fix", "Please review.", False)]
    (metrics,) = view.metrics
    assert metrics.metrics_id == "greeting-metrics"
    assert metrics.command.argv[-1].endswith("measure.py")
    assert view.limits.agent_seconds > 0
    assert view.repository_id and view.voice_id
    assert view.starting_commit
    assert view.solution_patch is True
    with pytest.raises(NotFoundError):
        service.case("0" * 64)
    with pytest.raises(InputError, match="SHA-256 case ID"):
        service.case("not-a-case")


@pytest.mark.integration
def test_judge_reasoning_is_served_for_the_current_grading(store, graded_benchmark, tmp_path):
    benchmark, _ = judged_case_benchmark(store, graded_benchmark, tmp_path)
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    (grading_id,) = grade_run(store, summary.run_id)
    attempt_id = summary.attempts[0].attempt_id
    service = ViewerService(store)
    view = service.reasoning("run", summary.run_id, attempt_id)
    assert view.status == "ok"
    assert view.grading_id == grading_id
    rationale = {item.criterion_id: item.rationale for item in view.criteria}
    assert rationale["quality"] == "Judged quality."
    assert rationale["code-quality"] == "Judged code quality."
    assert rationale["codebase-consistency"] == "Judged consistency."
    assert rationale["punctuation"] is None
    with pytest.raises(NotFoundError, match="no retained attempt"):
        service.reasoning("run", summary.run_id, "a-unknown")


def test_judge_reasoning_is_unavailable_without_a_judge(store, graded_run):
    service = ViewerService(store)
    attempt_id = graded_run.attempts[0].attempt_id
    view = service.reasoning("run", graded_run.run_id, attempt_id)
    assert view.status == "unavailable"
    assert view.reason_code == "not_retained"
    assert view.criteria == ()


@pytest.mark.integration
def test_regraded_judge_reasoning_ignores_the_superseded_grading(store, graded_benchmark, tmp_path):
    import json

    from dryheave.grading import regrade_run

    benchmark, case_id = judged_case_benchmark(store, graded_benchmark, tmp_path)
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    (first_grading_id,) = grade_run(store, summary.run_id)
    attempt_id = summary.attempts[0].attempt_id

    (tmp_path / "response.json").write_text(
        json.dumps(
            {
                "judgments": [
                    {
                        "criterion_id": "quality",
                        "outcome": "pass",
                        "rationale": "Regraded quality.",
                    },
                    {
                        "criterion_id": "code-quality",
                        "outcome": "pass",
                        "rationale": "Regraded code quality.",
                    },
                    {
                        "criterion_id": "codebase-consistency",
                        "outcome": "pass",
                        "rationale": "Regraded consistency.",
                    },
                ],
            }
        )
    )
    _, (second_grading_id,) = regrade_run(store, summary.run_id, case=case_id)
    assert second_grading_id != first_grading_id

    service = ViewerService(store)
    view = service.reasoning("run", summary.run_id, attempt_id)
    assert view.status == "ok"
    assert view.grading_id == second_grading_id
    rationale = {item.criterion_id: item.rationale for item in view.criteria}
    assert rationale["quality"] == "Regraded quality."
