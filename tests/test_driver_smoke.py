import json
import tomllib
import zipfile
from importlib.metadata import version
from pathlib import Path

import pytest

from conftest import newest_wheel
from dryheave.drivers.smoke import smoke_transport


@pytest.mark.integration
def test_the_packaged_terminal_delivers_exact_input_without_a_program_on_path(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("dryheave.drivers.tui_test.MAX_RUNTIME_PATH_BYTES", 1000)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    result = smoke_transport(tmp_path / "rt")
    assert (result.exact_input_observed, result.terminal_exit_code) == (True, 0)
    assert (result.cleanup.known_writers_stopped, result.cleanup.errors) == (True, ())
    observed = json.loads(next((tmp_path / "rt").glob("*-launch-observed.json")).read_bytes())
    assert observed["transport_version"] == version("tui-test")
    assert list((tmp_path / "rt" / "recordings").glob("*.cast"))


@pytest.mark.packaging
def test_the_built_wheel_brings_the_terminal_process_and_requires_its_package():
    project = Path(__file__).resolve().parents[1]
    declared = tomllib.loads((project / "pyproject.toml").read_text())["project"]["dependencies"]
    pinned = next(item for item in declared if item.startswith("tui-test=="))
    with zipfile.ZipFile(newest_wheel()) as archive:
        names = archive.namelist()
        metadata = archive.read(next(name for name in names if name.endswith("/METADATA")))
    assert "dryheave/drivers/terminal_child.py" in names
    assert f"Requires-Dist: {pinned}" in metadata.decode().splitlines()
