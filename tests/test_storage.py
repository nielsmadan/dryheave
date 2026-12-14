import json
from pathlib import Path

import pytest

from conftest import ExamplePayload
from dryheave import storage
from dryheave.constants import MAX_BLOB_BYTES
from dryheave.errors import (
    ConflictError,
    InputError,
    IntegrityError,
    LimitError,
    LockBusyError,
    NotFoundError,
    PathError,
)
from dryheave.filesystem import file_lock
from dryheave.models import CommandSpec, ObjectKind
from dryheave.serialization import digest
from dryheave.storage import ObjectStore, default_store_path


def test_hash_stability_deduplication_and_typed_round_trip(
    store: ObjectStore, payload: ExamplePayload
) -> None:
    first = store.put(ObjectKind.VOICE, payload, files={"b.txt": b"same", "a.txt": b"same"})
    second = store.put(ObjectKind.VOICE, payload, files={"a.txt": b"same", "b.txt": b"same"})
    assert first == second
    assert store.load(first, ExamplePayload, kind=ObjectKind.VOICE) == payload
    assert store.read_blob(first, "a.txt") == b"same"
    assert len(list((store.object_path(first) / "blobs").iterdir())) == 1
    assert list((store.root / "objects").iterdir()) == [store.object_path(first)]


def test_first_object_marks_the_store_with_format_three(
    tmp_path: Path, payload: ExamplePayload
) -> None:
    store = ObjectStore(tmp_path / "fresh")
    assert not store.root.exists()
    store.put(ObjectKind.VOICE, payload)
    assert json.loads((store.root / "format.json").read_text()) == {"format": 3}


def test_first_run_marks_an_empty_store_with_format_three(tmp_path: Path) -> None:
    from dryheave.journals import RunStore

    RunStore(tmp_path / "runs-only").create("a" * 64)
    assert json.loads((tmp_path / "runs-only" / "format.json").read_text()) == {"format": 3}
    assert ObjectStore(tmp_path / "runs-only").root == tmp_path / "runs-only"


@pytest.mark.parametrize("holding", ["objects", "runs"])
def test_store_with_data_but_no_format_marker_is_refused_as_older(
    tmp_path: Path, holding: str
) -> None:
    root = tmp_path / "old"
    (root / holding / "entry").mkdir(parents=True)
    with pytest.raises(InputError, match="made by an older Dryheave") as raised:
        ObjectStore(root)
    assert f"Remove {root} to start fresh" in str(raised.value)
    assert "commit 626c1b1" in str(raised.value)


@pytest.mark.parametrize(("version", "commit"), [(2, "33ad50d"), (1, "626c1b1")])
def test_store_with_an_older_format_names_the_store_to_remove(
    tmp_path: Path, version: int, commit: str
) -> None:
    root = tmp_path / "older"
    root.mkdir()
    (root / "format.json").write_text(json.dumps({"format": version}))
    with pytest.raises(InputError, match="made by an older Dryheave") as raised:
        ObjectStore(root)
    assert f"Remove {root} to start fresh" in str(raised.value)
    assert f"commit {commit}" in str(raised.value)


@pytest.mark.parametrize("content", [b'{"format": 4}', b"{}", b"not json"])
def test_store_with_an_unknown_format_marker_is_refused(tmp_path: Path, content: bytes) -> None:
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "format.json").write_bytes(content)
    with pytest.raises(InputError, match=r"unsupported format\.json; this Dryheave reads only"):
        ObjectStore(tmp_path / "other")


def test_empty_store_directories_open_without_a_marker(tmp_path: Path) -> None:
    (tmp_path / "empty" / "objects").mkdir(parents=True)
    assert ObjectStore(tmp_path / "empty").aliases() == {}
    assert not (tmp_path / "empty" / "format.json").exists()


def test_payload_and_blob_boundaries_are_revalidated(store: ObjectStore) -> None:
    with pytest.raises(InputError, match="StrictModel"):
        store.put(ObjectKind.CASE, {"title": "unvalidated"})
    invalid = ExamplePayload.model_construct(title="title", count="unvalidated")
    with pytest.raises(InputError, match="schema"):
        store.put(ObjectKind.CASE, invalid)
    with pytest.raises(InputError, match="bytes"):
        store.put(ObjectKind.CASE, ExamplePayload(title="title"), files={"file": "text"})


def test_hash_covers_payload_kind_and_blob_names_and_contents(
    store: ObjectStore, payload: ExamplePayload
) -> None:
    identifiers = {
        store.put(ObjectKind.VOICE, payload, files={"a": b"one"}),
        store.put(ObjectKind.PROFILE, payload, files={"a": b"one"}),
        store.put(ObjectKind.VOICE, ExamplePayload(title="other"), files={"a": b"one"}),
        store.put(ObjectKind.VOICE, payload, files={"b": b"one"}),
        store.put(ObjectKind.VOICE, payload, files={"a": b"two"}),
    }
    assert len(identifiers) == 5


@pytest.mark.parametrize(
    "mutation",
    ["manifest", "blob", "missing-blob", "extra-blob", "extra-entry", "missing-manifest"],
)
def test_object_mutation_detected(
    store: ObjectStore, payload: ExamplePayload, mutation: str
) -> None:
    identifier = store.put(ObjectKind.CASE, payload, files={"task.txt": b"original"})
    path = store.object_path(identifier)
    blob = path / "blobs" / digest(b"original")
    if mutation == "manifest":
        (path / "manifest.json").write_bytes(b"{}")
    elif mutation == "blob":
        blob.write_bytes(b"changed")
    elif mutation == "missing-blob":
        blob.unlink()
    elif mutation == "extra-blob":
        (path / "blobs" / "unexpected").write_bytes(b"x")
    elif mutation == "extra-entry":
        (path / "surprise").write_bytes(b"x")
    else:
        (path / "manifest.json").unlink()
    with pytest.raises(IntegrityError):
        store.verify(identifier)
    with pytest.raises(IntegrityError):
        store.put(ObjectKind.CASE, payload, files={"task.txt": b"original"})


@pytest.mark.parametrize(
    "content",
    [
        b'{"schema_version":2,"kind":"case","payload":{},"files":{},"references":[]}',
        b'{"schema_version":1,"kind":"case","kind":"profile","payload":{},"files":{},"references":[]}',
        b'{"files":{}, "kind":"case","payload":{},"references":[],"schema_version":1}',
        b'{"files":{"../outside":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"kind":"case","payload":{},"references":[],"schema_version":1}',
    ],
)
def test_hash_alone_does_not_accept_invalid_manifest(store: ObjectStore, content: bytes) -> None:
    identifier = digest(content)
    path = store.object_path(identifier)
    (path / "blobs").mkdir(parents=True)
    (path / "manifest.json").write_bytes(content)
    with pytest.raises(IntegrityError):
        store.verify(identifier)


def test_reference_closure_is_checked_and_frozen(
    store: ObjectStore, payload: ExamplePayload
) -> None:
    child = store.put(ObjectKind.VOICE, payload, files={"instructions": b"first"})
    parent = store.put(ObjectKind.CASE, payload, references=(child, child))
    assert store.get(parent).references == (child,)
    assert parent != store.put(ObjectKind.CASE, payload)
    (store.object_path(child) / "blobs" / digest(b"first")).write_bytes(b"altered")
    with pytest.raises(IntegrityError, match="blob hash"):
        store.verify(parent)


def test_a_verified_closure_is_probed_once_per_scope_and_again_in_a_new_scope(
    store: ObjectStore, payload: ExamplePayload, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = store.put(ObjectKind.VOICE, payload, files={"instructions": b"first"})
    parent = store.put(ObjectKind.CASE, payload, references=(child,))
    probe = store._probe
    probed: list[str] = []

    def counted(identifier: str):
        probed.append(identifier)
        return probe(identifier)

    monkeypatch.setattr(store, "_probe", counted)
    with store.verified_once():
        store.verify(parent)
        store.get(child)
        assert store.load(parent, ExamplePayload) == payload
    assert sorted(probed) == sorted([parent, child])
    (store.object_path(child) / "blobs" / digest(b"first")).write_bytes(b"altered")
    with store.verified_once(), pytest.raises(IntegrityError, match="blob hash"):
        store.verify(parent)


def test_a_fresh_verify_rehashes_a_blob_altered_after_the_scope_memoised_it(
    store: ObjectStore, payload: ExamplePayload
) -> None:
    child = store.put(ObjectKind.VOICE, payload, files={"instructions": b"first"})
    parent = store.put(ObjectKind.CASE, payload, references=(child,))
    with store.verified_once():
        store.verify(parent)
        (store.object_path(child) / "blobs" / digest(b"first")).write_bytes(b"altered")
        with pytest.raises(IntegrityError, match="blob hash"):
            store.verify(parent, fresh=True)
        with pytest.raises(IntegrityError, match="blob hash"):
            store.verify(parent)


def test_a_memoised_verify_still_checks_the_manifest(
    store: ObjectStore, payload: ExamplePayload
) -> None:
    child = store.put(ObjectKind.VOICE, payload, files={"instructions": b"first"})
    parent = store.put(ObjectKind.CASE, payload, references=(child,))
    with store.verified_once():
        store.verify(parent)
        (store.object_path(parent) / "manifest.json").write_bytes(b"{}")
        with pytest.raises(IntegrityError, match="manifest hash"):
            store.verify(parent)


def test_missing_reference_prevents_publication(
    store: ObjectStore, payload: ExamplePayload
) -> None:
    with pytest.raises(NotFoundError):
        store.put(ObjectKind.CASE, payload, references=("a" * 64,))
    assert not store.root.exists()


@pytest.mark.parametrize("name", ["../outside", "/absolute", "a/../b", "a\\b"])
def test_unsafe_file_names_cannot_escape_store(
    store: ObjectStore, payload: ExamplePayload, name: str
) -> None:
    with pytest.raises(InputError):
        store.put(ObjectKind.PROFILE, payload, files={name: b"x"})
    assert not store.root.exists()


def test_symlinked_object_or_blob_is_rejected(
    store: ObjectStore, payload: ExamplePayload, tmp_path: Path
) -> None:
    identifier = store.put(ObjectKind.PROFILE, payload, files={"config": b"x"})
    path = store.object_path(identifier) / "blobs" / digest(b"x")
    target = tmp_path / "external"
    target.write_bytes(b"x")
    path.unlink()
    path.symlink_to(target)
    with pytest.raises(PathError):
        store.verify(identifier)


def test_interrupted_publication_is_invisible_and_retryable(
    store: ObjectStore, payload: ExamplePayload, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dryheave import storage

    def fail(_staged: Path, _destination: Path) -> None:
        raise OSError("publication interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "publish_directory", fail)
        with pytest.raises(OSError, match="interrupted"):
            store.put(ObjectKind.CASE, payload, files={"task": b"x"})
    assert list((store.root / "objects").iterdir()) == []
    identifier = store.put(ObjectKind.CASE, payload, files={"task": b"x"})
    assert store.read_blob(identifier, "task") == b"x"


def test_alias_updates_are_explicit_and_leave_old_inputs_valid(
    store: ObjectStore, payload: ExamplePayload
) -> None:
    first = store.put(ObjectKind.PROFILE, payload)
    second = store.put(ObjectKind.PROFILE, ExamplePayload(title="revised"))
    store.set_alias("everyday", first)
    store.set_alias("everyday", first)
    assert store.resolve("everyday") == first
    with pytest.raises(ConflictError, match="--replace"):
        store.set_alias("everyday", second)
    store.set_alias("everyday", second, replace=True)
    assert store.aliases() == {"everyday": second}
    assert store.load(first, ExamplePayload) == payload
    store.delete_alias("everyday")
    assert store.aliases() == {}
    assert store.get(second).payload["title"] == "revised"
    with pytest.raises(NotFoundError):
        store.delete_alias("everyday")


@pytest.mark.parametrize(
    "alias", ["", "../elsewhere", "a/b/c", "Kind/b", "/b", "a/", "a" * 129, "a" * 64]
)
def test_invalid_aliases_fail(store: ObjectStore, payload: ExamplePayload, alias: str) -> None:
    identifier = store.put(ObjectKind.CASE, payload)
    with pytest.raises(InputError):
        store.set_alias(alias, identifier)


def test_kind_prefixed_aliases_name_a_full_length_name(
    store: ObjectStore, payload: ExamplePayload
) -> None:
    identifier = store.put(ObjectKind.CASE, payload)
    name = "red-green/" + "a" * 128
    store.set_alias(name, identifier)
    assert store.resolve(name) == identifier
    assert store.aliases() == {name: identifier}


def test_alias_lock_contention_preserves_index(store: ObjectStore, payload: ExamplePayload) -> None:
    identifier = store.put(ObjectKind.CASE, payload)
    store.set_alias("first", identifier)
    with file_lock(store.root / "locks" / "aliases.lock"), pytest.raises(LockBusyError):
        store.set_alias("second", identifier)
    assert store.aliases() == {"first": identifier}


def test_alias_index_schema_is_verified(store: ObjectStore) -> None:
    store.root.mkdir()
    (store.root / "aliases.json").write_text(json.dumps({"schema_version": 2, "aliases": {}}))
    with pytest.raises(IntegrityError, match="Alias index"):
        store.aliases()


def test_native_lock_excludes_other_store_instances(store: ObjectStore) -> None:
    other = ObjectStore(store.root)
    with store.native_lock(), pytest.raises(LockBusyError), other.native_lock():
        pytest.fail("native execution was concurrent")


def test_read_errors_and_typed_schema_mismatch(store: ObjectStore, payload: ExamplePayload) -> None:
    assert store.aliases() == {}
    with pytest.raises(NotFoundError, match="Alias"):
        store.get("missing")
    with pytest.raises(NotFoundError, match="Object"):
        store.get("b" * 64)
    with pytest.raises(InputError):
        store.object_path("../outside")
    identifier = store.put(ObjectKind.CASE, payload)
    with pytest.raises(InputError, match="Expected profile"):
        store.get(identifier, kind=ObjectKind.PROFILE)
    with pytest.raises(InputError, match="schema"):
        store.load(identifier, CommandSpec)
    with pytest.raises(NotFoundError, match="no file"):
        store.read_blob(identifier, "missing")


def test_default_store_uses_only_documented_xdg_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert default_store_path() == tmp_path / "dryheave"
    monkeypatch.setenv("XDG_DATA_HOME", "relative")
    with pytest.raises(InputError, match="absolute"):
        default_store_path()
    monkeypatch.delenv("XDG_DATA_HOME")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert default_store_path() == tmp_path / ".local/share/dryheave"


def test_scoped_blob_read_traverses_closure_once_and_rechecks_returned_bytes(
    store, payload, monkeypatch
):
    from dryheave.errors import IntegrityError
    from dryheave.models import ObjectKind

    dependency = store.put(ObjectKind.VOICE, payload, files={"dependency": b"stable"})
    files = {f"file-{index}": str(index).encode() for index in range(40)}
    identifier = store.put(ObjectKind.RESULT, payload, files=files, references=(dependency,))
    original = store._manifest
    visited = []

    def manifest(current):
        visited.append(current)
        return original(current)

    monkeypatch.setattr(store, "_manifest", manifest)
    assert store.read_blobs(identifier) == files
    assert visited == [identifier, dependency]
    verify = store.verify

    def mutate_after_verify(current):
        result = verify(current)
        (store.object_path(current) / "blobs" / result.files["file-0"]).write_bytes(b"altered")
        return result

    monkeypatch.setattr(store, "verify", mutate_after_verify)
    with pytest.raises(IntegrityError, match="hash mismatch"):
        store.read_blobs(identifier, ("file-0",))


def test_bounded_reads_authenticate_served_bytes_without_blob_allocation(
    store: ObjectStore, payload: ExamplePayload, monkeypatch: pytest.MonkeyPatch
) -> None:
    identifier = store.put(ObjectKind.CASE, payload, files={"notes.txt": b"evidence-bytes"})
    blob_hash = store.get(identifier).files["notes.txt"]
    blob = store.object_path(identifier) / "blobs" / blob_hash
    original = blob.read_bytes()
    blob.write_bytes(b"tampered-content")
    assert store.read_payload(identifier, ExamplePayload) == payload
    with pytest.raises(IntegrityError, match="hash mismatch"):
        store.read_blob_bounded(identifier, "notes.txt", limit=1024)
    blob.write_bytes(original)
    assert store.read_blob_bounded(identifier, "notes.txt", limit=len(original)) == original
    with pytest.raises(LimitError, match="limit"):
        store.read_blob_bounded(identifier, "notes.txt", limit=len(original) - 1)
    with pytest.raises(NotFoundError, match="no file named"):
        store.read_blob_bounded(identifier, "missing.txt", limit=1024)
    read_bytes = storage.read_bytes
    limits: list[int] = []

    def spy(path: Path, *, limit: int) -> bytes:
        if path.parent.name == "blobs":
            limits.append(limit)
        return read_bytes(path, limit=limit)

    monkeypatch.setattr(storage, "read_bytes", spy)
    assert store.read_blob_bounded(identifier, "notes.txt", limit=32) == original
    assert limits == [32]
    limits.clear()
    assert store.read_blobs(identifier)["notes.txt"] == original
    assert limits == [MAX_BLOB_BYTES]
    with pytest.raises(InputError, match="Expected voice object"):
        store.read_payload(identifier, ExamplePayload, kind=ObjectKind.VOICE)
    assert store.read_envelope(identifier).kind == ObjectKind.CASE
