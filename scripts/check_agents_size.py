from pathlib import Path
import sys


MAX_AGENTS_BYTES = 16000


def check_agents_size(root: Path) -> tuple[bool, int]:
    """Return whether AGENTS.md in root stays within the 16,000 byte limit."""
    agents_path = root / "AGENTS.md"
    size = agents_path.stat().st_size
    return size <= MAX_AGENTS_BYTES, size


if __name__ == "__main__":
    ok, size = check_agents_size(Path.cwd())
    if not ok:
        print(f"AGENTS.md is {size} bytes; maximum is {MAX_AGENTS_BYTES}", file=sys.stderr)
        sys.exit(1)
