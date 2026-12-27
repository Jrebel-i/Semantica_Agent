"""Periodic build and personal query outbox dispatch and expired worker recovery."""

from sqlalchemy import Engine, select

from semantica_agent.config import Settings, get_settings
from semantica_agent.db.engine import create_db_engine
from semantica_agent.modules.jobs.celery_app import dispatch_job_via_celery
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import scan_and_recover_jobs

from .events import drain
from .models import Build


def dispatch(engine: Engine, settings: Settings):
    from semantica_agent.modules.query.result_export import expire

    expire(engine, settings)
    drain(engine.execution_options(outbox_draining=True), settings)
    return scan_and_recover_jobs(
        engine,
        lambda jid: dispatch_job_via_celery(settings, jid),
        settings=settings,
        job_filter=(
            (BackgroundJob.kind == "s07_build") & BackgroundJob.job_id.in_(select(Build.job_id))
        )
        | BackgroundJob.kind.in_(
            (
                "synthesis",
                "evaluation.case",
                "query.execute",
                "feedback.draft",
                "distillation.regenerate",
                "zone_a.migrate",
                "zone_c_commit",
                "evolution.auto_alignment",
            )
        ),
    )


if __name__ == "__main__":
    settings = get_settings()
    engine = create_db_engine(settings.database_url)
    try:
        dispatch(engine, settings)
    finally:
        engine.dispose()
