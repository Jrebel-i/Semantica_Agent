import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_agents_size.py"


def run_check(directory: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=directory,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("char", ["a", "é", "汉", "🚀"])
def test_agents_size_limit(tmp_path: Path, char: str) -> None:
    agents = tmp_path / "AGENTS.md"
    unit = char.encode()
    count, padding = divmod(16000, len(unit))
    exact = unit * count + b"a" * padding
    agents.write_bytes(exact)
    assert run_check(tmp_path).returncode == 0
    agents.write_bytes(exact + b"a")
    result = run_check(tmp_path)
    assert result.returncode != 0
    assert "16001" in result.stderr


def test_repository_agents_size() -> None:
    assert run_check(ROOT).returncode == 0
