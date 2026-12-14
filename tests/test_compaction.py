import os
import shutil

import pytest

from conftest import HOST
from dryheave.benches import create_bench
from dryheave.compaction import (
    SKIP_LOCK_BUSY,
    SKIP_OPEN_REGRADE,
    SKIP_UNFINISHED,
    SKIP_UNRESOLVED,
    WORKING_DIRECTORIES,
    compact_run,
    prune_failed_launches,
)
from dryheave.errors import InputError
from dryheave.grading import grade_run, regrade_run
from dryheave.journals import RunStore
from dryheave.reports import report_run
from dryheave.runner import run_bench
from dryheave.runner_models import RunOptions
from dryheave.viewer import ViewerService


def offline_run(store, benchmark):
    return run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    ).run_id


def attempt_roots(store, run_id):
    return sorted((store.root / "runs" / run_id / "attempts").iterdir())


@pytest.mark.integration
def test_compaction_removes_working_copies_and_keeps_results_viewable_and_regradable(
    store, graded_benchmark
):
    run_id = offline_run(store, graded_benchmark)
    grade_run(store, run_id)
    before = report_run(store, run_id)
    (root,) = attempt_roots(store, run_id)
    assert (root / "workspace").is_dir()
    session_log = root / "agent-home" / "config" / "projects" / "a-project" / "session.jsonl"
    session_log.parent.mkdir(parents=True)
    session_log.write_text("{}\n")
    pruned = [
        root / "agent-home" / "config" / "plugins",
        root / "agent-home" / "config" / "skills",
        root / "agent-home" / "home" / "x" / "cache",
    ]
    for path in (pruned[0] / "demo" / "plugin.json", pruned[1] / "review" / "SKILL.md"):
        path.parent.mkdir(parents=True)
        path.write_text("{}")
    pruned[2].mkdir(parents=True)
    (pruned[2] / "blob").write_text("{}")
    working = [name for name in WORKING_DIRECTORIES if (root / name).is_dir()]

    compaction = compact_run(store, run_id)

    assert compaction.attempts == 1
    assert compaction.bytes_freed > 0
    assert "workspace" in working
    assert compaction.removed == (
        *(f"attempts/{root.name}/{name}" for name in working),
        f"attempts/{root.name}/agent-home/config/plugins",
        f"attempts/{root.name}/agent-home/config/skills",
        f"attempts/{root.name}/agent-home/home/x/cache",
    )
    assert [(root / name).exists() for name in WORKING_DIRECTORIES] == [False] * len(
        WORKING_DIRECTORIES
    )
    assert session_log.is_file()
    assert [path.exists() for path in pruned] == [False, False, False]
    after = report_run(store, run_id)
    assert [attempt.result for attempt in after.attempts] == [
        attempt.result for attempt in before.attempts
    ]
    attempt_id = before.attempts[0].attempt_id
    assert ViewerService(store).dialogue("run", run_id, attempt_id).status == "ok"
    journal = RunStore(store.root).inspect(run_id)
    intent, event = [
        event for event in journal.events if event.event in {"compaction-intent", "compacted"}
    ]
    assert (intent.event, event.event) == ("compaction-intent", "compacted")
    assert intent.data["removed"] == list(compaction.removed)
    assert event.data["bytes_freed"] == compaction.bytes_freed
    _, regraded = regrade_run(store, run_id)
    assert len(regraded) == 1


@pytest.mark.integration
def test_compacting_again_removes_nothing_and_journals_nothing(store, graded_run):
    first = compact_run(store, graded_run.run_id)
    sequence = RunStore(store.root).inspect(graded_run.run_id).sequence

    again = compact_run(store, graded_run.run_id)

    assert first.removed
    assert (again.removed, again.bytes_freed, again.skipped) == ((), 0, None)
    assert RunStore(store.root).inspect(graded_run.run_id).sequence == sequence


def corrupt_capture(store, run_id):
    (attempt,) = report_run(store, run_id).attempts
    blob = next(iter(store.get(attempt.capture_id).files.values()))
    (store.object_path(attempt.capture_id) / "blobs" / blob).write_bytes(b"corrupt")


@pytest.mark.integration
def test_compaction_refuses_a_run_whose_retained_capture_does_not_verify(store, graded_run):
    corrupt_capture(store, graded_run.run_id)

    with pytest.raises(InputError, match="has a retained object that does not verify"):
        compact_run(store, graded_run.run_id)

    (root,) = attempt_roots(store, graded_run.run_id)
    assert (root / "workspace").is_dir()


@pytest.mark.integration
def test_compacting_again_returns_before_verifying_retained_objects(store, graded_run):
    compact_run(store, graded_run.run_id)
    corrupt_capture(store, graded_run.run_id)

    again = compact_run(store, graded_run.run_id)

    assert (again.attempts, again.removed, again.skipped) == (1, (), None)


@pytest.mark.integration
def test_compaction_removes_credential_files_and_never_follows_agent_home_links(
    store, graded_benchmark, tmp_path
):
    run_id = offline_run(store, graded_benchmark)
    grade_run(store, run_id)
    (root,) = attempt_roots(store, run_id)
    outside = tmp_path / "outside"
    outside_files = [outside / "cache" / "keep.txt", outside / "plugins" / "keep.txt"]
    for path in outside_files:
        path.parent.mkdir(parents=True)
        path.write_text("keep")
    live_auth = tmp_path / "live-auth.json"
    live_auth.write_text("{}")
    config = root / "agent-home" / "config"
    config.mkdir(parents=True, exist_ok=True)
    (config / "linked").symlink_to(outside, target_is_directory=True)
    (config / "cache").symlink_to(outside, target_is_directory=True)
    (config / "auth.json").symlink_to(live_auth)
    (config / ".credentials.json").write_text('{"token": "x"}')
    credential_directory = config / "nested" / "auth.json"
    credential_directory.mkdir(parents=True)
    (credential_directory / "keep.txt").write_text("keep")
    replaced = root / "agent-home" / "home" / ".codex" / "auth.json"
    replaced.parent.mkdir(parents=True)
    replaced.write_text('{"tokens": {}}')
    session_log = config / "sessions" / "rollout.jsonl"
    session_log.parent.mkdir(parents=True)
    session_log.write_text("{}\n")

    compaction = compact_run(store, run_id)

    prefix = f"attempts/{root.name}/agent-home"
    assert [path for path in compaction.removed if path.startswith(prefix)] == [
        f"{prefix}/config/.credentials.json",
        f"{prefix}/config/auth.json",
        f"{prefix}/home/.codex/auth.json",
    ]
    assert [path.read_text() for path in outside_files] == ["keep", "keep"]
    assert live_auth.read_text() == "{}"
    assert (config / "linked").is_symlink()
    assert (config / "cache").is_symlink()
    assert [os.path.lexists(config / name) for name in ("auth.json", ".credentials.json")] == [
        False,
        False,
    ]
    assert [path.name for path in replaced.parent.iterdir()] == []
    assert session_log.is_file()
    assert (credential_directory / "keep.txt").read_text() == "keep"


@pytest.mark.integration
def test_compaction_leaves_a_symlinked_agent_home_and_its_target_alone(
    store, graded_benchmark, tmp_path
):
    run_id = offline_run(store, graded_benchmark)
    grade_run(store, run_id)
    (root,) = attempt_roots(store, run_id)
    outside = tmp_path / "outside-agent-home"
    kept = [outside / "config" / "plugins" / "keep.txt", outside / "config" / "auth.json"]
    for path in kept:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("keep")
    shutil.rmtree(root / "agent-home")
    (root / "agent-home").symlink_to(outside, target_is_directory=True)
    working = [name for name in WORKING_DIRECTORIES if (root / name).is_dir()]

    compaction = compact_run(store, run_id)

    assert compaction.removed == tuple(f"attempts/{root.name}/{name}" for name in working)
    assert (root / "agent-home").is_symlink()
    assert [path.read_text() for path in kept] == ["keep", "keep"]


@pytest.mark.integration
@pytest.mark.parametrize("linked", ["attempt", "attempts"])
def test_compaction_refuses_a_symlinked_attempt_directory(
    store, graded_benchmark, tmp_path, linked
):
    run_id = offline_run(store, graded_benchmark)
    grade_run(store, run_id)
    (root,) = attempt_roots(store, run_id)
    moved = root if linked == "attempt" else root.parent
    outside = tmp_path / "outside"
    shutil.move(moved, outside)
    moved.symlink_to(outside, target_is_directory=True)
    relative = moved.relative_to(store.root / "runs" / run_id)
    with pytest.raises(InputError, match=f"Attempt path {relative} is a symlink"):
        compact_run(store, run_id)
    inside = outside / root.name if linked == "attempts" else outside
    assert (inside / "workspace").is_dir()


@pytest.mark.integration
def test_compaction_skips_a_captured_run_that_is_not_graded(store, graded_benchmark):
    run_id = offline_run(store, graded_benchmark)
    assert compact_run(store, run_id).skipped == SKIP_UNFINISHED
    (root,) = attempt_roots(store, run_id)
    assert (root / "workspace").is_dir()


@pytest.mark.integration
def test_compaction_skips_a_run_whose_lock_is_held(store, graded_run):
    with RunStore(store.root).open(graded_run.run_id):
        assert compact_run(store, graded_run.run_id).skipped == SKIP_LOCK_BUSY
    (root,) = attempt_roots(store, graded_run.run_id)
    assert (root / "workspace").is_dir()


@pytest.mark.integration
def test_compaction_skips_an_open_regrade(store, graded_run):
    with RunStore(store.root).open(graded_run.run_id) as journal:
        journal.append("regrade-start", {"regrade_id": "r-open"})
    assert compact_run(store, graded_run.run_id).skipped == SKIP_OPEN_REGRADE
    (root,) = attempt_roots(store, graded_run.run_id)
    assert (root / "workspace").is_dir()


@pytest.mark.integration
def test_compaction_skips_an_attempt_with_unreconciled_processes(store, graded_run):
    attempt = graded_run.attempts[0]
    with RunStore(store.root).open(graded_run.run_id) as journal:
        journal.append(
            "owned-processes",
            {"identities": [{"pid": 999999, "created": 1.0}]},
            trial_id=attempt.trial_id,
            attempt_id=attempt.attempt_id,
        )
    assert compact_run(store, graded_run.run_id).skipped == SKIP_UNRESOLVED
    (root,) = attempt_roots(store, graded_run.run_id)
    assert (root / "workspace").is_dir()


def test_prune_failed_launches_removes_every_launch_check_folder(store):
    folders = [store.root / "failed-launches" / name for name in ("first", "second")]
    for path in folders:
        (path / "live-config").mkdir(parents=True)
        (path / "live-config" / "manifest.json").write_text("{}")

    pruned = prune_failed_launches(store)

    assert (pruned.status, pruned.removed, pruned.bytes_freed) == ("pruned", ("first", "second"), 4)
    assert [path.exists() for path in folders] == [False, False]


def test_prune_failed_launches_is_skipped_while_the_native_lock_is_held(store):
    folder = store.root / "failed-launches" / "in-progress"
    folder.mkdir(parents=True)
    with store.native_lock():
        assert prune_failed_launches(store).status == "busy"
    assert folder.is_dir()


def test_prune_failed_launches_without_a_folder_removes_nothing(store):
    assert prune_failed_launches(store).removed == ()
