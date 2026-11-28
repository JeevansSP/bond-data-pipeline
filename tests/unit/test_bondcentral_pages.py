"""Coverage of historical compaction, including a later refresh of a shared page."""

import datetime as dt
from pathlib import Path

import pytest
from typer.testing import CliRunner

from bonds import cli
from bonds.config import Settings
from bonds.storage.bondcentral_pages import compact_snapshot, snapshot_dirs, write_page


def test_shared_page_refresh_cannot_modify_older_snapshots(tmp_path: Path) -> None:
    old = tmp_path / "2026-11-17"
    new = tmp_path / "2026-11-18"
    name = "page_0002_size010.json"
    for directory in (old, new):
        write_page(directory / name, b'{"value":1}')
    write_page(old / "page_0001.json", b'{"value":1}')
    write_page(new / "page_0001.json", b'{"value":2}')
    for directory in (old, new):
        write_page(directory / "page_0003.json", b"restricted")
    restricted = new / "page_0003.json"
    restricted.chmod(0o600)
    (old / restricted.name).chmod(0o644)
    assert compact_snapshot(old, new, apply=False)[0] == 1
    assert not (old / name).samefile(new / name)
    assert compact_snapshot(old, new, apply=True)[0] == 1
    assert (old / name).samefile(new / name)
    assert compact_snapshot(old, new, apply=True) == (0, 0)
    assert not restricted.samefile(old / restricted.name)
    write_page(restricted, b"updated")
    assert restricted.stat().st_mode & 0o777 == 0o600
    write_page(new / name, b'{"value":3}')
    assert (old / name).read_bytes() == b'{"value":1}'
    assert (new / name).read_bytes() == b'{"value":3}'
    assert (new / "page_0001.json").read_bytes() == b'{"value":2}'


def test_compact_cli_preserves_cutoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "raw" / "bondcentral"
    for day in ("2026-11-17", "2026-11-18", "2026-11-19", "other"):
        write_page(root / day / "page_0001.json", b"same contents")
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(data_root=tmp_path))
    cutoff = dt.date(2026, 11, 19)
    old, new = snapshot_dirs(root, before=cutoff)
    runner = CliRunner()
    args = ["lake", "compact-bondcentral", "--before", str(cutoff)]
    assert "Can share 1 duplicate" in runner.invoke(cli.app, args).output
    assert not (old / "page_0001.json").samefile(new / "page_0001.json")
    assert "Shared 1 duplicate" in runner.invoke(cli.app, [*args, "--apply"]).output
    assert not (root / str(cutoff) / "page_0001.json").samefile(new / "page_0001.json")
