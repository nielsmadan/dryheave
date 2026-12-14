import pytest

from dryheave.benches import create_bench, load_bench
from dryheave.drivers.models import ProcessIdentity
from dryheave.errors import InputError
from dryheave.journals import RunStore
from dryheave.models import TrialStage
from dryheave.runner_models import RunOptions
from dryheave.runner_state import ExecutionJournal


def test_grading_index_observes_new_durable_events_and_keeps_attempts_separate(store):
    from dryheave.grading_inputs import saved_judge_calls
    from dryheave.role_models import RoleCall

    run_id = RunStore(store.root).create("a" * 64)
    with RunStore(store.root).open(run_id) as journal:
        execution = ExecutionJournal(journal)
        first, second = execution.reserve("first"), execution.reserve("second")
        call = RoleCall(call_id="shared-id", role="judge", status="intent")
        execution.evidence(first, "judge-intent", call)
        assert saved_judge_calls(execution, first)[0].status == "interrupted"
        execution.evidence(second, "judge-intent", call)
        execution.evidence(
            first, "judge-result", call.model_copy(update={"status": "completed", "cost": 0.5})
        )
        assert saved_judge_calls(execution, first)[0].cost == 0.5
        assert saved_judge_calls(execution, second)[0].status == "interrupted"
        journal.append("criterion-intent", {"criterion_id": "check"}, attempt_id=first.attempt_id)
        events = execution.events_for(first.attempt_id, "criterion-intent")
        assert events[0].data == {"criterion_id": "check"}
        events[0].data["criterion_id"] = "edited"
        assert execution.events_for(first.attempt_id, "criterion-intent")[0].data == {
            "criterion_id": "check"
        }


def _owned_run(store, benchmark):
    identifier = create_bench(store, benchmark)
    bench = load_bench(store, identifier)
    run_id = RunStore(store.root).create(identifier)
    return run_id, bench.trials[0].trial_id


def test_many_owned_identities_are_batched_into_a_bounded_number_of_events(store, benchmark):
    run_id, trial_id = _owned_run(store, benchmark)
    identities = tuple(
        ProcessIdentity(pid=10000 + index, created=float(index), parent_pid=1)
        for index in range(2500)
    )
    with RunStore(store.root).open(run_id) as journal:
        execution = ExecutionJournal(journal)
        execution.configure(RunOptions(mode="offline-fixture"))
        state = execution.reserve(trial_id)
        state = execution.own(state, identities[:2000])
        state = execution.own(state, (*identities[:2000], *identities[2000:], identities[2400]))
        execution.save(state.model_copy(update={"stage": TrialStage.PREPARING}))
        batches = [event for event in journal.events if event.event == "owned-processes"]
        assert [len(event.data["identities"]) for event in batches] == [1024, 976, 500]
        assert (journal.path / "events.jsonl").stat().st_size < 250000
        assert len([event for event in journal.events if event.event == "attempt-state"]) == 2
        sequence = journal.sequence
        assert execution.own(state, identities[:10]) == state
        assert journal.sequence == sequence
    with RunStore(store.root).open(run_id) as journal:
        restored = ExecutionJournal(journal)
        assert restored.attempts[state.attempt_id].owned == identities
        assert restored.attempts[state.attempt_id].stage == TrialStage.PREPARING
        assert state.attempt_id in restored.unreconciled


def test_legacy_per_process_ownership_events_still_replay(store, benchmark):
    run_id, trial_id = _owned_run(store, benchmark)
    legacy = tuple(ProcessIdentity(pid=20000 + index, created=float(index)) for index in range(3))
    with RunStore(store.root).open(run_id) as journal:
        execution = ExecutionJournal(journal)
        state = execution.reserve(trial_id)
        for identity in legacy[:2]:
            journal.append(
                "owned-process",
                identity.model_dump(mode="json"),
                trial_id=trial_id,
                attempt_id=state.attempt_id,
            )
        restored = ExecutionJournal(journal)
        state = restored.own(restored.attempts[state.attempt_id], legacy)
        assert state.owned == legacy
        assert [len(event.data["identities"]) for event in journal.events[-1:]] == [1]
    with RunStore(store.root).open(run_id) as journal:
        replayed = ExecutionJournal(journal)
        assert replayed.attempts[state.attempt_id].owned == legacy
        assert state.attempt_id in replayed.unreconciled


def test_ownership_batch_with_unknown_fields_is_rejected_on_replay(store, benchmark):
    run_id, trial_id = _owned_run(store, benchmark)
    with RunStore(store.root).open(run_id) as journal:
        state = ExecutionJournal(journal).reserve(trial_id)
        journal.append(
            "owned-processes",
            {"identities": [{"pid": 1, "created": 1.0}], "extra": True},
            trial_id=trial_id,
            attempt_id=state.attempt_id,
        )
        with pytest.raises(InputError):
            ExecutionJournal(journal)


def test_regrade_scope_keeps_its_grading_events_apart_from_the_normal_index(store):
    from dryheave.drivers.models import CleanupReport
    from dryheave.grading_inputs import saved_judge_calls
    from dryheave.role_models import RoleCall

    run_id = RunStore(store.root).create("a" * 64)
    with RunStore(store.root).open(run_id) as journal:
        normal = ExecutionJournal(journal)
        state = normal.reserve("trial")
        normal.evidence(
            state, "judge-intent", RoleCall(call_id="j-old", role="judge", status="intent")
        )
        regrade = ExecutionJournal(journal, regrade_id="r-1")
        regrade.evidence(
            state, "judge-intent", RoleCall(call_id="j-new", role="judge", status="intent")
        )
        regrade.record(state, "criterion-intent", {"criterion_id": "quality"})
        regrade.evidence(
            state,
            "grading-recovery-cleanup",
            CleanupReport(terminal_closed=True, known_writers_stopped=True),
        )
        assert [call.call_id for call in saved_judge_calls(normal, state)] == ["j-old"]
        assert [call.call_id for call in saved_judge_calls(regrade, state)] == ["j-new"]
        assert normal.events_for(state.attempt_id, "criterion-intent") == ()
        assert regrade.events_for(state.attempt_id, "criterion-intent")[0].data == {
            "criterion_id": "quality"
        }
        assert regrade.grading_root(state) == (
            normal.attempt_root(state) / "regrades" / "r-1" / "grading"
        )
        raw = [event.data for event in journal.events if event.event == "judge-intent"]
        assert [item.get("regrade_id") for item in raw] == [None, "r-1"]
    with RunStore(store.root).open(run_id) as journal:
        reopened = ExecutionJournal(journal)
        assert reopened.cleanup_reports[state.attempt_id].known_writers_stopped
        assert [call.call_id for call in saved_judge_calls(reopened, state)] == ["j-old"]


def test_attempt_paths_are_stored_relative_and_resolve_under_a_moved_run(store, tmp_path):
    run_id = RunStore(store.root).create("a" * 64)
    with RunStore(store.root).open(run_id) as journal:
        state = ExecutionJournal(journal).reserve("trial")
    moved = tmp_path / "moved" / "store"
    moved.parent.mkdir()
    store.root.rename(moved)
    with RunStore(moved).open(run_id) as journal:
        execution = ExecutionJournal(journal)
        restored = execution.attempts[state.attempt_id]
        original = store.root / "runs" / run_id / "attempts" / state.attempt_id

        assert restored.workspace == f"attempts/{state.attempt_id}/workspace"
        assert execution.workspace_path(restored) == journal.path / restored.workspace
        assert execution.original_workspaces(restored) == (
            original / "workspace",
            execution.workspace_path(restored),
        )
        assert execution.rebase(restored, str(original / "agent-home" / "config")) == (
            execution.attempt_root(restored) / "agent-home" / "config"
        )
        assert execution.rebase(restored, str(tmp_path / "elsewhere" / "config")) is None
        assert execution.scratch_path(f"scratch/done-check-{'a' * 32}") == (
            moved / "scratch" / f"done-check-{'a' * 32}"
        )
        assert execution.scratch_path(str(store.root / "scratch" / "done-check-x")) is None


def test_an_absolute_attempt_workspace_is_refused_on_replay(store):
    run_id = RunStore(store.root).create("a" * 64)
    with RunStore(store.root).open(run_id) as journal:
        state = ExecutionJournal(journal).reserve("trial")
        journal.append(
            "attempt-state",
            state.model_copy(
                update={"attempt_id": "a-other", "workspace": str(journal.path / state.workspace)}
            ).model_dump(mode="json", exclude={"owned"}),
            trial_id=state.trial_id,
            attempt_id="a-other",
        )
    with (
        RunStore(store.root).open(run_id) as journal,
        pytest.raises(InputError, match="outside its owned run directory"),
    ):
        ExecutionJournal(journal)


def test_identities_recorded_under_another_store_root_are_foreign(store, tmp_path):
    run_id = RunStore(store.root).create("a" * 64)
    before = ProcessIdentity(pid=30001, created=1.0)
    after = ProcessIdentity(pid=30002, created=2.0)
    with RunStore(store.root).open(run_id) as journal:
        execution = ExecutionJournal(journal)
        state = execution.own(execution.reserve("trial"), (before,))
        assert not execution.foreign(before)
    moved = tmp_path / "moved"
    store.root.rename(moved)
    with RunStore(moved).open(run_id) as journal:
        execution = ExecutionJournal(journal)
        assert execution.host_paths_moved()
        execution.locate()
        execution.own(execution.attempts[state.attempt_id], (after,))
        assert (execution.foreign(before), execution.foreign(after)) == (True, False)
        assert execution.store_roots() == (store.root, moved)
    with RunStore(moved).open(run_id) as journal:
        restored = ExecutionJournal(journal)
        assert (restored.foreign(before), restored.foreign(after)) == (True, False)
        assert restored.location.store_root == str(moved)
