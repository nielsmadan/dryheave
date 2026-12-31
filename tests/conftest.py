import io
import json
import os
import re
import shutil
import sys
import textwrap
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import psutil
import pytest

from dryheave.bench_models import BenchSpec
from dryheave.drivers.models import ProcessIdentity, Screen
from dryheave.errors import LimitError
from dryheave.host import HostContext
from dryheave.models import AgentKind, CommandSpec, StrictModel
from dryheave.process_ownership import ProcessOwner
from dryheave.profile_models import (
    AssetSelection,
    CaptureLimits,
    CaptureSpec,
    LiveConfigManifest,
    NativeRecipe,
)
from dryheave.profiles import capture_profile
from dryheave.role_models import RoleRecipe, RoleRuntime
from dryheave.runner_models import RunBudget, RunOptions, RunSummary
from dryheave.setup_helpers import runtime_references
from dryheave.storage import ObjectStore

HOST = HostContext(os.environ, Path.home())


class Terminal(io.StringIO):
    def isatty(self):
        return True


def fake_commands(monkeypatch, module, respond):
    calls = []

    def run(command, root, **options):
        calls.append(command)
        return respond(command, root, options)

    monkeypatch.setattr(f"{module}.run_command", run)
    return calls


class ExamplePayload(StrictModel):
    title: str
    count: int = 1


FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def default_store_in_tmp(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path_factory.mktemp("xdg-data")))


@pytest.fixture
def payload() -> ExamplePayload:
    return ExamplePayload(title="Historical task")


def codex_recipe(executable):
    return RoleRecipe(
        kind="codex",
        version="0.154.0",
        model="fixture-model",
        effort="low",
        isolation="trusted-native",
        command=CommandSpec(argv=tuple(executable)),
        runtime=RoleRuntime(
            runtime_files=runtime_references("SYNTHETIC_AUTH_PATH", acknowledge=True)
        ),
    )


def profile_recipe(**changes) -> NativeRecipe:
    return NativeRecipe(
        agent=AgentKind.CODEX, executable=sys.executable, version="0.153.4", **changes
    )


def profile_selection(
    path: str,
    *,
    target: str | None = None,
    kind="instruction",
    layer="global",
    overlay="preserve",
    target_root=None,
) -> AssetSelection:
    return AssetSelection(
        root="selected",
        path=path,
        kind=kind,
        layer=layer,
        target_root=target_root or ("project" if layer == "project" else "config"),
        target=target or path,
        overlay=overlay,
    )


def capture_profile_fixture(
    store, source: Path, *assets: AssetSelection, native=None, limits=None
) -> str:
    return capture_profile(
        store,
        CaptureSpec(
            recipe=native or profile_recipe(),
            include_roots={"selected": str(source)},
            assets=assets,
            limits=limits or CaptureLimits(),
        ),
    )


CODEX_CONFIG = """
model = "gpt-5.6-terra"
model_reasoning_effort = "medium"
approval_policy = "on-request"
sandbox_mode = "workspace-write"
approvals_reviewer = "auto_review"

[plugins."nono@nolabs-ai"]
enabled = true

[plugins."off@nolabs-ai"]
enabled = false

[mcp_servers.jina]
url = "https://example.invalid/mcp"

[mcp_servers.context7]
command = "npx"

[marketplaces.local]
source = "/opt/marketplace"

[projects."/elsewhere"]
trust_level = "trusted"
"""
CODEX_EXCLUDED = (
    "auth.json",
    "sessions/2026/10/16/rollout.jsonl",
    "archived_sessions/rollout.jsonl",
    "memories/note.md",
    "history.jsonl",
    "state_5.sqlite",
    "state_5.sqlite-wal",
    "log/codex-tui.log",
    "cache/models.json",
    "tmp/scratch",
    ".tmp/scratch",
    "shell_snapshots/zsh.sh",
    "generated_images/image.png",
    "plugins/cache/nono/plugin.json",
    "version.json",
)


def live_codex_home(root: Path) -> Path:
    home = root / "codex"
    files = {
        "config.toml": CODEX_CONFIG,
        "AGENTS.md": "Be brief.",
        "skills/review/SKILL.md": "Review carefully.",
        "rules/default.rules": "prefix_rule()",
        "prompts/plan.md": "Plan first.",
        "hooks/stop.sh": "exit 0",
        "hooks.json": '{"hooks": {"Stop": [], "SessionStart": []}}',
    } | dict.fromkeys(CODEX_EXCLUDED, "synthetic")
    for name, content in files.items():
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text(content)
    return home


def codex_manifest(*skills: str) -> LiveConfigManifest:
    return LiveConfigManifest(
        source="/codex",
        entries=("skills",),
        files=len(skills),
        bytes=len(skills),
        tree_sha256="a" * 64,
        settings_sha256=None,
        instructions_sha256=None,
        skills=skills,
        enabled_plugins=(),
        mcp_servers=(),
        hook_events=(),
        agent=AgentKind.CODEX,
    )


@pytest.fixture
def driver_plan(tmp_path: Path):
    from dryheave.profile_models import ExecutableResolution, LaunchPlan

    config = tmp_path / "config"
    config.mkdir()
    return LaunchPlan(
        profile_id="a" * 64,
        agent=AgentKind.CODEX,
        argv=(sys.executable, "-u", "fixture.py"),
        cwd=str(tmp_path),
        executable=ExecutableResolution(
            requested=sys.executable, resolved=sys.executable, expected_version=None
        ),
        config_roots={"config": str(config)},
        generated_environment={"CODEX_HOME": str(config)},
        environment_references=(),
        runtime_files=(),
        generated_files={},
        overlays=(),
        discovery_roots=(),
        issues=(),
        fidelity="captured",
        launchable=True,
    )


def survey_repo(root: Path, name: str = "source"):
    from dryheave.repositories import Git, SnapshotLimits

    repo = root / name
    repo.mkdir()
    git = Git(repo, SnapshotLimits())
    git.environment.update(
        {
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        }
    )
    git.run("init", "--quiet", "--template=", "--initial-branch=main", ".")
    return git


def survey_commit(git, subject: str, files: dict[str, str], body: str = "") -> str:
    for name, content in files.items():
        target = git.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    git.run("add", "-A")
    git.run("commit", "--quiet", "-m", f"{subject}\n\n{body}" if body else subject)
    return git.run("rev-parse", "HEAD").stdout.decode().strip()


def write_starting_log(
    path: Path, starting: str | None, cwd: str, session_id: str, parent: str | None = None
) -> None:
    import json

    payload: dict[str, object] = {"id": session_id, "cwd": cwd, "cli_version": "0.153.4"}
    if starting is not None:
        payload["git"] = {"commit_hash": starting, "branch": "main"}
    if parent is not None:
        payload["parent_thread_id"] = parent
    path.write_text(
        json.dumps({"type": "session_meta", "payload": payload})
        + "\n"
        + json.dumps(
            {"type": "event_msg", "payload": {"type": "user_message", "message": "Fix the parser."}}
        )
        + "\n"
    )


OPENCODE_SCHEMA = """
CREATE TABLE session (
    id text PRIMARY KEY, project_id text NOT NULL, parent_id text, slug text NOT NULL,
    directory text NOT NULL, title text NOT NULL, version text NOT NULL,
    time_created integer NOT NULL, time_updated integer NOT NULL
);
CREATE TABLE message (
    id text PRIMARY KEY, session_id text NOT NULL, time_created integer NOT NULL,
    time_updated integer NOT NULL, data text NOT NULL
);
CREATE TABLE part (
    id text PRIMARY KEY, message_id text NOT NULL, session_id text NOT NULL,
    time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL
);
CREATE TABLE account (
    id text PRIMARY KEY, email text NOT NULL, access_token text NOT NULL
);
"""


def write_opencode_database(path: Path, fixture: Path) -> Path:
    import json
    import sqlite3
    from contextlib import closing

    recorded = json.loads(fixture.read_text())
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript(OPENCODE_SCHEMA)
        connection.execute(
            "INSERT INTO account VALUES ('fixture-account', 'fixture@example.invalid', 'not-a-token')"
        )
        connection.executemany(
            "INSERT INTO session VALUES (?, 'fixture-project', ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    item["id"],
                    item["parent_id"],
                    item["id"],
                    item["directory"],
                    item["title"],
                    item["version"],
                    item["time_created"],
                    item["time_created"],
                )
                for item in recorded["sessions"]
            ],
        )
        for message in recorded["messages"]:
            created = message["time_created"]
            connection.execute(
                "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
                (
                    message["id"],
                    message["session_id"],
                    created,
                    created,
                    json.dumps(message["data"]),
                ),
            )
            connection.executemany(
                "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        part["id"],
                        message["id"],
                        message["session_id"],
                        created,
                        created,
                        json.dumps(part["data"]),
                    )
                    for part in message["parts"]
                ],
            )
    return path


OPENCODE_CURRENT_SCHEMA = (
    OPENCODE_SCHEMA
    + """
CREATE TABLE session_v2 (
    id text PRIMARY KEY, project_id text NOT NULL, parent_id text, slug text NOT NULL,
    directory text NOT NULL, title text, version text NOT NULL,
    time_created integer NOT NULL, time_updated integer NOT NULL
);
CREATE TABLE session_message (
    id text PRIMARY KEY, session_id text NOT NULL, type text NOT NULL, seq integer NOT NULL,
    time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL
);
CREATE TABLE session_part (
    message_id text NOT NULL, session_id text NOT NULL, ordinal integer NOT NULL,
    type text NOT NULL, time_created integer NOT NULL, time_updated integer NOT NULL,
    data text NOT NULL
);
"""
)


def write_opencode_current_database(path: Path, fixture: Path) -> Path:
    import json
    import sqlite3
    from contextlib import closing

    recorded = json.loads(fixture.read_text())

    def sessions(key: str) -> list[tuple[object, ...]]:
        return [
            (
                item["id"],
                item["parent_id"],
                item["id"],
                item["directory"],
                item["title"],
                item["version"],
                item["time_created"],
                item["time_created"],
            )
            for item in recorded[key]
        ]

    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript(OPENCODE_CURRENT_SCHEMA)
        connection.execute(
            "INSERT INTO account VALUES ('fixture-account', 'fixture@example.invalid', 'not-a-token')"
        )
        connection.executemany(
            "INSERT INTO session VALUES (?, 'fixture-project', ?, ?, ?, ?, ?, ?, ?)",
            sessions("legacy_sessions"),
        )
        connection.executemany(
            "INSERT INTO session_v2 VALUES (?, 'fixture-project', ?, ?, ?, ?, ?, ?, ?)",
            sessions("sessions"),
        )
        connection.executemany(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    item["id"],
                    item["session_id"],
                    item["type"],
                    item["seq"],
                    item["time_created"],
                    item["time_created"],
                    json.dumps(item["data"]),
                )
                for item in recorded["messages"]
            ],
        )
    return path


def build_historical_repo(root: Path) -> tuple[Path, str, str, str]:
    from dryheave.repositories import Git, SnapshotLimits

    repo = root / "source"
    repo.mkdir()
    git = Git(repo, SnapshotLimits())
    git.environment.update(
        {
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        }
    )
    git.run("init", "--quiet", "--template=", "--initial-branch=main", ".")
    (repo / "greet.py").write_text('def greet(name):\n    return "Hello " + name\n')
    git.run("add", "greet.py")
    git.run("commit", "--quiet", "-m", "initial")
    (repo / "history.txt").write_text("Historical context\n")
    (repo / ".gitattributes").write_text(
        "history.txt export-ignore\nsubst.txt export-subst\ngreet.py filter=hostile text\n"
    )
    (repo / "subst.txt").write_bytes(b"$Format:%H$\r\n")
    git.run("add", ".")
    git.run("commit", "--quiet", "-m", "starting")
    starting = git.run("rev-parse", "HEAD").stdout.decode().strip()
    (repo / "greet.py").write_text(
        'def greet(name):\n    return "Secret future solution, " + name\n'
    )
    git.run("add", "greet.py")
    git.run("commit", "--quiet", "-m", "secret future solution")
    future = git.run("rev-parse", "HEAD").stdout.decode().strip()
    tree = git.run("rev-parse", "HEAD^{tree}").stdout.decode().strip()
    unreachable = (
        git.run("commit-tree", tree, "-p", starting, input_bytes=b"Unreachable solution\n")
        .stdout.decode()
        .strip()
    )
    return repo, starting, future, unreachable


def write_case(root: Path, case, source, files=None) -> Path:
    from dryheave.case_file import write_case_folder

    write_case_folder(root, case, source)
    for name, content in (files or {}).items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return root


def case_folder(store, case_id, root: Path, *, case=None, files=None, remove=()) -> Path:
    from dryheave.cases import load_frozen_case

    frozen = load_frozen_case(store, case_id)
    blobs = store.read_blobs(case_id) | (files or {})
    kept = {name: content for name, content in blobs.items() if name not in remove}
    return write_case(root, case or frozen.case, frozen.source, kept)


JUDGE = """
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
request = json.load(sys.stdin)
count = len(list(root.glob("request-*.json")))
(root / f"request-{count}.json").write_text(json.dumps(request))
verdicts = json.loads((root / "verdicts.json").read_text())[count]
print(json.dumps({"judgments": [
    {"criterion_id": key, "verdict": verdict, "observation": "Seen.", "evidence": "greet.py:2"}
    for key, verdict in verdicts.items()
]}))
"""


def fake_judge(tmp_path: Path, *sides):
    from dryheave.role_models import RoleRecipe

    root = tmp_path / "judge"
    root.mkdir()
    (root / "verdicts.json").write_text(json.dumps(list(sides)))
    script = tmp_path / "judge.py"
    script.write_text(JUDGE)
    recipe = RoleRecipe(
        kind="json-command",
        isolation="trusted-native",
        command=CommandSpec(argv=(sys.executable, str(script), str(root))),
    )
    return recipe, root


def put_case(store, frozen, files) -> str:
    from dryheave.cases import FrozenCase, case_references
    from dryheave.models import ObjectKind

    frozen = FrozenCase.model_validate_json(
        frozen.model_copy(update={"files": tuple(sorted(files))}).model_dump_json()
    )
    return store.put(ObjectKind.CASE, frozen, files=files, references=case_references(frozen))


def build_case(*phases, opening_prompt="Fix the greeting.", **sections):
    from dryheave.case_file import CaseFile

    return CaseFile.model_validate_json(
        json.dumps(
            {
                "title": "Greeting",
                "voice": "user",
                "start": {"starting_commit": "0" * 40, "opening_prompt": opening_prompt},
                "phase": list(phases),
                **sections,
            }
        )
    )


PHASED_CASE = {
    "fix": {
        "name": "fix",
        "criterion": [
            {
                "id": "comma",
                "must": True,
                "user_knows": "Use a comma after Hello.",
                "pass_if": "greet returns Hello, NAME.",
            }
        ],
        "follow_up": [{"prompt": "Review your work."}],
    },
    "polish": {
        "name": "polish",
        "criterion": [
            {
                "id": "tests",
                "must": True,
                "user_knows": "Add a test.",
                "pass_if": "A test covers greet.",
            }
        ],
    },
}


def phased_case(**sections):
    return build_case(PHASED_CASE["fix"], PHASED_CASE["polish"], **sections)


def put_changed(store, case_id, update, files=None) -> str:
    from dryheave.cases import load_frozen_case

    frozen = load_frozen_case(store, case_id)
    blobs = store.read_blobs(case_id) | (files or {})
    return put_case(store, frozen.model_copy(update={"case": update(frozen.case)}), blobs)


def add_criteria(case, phase, *criteria):
    from dryheave.case_file import Criterion

    built = tuple(
        item if isinstance(item, Criterion) else Criterion.model_validate_json(json.dumps(item))
        for item in criteria
    )
    return case.model_copy(
        update={
            "phase": tuple(
                item.model_copy(update={"criterion": (*item.criterion, *built)})
                if item.name == phase
                else item
                for item in case.phase
            )
        }
    )


def with_phases(case, *phases):
    from dryheave.case_file import Phase

    return case.model_copy(
        update={
            "phase": tuple(
                item if isinstance(item, Phase) else Phase.model_validate_json(json.dumps(item))
                for item in phases
            )
        }
    )


def with_follow_ups(case, phase, *prompts):
    from dryheave.case_file import FollowUp

    return case.model_copy(
        update={
            "phase": tuple(
                item.model_copy(
                    update={
                        "follow_up": tuple(
                            entry
                            if isinstance(entry, FollowUp)
                            else FollowUp.model_validate_json(json.dumps(entry))
                            for entry in prompts
                        )
                    }
                )
                if item.name == phase
                else item
                for item in case.phase
            )
        }
    )


def with_section(case, section, **changes):
    return case.model_copy(update={section: getattr(case, section).model_copy(update=changes)})


def with_rubrics(store, case_id, rubrics, update=lambda case: case, **sections):
    from dryheave.case_file import AfterRunCriterion

    files = {f"graders/{key}.md": text.encode() for key, text in rubrics.items()}

    def changed(case):
        case = update(case)
        declared = tuple(
            AfterRunCriterion(id=key, rubric_file=f"graders/{key}.md") for key in rubrics
        )
        return with_section(
            case,
            "after_the_run",
            criterion=(*case.after_the_run.criterion, *declared),
            **sections,
        )

    return put_changed(store, case_id, changed, files)


def citing_nothing(draft):
    script = tuple(
        step.model_copy(update={"decision": step.decision.model_copy(update={"criterion_ids": ()})})
        for step in draft.simulated_user.script
    )
    return draft.model_copy(
        update={"simulated_user": draft.simulated_user.model_copy(update={"script": script})}
    )


def replace_criteria(case, phase, *criteria):
    return case.model_copy(
        update={
            "phase": tuple(
                item.model_copy(update={"criterion": criteria}) if item.name == phase else item
                for item in case.phase
            )
        }
    )


VERIFIER_SCRIPT = 'print("PRIVATE_VERIFIER_SENTINEL")\n'


def build_benchmark(store, historical_repo, root: Path) -> BenchSpec:
    from dryheave.bench_models import FixtureTurn, VariantSpec
    from dryheave.case_file import Criterion, Phase, Verifier
    from dryheave.cases import check_case_folder, draft_case, put_frozen_case
    from dryheave.logs.service import import_session
    from dryheave.repositories import capture_repository
    from dryheave.role_models import RoleRecipe, ScriptStep, SimulatedUserDecision
    from dryheave.voices import Voice, freeze_voice

    source, starting, _, _ = historical_repo
    repository = capture_repository(store, source, starting)
    session = import_session(store, FIXTURES / "codex-recorded.jsonl", AgentKind.CODEX)
    voice = freeze_voice(
        store,
        Voice(
            name="user",
            instructions="Give concise factual replies.",
            disclosure_policy="Share what the user knows only when asked.",
            unknown_answer_policy="Say when the user does not know.",
            reviewed_agent_safe=True,
            safety_review="Synthetic test voice.",
        ),
        replace_alias=False,
    )
    draft = draft_case(store, session, repository_id=repository, voice=voice)
    verifier = Verifier.model_validate(
        {
            "script": "graders/hidden.py",
            "run": (sys.executable, "{script}"),
            "pass_marker": "PRIVATE_VERIFIER_SENTINEL",
        }
    )
    case = draft.case.model_copy(
        update={
            "start": draft.case.start.model_copy(
                update={"opening_prompt": "Fix the greeting; ask me which punctuation."}
            ),
            "phase": (
                Phase(
                    name="fix",
                    criterion=(
                        Criterion(
                            id="punctuation",
                            must=True,
                            user_knows="Use a comma after Hello.",
                            verifier=verifier,
                        ),
                    ),
                ),
            ),
        }
    )
    folder = write_case(
        root / "cases" / "task",
        case,
        draft.source.model_copy(update={"written_by_hand": ("punctuation",)}),
        {"graders/hidden.py": VERIFIER_SCRIPT},
    )
    case_id = put_frozen_case(store, *check_case_folder(store, folder, {}))
    profile = capture_profile(store, CaptureSpec(recipe=profile_recipe()))
    store.set_alias("task", case_id)
    store.set_alias("agent", profile)
    return BenchSpec(
        name="Greeting",
        cases=("task",),
        variants=(VariantSpec(name="base", profile="agent"),),
        simulated_user=RoleRecipe(
            script=(
                ScriptStep(
                    assistant="Which punctuation?",
                    decision=SimulatedUserDecision(
                        action="reply",
                        text="Use a comma after Hello.",
                        criterion_ids=("punctuation",),
                        reason="The approved punctuation criterion answers the question.",
                    ),
                ),
                ScriptStep(
                    assistant="Done.",
                    decision=SimulatedUserDecision(
                        action="stop", reason="The agent reported its implementation."
                    ),
                ),
            )
        ),
        fixture=(
            FixtureTurn(
                prompt="Fix the greeting; ask me which punctuation.", assistant="Which punctuation?"
            ),
            FixtureTurn(
                prompt="Use a comma after Hello.",
                assistant="Done.",
                files={
                    "greet.py": 'def greet(name):\n    return "Hello, " + name\n',
                    "added.txt": "new task file\n",
                },
            ),
        ),
    )


GRADED_VERIFIER = (
    b"import runpy\n"
    b'greet = runpy.run_path("greet.py")["greet"]\n'
    b"try:\n"
    b'    assert greet("Niels") == "Hello, Niels"\n'
    b'    assert greet("") == "Hello, "\n'
    b"except AssertionError:\n"
    b'    print("GREETING_ASSERTION_FAILED", flush=True)\n'
    b"    raise SystemExit(1)\n"
    b'print("PRIVATE_VERIFIER_SENTINEL", flush=True)\n'
)
SOLUTION_PATCH = (
    b"diff --git a/greet.py b/greet.py\n"
    b"--- a/greet.py\n"
    b"+++ b/greet.py\n"
    b"@@ -1,2 +1,2 @@\n"
    b" def greet(name):\n"
    b'-    return "Hello " + name\n'
    b'+    return "Hello, " + name\n'
)


def build_graded_benchmark(store, benchmark) -> BenchSpec:
    from dryheave.cases import load_frozen_case

    case_id = store.resolve(benchmark.cases[0])
    case = load_frozen_case(store, case_id)
    files = store.read_blobs(case_id) | {
        "graders/hidden.py": GRADED_VERIFIER,
        "solution.patch": SOLUTION_PATCH,
    }
    phase = case.case.phase[0]
    criterion = phase.criterion[0]
    verifier = criterion.verifier.model_copy(update={"fail_marker": "GREETING_ASSERTION_FAILED"})
    changed = case.model_copy(
        update={
            "case": case.case.model_copy(
                update={
                    "phase": (
                        phase.model_copy(
                            update={
                                "criterion": (criterion.model_copy(update={"verifier": verifier}),)
                            }
                        ),
                    )
                }
            )
        }
    )
    return benchmark.model_copy(update={"cases": (put_case(store, changed, files),)})


HOSTILE = (
    "<script>alert(1)</script><img src=x onerror=alert(1)> javascript:alert(1) </script><!-- \"&'`"
)


FIRST_SHOT = RunOptions(mode="offline-fixture", budget=RunBudget(max_done_checks=0))


def baseline_run(store, spec, case_id, *, variant="baseline", options=FIRST_SHOT) -> str:
    from dryheave.bench_models import VariantSpec
    from dryheave.benches import create_bench
    from dryheave.grading import grade_run
    from dryheave.runner import run_bench

    renamed = spec.model_copy(
        update={"variants": (VariantSpec(name=variant, profile=spec.variants[0].profile),)}
    )
    options = options.model_copy(update={"baseline_of": case_id})
    summary = run_bench(store, create_bench(store, renamed), options=options, host=HOST)
    grade_run(store, summary.run_id)
    return summary.run_id


def build_graded_run(store, graded_benchmark) -> RunSummary:
    from dryheave.benches import create_bench
    from dryheave.grading import grade_run
    from dryheave.runner import run_bench

    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=FIRST_SHOT,
        host=HOST,
    )
    grade_run(store, summary.run_id)
    return summary


def build_hostile_run(store, graded_benchmark) -> tuple[str, str]:
    from dryheave.benches import create_bench
    from dryheave.grading import grade_run
    from dryheave.runner import run_bench

    case_id = store.resolve(graded_benchmark.cases[0])
    files = {}
    files["graders/hidden.py"] = (
        b"import runpy\nimport sys\n"
        b'greet = runpy.run_path("greet.py")["greet"]\n'
        b'assert greet("Niels") == "Hello, Niels"\n'
        + f"sys.stdout.buffer.write({HOSTILE!r}.encode())\n".encode()
        + b'sys.stdout.buffer.write(b"\\xed\\xa0\\x80")\n'
        b'sys.stdout.buffer.write(b"PRIVATE_VERIFIER_SENTINEL\\n")\n'
    )
    changed = put_changed(
        store,
        case_id,
        lambda case: with_section(case, "start", opening_prompt=HOSTILE),
        files,
    )
    script = graded_benchmark.simulated_user.script
    draft = graded_benchmark.model_copy(
        update={
            "cases": (changed,),
            "simulated_user": graded_benchmark.simulated_user.model_copy(
                update={"script": (script[0].model_copy(update={"assistant": HOSTILE}), script[1])}
            ),
            "fixture": (
                graded_benchmark.fixture[0].model_copy(
                    update={"prompt": HOSTILE, "assistant": HOSTILE}
                ),
                graded_benchmark.fixture[1].model_copy(
                    update={
                        "files": {**graded_benchmark.fixture[1].files, "added.txt": HOSTILE + "\n"}
                    }
                ),
            ),
        }
    )
    summary = run_bench(
        store,
        create_bench(store, draft),
        options=FIRST_SHOT,
        host=HOST,
    )
    grade_run(store, summary.run_id)
    return summary.run_id, summary.attempts[0].attempt_id


GRADED_CASE = "graded"


def build_red_green(store, graded_benchmark) -> str:
    from dryheave.red_green import run_red_green

    folder = case_folder(
        store, graded_benchmark.cases[0], store.root.parent / "red-green-cases" / GRADED_CASE
    )
    return run_red_green(store, folder, {}, inherited={})


FINAL_JUDGE = """
import json, pathlib, sys
root = pathlib.Path(ROOT)
request = json.load(sys.stdin)
if not request["criteria"] or "rubric" in request["criteria"][0]:
    print((root / "response.json").read_text())
    raise SystemExit(0)
count = len(list(root.glob("criterion-request-*.json")))
(root / f"criterion-request-{count}.json").write_text(json.dumps(request))
verdicts = root / "criterion-verdicts.json"
answers = json.loads(verdicts.read_text()) if verdicts.exists() else [{}]
answer = answers[min(count, len(answers) - 1)]
judgments = [
    {
        "criterion_id": item["criterion_id"],
        "verdict": answer.get(item["criterion_id"], "met"),
        "observation": "The greeting reads as asked.",
        "evidence": "greet.py:2",
    }
    for item in request["criteria"]
    if answer.get(item["criterion_id"]) != "missing"
]
print(json.dumps({"judgments": judgments, "other_problems": answer.get("other_problems", [])}))
"""


def judged_case_benchmark(store, graded_benchmark, tmp_path):
    import json as jsonlib

    from dryheave.bench_models import ScoringConfig
    from dryheave.case_file import AfterRunCriterion, Metric
    from dryheave.models import CommandSpec
    from dryheave.role_models import RoleRecipe

    case_id = graded_benchmark.cases[0]
    measure = (
        b"import json, os\n"
        b"from pathlib import Path\n"
        b'Path(os.environ["DRYHEAVE_METRICS_OUTPUT"]).write_text(json.dumps(\n'
        b'    {"metrics": [{"metric_id": "changed_lines", "label": "Changed lines", "value": 1}]}\n'
        b"))\n"
    )
    files = {
        "graders/measure.py": measure,
        "graders/quality.md": b"The greeting keeps its public interface.",
    }

    def judged(case):
        return with_section(
            case,
            "after_the_run",
            criterion=(
                *case.after_the_run.criterion,
                AfterRunCriterion(id="quality", rubric_file="graders/quality.md"),
            ),
            metric=(
                Metric(
                    id="greeting-metrics",
                    measures="Measure how the final greeting differs from the baseline.",
                    script="graders/measure.py",
                    run=(sys.executable, "{script}"),
                ),
            ),
            skip_defaults=("test-quality",),
        )

    changed_id = put_changed(store, case_id, judged, files)
    script = tmp_path / "judge.py"
    script.write_text(FINAL_JUDGE.replace("ROOT", repr(str(tmp_path))))
    (tmp_path / "response.json").write_text(
        jsonlib.dumps(
            {
                "judgments": [
                    {
                        "criterion_id": "quality",
                        "outcome": "pass",
                        "rationale": "Judged quality.",
                    },
                    {
                        "criterion_id": "code-quality",
                        "outcome": "pass",
                        "rationale": "Judged code quality.",
                    },
                    {
                        "criterion_id": "codebase-consistency",
                        "outcome": "pass",
                        "rationale": "Judged consistency.",
                    },
                ],
            }
        )
    )
    scoring = ScoringConfig(
        judge=RoleRecipe(
            kind="json-command",
            isolation="trusted-native",
            command=CommandSpec(argv=(sys.executable, str(script))),
        )
    )
    benchmark = graded_benchmark.model_copy(update={"cases": (changed_id,), "scoring": scoring})
    return benchmark, changed_id


DONE_CHECK_JUDGE = """
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
request = json.load(sys.stdin)
count = len(list(root.glob("request-*.json")))
(root / f"request-{count}.json").write_text(json.dumps(request))
outcomes = json.loads((root / "outcomes.json").read_text())
outcome = outcomes[min(count, len(outcomes) - 1)]
if outcome == "broken":
    print("not json")
    raise SystemExit(0)
def judged(key):
    value = outcome.get(key, "pass") if isinstance(outcome, dict) else outcome
    verdict = {"pass": "met", "fail": "unmet"}.get(value, value)
    observation = "The greeting reads oddly when used." if verdict == "unmet" else "Reads well."
    return {
        "criterion_id": key,
        "verdict": verdict,
        "observation": observation,
        "evidence": "greet.py:2",
    }
print(json.dumps({
    "judgments": [judged(item["criterion_id"]) for item in request["criteria"]],
    "usage": {"output": 7, "provenance": "fixture"},
}))
"""
INTERFACE_CRITERION = {
    "id": "interface",
    "must": True,
    "user_knows": "Keep greet's public interface.",
    "pass_if": "greet still takes exactly one name argument and returns a string.",
}


def done_check_benchmark(  # noqa: PLR0913
    store, graded_benchmark, tmp_path, *, outcomes=("pass",), follow_ups=(), criteria=(), phases=()
):
    import json as jsonlib

    from dryheave.models import CommandSpec
    from dryheave.role_models import RoleRecipe

    benchmark, case_id = judged_case_benchmark(store, graded_benchmark, tmp_path)

    def extended(case):
        case = add_criteria(case, "fix", INTERFACE_CRITERION)
        if phases:
            case = with_phases(case, *case.phase, *phases)
        for phase, criterion in criteria:
            case = add_criteria(case, phase, criterion)
        for phase, prompts in follow_ups:
            case = with_follow_ups(case, phase, *prompts)
        return case

    case_id = put_changed(store, case_id, extended)
    root = tmp_path / "done_check_judge"
    root.mkdir()
    (root / "outcomes.json").write_text(jsonlib.dumps(list(outcomes)))
    script = tmp_path / "done_check_judge.py"
    script.write_text(DONE_CHECK_JUDGE)
    done_check_judge = RoleRecipe(
        kind="json-command",
        isolation="trusted-native",
        command=CommandSpec(argv=(sys.executable, str(script), str(root))),
    )
    return benchmark.model_copy(
        update={
            "cases": (case_id,),
            "scoring": benchmark.scoring.model_copy(update={"done_check_judge": done_check_judge}),
        }
    ), root


FIXED_GREETING = 'def greet(name):\n    return "Hello, " + name\n'
FIX_REPLY = "When I greet someone there is no comma after Hello."


def broken_then_fixed(benchmark, *, max_calls=4):
    from dryheave.bench_models import FixtureTurn
    from dryheave.role_models import RoleBudget, ScriptStep, SimulatedUserDecision

    broken = benchmark.fixture[1].model_copy(update={"files": {"added.txt": "new task file\n"}})
    return benchmark.model_copy(
        update={
            "fixture": (
                benchmark.fixture[0],
                broken,
                FixtureTurn(
                    prompt=FIX_REPLY, assistant="Fixed.", files={"greet.py": FIXED_GREETING}
                ),
            ),
            "simulated_user": benchmark.simulated_user.model_copy(
                update={
                    "budget": RoleBudget(max_calls=max_calls),
                    "script": (
                        *benchmark.simulated_user.script,
                        ScriptStep(
                            match="contains",
                            assistant="Done.",
                            decision=SimulatedUserDecision(
                                action="reply",
                                text=FIX_REPLY,
                                criterion_ids=("interface",),
                                reason="Using the greeting shows the comma is missing.",
                            ),
                        ),
                        ScriptStep(
                            assistant="Fixed.",
                            decision=SimulatedUserDecision(
                                action="stop", reason="The greeting now works."
                            ),
                        ),
                    ),
                },
            ),
        }
    )


DIALOG_RULE = "\u2500" * 60


@dataclass(frozen=True)
class AskedQuestion:
    header: str
    question: str
    options: tuple[tuple[str, str], ...]
    multi: bool = False
    previews: tuple[str, ...] = ()


class ClaudeQuestionUI:
    def __init__(
        self,
        questions: tuple[AskedQuestion, ...],
        *,
        numbered: bool = True,
        wrap_width: int | None = None,
    ) -> None:
        self.questions, self.numbered, self.wrap_width = questions, numbered, wrap_width
        self.index = self.focus = 0
        self.checked: list[set[str]] = [set() for _ in questions]
        self.typed = ["" for _ in questions]
        self.answers: dict[int, str] = {}
        self.result: str | None = None

    @property
    def open(self) -> bool:
        return self.result is None

    @property
    def reviewing(self) -> bool:
        return self.index == len(self.questions)

    def press(self, key: str) -> None:
        if not self.open:
            return
        if self.reviewing:
            if key in {"Up", "Down"}:
                self.focus = 1 if key == "Down" else 0
            elif key == "Enter":
                self.result = "submitted" if self.focus == 0 else "cancelled"
            return
        question = self.questions[self.index]
        count = len(question.options)
        last = count + (0 if question.previews else 2 if question.multi else 1)
        if key in {"Up", "Down"}:
            self.focus = max(0, min(last, self.focus + (1 if key == "Down" else -1)))
        elif key in {"Space", "Enter"} and self.focus < count and question.multi:
            label = question.options[self.focus][0]
            self.checked[self.index] ^= {label}
        elif key == "Enter" and question.multi and self.focus == count + 1:
            chosen = [label for label, _ in question.options if label in self.checked[self.index]]
            self._answer(", ".join([*chosen, *filter(None, [self.typed[self.index]])]))
        elif key == "Enter" and not question.multi and self.focus < count:
            self._answer(question.options[self.focus][0])
        elif (
            key == "Enter" and not question.multi and self.focus == count and self.typed[self.index]
        ):
            self._answer(self.typed[self.index])

    def type(self, text: str) -> None:
        if (
            self.open
            and not self.reviewing
            and self.focus == len(self.questions[self.index].options)
        ):
            self.typed[self.index] += text

    def _answer(self, value: str) -> None:
        self.answers[self.index] = value
        if len(self.questions) == 1 and not self.questions[0].multi:
            self.result = "submitted"
            return
        self.index += 1
        self.focus = 0

    def tabs(self) -> str:
        if len(self.questions) == 1 and not self.questions[0].multi:
            return f"\u2610 {self.questions[0].header}"
        marks = "  ".join(
            f"{'\u2612' if index in self.answers else '\u2610'} {question.header}"
            for index, question in enumerate(self.questions)
        )
        return f"\u2190 {marks}  \u2714 Submit \u2192"

    def marker(self, index: int) -> str:
        return "\u276f" if self.focus == index else " "

    def render(self) -> str:
        lines = [DIALOG_RULE, self.tabs(), ""]
        if self.reviewing:
            lines += ["Review your answers", ""]
            for index, question in enumerate(self.questions):
                lines += [f" \u25cf {question.question}", f"   \u2192 {self.answers[index]}"]
            lines += ["", "Ready to submit your answers?", ""]
            lines += [f"{self.marker(0)} 1. Submit answers", f"{self.marker(1)} 2. Cancel"]
            return "\n".join(" " + line if line else "" for line in lines)
        question = self.questions[self.index]
        lines += [question.question, ""]
        if question.previews:
            return self._preview_render(lines, question)
        for index, (label, description) in enumerate(question.options):
            number = f"{index + 1}. " if self.numbered else ""
            box = (
                f"[{'\u2714' if label in self.checked[self.index] else ' '}] "
                if question.multi
                else ""
            )
            indent = 2 + len(number) + len(box) if self.numbered else 4 + len(box)
            lines += [f"{self.marker(index)} {number}{box}{label}", " " * indent + description]
        count = len(question.options)
        typed = self.typed[self.index]
        placeholder = "Type something" if question.multi else "Type something."
        box = f"[{'\u2714' if typed else ' '}] " if question.multi else ""
        number = f"{count + 1}. " if self.numbered else ""
        content = typed or placeholder
        first, *rest = (
            textwrap.wrap(content, self.wrap_width) or [""] if self.wrap_width else [content]
        )
        lines.append(f"{self.marker(count)} {number}{box}{first}")
        indent = 2 + len(number) + len(box) if self.numbered else 4 + len(box)
        lines += [" " * indent + line for line in rest]
        if question.multi:
            label = "Submit" if self.index == len(self.questions) - 1 else "Next"
            lines.append(f"{self.marker(count + 1)}    {label}")
        chat = count + (2 if question.multi else 1)
        lines += [
            DIALOG_RULE,
            f"{self.marker(chat)} {count + 2}. Chat about this",
            "",
            "Enter to select \u00b7 \u2191/\u2193 to navigate \u00b7 Esc to cancel",
        ]
        return "\n".join(" " + line if line else "" for line in lines)

    def _preview_render(self, lines: list[str], question: AskedQuestion) -> str:
        left = []
        for index, (label, _) in enumerate(question.options):
            tick = " \u2714" if self.answers.get(self.index) == label else ""
            first, *rest = textwrap.wrap(label + tick, 25)
            left += [
                f"{self.marker(index)} {index + 1}. {first}",
                *("     " + line for line in rest),
            ]
        content = question.previews[self.focus] if self.focus < len(question.options) else ""
        body = content.splitlines() or ["No preview available"]
        width = max(map(len, body)) + 4
        pane = [
            "\u250c" + "\u2500" * (width - 2) + "\u2510",
            *(f"\u2502 {line.ljust(width - 4)} \u2502" for line in body),
            "\u2514" + "\u2500" * (width - 2) + "\u2518",
            "",
            "Notes: press n to add notes",
        ]
        left += [""] * (len(pane) - len(left))
        pane += [""] * (len(left) - len(pane))
        lines += [(row.ljust(34) + side).rstrip() for row, side in zip(left, pane, strict=True)]
        lines += [
            "",
            DIALOG_RULE,
            f"{self.marker(len(question.options))} Chat about this",
            "",
            "Enter to select \u00b7 \u2191/\u2193 to navigate \u00b7 n to add notes \u00b7 Esc to cancel",
        ]
        return "\n".join(" " + line if line else "" for line in lines)


FIX_SCOPE = Path(__file__).parent.joinpath("fixtures/claude-2.1.296-fix-scope.txt").read_text()
QUESTION_MENU = Path(__file__).parent.joinpath("fixtures/claude-2.1.355-question.txt").read_text()
NAME_MENU = (
    Path(__file__).parent.joinpath("fixtures/claude-2.1.355-question-text-row.txt").read_text()
)
SELECT_FOOTER = "enter to select \u00b7 esc"
SUBMIT_FOOTER = "enter to submit \u00b7 ctrl+g to edit in Vim \u00b7 esc"
UNPARSED_MENU = QUESTION_MENU.replace(
    "Ask \u00b7 Punctuation", "Ask \u00b7 Punctuation \u00b7 Tone"
)
CHANNEL = (
    " Which release channel?\n\n"
    "\u276f 1. Stable\n  2. Beta\n  3. Nightly\n  4. Type something.\n\n  5. Chat about this\n\n"
    "Enter to select \u00b7 \u2191/\u2193 to navigate \u00b7 Esc to cancel\n"
)
EDIT_PERMISSION = (
    ' Edit file\n greet.py\n\n  1 def greet(name):\n  2 -    return "Hello " + name\n'
    '  2 +    return "Hello, " + name\n\n'
    "Do you want to make this edit to greet.py?\n"
    "\u276f 1. Yes\n"
    "  2. Yes, allow all edits during this session (shift+tab)\n"
    "  3. No, and tell Claude what to do differently (esc)\n"
)
SCREEN_OPTION = re.compile(
    r"(?P<indent>(?:  )?)(?P<marker>[\u276f ]) (?P<number>\d+)\. (?P<label>.+)"
)
TEXT_ROWS = {"Type something.", "Type something else"}


class ScreenUI:
    def __init__(self, template: str) -> None:
        self.lines = template.rstrip("\n").split("\n")
        matches = [(index, SCREEN_OPTION.fullmatch(line)) for index, line in enumerate(self.lines)]
        self.rows = [index for index, match in matches if match]
        self.labels = [match["label"] for _, match in matches if match]
        self.indents = [match["indent"] for _, match in matches if match]
        self.focus = 0
        self.typed = ""
        self.answer: str | None = None

    @property
    def open(self) -> bool:
        return self.answer is None

    def press(self, key: str) -> None:
        if not self.open:
            return
        if key in {"Up", "Down"}:
            self.focus = max(0, min(len(self.rows) - 1, self.focus + (1 if key == "Down" else -1)))
        elif key.isdigit() and int(key) <= len(self.rows):
            self.focus = int(key) - 1
            self.press("Enter")
        elif key == "Enter":
            label = self.labels[self.focus]
            if label in TEXT_ROWS:
                self.answer = self.typed or None
            else:
                self.answer = label

    def type(self, text: str) -> None:
        if self.open and self.labels[self.focus] in TEXT_ROWS:
            self.typed += text

    def render(self) -> str:
        lines = list(self.lines)
        for position, index in enumerate(self.rows):
            label = self.labels[position]
            shown = self.typed if label in TEXT_ROWS and self.typed else label
            marker = "\u276f" if position == self.focus else " "
            row = f"{self.indents[position]}{marker} {position + 1}. "
            lines[index] = textwrap.fill(
                shown, 100, initial_indent=row, subsequent_indent=" " * len(row)
            )
        return "\n".join(lines)

    def screen(self) -> Screen:
        return Screen(text=self.render(), exited=None, cursor={"x": 0, "y": 0})


class MenuUI(ScreenUI):
    def __init__(self, template: str, submit_footer: str = SUBMIT_FOOTER) -> None:
        super().__init__(template)
        self.submit_footer = submit_footer

    def render(self) -> str:
        text = super().render()
        typing = self.labels[self.focus] in TEXT_ROWS
        return text.replace(SELECT_FOOTER, self.submit_footer) if typing else text


MENU_KEYS = "\u2191/\u2193 to navigate \u00b7 enter to confirm \u00b7 esc to cancel"
UNSEEN_REVIEW = f"  Everything answered\n  \u276f Send\n    Back\n\n  {MENU_KEYS}"


RECORDED_REVIEW = (
    "\n  \u276f 1. Submit answers\n    2. Cancel\n\n  \u2191/\u2193 to navigate"
    " \u00b7 \u2190/\u2192 to switch \u00b7 enter to select \u00b7 esc to cancel"
)


@dataclass(frozen=True)
class MenuQuestion:
    tab: str
    question: str
    options: tuple[str, ...]
    multi: bool = False


class TabbedMenuUI:
    def __init__(
        self, questions: tuple[MenuQuestion, ...], *, last: str | None = None, ticks: bool = True
    ) -> None:
        self.questions, self.last, self.ticks = questions, last, ticks
        self.index = self.focus = 0
        self.typed = ""
        self.ticked: set[int] = set()
        self.answers: list[str] = []
        self.answer: str | None = None

    @property
    def open(self) -> bool:
        return self.answer is None

    @property
    def text_row(self) -> int:
        return len(self.questions[self.index].options)

    def press(self, key: str) -> None:
        if self.index == len(self.questions):
            if key == "Enter":
                self.answer = "submitted"
            self.focus = {"Up": 0, "Down": 1}.get(key, self.focus)
            return
        question = self.questions[self.index]
        if key in {"Up", "Down"}:
            last = self.text_row + question.multi
            self.focus = max(0, min(last, self.focus + (1 if key == "Down" else -1)))
        elif question.multi and self.focus <= self.text_row:
            if key == "Enter" or (key == "Space" and self.focus < self.text_row):
                self.ticked ^= {self.focus}
        elif key == "Enter":
            chosen = sorted(self.ticked) if question.multi else [self.focus]
            self.answers.append(", ".join([*question.options, self.typed][row] for row in chosen))
            self.index, self.focus, self.typed, self.ticked = self.index + 1, 0, "", set()
            if self.index == len(self.questions) and self.last is None:
                self.answer = "submitted"

    def type(self, text: str) -> None:
        if self.focus == self.text_row:
            self.typed += text
            if self.questions[self.index].multi and self.ticks:
                self.ticked.add(self.focus)

    def title(self) -> str:
        tabs = [
            question.tab
            + (" \u2714" if index < self.index or (index == self.index and self.ticked) else "")
            for index, question in enumerate(self.questions)
        ]
        return "  Ask  " + "   ".join([*tabs, "Submit"])

    def render(self) -> str:
        head = ["\u2500" * 120, self.title(), ""]
        if self.index == len(self.questions):
            last = self.last or ""
            if last == RECORDED_REVIEW:
                last = "\n".join(
                    [
                        *(
                            f"  {item.tab}:  {given}"
                            for item, given in zip(self.questions, self.answers, strict=True)
                        ),
                        RECORDED_REVIEW,
                    ]
                )
            if self.focus:
                last = last.replace("\u276f Send\n    Back", "  Send\n  \u276f Back")
            return "\n".join([*head, last])
        question = self.questions[self.index]
        rows = []
        for row, label in enumerate([*question.options, self.typed or "Type something else"]):
            marker = "\u276f" if row == self.focus else " "
            box = f"[{'\u2714' if row in self.ticked else ' '}] " if question.multi else ""
            rows.append(f"  {marker} {row + 1}. {box}{label}")
            if row < self.text_row:
                rows.append(" " * (11 if question.multi else 7) + f"About {label}")
        if question.multi:
            rows.append(f"  {'\u276f' if self.focus > self.text_row else ' '}    Next")
        return "\n".join([*head, f"  {question.question}", *rows, "", self.footer()])

    def footer(self) -> str:
        multi = self.questions[self.index].multi
        switch = "\u2190/\u2192 to switch \u00b7 "
        editor = " \u00b7 ctrl+g to edit in Vim"
        if self.focus < self.text_row:
            keys = switch + ("space to toggle" if multi else "enter to select")
        elif self.focus == self.text_row:
            keys = ("enter to confirm" if multi else "enter to submit") + editor
        else:
            keys = "enter to confirm"
        return f"  \u2191/\u2193 to navigate \u00b7 {keys} \u00b7 esc to cancel"

    def screen(self) -> Screen:
        return Screen(text=self.render(), exited=None, cursor={"x": 0, "y": 0})


class SingleBoxesUI(TabbedMenuUI):
    def title(self) -> str:
        if self.index == len(self.questions):
            return super().title()
        return f"  Ask \u00b7 {self.questions[self.index].tab}"

    def press(self, key: str) -> None:
        if self.index == 0 and key == "Space" and self.focus == self.text_row and not self.typed:
            self.ticked ^= {self.focus}
        else:
            super().press(key)

    def render(self) -> str:
        text = super().render()
        if self.index < len(self.questions):
            text = text.replace("    Next\n", "    Submit\n")
            if self.text_row in self.ticked and not self.typed:
                text = text.replace("[\u2714] Type something else", "[\u2714]")
        return text

    def footer(self) -> str:
        return super().footer().replace("\u2190/\u2192 to switch \u00b7 ", "")


@dataclass(frozen=True)
class Baseline:
    source: Path
    commits: tuple[str, str, str]
    stores: dict[str, Path]
    benchmark: BenchSpec
    graded_benchmark: BenchSpec
    graded_run: RunSummary
    red_green_checked: str
    hostile_run: tuple[str, str]


STAGES = ("benchmark", "graded_benchmark", "graded_run", "red_green_checked", "hostile_run")
DERIVED = ("graded_run", "red_green_checked", "hostile_run")


def requested_stage(request) -> str | None:
    names = set(request.fixturenames)
    stages = [stage for stage in STAGES if stage in names]
    if len([stage for stage in stages if stage in DERIVED]) > 1:
        raise RuntimeError("A test cannot share one baseline store with two prebuilt artefacts.")
    return stages[-1] if stages else None


def rebuilds_repository(request) -> bool:
    return "historical_repo" in request.fixturenames


@pytest.fixture(scope="session")
def baseline(tmp_path_factory) -> Baseline:
    root = tmp_path_factory.mktemp("baseline")
    repo_root = root / "repo"
    repo_root.mkdir()
    source, first, future, unreachable = build_historical_repo(repo_root)
    stores: dict[str, Path] = {}

    benchmark_root = root / "benchmark"
    shutil.copytree(repo_root, benchmark_root)
    benchmark_store = ObjectStore(benchmark_root / "store")
    benchmark = build_benchmark(
        benchmark_store,
        (benchmark_root / "source", first, future, unreachable),
        benchmark_root,
    )
    stores["benchmark"] = benchmark_store.root

    graded_root = root / "graded"
    shutil.copytree(benchmark_root, graded_root)
    graded = build_graded_benchmark(ObjectStore(graded_root / "store"), benchmark)
    stores["graded_benchmark"] = graded_root / "store"

    graded_run_root = root / "graded-run"
    shutil.copytree(graded_root, graded_run_root)
    graded_run = build_graded_run(ObjectStore(graded_run_root / "store"), graded)
    stores["graded_run"] = graded_run_root / "store"

    red_green_root = root / "red-green"
    shutil.copytree(graded_root, red_green_root)
    red_green_checked = build_red_green(ObjectStore(red_green_root / "store"), graded)
    stores["red_green_checked"] = red_green_root / "store"

    hostile_root = root / "hostile"
    shutil.copytree(graded_root, hostile_root)
    hostile = build_hostile_run(ObjectStore(hostile_root / "store"), graded)
    stores["hostile_run"] = hostile_root / "store"

    return Baseline(
        source=source,
        commits=(first, future, unreachable),
        stores=stores,
        benchmark=benchmark,
        graded_benchmark=graded,
        graded_run=graded_run,
        red_green_checked=red_green_checked,
        hostile_run=hostile,
    )


@pytest.fixture
def store(tmp_path: Path, request) -> ObjectStore:
    root = tmp_path / "store"
    stage = requested_stage(request)
    if stage is not None and not rebuilds_repository(request):
        shutil.copytree(request.getfixturevalue("baseline").stores[stage], root)
    return ObjectStore(root)


@pytest.fixture
def historical_repo(tmp_path: Path, request) -> tuple[Path, str, str, str]:
    if requested_stage(request) is not None:
        return build_historical_repo(tmp_path)
    prebuilt = request.getfixturevalue("baseline")
    shutil.copytree(prebuilt.source, tmp_path / "source")
    return (tmp_path / "source", *prebuilt.commits)


@pytest.fixture
def benchmark(store, tmp_path: Path, request) -> BenchSpec:
    if rebuilds_repository(request):
        return build_benchmark(store, request.getfixturevalue("historical_repo"), tmp_path)
    return request.getfixturevalue("baseline").benchmark


@pytest.fixture
def graded_benchmark(store, benchmark, request) -> BenchSpec:
    if rebuilds_repository(request):
        return build_graded_benchmark(store, benchmark)
    return request.getfixturevalue("baseline").graded_benchmark


@pytest.fixture
def graded_run(store, graded_benchmark, request) -> RunSummary:
    if rebuilds_repository(request):
        return build_graded_run(store, graded_benchmark)
    return request.getfixturevalue("baseline").graded_run


@pytest.fixture
def red_green_checked(store, graded_benchmark, request) -> str:
    if rebuilds_repository(request):
        return build_red_green(store, graded_benchmark)
    return request.getfixturevalue("baseline").red_green_checked


@pytest.fixture
def hostile_run(store, graded_benchmark, request) -> tuple[str, str]:
    if rebuilds_repository(request):
        return build_hostile_run(store, graded_benchmark)
    return request.getfixturevalue("baseline").hostile_run


@pytest.fixture
def git_identity(monkeypatch):
    for name, value in {
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def short_runtime():
    path = (Path(".cache") / ("w" + uuid4().hex[:5])).absolute()
    yield path
    if path.exists():
        shutil.rmtree(path)


class Executed(Exception):
    pass


@pytest.fixture
def bench_workspace(tmp_path, short_runtime):
    from dryheave.workspaces import initialize_workspace

    return initialize_workspace(tmp_path / "ws", runtime_root=short_runtime)


@pytest.fixture
def launched(store, monkeypatch):
    from dryheave import bench_cli

    calls = {"launch_checks": [], "executed": []}

    def execute(_store, bench_id, resume, options, *, host, cases_dir, progress):
        calls["executed"].append((bench_id, resume, options))
        raise Executed

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "reference-only")
    monkeypatch.setattr(bench_cli, "_native_runtime", lambda _settings: store.root / "rt")
    monkeypatch.setattr(
        bench_cli, "_launch_checks", lambda *args, **kwargs: calls["launch_checks"].append(args)
    )
    monkeypatch.setattr(bench_cli, "_execute", execute)
    return calls


@pytest.fixture
def logs_workspace(tmp_path, monkeypatch):
    from dryheave.workspaces import initialize_workspace

    fixture = (FIXTURES / "codex-recorded.jsonl").absolute()
    runtime = (Path(".cache") / ("m" + uuid4().hex[:5])).absolute()
    workspace = tmp_path / "bench"
    initialize_workspace(workspace, runtime_root=runtime)
    nested = workspace / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    yield workspace, fixture
    shutil.rmtree(runtime)


def invoke(capsys, *arguments):
    from dryheave.cli import main

    assert main([*arguments, "--json"]) == 0
    return json.loads(capsys.readouterr().out)["data"]


def write_codex_log(path: Path, texts: tuple[str, ...], cwd: str | None = None) -> None:
    header = (
        json.dumps({"type": "session_meta", "payload": {"id": path.stem, "cwd": cwd}}) + "\n"
        if cwd is not None
        else ""
    )
    path.write_text(
        header
        + "".join(
            json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": text}})
            + "\n"
            for text in texts
        )
    )


FEATURE_TEXTS = (
    "Can you add a greeting command that takes a name and prints it back?",
    "I want the empty name case handled too, and a test for it.",
)
BUGFIX_TEXTS = (
    "The parser drops the trailing flag; can you work out why?",
    "Yes, the second one, and keep the fix small.",
)


def curate_voice(capsys, log_set: str, name: str, revision: int) -> dict:
    drafted = invoke(capsys, "voice", "draft", "--set", log_set, "--name", name)
    candidate = drafted["evidence"]["candidates"][0]
    page = invoke(
        capsys,
        "logs",
        "read",
        log_set,
        "--session",
        candidate["session_id"],
        "--event",
        candidate["event_id"],
    )
    path = Path(drafted["path"])
    payload = json.loads(path.read_text())
    payload["safety_review"] = "Reviewed direct user wording without injected blocks."
    payload.update(
        instructions="Use concise factual replies.",
        disclosure_policy="Share what the user knows only when asked.",
        unknown_answer_policy="Say when unknown.",
        reviewed_agent_safe=True,
        examples=[
            {
                "session_id": candidate["session_id"],
                "event_id": candidate["event_id"],
                "visibility": "agent",
                "excerpt": page["events"][0]["text"],
            }
        ],
    )
    path.write_text(json.dumps(payload))
    return invoke(capsys, "voice", "save", name, str(path), "--expect-revision", str(revision))


TRIAGED_TEXTS = (
    ("user", "Please add a greeting command that takes a name."),
    ("user", "Handle the empty name case too, with a test."),
)


def synthetic_model(texts: list[tuple[str, str]], cwd: str | None = None):
    from dryheave.logs.base import LogEvent, Session

    return Session(
        agent=AgentKind.CLAUDE,
        source_id="synthetic",
        source_path_hash="a" * 64,
        source_content_hash="b" * 64,
        metadata={"cwd": cwd} if cwd is not None else {},
        events=tuple(
            LogEvent(event_id=f"e{index:06d}", source_line=index + 1, kind=kind, text=text)
            for index, (kind, text) in enumerate(texts)
        ),
    )


def synthetic_session(store, texts: list[tuple[str, str]], cwd: str | None = None) -> str:
    from dryheave.models import ObjectKind

    return store.put(ObjectKind.SESSION, synthetic_model(texts, cwd))


@pytest.fixture
def set_context(store, tmp_path):
    from dryheave.log_catalog import Suggestion
    from dryheave.log_sets import LogSetInputs, pick_logs
    from dryheave.logs.base import EvidenceExcerpt, Session
    from dryheave.models import ObjectKind
    from dryheave.suggestions import request_suggestions
    from dryheave.voices import Voice

    root = tmp_path / "logs"
    root.mkdir()
    catalog = pick_logs(
        store,
        root,
        "chosen",
        LogSetInputs(paths=(FIXTURES / "codex-recorded.jsonl",), agent=AgentKind.CODEX),
        expected_revision=0,
    )
    log_set = catalog.sets["chosen"]
    session_id = log_set.session_ids[0]
    session = store.load(session_id, Session, kind=ObjectKind.SESSION)
    user = next(event for event in session.events if event.kind == "user")
    evidence = EvidenceExcerpt(
        session_id=session_id, event_id=user.event_id, visibility="agent", excerpt=user.text
    )
    request_suggestions(
        root, "tasks", "chosen", "Find a greeting change", micro_bug=False, expected_revision=1
    )
    voice = Voice(
        name="voice",
        instructions="Answer directly.",
        disclosure_policy="Share what the user knows only when asked.",
        unknown_answer_policy="Say when unknown.",
        examples=(evidence,),
        reviewed_agent_safe=True,
        set_id=log_set.identifier,
        safety_review="Reviewed exact user wording for safe style only.",
    )
    suggestion = Suggestion(
        name="greeting",
        request="tasks",
        title="Greeting command",
        category="cli",
        session_id=session_id,
        start_event=user.event_id,
        end_event=session.events[-1].event_id,
        evidence=(evidence,),
        rationale="An explicit command request.",
        boundary_rationale="The selected exchange covers the command request.",
        repository=str(tmp_path / "source"),
        starting_commit="0" * 40,
        starting_rationale="Needs historical repository evidence.",
        dirty_state="unknown",
        dirty_state_rationale="Not established from the log.",
    )
    return root, log_set, session, voice, suggestion


def wait_until(condition, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    pytest.fail(f"The expected state did not appear within {seconds} seconds.")


def newest_wheel():
    wheels = sorted((Path(__file__).resolve().parents[1] / "dist").glob("*.whl"))
    assert wheels, "run just build before the packaging tests"
    return max(wheels, key=lambda path: path.stat().st_mtime)


WAIT_FOR = """
import os, sys, time
def wait_for(path):
    deadline = time.monotonic() + 60
    while not os.path.exists(path):
        if time.monotonic() >= deadline:
            sys.exit(1)
        time.sleep(.01)
"""


class FailedFinalPublish:
    def __init__(self, root: Path) -> None:
        self.parent_published = root / "parent-published"
        self.child_observed = root / "child-observed"
        self.parent: psutil.Process | None = None
        self.failed: list[tuple[int, ...]] = []
        self.identities: list[ProcessIdentity] = []

    def owner(self) -> ProcessOwner:
        child_observed = self.child_observed

        class HeldOwner(ProcessOwner):
            def add(self, process: psutil.Process) -> ProcessIdentity:
                identity = super().add(process)
                if identity.parent_pid != os.getpid():
                    child_observed.touch()
                return identity

        return HeldOwner(publish_interval=3600)

    def script(self, spawn: str, finish: str) -> str:
        return (
            f"{WAIT_FOR}wait_for({str(self.parent_published)!r})\n"
            f"{spawn}wait_for({str(self.child_observed)!r})\n{finish}"
        )

    def on_identities(self, batch: tuple[ProcessIdentity, ...]) -> None:
        if self.parent is None:
            self.parent = psutil.Process(batch[0].pid)
            self.parent_published.touch()
        if not self.failed and not self.parent.is_running():
            self.failed.append(tuple(item.pid for item in batch))
            raise LimitError("Journal exceeds the limit.")
        self.identities.extend(batch)
