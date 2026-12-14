from argparse import Namespace

from dryheave.catalog_cli import expected_revision, import_limits
from dryheave.log_catalog import LogCatalog, save_catalog
from dryheave.logs.base import ImportLimits


def test_expected_revision_reads_the_catalog_unless_given(tmp_path):
    save_catalog(tmp_path, save_catalog(tmp_path, LogCatalog()))
    assert expected_revision(Namespace(expect_revision=None), tmp_path) == 2
    assert expected_revision(Namespace(expect_revision=7), tmp_path) == 7


def test_import_limits_come_from_the_byte_and_event_flags():
    limits = import_limits(Namespace(max_bytes=1024, max_events=10))
    assert limits == ImportLimits(max_bytes=1024, max_events=10)
