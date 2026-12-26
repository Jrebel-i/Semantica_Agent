"""Isolated Redis and Celery check invoked by test_production.py after migration."""

import os
import secrets
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine
from semantica_agent.modules.jobs import usecases as jobs
from semantica_agent.modules.jobs.celery_app import create_celery_app, dispatch_job_via_celery

# Hold a real worker after its first claim, before the transaction publishing the effect.
# Register the synthetic handler only in the isolated worker, never in project code.
WORKER_CONFIG = """
import time
from semantica_agent.modules.jobs.usecases import DEFAULT_HANDLERS

worker_pool = "solo"
worker_concurrency = 1

def pause(job):
    if job.attempt == 1:
        time.sleep(180)
    return DEFAULT_HANDLERS["system.noop"](job)

DEFAULT_HANDLERS["system.probe_pause"] = pause
"""


@contextmanager
def running(*command, **env):
    with subprocess.Popen(command, env=os.environ | env) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()


def wait_for(process, condition):
    deadline = time.monotonic() + 90
    while not condition():
        assert process.poll() is None, f"{process.args[0]} stopped unexpectedly"
        assert time.monotonic() < deadline, f"Timeout waiting for {process.args[0]}"
        time.sleep(0.1)


def exercise(settings):
    db = create_db_engine(settings.database_url)
    app = create_celery_app(settings)
    name = "celery@" + socket.gethostname()

    def send(job_id):
        dispatch_job_via_celery(settings, job_id)

    def submit(key, kind="system.noop"):
        payload = jobs.SubmitJobInput(kind=kind, dedupe_key=key, payload={"probe": key})
        return jobs.submit_job(db, payload).job_id

    def enqueue(key, kind="system.noop"):
        job_id = submit(key, kind)
        assert jobs.dispatch_pending_job(db, job_id, send, settings=settings)
        return job_id

    def state(job_id):
        return jobs.get_job_detail(db, job_id)

    @contextmanager
    def worker():
        with running(
            Path(sys.prefix) / "bin/semantica-worker",
            CELERY_CONFIG_MODULE="probe_config",
            PYTHONPATH=str(Path.cwd()),
        ) as child:
            wait_for(
                child,
                lambda: {name: {"ok": "pong"}} in app.control.ping(destination=[name], timeout=3),
            )
            print(f"Worker pid={child.pid} replied to its targeted ping", flush=True)
            yield child

    try:
        with worker() as first:
            original = enqueue("duplicate")
            for _ in range(2):
                send(original)
            interrupted = enqueue("interrupted", "system.probe_pause")
            wait_for(first, lambda: state(interrupted).state == "running")
            assert state(interrupted).attempt == 1 and state(interrupted).business_effect_count == 0
            first.kill()
            first.wait(timeout=10)
            stopped_at = time.monotonic()
            print("Stopped the first worker during attempt 1, before any effect", flush=True)

        backlog = enqueue("backlog")
        assert state(backlog).state == "queued"
        pending = submit("pending")
        with worker() as second:
            wait_for(second, lambda: state(backlog).state == "succeeded")
            # Wait out the short lease if this machine started the replacement faster.
            wait_for(second, lambda: time.monotonic() >= stopped_at + settings.job_lease_seconds)
            outcome = jobs.scan_and_recover_jobs(db, send, settings=settings)
            assert outcome.dispatched_pending == 1 and outcome.requeued_expired == 1, outcome
            assert set(outcome.recovered_job_ids) == {interrupted, pending}
            send(interrupted)
            last = enqueue("barrier")
            wait_for(second, lambda: state(last).state == "succeeded")
            for job in (original, interrupted, backlog, pending, last):
                result = state(job)
                assert result.state == "succeeded" and result.business_effect_count == 1
                assert result.attempt == (2 if job == interrupted else 1)
                assert result.result["echo"] == {"probe": result.dedupe_key}
                print(f"{result.dedupe_key} succeeded, attempt={result.attempt}, effects=1")
    finally:
        db.dispose()
        app.close()


if __name__ == "__main__":
    root = Path.home()
    assert Path.cwd() == root / "backend" and Path(sys.prefix) == Path.cwd() / ".venv"
    assert os.environ["SEMANTICA_DATABASE_URL"] == f"sqlite:///{root / 'db.sqlite3'}"
    assert os.environ["SEMANTICA_APP_ENV"] == "test" and Path(sys.argv[1]).is_absolute()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        host, port = sock.getsockname()
    password = secrets.token_hex(24)
    config = root / "redis.conf"
    config.write_text(
        f"bind {host}\nport {port}\nprotected-mode yes\nrequirepass {password}\n"
        'daemonize no\nsave ""\nappendonly no\n'
    )
    Path("probe_config.py").write_text(WORKER_CONFIG)
    os.environ.update(
        SEMANTICA_REDIS_URL=f"redis://:{password}@{host}:{port}/0", SEMANTICA_JOB_LEASE_SECONDS="5"
    )
    with running(sys.argv[1], config) as broker:

        def ready():
            with socket.socket() as conn:
                return conn.connect_ex((host, port)) == 0

        wait_for(broker, ready)
        exercise(Settings())
