import argparse
import hashlib
import json
import shlex
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import JsonValue

from dryheave.bundles import SENSITIVE_CLASSES, export_bundle, import_bundle
from dryheave.commands import CommandRegistry
from dryheave.errors import CancelledError, InputError
from dryheave.filesystem import atomic_write
from dryheave.grading import grade_run, regrade_run, review_cheat_finding
from dryheave.report_export import write_report_html
from dryheave.report_models import RunReport, RunSetup
from dryheave.reports import compare_runs, report_run, run_setups
from dryheave.result_models import CheatReview
from dryheave.storage import ObjectStore
from dryheave.workspace_git import checkpoint
from dryheave.workspaces import Workspace

REPORT_SENSITIVE_CLASSES = ("grading-evidence",)
MAX_REPORT_REFERENCES = 16


def _grade_command(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    if args.case is not None and not args.regrade:
        raise InputError("--case requires --regrade.")
    regrade: dict[str, JsonValue] = {}
    try:
        if args.regrade:
            regrade_id, identifiers = regrade_run(store, args.run_id, case=args.case)
            regrade = {"regrade_id": regrade_id}
        else:
            identifiers = grade_run(store, args.run_id)
    except KeyboardInterrupt as error:
        options = (
            ("--regrade", *(("--case", args.case) if args.case else ())) if args.regrade else ()
        )
        resume = shlex.join(
            ("dryheave", "--store", str(store.root), "grade", args.run_id, *options)
        )
        raise CancelledError(
            f"Grading interrupted; captured output and grading progress are retained. Resume with: {resume}"
        ) from error
    return {
        "grading_ids": list(identifiers),
        **regrade,
        "report": report_run(store, args.run_id).model_dump(mode="json"),
    }


def report_stem(reports: Sequence[RunReport]) -> str:
    if len(reports) == 1:
        report = reports[0]
        return f"{report.bench_name or 'run'}-{_report_date(report)}-{report.run_id[:6]}"
    joined = "\n".join(sorted(report.run_id for report in reports))
    newest = max(reports, key=lambda report: report.created_at)
    return f"combined-{_report_date(newest)}-{hashlib.sha256(joined.encode()).hexdigest()[:6]}"


def _report_date(report: RunReport) -> str:
    return report.created_at.astimezone(UTC).strftime("%Y-%m-%d")


def report_payload(
    reports: Sequence[RunReport], setups: Sequence[RunSetup | None]
) -> dict[str, JsonValue]:
    if len(reports) == 1:
        return reports[0].model_dump(mode="json")
    return {
        "reports": [report.model_dump(mode="json") for report in reports],
        "setups": [setup.model_dump(mode="json") for setup in setups if setup is not None],
    }


def write_workspace_report(
    store: ObjectStore,
    workspace: Workspace,
    reports: Sequence[RunReport],
    setups: Sequence[RunSetup | None],
    *,
    include_reasoning: bool,
) -> tuple[Path, Path]:
    stem = report_stem(reports)
    data = workspace.reports_dir / f"{stem}.json"
    text = json.dumps(report_payload(reports, setups), indent=2, ensure_ascii=False) + "\n"
    atomic_write(data, text.encode("utf-8"))
    page = write_report_html(
        store,
        list(zip(reports, setups, strict=True)),
        workspace.reports_dir / f"{stem}.html",
        include_reasoning=include_reasoning,
        replace=True,
    )
    return data, page


def _report(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    workspace: Workspace | None = args.benchmark_workspace
    if args.html is None and args.force:
        raise InputError("--force requires --html.")
    if args.html is None and workspace is None and args.include_sensitive:
        raise InputError(
            "--include-sensitive requires --html, or a workspace to write its reports into."
        )
    if len(args.references) > MAX_REPORT_REFERENCES:
        raise InputError(f"Report at most {MAX_REPORT_REFERENCES} runs at once.")
    if len(set(args.references)) != len(args.references):
        raise InputError("Each report reference may appear only once.")
    with store.verified_once():
        reports = [report_run(store, reference) for reference in args.references]
        if len({report.run_id for report in reports}) != len(reports):
            raise InputError("Each run may appear only once; two references name the same run.")
        setups: tuple[RunSetup | None, ...] = (
            run_setups(store, reports) if len(reports) > 1 else (None,)
        )
    include_reasoning = "grading-evidence" in args.include_sensitive
    message = f"report: {report_stem(reports)}"
    if args.html is not None:
        path = write_report_html(
            store,
            list(zip(reports, setups, strict=True)),
            args.html,
            include_reasoning=include_reasoning,
            replace=args.force,
        )
        return checkpoint(workspace, message, (path,)) | {"path": str(path)}
    payload = report_payload(reports, setups)
    if workspace is None:
        return payload
    written = write_workspace_report(
        store, workspace, reports, setups, include_reasoning=include_reasoning
    )
    return (
        payload
        | checkpoint(workspace, message, written)
        | {"written": [str(path) for path in written]}
    )


def _compare(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    return compare_runs(
        store,
        args.before,
        args.after,
        before_variant=args.before_variant,
        after_variant=args.after_variant,
    ).model_dump(mode="json")


def _cheat_review(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    review = CheatReview(
        finding_id=args.finding,
        decision=args.decision,
        reviewer=args.reviewer,
        reason=args.reason,
        reviewed_at=datetime.now(UTC),
    )
    identifier = review_cheat_finding(store, args.run_id, args.attempt, review)
    return {
        "grading_id": identifier,
        "report": report_run(store, args.run_id).model_dump(mode="json"),
    }


def _export(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    result = export_bundle(
        store,
        args.reference,
        args.output,
        include_sensitive=tuple(args.include_sensitive),
        aliases=tuple(args.alias),
    )
    return {"path": str(args.output.absolute()), "bundle": result.model_dump(mode="json")}


def _import(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    result = import_bundle(store, args.path, alias_policy=args.alias_policy)
    return {"bundle": result.model_dump(mode="json"), "roots": list(result.roots)}


def register_results(registry: CommandRegistry) -> None:
    grade = registry.add(
        "grade",
        help_text="Cheat-check stopped attempts, run verifiers and the optional judge, and retain finished results.",
        audiences=("agent",),
        skills=("run-baseline", "run-bench", "explain-results"),
        scenario="A bench run stopped before grading, or a fixed case or judge needs a --regrade.",
    )
    grade.add_argument("run_id", metavar="RUN")
    grade.add_argument(
        "--regrade",
        action="store_true",
        help="Grade every captured attempt again, including finished ones, as a new chained grading.",
    )
    grade.add_argument(
        "--case",
        help="With --regrade, grade against this replacement case (same repository and opening prompt).",
    )
    registry.handler(grade, _grade_command)
    report = registry.add(
        "report",
        help_text=(
            "Report durable run progress or an imported portable report without taking the "
            "writer lock; inside a workspace it also writes reports/ as a checkpoint "
            "(committed when [git] commit = auto)."
        ),
        audiences=("agent",),
        skills=("explain-results",),
        scenario="The user asks how a run went or wants a shareable HTML report.",
    )
    report.add_argument(
        "references",
        metavar="REF",
        nargs="+",
        help="Run or portable report IDs; several give one combined report.",
    )
    report.add_argument(
        "--html",
        type=Path,
        help="Write a self-contained shareable HTML report to this path "
        "(default inside a workspace: reports/NAME-DATE-ID6.json and .html for a bench "
        "file's run, run-DATE-ID6 for any other run, or combined-DATE-HASH6 for several runs).",
    )
    report.add_argument(
        "--force", action="store_true", help="With --html, overwrite an existing destination."
    )
    report.add_argument(
        "--include-sensitive",
        choices=REPORT_SENSITIVE_CLASSES,
        action="append",
        default=[],
        help="Include judge reasoning in the HTML report only when 'grading-evidence' is given.",
    )
    registry.handler(report, _report)
    compare = registry.add(
        "compare",
        help_text="Pair compatible retained results and show attrition and spending.",
        audiences=("agent",),
        skills=("explain-results",),
        scenario="The user asks whether one run or variant did better than another.",
    )
    compare.add_argument("before")
    compare.add_argument("after")
    compare.add_argument("--before-variant")
    compare.add_argument("--after-variant")
    registry.handler(compare, _compare)
    review = registry.add(
        "cheat-review",
        help_text="Append an explicit review of a suspected cheat-check finding.",
        audiences=("agent",),
        skills=("explain-results",),
        scenario="A report shows a suspected cheat and the user decides to dismiss or uphold it.",
    )
    review.add_argument("run_id", metavar="RUN")
    review.add_argument("--attempt", required=True)
    review.add_argument("--finding", required=True)
    review.add_argument("--decision", choices=["dismiss", "uphold"], required=True)
    review.add_argument("--reviewer", required=True)
    review.add_argument("--reason", required=True)
    registry.handler(review, _cheat_review)
    export = registry.add(
        "export",
        help_text="Write a verified portable bundle with explicit sensitive artifact selection.",
        audiences=("agent",),
        skills=("explain-results",),
        scenario="The user wants to share a run's results with someone on another machine.",
    )
    export.add_argument("reference")
    export.add_argument("--output", type=Path, required=True)
    export.add_argument(
        "--include-sensitive", choices=SENSITIVE_CLASSES, action="append", default=[]
    )
    export.add_argument("--alias", action="append", default=[])
    registry.handler(export, _export)
    import_ = registry.add(
        "import",
        help_text="Verify and import a portable bundle; aliases use an explicit collision policy.",
        audiences=("agent",),
        skills=("explain-results",),
        scenario="The user received a portable bundle and wants to read its results here.",
    )
    import_.add_argument("path", type=Path)
    import_.add_argument("--alias-policy", choices=["error", "skip", "replace"], default="error")
    registry.handler(import_, _import)
