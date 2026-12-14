import json
import shutil
import sys
import threading
import time

import psutil
import pytest

from conftest import codex_recipe
from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.errors import InputError
from dryheave.profile_models import codex_auth_reference
from dryheave.role_calls import CallContext, invoke_role
from dryheave.role_models import RoleRuntime
from dryheave.role_runtime import prepare_runtime, reconcile_runtimes
from dryheave.role_watch import MAX_ROLE_DEPTH
from test_role_calls import request_for


def test_modern_codex_runtime_keeps_auth_links_out_of_evidence(tmp_path):
    recipe = codex_recipe(("codex",))
    root = tmp_path / "roles/call"
    artifacts = ArtifactWriter(tmp_path / "evidence", 100000)
    reference = tmp_path / "unread-nonexistent-credential"
    bindings = prepare_runtime(recipe, root, {"SYNTHETIC_AUTH_PATH": str(reference)}, artifacts)
    assert (root / "config/auth.json").is_symlink()
    marker = json.loads((root / "runtime-bindings.json").read_bytes())
    assert set(marker["identities"]) == {"auth.json"}
    reconcile_runtimes(root.parent)
    assert not (root / "config/auth.json").is_symlink()
    assert bindings.close() == ()
    reconcile_runtimes(root.parent)
    assert not reference.exists()


def test_a_moved_runtime_reconciles_through_its_relative_marker(tmp_path):
    reference = tmp_path / "unread-nonexistent-credential"
    root = tmp_path / "before/roles/call"
    prepare_runtime(
        codex_recipe(("codex",)),
        root,
        {"SYNTHETIC_AUTH_PATH": str(reference)},
        ArtifactWriter(tmp_path / "evidence", 100000),
    )
    marker = json.loads((root / "runtime-bindings.json").read_bytes())
    moved = tmp_path / "after"
    (tmp_path / "before").rename(moved)

    reconcile_runtimes(moved / "roles")

    assert marker["config_roots"] == {"config": "config"}
    assert [path.name for path in (moved / "roles/call/config").iterdir()] == []
    assert not (tmp_path / "before").exists()


def test_a_copied_runtime_with_a_bound_link_reconciles_without_touching_the_original(tmp_path):
    reference = tmp_path / "unread-nonexistent-credential"
    root = tmp_path / "before/roles/call"
    bindings = prepare_runtime(
        codex_recipe(("codex",)),
        root,
        {"SYNTHETIC_AUTH_PATH": str(reference)},
        ArtifactWriter(tmp_path / "evidence", 100000),
    )
    copy = tmp_path / "after"
    shutil.copytree(tmp_path / "before", copy, symlinks=True)

    reconcile_runtimes(copy / "roles")

    assert [path.name for path in (copy / "roles/call/config").iterdir()] == []
    assert (root / "config/auth.json").readlink() == reference
    assert bindings.close() == ()


def test_codex_role_binds_the_default_codex_auth_file(tmp_path):
    recipe = codex_recipe(("codex",)).model_copy(
        update={"runtime": RoleRuntime(runtime_files=(codex_auth_reference(),))}
    )
    auth = tmp_path / "user/.codex/auth.json"
    auth.parent.mkdir(parents=True)
    auth.write_text("{}")
    root = tmp_path / "roles/call"
    bindings = prepare_runtime(
        recipe,
        root,
        {"HOME": str(tmp_path / "user")},
        ArtifactWriter(tmp_path / "evidence", 100000),
    )
    assert (root / "config/auth.json").readlink() == auth
    assert bindings.close() == ()


def test_recovery_preserves_replaced_binding(tmp_path):
    root = tmp_path / "roles/call"
    writer = ArtifactWriter(tmp_path / "evidence", 100000)
    bindings = prepare_runtime(
        codex_recipe(("codex",)), root, {"SYNTHETIC_AUTH_PATH": str(tmp_path / "opaque")}, writer
    )
    path = root / "config/auth.json"
    path.unlink()
    path.write_text("foreign replacement")
    with pytest.raises(InputError, match="replaced"):
        reconcile_runtimes(root.parent)
    assert path.read_text() == "foreign replacement"
    assert bindings.close() == ("runtime_binding_replaced",)


def test_runtime_rejects_evidence_overlap_and_reuse(tmp_path):
    writer = ArtifactWriter(tmp_path / "evidence", 100000)
    recipe = codex_recipe(("codex",))
    with pytest.raises(InputError, match="separate"):
        prepare_runtime(recipe, writer.root / "runtime", {}, writer)
    runtime = tmp_path / "runtime"
    bindings = prepare_runtime(
        recipe, runtime, {"SYNTHETIC_AUTH_PATH": str(tmp_path / "opaque")}, writer
    )
    with pytest.raises(FileExistsError):
        prepare_runtime(recipe, runtime, {}, writer)
    assert bindings.close() == ()


def test_failed_binding_leaves_reconcilable_marker(tmp_path):
    writer = ArtifactWriter(tmp_path / "evidence", 100000)
    with pytest.raises(InputError, match="unavailable"):
        prepare_runtime(codex_recipe(("codex",)), tmp_path / "roles/call", {}, writer)
    reconcile_runtimes(tmp_path / "roles")
    assert (
        json.loads((tmp_path / "roles/call/runtime-bindings.json").read_bytes())["identities"] == {}
    )


@pytest.mark.integration
def test_modern_codex_protocol_and_cleanup_are_versioned(store, benchmark, tmp_path):
    script = tmp_path / "synthetic-codex.py"
    script.write_text(
        "import json,os,pathlib,sys\n"
        "if sys.argv[-1]=='--version':\n    print('codex-cli 0.154.0')\n    raise SystemExit(0)\n"
        "argv=sys.argv\n"
        "assert argv[argv.index('--disable')+1] == 'plugins'\n"
        "assert 'skills.bundled.enabled=false' in argv\n"
        "assert '--ignore-user-config' in argv and '--ignore-rules' in argv\n"
        "assert pathlib.Path(os.environ['CODEX_HOME'],'auth.json').is_symlink()\n"
        "request=json.load(sys.stdin)\n"
        "pathlib.Path(argv[argv.index('--output-last-message')+1]).write_text(json.dumps({'action':'stop','text':'','criterion_ids':[],'reason':'Synthetic fixture'}))\n"
        "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':20,'cached_input_tokens':2,'output_tokens':7}}))\n"
    )
    recipe = codex_recipe((sys.executable, str(script)))
    writer = ArtifactWriter(tmp_path / "evidence", 1000000)
    context = CallContext(
        call_id="codex-call",
        index=0,
        deadline=time.monotonic() + 15,
        cancelled=threading.Event(),
        inherited={"SYNTHETIC_AUTH_PATH": str(tmp_path / "opaque")},
        on_identities=lambda _identities: None,
        runtime_root=tmp_path / "roles/call",
    )
    result = invoke_role(recipe, request_for(store), writer, context)
    assert result.status == "completed"
    assert result.cleanup.known_writers_stopped
    assert result.usage.uncached_input == 18
    assert "0.154.0" in result.usage.provenance
    assert result.observed_model is None
    assert not (context.runtime_root / "config/auth.json").is_symlink()


@pytest.mark.integration
@pytest.mark.parametrize(
    "mutation,expected",
    [
        ("pathlib.Path('large.bin').write_bytes(b'x' * 700000)", "role_file_limit"),
        (
            "[pathlib.Path(os.environ['TMPDIR'], str(i)).mkdir() for i in range(257)]",
            "role_file_limit",
        ),
        (
            f"pathlib.Path(os.environ['CODEX_HOME'], *(['deep'] * {MAX_ROLE_DEPTH})).mkdir(parents=True)",
            "role_file_depth",
        ),
    ],
)
def test_runtime_limits_cancel_role_and_child_and_remove_auth_binding(
    store, benchmark, tmp_path, monkeypatch, mutation, expected
):
    monkeypatch.setattr("dryheave.role_calls.MAX_RUNTIME_FILES", 256)
    monkeypatch.setattr("dryheave.role_calls.MAX_RUNTIME_BYTES", 0)
    child = (
        "import os,pathlib,time\n"
        "pathlib.Path('child.pid').write_text(str(os.getpid()))\n"
        "deadline = time.monotonic() + 3\n"
        "while not pathlib.Path('observed').exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
        f"{mutation}\n"
        "time.sleep(30)\n"
    )
    script = tmp_path / "synthetic-codex.py"
    script.write_text(
        "import subprocess,sys\n"
        "if sys.argv[-1]=='--version':\n    print('codex-cli 0.154.0')\n    raise SystemExit(0)\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}]).wait()\n"
    )
    recipe = codex_recipe((sys.executable, str(script)))
    writer = ArtifactWriter(tmp_path / "evidence", 1000000)
    identities = []
    runtime = tmp_path / "roles/call"

    def observe(batch):
        identities.extend(batch)
        pid_file = runtime / "work/child.pid"
        if pid_file.exists() and any(
            str(identity.pid) == pid_file.read_text() for identity in identities
        ):
            (runtime / "work/observed").touch()

    context = CallContext(
        call_id="codex-call",
        index=0,
        deadline=time.monotonic() + 10,
        cancelled=threading.Event(),
        inherited={"SYNTHETIC_AUTH_PATH": str(tmp_path / "nonexistent-opaque-source")},
        on_identities=observe,
        runtime_root=runtime,
    )
    started = time.monotonic()
    result = invoke_role(recipe, request_for(store), writer, context)
    assert time.monotonic() - started < 5
    assert result.status == "failed"
    assert result.cleanup.known_writers_stopped
    assert result.cleanup.errors == (expected,)
    assert result.cleanup.survivors == ()
    child_pid = int((runtime / "work/child.pid").read_text())
    assert any(identity.pid == child_pid for identity in identities)
    assert (
        not psutil.pid_exists(child_pid)
        or psutil.Process(child_pid).status() == psutil.STATUS_ZOMBIE
    )
    command = json.loads(next(writer.root.glob("*-command-result.json")).read_bytes())
    assert command["outcome"] == "timeout"
    assert not (runtime / "config/auth.json").is_symlink()
    cleanup = json.loads(next(writer.root.glob("*-cleanup.json")).read_bytes())
    assert cleanup == result.cleanup.model_dump(mode="json")


@pytest.mark.integration
@pytest.mark.parametrize(
    "state",
    [
        "[pathlib.Path(os.environ['TMPDIR'], str(i)).mkdir() for i in range(300)]",
        "pathlib.Path(os.environ['CODEX_HOME'], 'cache.json').write_bytes(b'x' * 3000000)",
    ],
)
def test_native_state_below_the_runtime_limits_completes(store, benchmark, tmp_path, state):
    script = tmp_path / "synthetic-codex.py"
    script.write_text(
        "import json,os,pathlib,sys\n"
        "if sys.argv[-1]=='--version':\n    print('codex-cli 0.154.0')\n    raise SystemExit(0)\n"
        f"{state}\n"
        "argv=sys.argv\n"
        "json.load(sys.stdin)\n"
        "pathlib.Path(argv[argv.index('--output-last-message')+1]).write_text(json.dumps({'action':'stop','text':'','criterion_ids':[],'reason':'Synthetic fixture'}))\n"
        "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':20,'cached_input_tokens':2,'output_tokens':7}}))\n"
    )
    recipe = codex_recipe((sys.executable, str(script)))
    writer = ArtifactWriter(tmp_path / "evidence", 1000000)
    context = CallContext(
        call_id="codex-call",
        index=0,
        deadline=time.monotonic() + 15,
        cancelled=threading.Event(),
        inherited={"SYNTHETIC_AUTH_PATH": str(tmp_path / "opaque")},
        on_identities=lambda _identities: None,
        runtime_root=tmp_path / "roles/call",
    )
    result = invoke_role(recipe, request_for(store), writer, context)
    assert result.status == "completed"
    assert result.cleanup is not None
    assert result.cleanup.errors == ()
