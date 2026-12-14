import json
import signal
import sys
import threading
import time
from contextlib import suppress
from types import SimpleNamespace

import psutil
import pytest

from dryheave.case_file import CaseFile, Criterion, Verifier
from dryheave.cases import GradedCriterion
from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.errors import LimitError
from dryheave.models import CommandSpec
from dryheave.verifiers import command_problems, execute_check


def verifier_criterion(**verifier) -> GradedCriterion:
    marker = verifier.pop("marker")
    built = Verifier.model_validate(
        {"script": "graders/check.py", "run": (sys.executable, "{script}"), "pass_marker": marker}
        | verifier
    )
    return GradedCriterion(
        "fix",
        Criterion(id="check", must=True, user_knows="The hidden check passes.", verifier=built),
    )


def hidden_dir(root):
    (root / "graders").mkdir(parents=True)
    return root / "graders" / "check.py"


def test_agent_owned_executable_is_rejected_before_execution(tmp_path):
    workspace, hidden = tmp_path / "workspace", tmp_path / "hidden"
    workspace.mkdir()
    hidden_dir(hidden).write_text('print("CHECKS_PASSED")\n')
    canary = workspace / "executed"
    executable = workspace / "wrapper"
    executable.write_text(
        f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(canary)!r}).write_text('ran')\nprint('CHECKS_PASSED')\n"
    )
    executable.chmod(0o700)
    criterion = verifier_criterion(
        run=(str(executable), "{script}"),
        marker="CHECKS_PASSED",
    )
    context = SimpleNamespace(
        cancelled=threading.Event(),
        original_workspace=tmp_path / "original",
        on_identities=lambda _identities: None,
    )
    evidence = ArtifactWriter(tmp_path / "evidence", 1000000)
    execution = execute_check(criterion, workspace, hidden, evidence, context)
    assert execution.outcome == "error"
    assert json.loads(next(evidence.root.glob("*-error.json")).read_text()) == {
        "type": "InputError",
        "message": "Verifier executable resolves into agent-owned content.",
    }
    assert not canary.exists()


@pytest.mark.integration
@pytest.mark.parametrize(
    "program, failure_marker, outcome, observed",
    [
        ('print("CHECKS_PASSED")', "ASSERTION_FAILED", "pass", True),
        ('print("ASSERTION_FAILED"); raise SystemExit(1)', "ASSERTION_FAILED", "fail", True),
        ('print("CHECKS_PASSED"); raise SystemExit(1)', "ASSERTION_FAILED", "error", False),
        ('print("CHECKS_PASSED"); raise SystemExit(1)', None, "fail", True),
        ("raise SystemExit(1)", "ASSERTION_FAILED", "error", False),
        ("invalid syntax here", "ASSERTION_FAILED", "error", False),
        ("import absent_verifier_dependency", "ASSERTION_FAILED", "error", False),
        ('raise RuntimeError("setup failed")', "ASSERTION_FAILED", "error", False),
        ('print("zero checks")', "ASSERTION_FAILED", "error", False),
        (
            'import os,signal; print("CHECKS_PASSED", flush=True); os.kill(os.getpid(), signal.SIGTERM)',
            "ASSERTION_FAILED",
            "error",
            True,
        ),
    ],
)
def test_exit_codes_require_truthful_execution_evidence(
    tmp_path, program, failure_marker, outcome, observed
):
    workspace = tmp_path / "workspace"
    hidden = tmp_path / "hidden"
    workspace.mkdir()
    hidden_dir(hidden).write_text(program + "\n")
    criterion = verifier_criterion(
        marker="CHECKS_PASSED",
        fail_marker=failure_marker,
    )
    identities = []
    context = SimpleNamespace(
        cancelled=threading.Event(),
        original_workspace=tmp_path / "original",
        on_identities=identities.extend,
    )
    execution = execute_check(
        criterion, workspace, hidden, ArtifactWriter(tmp_path / "evidence", 1000000), context
    )
    assert (execution.outcome, execution.execution_observed) == (outcome, observed)
    if not observed:
        assert execution.error == "expected_execution_evidence_missing"
    if "SIGTERM" in program:
        assert execution.returncode == -signal.SIGTERM
    assert identities


@pytest.mark.integration
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_one_byte_stream_limit_remains_independent_of_evidence_budget(
    tmp_path, stream, monkeypatch
):
    from dryheave import verifiers

    workspace = tmp_path / "workspace"
    hidden = tmp_path / "hidden"
    workspace.mkdir()
    hidden_dir(hidden).write_text(f"import sys\nsys.{stream}.write('PP')\n")
    criterion = verifier_criterion(marker="P")
    monkeypatch.setattr(
        verifiers,
        "verifier_command",
        lambda verifier: CommandSpec(
            argv=(sys.executable, "{verifier}/graders/check.py"), max_output_bytes=1
        ),
    )
    context = SimpleNamespace(
        cancelled=threading.Event(), original_workspace=None, on_identities=lambda _identities: None
    )
    evidence = ArtifactWriter(tmp_path / "evidence", 65536)
    execution = execute_check(criterion, workspace, hidden, evidence, context)
    assert execution.outcome == "error"
    assert execution.process_outcome == "output_limit"
    assert (evidence.root / (stream + ".bin")).read_bytes() == b"P"


@pytest.mark.integration
def test_failed_pre_stop_publish_still_stops_the_owned_child(tmp_path):
    workspace, hidden = tmp_path / "workspace", tmp_path / "hidden"
    workspace.mkdir()
    marker = tmp_path / "heartbeat"
    child_code = "import pathlib,sys,time\np=pathlib.Path(sys.argv[1])\nend=time.monotonic()+10\nwhile time.monotonic()<end:\n with p.open('a') as f: f.write('beat\\n')\n time.sleep(.02)\n"
    hidden_dir(hidden).write_text(
        "import pathlib,subprocess,sys,time\n"
        f"child=subprocess.Popen([sys.executable,'-c',{child_code!r},{str(marker)!r}],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
        f"while not pathlib.Path({str(marker)!r}).exists(): time.sleep(.01)\n"
        "time.sleep(.3)\n"
        "print(child.pid, 'CHECKS_PASSED')\n"
    )
    criterion = verifier_criterion(
        marker="CHECKS_PASSED",
    )
    parent: list[psutil.Process] = []
    failed: list[tuple[int, ...]] = []
    identities = []

    def on_identities(batch):
        if not parent:
            parent.append(psutil.Process(batch[0].pid))
        if not failed and not parent[0].is_running():
            failed.append(tuple(item.pid for item in batch))
            raise LimitError("Journal exceeds the limit.")
        identities.extend(batch)

    context = SimpleNamespace(
        cancelled=threading.Event(), original_workspace=None, on_identities=on_identities
    )
    evidence = ArtifactWriter(tmp_path / "evidence", 1000000)
    execution = execute_check(criterion, workspace, hidden, evidence, context)
    child = int((evidence.root / "stdout.bin").read_text().split()[0])
    try:
        assert child in failed[0]
        assert (execution.outcome, execution.error) == ("error", "verifier_cleanup_failed")
        cleanup = json.loads(next(evidence.root.glob("*-cleanup.json")).read_text())
        assert cleanup["errors"] == ["process_identity_publish_failed"]
        assert cleanup["known_writers_stopped"] is True
        assert child in {item["pid"] for item in cleanup["owned"]}
        assert child in {item.pid for item in identities}
        assert (
            not psutil.pid_exists(child) or psutil.Process(child).status() == psutil.STATUS_ZOMBIE
        )
        at_close = marker.read_bytes()
        time.sleep(0.08)
        assert marker.read_bytes() == at_close
    finally:
        with suppress(psutil.NoSuchProcess):
            psutil.Process(child).kill()


@pytest.mark.integration
def test_execute_check_stops_the_verifier_at_its_deadline(tmp_path):
    workspace, hidden = tmp_path / "workspace", tmp_path / "hidden"
    workspace.mkdir()
    hidden_dir(hidden).write_text('import time\ntime.sleep(30)\nprint("CHECKS_PASSED")\n')
    criterion = verifier_criterion(
        marker="CHECKS_PASSED",
    )
    context = SimpleNamespace(
        cancelled=threading.Event(), original_workspace=None, on_identities=lambda _identities: None
    )
    started = time.monotonic()
    execution = execute_check(
        criterion,
        workspace,
        hidden,
        ArtifactWriter(tmp_path / "evidence", 1000000),
        context,
        started + 0.5,
    )
    assert (execution.outcome, execution.process_outcome, execution.error) == (
        "error",
        "timeout",
        "deadline_exhausted",
    )
    assert time.monotonic() - started < 10


@pytest.mark.integration
def test_check_snapshot_materializes_saved_files_into_a_fresh_final_copy(tmp_path):
    from dryheave.errors import InputError
    from dryheave.saved_files_models import SavedFile, SavedFiles
    from dryheave.serialization import digest
    from dryheave.verifiers import VerifierContext, check_snapshot

    content = b'print(open("greet.txt").read().strip())\n'
    greeting = b"CHECKS_PASSED\n"
    snapshot = SavedFiles(
        files=(
            SavedFile(
                path="greet.txt",
                blob="workspace/greet.txt",
                mode="file",
                sha256=digest(greeting),
                size=len(greeting),
            ),
        ),
        complete=True,
        git_complete=True,
    )
    criterion = verifier_criterion(
        marker="CHECKS_PASSED",
    )
    context = VerifierContext(
        store=None,
        case=SimpleNamespace(frozen=SimpleNamespace(files=("graders/check.py",))),
        blobs={"workspace/greet.txt": greeting, "graders/check.py": content},
        root=tmp_path / "grading",
        original_workspace=tmp_path / "live",
        on_identities=lambda _identities: None,
        cancelled=threading.Event(),
    )
    execution, evidence = check_snapshot(context, criterion, snapshot, time.monotonic() + 30)
    assert (execution.outcome, execution.execution_observed) == ("pass", True)
    assert evidence == tmp_path / "grading/criteria/check/final/check-evidence"
    assert json.loads((evidence / "result.json").read_text())["outcome"] == "pass"
    with pytest.raises(InputError, match="fresh directory"):
        check_snapshot(context, criterion, snapshot, time.monotonic() + 30)


def test_run_copy_keeps_cleanup_failure_precedence_over_a_later_hidden_file_change(
    tmp_path, monkeypatch
):
    from dryheave import verifiers
    from dryheave.result_models import CheckExecution
    from dryheave.verifiers import VerifierContext, _run_copy

    context = VerifierContext(
        store=None,
        case=SimpleNamespace(frozen=SimpleNamespace(files=("graders/check.py",))),
        blobs={"graders/check.py": b"print('CHECKS_PASSED')\n"},
        root=tmp_path / "grading",
        original_workspace=None,
        on_identities=lambda _identities: None,
        cancelled=threading.Event(),
    )
    criterion = verifier_criterion(
        marker="CHECKS_PASSED",
    )

    def forced_execute_check(criterion, workspace, hidden, artifacts, context, deadline=None):
        (hidden / "graders" / "check.py").write_text("tampered\n")
        return CheckExecution(outcome="error", error="verifier_cleanup_failed")

    monkeypatch.setattr(verifiers, "execute_check", forced_execute_check)
    artifacts = ArtifactWriter(context.root / "evidence", 1_000_000)
    execution = _run_copy(
        context, criterion, context.root, artifacts, lambda workspace: workspace.mkdir(), None
    )
    assert (execution.outcome, execution.error) == ("error", "verifier_cleanup_failed")


def preflight_case(*criteria, metrics=()):
    return CaseFile.model_validate_json(
        json.dumps(
            {
                "title": "Greeting",
                "voice": "user",
                "start": {"starting_commit": "a" * 40, "opening_prompt": "Fix the greeting."},
                "phase": [{"name": "fix", "criterion": list(criteria)}],
                "after_the_run": {"metric": list(metrics)},
            }
        )
    )


def verified(identifier, run, script="graders/check.py"):
    return {
        "id": identifier,
        "must": True,
        "user_knows": "Use a comma after Hello.",
        "verifier": {"script": script, "run": run, "pass_marker": "OK"},
    }


def test_command_preflight_names_each_untrusted_command_without_touching_scripts(tmp_path):
    graders = tmp_path / "graders"
    graders.mkdir()
    for name in ("check.py", "direct.py", "size.py"):
        (graders / name).write_text("print('OK')\n")
        (graders / name).chmod(0o644)
    case = preflight_case(
        verified("trusted", [sys.executable, "{script}"]),
        verified("direct", ["{script}"], "graders/direct.py"),
        verified("missing", ["no-such-runner-for-dryheave", "{script}"]),
        metrics=[
            {
                "id": "size",
                "measures": "Counts the lines of the greeting module.",
                "script": "graders/size.py",
                "run": ["tools/python", "{script}"],
            }
        ],
    )
    assert command_problems(case, tmp_path) == [
        "case.toml: criterion missing: Trusted verifier executable is unavailable.",
        (
            "case.toml: metric size: Verifier executable must be an absolute trusted path or a "
            "system executable name."
        ),
    ]
    assert {path.name: path.stat().st_mode & 0o777 for path in graders.iterdir()} == {
        "check.py": 0o644,
        "direct.py": 0o644,
        "size.py": 0o644,
    }
