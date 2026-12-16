"""Two independent, bounded reads of each source group followed by one reduction layer."""

import http.client
from hashlib import sha256

from sqlalchemy import select

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.documents.migrator import DualModelCallError
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.request_budget import BudgetError

from . import evidence_ledger as ledger
from . import semantic_batches, semantic_extract, semantic_reduce
from .evidence_identity import evidence_fingerprint, semantic_fingerprint
from .evidence_sources import iter_sources, reauthorize

_FAILURES = (
    BudgetError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    RecursionError,
    TimeoutError,
    OSError,
    http.client.HTTPException,
    DualModelCallError,
)


def _inputs(engine, settings, run):
    with create_session_factory(engine)() as db:
        expected = {
            row.fingerprint: row.status
            for row in db.scalars(
                select(ledger.Evidence).where(ledger.Evidence.run_id == run.run_id)
            )
        }
    sources = {}
    for mention, anchor, text in iter_sources(
        engine, settings, user_id=run.user_id, frozen=run.frozen, target=run.target
    ):
        key = evidence_fingerprint(anchor, text)
        if key not in expected:
            raise ledger.invalid()
        if expected[key] != "PENDING":
            continue
        source = sources.setdefault(key, dict(id=key, anchor=anchor, text=text, mentions=[]))
        source["mentions"].append(
            {
                name: mention.get(name)
                for name in (
                    "mention_id",
                    "triage_category",
                    "mention_role",
                    "business_domain",
                    "applicable_scope",
                    "effective_from",
                    "effective_to",
                    "statement_type",
                    "unresolved_terms",
                )
            }
        )
    if set(sources) != {k for k, v in expected.items() if v == "PENDING"}:
        raise ledger.invalid()
    return list(sources.values())


def _extract(batch, target, calls):
    def parse(stage, request):
        return semantic_extract.validate_extract(target, batch.sources, calls(stage, request))

    primary, issues = parse("map", batch.generate)
    checked, other = parse("verify", batch.verify)
    for key, note in other.items():
        if issues.get(key, semantic_extract.BATCH_CONFLICT) == semantic_extract.BATCH_CONFLICT:
            issues[key] = note
    verified = {}
    for src in batch.sources:
        key = src["id"]
        if key in issues and issues[key] != semantic_extract.BATCH_CONFLICT:
            continue
        left = {semantic_fingerprint(r): r for r in primary[key]}
        if not left or set(left) != {semantic_fingerprint(r) for r in checked[key]}:
            issues[key] = "独立核验未能复现全部规则"
        else:
            verified[key] = list(left.values())
    return verified, issues


def _links(rules, status, reason):
    return {
        key: [
            dict(
                rule=r.model_dump(),
                status=status,
                reason=reason,
                mention_ids=[m["mention_id"] for m in mentions if semantic_extract._aligned(m, r)],
            )
            for r in values
        ]
        for key, (values, mentions) in rules.items()
        if values
    }


def _save(engine, settings, run, calls, rules, issues, blocker):
    with create_session_factory(engine).begin() as db:
        live = db.get(ledger.Run, run.run_id, with_for_update=True)
        if (
            not live
            or live.version != run.version
            or live.phase != "discovered"
            or live.proposal_id
        ):
            raise ledger.invalid()
        reauthorize(db, user_id=live.user_id, frozen=live.frozen, settings=settings)
        if calls:
            live.usage = calls.usage
            live.config = dict(
                models=[
                    dict(model=m.model, version=m.version, budget=m.window.version)
                    for m in calls.models
                ],
                prompt=sha256(semantic_extract.MAP_SYSTEM.encode()).hexdigest(),
            )
        db.flush()
        for status, reason in (
            ("EXTRACTED", "原文规则已提取"),
            ("VERIFIED", "独立核验一致"),
            ("MERGED", "已归并到候选规则"),
        ):
            eligible = {}
            for key, values in rules.items():
                row = db.get(ledger.Evidence, (live.run_id, key))
                if row.status == "CONFLICTED":
                    continue
                if status == "MERGED" and (key in issues or blocker or row.status != "VERIFIED"):
                    continue
                eligible[key] = values, row.mentions
            if eligible:
                ledger.change(
                    db,
                    live,
                    _links(eligible, status, reason),
                    user_id=live.user_id,
                    expected_version=live.version,
                    settings=settings,
                )
        live.version += 1
        for key, reason in issues.items():
            item = db.get(ledger.Evidence, (live.run_id, key))
            if item.status == "CONFLICTED":
                continue
            item.reason = reason
            if item.rules and reason == semantic_reduce._CONFLICT:
                item.status = "CONFLICTED"
                item.rules = [dict(link, status="CONFLICTED", reason=reason) for link in item.rules]
            ledger._record(db, live, item, live.user_id)
        db.flush()
        stats = ledger.coverage(db, live.run_id)
        live.blocker = blocker or ("仍有来源或规则待核实" if stats["blocked"] else None)
        live.phase = "blocked" if live.blocker else "merged"
        live.updated_at = _utc_now()
    return live


def analyze(engine, settings, run_id, *, client=None):
    """Internal operation on a newly discovered run. Never create or approve a proposal."""
    with create_session_factory(engine)() as db:
        run = db.get(ledger.Run, run_id)
        if not run or run.phase != "discovered" or run.proposal_id:
            raise ledger.invalid()
        reauthorize(db, user_id=run.user_id, frozen=run.frozen, settings=settings)
    sources = _inputs(engine, settings, run)
    rules = {}
    issues = {}
    calls = None
    blocker = None
    try:
        if not sources:
            return _save(engine, settings, run, None, {}, {}, run.blocker or "没有待提取的可用证据")
        calls = semantic_batches.Calls(engine, settings, run, client)
        for index, batch in enumerate(semantic_batches.plan(run.target, sources, calls.models)):
            if index >= 6:
                blocker = "已达到本次六批额度，仍有证据待续扫"
                break
            try:
                verified, pending = _extract(batch, run.target, calls)
            except BudgetError:
                raise
            except _FAILURES:
                issues.update({s["id"]: "提取或独立核验不完整，请回读原文" for s in batch.sources})
            else:
                rules.update(verified)
                issues.update(pending)
        if rules and not blocker:
            model = calls.models[0]
            merged, review = semantic_reduce.reduce_rules(
                rules, window=model.window, model=model.model, invoke=calls
            )
            issues.update(review)
            for key, values in rules.items():
                if any(semantic_fingerprint(r) not in merged for r in values):
                    issues.setdefault(key, "归并未覆盖全部规则")
        calls.check()
    except BudgetError:
        blocker = "窗口、输出或累计预算不足，请核对未完成的批次"
    except _FAILURES:
        blocker = "平台模型不可用或归并未完成"
    return _save(engine, settings, run, calls, rules, issues, blocker)
