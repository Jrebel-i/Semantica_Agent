"""Celery worker application configured to dispatch only job_id via Redis."""

from celery import Celery

from semantica_agent.config import Settings, get_settings
from semantica_agent.db.engine import create_db_engine
from semantica_agent.modules.jobs.usecases import run_claimed_job


def create_celery_app(settings: Settings | None = None) -> Celery:
    """Build a Celery app backed by Redis broker and PostgreSQL/SQLAlchemy job state."""
    resolved = settings or get_settings()
    celery = Celery("semantica_agent", broker=resolved.redis_url)
    celery.conf.update(
        task_acks_late=True,
        worker_prefetch_multiplier=1,
        task_reject_on_worker_lost=True,
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        timezone="UTC",
        enable_utc=True,
    )

    @celery.task(name="semantica.execute_job", shared=False)
    def execute_job_task(job_id: str) -> str:
        engine = create_db_engine(resolved.database_url)
        engine.update_execution_options(zone_a_root=resolved.resolved_zone_a_snapshot_root)
        try:
            return run_claimed_job(
                engine,
                job_id,
                settings=resolved,
                lease_seconds=resolved.job_lease_seconds,
            )
        finally:
            engine.dispose()

    return celery


def dispatch_job_via_celery(settings: Settings, job_id: str) -> None:
    """Enqueue only job_id onto Celery/Redis broker with bounded producer timeouts."""
    celery = create_celery_app(settings)
    celery.conf.update(
        broker_connection_timeout=5,
        broker_transport_options={
            "socket_connect_timeout": 5,
            "socket_timeout": 10,
            "max_retries": 0,
        },
    )
    celery.send_task("semantica.execute_job", args=[job_id], retry=False)
