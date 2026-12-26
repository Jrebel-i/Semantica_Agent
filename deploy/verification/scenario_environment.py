"""Protect the local scenario browser and its database fixture from ambient settings."""

import os
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn
from semantica_agent.config import Settings


@contextmanager
def local_environment(home: Path):
    with pytest.MonkeyPatch.context() as env:
        for key in list(os.environ):
            if key.upper().startswith(("SEMANTICA_", "GIT_")):
                env.delenv(key)
        env.setenv("HOME", str(home))
        env.setenv("XDG_CONFIG_HOME", str(home / ".config"))
        env.setenv("GIT_CONFIG_NOSYSTEM", "1")
        env.setenv("KUBECONFIG", os.devnull)
        env.setitem(Settings.model_config, "env_file", None)
        yield env


@contextmanager
def browser_environment(home: Path):
    tools = Path(os.environ.get("SEMANTICA_TEST_PG_BIN", ""))
    if not tools.is_absolute() or not all(
        (tools / tool).is_file() and os.access(tools / tool, os.X_OK)
        for tool in ("initdb", "pg_ctl", "psql")
    ):
        pytest.fail("SEMANTICA_TEST_PG_BIN must point to an absolute PostgreSQL bin directory")

    with local_environment(home) as env:
        env.setenv("SEMANTICA_TEST_PG_BIN", str(tools))
        yield


@pytest.fixture(scope="module", autouse=True)
def isolated_environment(tmp_path_factory):
    """The module-scoped pg fixture itself starts TestClient during setup."""
    with browser_environment(tmp_path_factory.mktemp("home")):
        yield


@contextmanager
def serve(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="critical", access_log=False, lifespan="off")
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            deadline = time.monotonic() + 20
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.02)
            yield "http://127.0.0.1:" + str(sock.getsockname()[1])
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()
