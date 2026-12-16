"""SQLite-only test configuration shared by publication and health checks."""


def fixture_config() -> dict:
    return {"backend": "local", "model": "local-sha256-v1", "dim": 32, "services": {}}
