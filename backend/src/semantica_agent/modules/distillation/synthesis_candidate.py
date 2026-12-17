"""Validate a complete synthesis candidate without persisting a draft or touching Zone C."""

from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.modules.semantics.batch_validator import (
    BatchFileChangeInput,
    BatchValidationResult,
    validate_zone_c_batch_overlay,
)
from semantica_agent.modules.semantics.promotions import pending_history
from semantica_agent.modules.semantics.usecases import _ScenarioDocuments
from semantica_agent.modules.semantics.validator import require_writable_zone_c_path

from .evidence_ledger import Run, coverage, invalid
from .evidence_sources import reauthorize
from .usecases import _load_baseline_file_records


def validate_candidate(
    db: Session,
    run: Run,
    *,
    user_id: str,
    settings: Settings,
    changes: list[BatchFileChangeInput],
) -> BatchValidationResult:
    """Recheck the persisted run and validate the whole revision against its project tree."""
    expected_version, project_id = run.version, run.project_id
    # Production sessions disable autoflush. Refreshing first could erase a pending blocker.
    db.flush()
    locked = db.info.get("synthesis_locked") == (db.get_transaction(), run.run_id)
    live = db.get(Run, run.run_id, with_for_update=not locked, populate_existing=True)
    if (
        not live
        or live.version != expected_version
        or live.project_id != project_id
        or live.frozen.get("project_id") != project_id
    ):
        raise invalid()
    reauthorize(db, user_id=user_id, settings=settings, frozen=live.frozen)
    # Overlay validation also runs while computing destinations. Publication and approval
    # require the final per-statement routes and independently recheck their targets.
    if (
        live.phase != "merged"
        or live.blocker
        or coverage(db, live.run_id, before_routing=True)["blocked"]
    ):
        raise invalid()
    for item in changes:
        require_writable_zone_c_path(item.file_path)
    result = validate_zone_c_batch_overlay(
        pending_history=lambda refs: pending_history(db, project_id, refs),
        baseline_files=_load_baseline_file_records(db, project_id),
        project_type=live.frozen["project_type"],
        changes=changes,
        resolve_documents=_ScenarioDocuments(db, project_id, live.frozen["a_snapshot_ref"]),
    )
    if not result.valid:
        first = result.issues[0]
        raise AppError(
            status_code=422,
            code=first.code,
            message=first.message,
            data={"issues": [issue.to_dict() for issue in result.issues]},
        )
    reauthorize(db, user_id=user_id, settings=settings, frozen=live.frozen)
    return result
