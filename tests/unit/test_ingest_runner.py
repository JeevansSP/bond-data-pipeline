"""Run the scheduler wrapper with isolated binaries to verify container ownership."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("initial_state", ["running", "stopped", "unknown"])
def test_runner_only_stops_postgres_it_started(tmp_path: Path, initial_state: str) -> None:
    scripts = tmp_path / "repo" / "scripts"
    scripts.mkdir(parents=True)
    runner = scripts / "run_daily_ingest.sh"
    shutil.copy(Path(__file__).parents[2] / "scripts" / runner.name, runner)
    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    for name, body in {
        "uv": "exit 0",
        "caffeinate": 'shift\nexec "$@"',
        "docker": """
echo "$*" >> "$HOME/docker-calls"
if [ "$*" = "compose ps --status running -q postgres" ]; then
  case "$INITIAL_STATE" in
    running) echo container-id ;;
    unknown) exit 1 ;;
  esac
fi
exit 0
""",
    }.items():
        exe = bin_dir / name
        exe.write_text("#!/bin/sh\n" + body)
        exe.chmod(0o755)
    env = {**os.environ, "HOME": str(tmp_path), "INITIAL_STATE": initial_state}
    subprocess.run(["bash", str(runner)], env=env, check=True, capture_output=True)
    calls = (tmp_path / "docker-calls").read_text().splitlines()
    assert ("compose up -d postgres" in calls) == (initial_state != "running")
    assert ("compose stop postgres" in calls) == (initial_state == "stopped")
