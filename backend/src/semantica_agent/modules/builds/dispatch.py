"""Periodic build and personal query outbox dispatch and expired worker recovery."""

import logging

from sqlalchemy import Engine, select

from semantica_agent.config import Settings, get_settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.jobs.celery_app import dispatch_job_via_celery
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import BUSINESS_KINDS, scan_and_recover_jobs
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.publication import lock_project

from .events import drain
from .models import Build, CurrentRelease


def _recover_adoptions(engine):
    """Repair missed runtime writes after the builder committed the release pointer."""
    from ..distillation.feedback import Feedback
    from ..distillation.feedback_receipts import pending_adoptions, snapshot_published_adoptions

    factory = create_session_factory(engine)
    active = (
        select(CurrentRelease.project_id, CurrentRelease.release_id)
        .join(Project, Project.project_id == CurrentRelease.project_id)
        .where(Project.status == "active")
    )
    pending = pending_adoptions().where(Feedback.project_id == CurrentRelease.project_id)
    with factory() as db:
        projects = db.scalars(active.where(pending.exists())).all()
    for pid in projects:
        try:
            with factory.begin() as db:
                lock_project(db, pid)
                current = db.execute(active.where(CurrentRelease.project_id == pid)).first()
                if current:
                    snapshot_published_adoptions(db, project_id=pid, release_id=current.release_id)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Adoption recovery skipped project=%s code=%s", pid, type(exc).__name__
            )


def dispatch(engine: Engine, settings: Settings):
    from semantica_agent.modules.distillation.evolution.verification import reconcile_due_alignments
    from semantica_agent.modules.query.result_export import expire
    from semantica_agent.modules.warehouse.usecases import reconcile_delivered_batches

    reconcile_delivered_batches(engine, settings)
    reconcile_due_alignments(engine)
    _recover_adoptions(engine)
    expire(engine, settings)
    drain(engine.execution_options(outbox_draining=True), settings)
    business_filter = (
        (BackgroundJob.kind == "s07_build") & BackgroundJob.job_id.in_(select(Build.job_id))
    ) | BackgroundJob.kind.in_(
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
    )
    # Recover stale queued / expired running / previously-attempted or broker-failed
    # non-business jobs, while preserving explicit deferred_outbox (attempt==0, lease_token=None).
    non_business_recovery = BackgroundJob.kind.not_in(BUSINESS_KINDS) & (
        BackgroundJob.state.in_(("queued", "running"))
        | (BackgroundJob.attempt > 0)
        | (BackgroundJob.lease_token == "redeliver")
    )
    return scan_and_recover_jobs(
        engine,
        lambda jid: dispatch_job_via_celery(settings, jid),
        settings=settings,
        job_filter=business_filter | non_business_recovery,
    )


if __name__ == "__main__":
    settings = get_settings()
    engine = create_db_engine(settings.database_url)
    try:
        dispatch(engine, settings)
    finally:
        engine.dispose()
