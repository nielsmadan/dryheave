import argparse
import os
import sys
from pathlib import Path
from threading import Event

from pydantic import JsonValue

from dryheave.benches import (
    create_bench,
    load_bench,
    read_bench_spec,
    validate_bench_spec,
)
from dryheave.commands import CommandRegistry
from dryheave.errors import DryheaveError, InputError
from dryheave.grading import grade_run
from dryheave.host import HostContext
from dryheave.native_recovery import cleanup_resolved
from dryheave.runner import cancellation_signals, load_capture, run_bench, run_status
from dryheave.runner_models import RunBudget, RunOptions, RunSummary
from dryheave.storage import ObjectStore
from dryheave.tui_test_release import TUI_TEST_UNUSED_HELP, unused_tui_test_notice
from dryheave.workspaces import Workspace, validate_runtime_root


def _validate(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    pinned = validate_bench_spec(store, read_bench_spec(args.path))
    return {
        "valid": True,
        "resolved": pinned.model_dump(mode="json"),
        "trial_count": len(pinned.cases) * len(pinned.variants) * pinned.repetitions,
    }


def _create(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    identifier = create_bench(store, read_bench_spec(args.path))
    if args.name:
        store.set_alias(args.name, identifier)
    return {
        "id": identifier,
        "bench": load_bench(store, identifier).model_dump(mode="json"),
    }


def _show(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    return {
        "id": store.resolve(args.reference),
        "bench": load_bench(store, args.reference).model_dump(mode="json"),
    }


def _run(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    if args.status:
        if (
            args.reference
            or args.resume
            or args.retry
            or args.mode
            or args.runtime_root
            or args.tui_test
            or args.strict
            or args.grade
            or args.follow_ups
            or args.max_done_checks is not None
        ):
            raise InputError("Run status cannot be combined with execution options.")
        return run_status(store, args.status).model_dump(mode="json")
    runtime_root = args.runtime_root
    workspace: Workspace | None = args.benchmark_workspace
    new_native_run = not args.resume and args.mode != "offline-fixture"
    notice = unused_tui_test_notice(
        flag=args.tui_test is not None,
        configured=new_native_run
        and workspace is not None
        and workspace.config.tui_test is not None,
    )
    if notice is not None:
        print(notice, file=sys.stderr, flush=True)
    if new_native_run:
        if runtime_root is None and workspace is not None:
            runtime_root = workspace.path("running")
        if runtime_root is not None:
            validate_runtime_root(runtime_root)
    options = None
    if (
        not args.resume
        or args.mode
        or args.runtime_root
        or args.strict
        or args.follow_ups
        or args.max_done_checks is not None
    ):
        options = RunOptions.model_validate(
            {
                "mode": args.mode or "native",
                "strict": args.strict,
                "runtime_root": str(runtime_root) if runtime_root else None,
                "follow_ups": args.follow_ups,
                "budget": {}
                if args.max_done_checks is None
                else {"max_done_checks": args.max_done_checks},
            }
        )
    cancelled = Event()
    with cancellation_signals(cancelled):
        summary = run_bench(
            store,
            args.reference,
            resume=args.resume,
            retry=tuple(args.retry),
            options=options,
            cancelled=cancelled,
            host=HostContext(os.environ, Path.home()),
            cases_dir=workspace.cases_dir if workspace is not None else None,
        )
        if not args.grade:
            return summary.model_dump(mode="json")
        grading_ids = grade_captured_run(store, summary, cancelled)
        return run_status(store, summary.run_id).model_dump(mode="json") | {
            "grading_ids": list(grading_ids)
        }


def grade_captured_run(
    store: ObjectStore, summary: RunSummary, cancelled: Event
) -> tuple[str, ...]:
    run_id = summary.run_id
    try:
        if cancelled.is_set():
            raise InputError("Capture was interrupted; grading was not started.")
        if (
            summary.input_error
            or summary.unstarted_trials
            or any(state.capture_id is None or state.capture_error for state in summary.attempts)
        ):
            raise InputError("Capture is incomplete; reconcile execution before grading.")
        with store.verified_once():
            for state in summary.attempts:
                if state.capture_id is not None and not cleanup_resolved(
                    load_capture(store, state.capture_id).cleanup
                ):
                    raise InputError("Owned cleanup is unresolved; grading was not started.")
            return grade_run(store, run_id, cancelled=cancelled)
    except (DryheaveError, OSError, KeyboardInterrupt) as error:
        raise InputError(
            f"Run {run_id} retains its evidence. {str(error) or 'Grading interrupted.'} "
            f"Use dryheave advanced run --resume {run_id} to reconcile execution, or dryheave grade {run_id} for separate grading."
        ) from error


def _capture(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    return {
        "id": store.resolve(args.reference),
        "capture": load_capture(store, args.reference).model_dump(mode="json"),
    }


def register_runner(registry: CommandRegistry) -> None:
    spec = registry.add(
        "bench-spec",
        help_text="Validate and freeze a bench from a JSON draft.",
        audiences=("advanced",),
    )
    commands = spec.add_subparsers(dest="bench_spec_command", required=True)
    for name, handler in (("validate", _validate), ("create", _create)):
        command = commands.add_parser(name)
        command.add_argument("path", type=Path)
        if name == "create":
            command.add_argument("--name")
        registry.handler(command, handler)
    show = commands.add_parser("show")
    show.add_argument("reference")
    registry.handler(show, _show)
    run = registry.add(
        "run",
        help_text="Execute native or explicit offline trials, resume, retry or inspect status.",
        audiences=("advanced",),
    )
    run.add_argument("reference", nargs="?")
    run.add_argument("--resume")
    run.add_argument("--retry", action="append", default=[], metavar="TRIAL_ID")
    run.add_argument("--status", metavar="RUN_ID")
    run.add_argument("--mode", choices=["native", "offline-fixture"])
    run.add_argument("--strict", action="store_true")
    run.add_argument(
        "--follow-ups",
        action="store_true",
        help="Send the case's follow-up prompts once each phase passes its done check; "
        "without it done checks and nudges still run.",
    )
    run.add_argument(
        "--max-done-checks",
        type=int,
        help="Most done checks of the agent's work; 0 ends the attempt the first time the "
        f"simulated user is done (default {RunBudget().max_done_checks}).",
    )
    run.add_argument("--runtime-root", type=Path)
    run.add_argument("--tui-test", type=Path, help=TUI_TEST_UNUSED_HELP)
    run.add_argument(
        "--grade",
        action="store_true",
        help="After capture and owned cleanup, run frozen grading; may invoke configured judges.",
    )
    registry.handler(run, _run)
    capture = registry.add(
        "capture",
        help_text="Inspect immutable final files and pending-grading evidence.",
        audiences=("advanced",),
    )
    capture.add_argument("reference")
    registry.handler(capture, _capture)
