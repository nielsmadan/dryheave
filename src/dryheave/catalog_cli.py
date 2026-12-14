import argparse
from pathlib import Path

from dryheave.log_catalog import read_catalog
from dryheave.logs.base import ImportLimits
from dryheave.workspaces import initialized_workspace


def logs_root() -> Path:
    return initialized_workspace().path("logs")


def expected_revision(args: argparse.Namespace, root: Path) -> int:
    return (
        read_catalog(root).revision if args.expect_revision is None else int(args.expect_revision)
    )


def import_limits(args: argparse.Namespace) -> ImportLimits:
    return ImportLimits(max_bytes=args.max_bytes, max_events=args.max_events)
