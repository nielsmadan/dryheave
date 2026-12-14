import argparse

from pydantic import JsonValue

from dryheave.commands import CommandRegistry
from dryheave.compaction import Compaction, FailedLaunches, compact_run, prune_failed_launches
from dryheave.errors import CleanError, DryheaveError
from dryheave.journals import RunStore
from dryheave.storage import ObjectStore


def _path(_args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    return {"path": str(store.root)}


def _inspect(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    identifier = store.resolve(args.reference)
    return {"id": identifier, "manifest": store.get(identifier).model_dump(mode="json")}


def _verify(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    identifier = store.resolve(args.reference)
    manifest = store.verify(identifier)
    return {"id": identifier, "kind": manifest.kind.value, "verified": True}


def _aliases(_args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    return {"aliases": dict(store.aliases())}


def _alias_set(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    store.set_alias(args.name, args.object_id, replace=args.replace)
    return {"name": args.name, "id": args.object_id}


def _alias_delete(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    store.delete_alias(args.name)
    return {"deleted": args.name}


def _run_line(item: Compaction) -> str:
    if item.skipped is not None:
        return f"run {item.run_id}: skipped ({item.skipped})"
    if not item.removed:
        return f"run {item.run_id}: nothing to remove"
    return f"run {item.run_id}: removed {len(item.removed)} paths, freed {item.bytes_freed} bytes"


def _launch_line(item: FailedLaunches) -> str:
    if item.status == "busy":
        return (
            "failed launches: busy, skipped (another dryheave command, such as a run, grade, "
            "red/green or launch check, holds the store's native lock)"
        )
    return f"failed launches: removed {len(item.removed)}, freed {item.bytes_freed} bytes"


def _clean_text(
    runs: list[Compaction], launches: FailedLaunches | None, errors: list[tuple[str, str]]
) -> str:
    total = sum(item.bytes_freed for item in runs) + (launches.bytes_freed if launches else 0)
    return "\n".join(
        (
            *(
                line
                for item in runs
                for line in (_run_line(item), *(f"  {path}" for path in item.removed))
            ),
            *(f"{label}: error: {message}" for label, message in errors),
            *((_launch_line(launches),) if launches else ()),
            f"freed {total} bytes",
        )
    )


def _clean_payload(runs: list[Compaction], launches: FailedLaunches | None) -> dict[str, JsonValue]:
    return {
        "runs": [
            {
                "run_id": item.run_id,
                "skipped": item.skipped,
                "removed": list(item.removed),
                "bytes_freed": item.bytes_freed,
            }
            for item in runs
        ],
        **(
            {
                "failed_launches": {
                    "status": launches.status,
                    "removed": list(launches.removed),
                    "bytes_freed": launches.bytes_freed,
                }
            }
            if launches
            else {}
        ),
        "bytes_freed": sum(item.bytes_freed for item in runs)
        + (launches.bytes_freed if launches else 0),
    }


def _clean(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    journals = RunStore(store.root)
    if args.run_id:
        journals.read_metadata(args.run_id)
    run_ids = [args.run_id] if args.run_id else list(journals.list_runs())
    runs: list[Compaction] = []
    errors: list[tuple[str, str]] = []
    for run_id in run_ids:
        try:
            runs.append(compact_run(store, run_id))
        except (DryheaveError, OSError) as error:
            errors.append((f"run {run_id}", str(error)))
    launches = None
    if not args.run_id:
        try:
            launches = prune_failed_launches(store)
        except (DryheaveError, OSError) as error:
            errors.append(("failed launches", str(error)))
    text = _clean_text(runs, launches, errors)
    payload = _clean_payload(runs, launches)
    if errors:
        failed: list[JsonValue] = [{"item": label, "message": message} for label, message in errors]
        raise CleanError(
            f"{text}\nclean failed for {len(errors)} item(s).", payload | {"errors": failed}
        )
    return payload if args.json else {"text": text}


def register_clean(registry: CommandRegistry) -> None:
    parser = registry.add(
        "clean",
        help_text="Delete finished runs' working copies and failed launch-check evidence; "
        "results and evidence stay in the store.",
        audiences=("user",),
    )
    parser.add_argument("run_id", nargs="?", metavar="RUN", help="Clean only this run.")
    registry.handler(parser, _clean)


def register_store(registry: CommandRegistry) -> None:
    parser = registry.add(
        "store",
        help_text="Inspect and verify stored artifacts and aliases.",
        audiences=("advanced",),
    )
    commands = parser.add_subparsers(dest="store_command", required=True)
    location = commands.add_parser("path", help="Show the selected store path.")
    registry.handler(location, _path)
    for name, handler, text in (
        ("inspect", _inspect, "Read a verified object manifest."),
        ("verify", _verify, "Check an object and all referenced content."),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("reference", help="Immutable object ID or alias.")
        registry.handler(command, handler)
    aliases = commands.add_parser("alias", help="Manage names pointing to immutable objects.")
    actions = aliases.add_subparsers(dest="alias_action", required=True)
    listing = actions.add_parser("list", help="List aliases.")
    registry.handler(listing, _aliases)
    setting = actions.add_parser("set", help="Create an alias, or explicitly replace its target.")
    setting.add_argument("name")
    setting.add_argument("object_id")
    setting.add_argument("--replace", action="store_true")
    registry.handler(setting, _alias_set)
    deleting = actions.add_parser("delete", help="Remove an alias, preserving its object.")
    deleting.add_argument("name")
    registry.handler(deleting, _alias_delete)
