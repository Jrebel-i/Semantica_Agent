"""Two independent, bounded reads of each source group followed by one reduction layer."""

import http.client
from collections import Counter
from itertools import batched

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory, database_session
from semantica_agent.modules.documents.migrator import DualModelCallError
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.request_budget import BudgetError

from . import evidence_ledger as ledger
from . import semantic_batches, semantic_extract, semantic_reduce, semantic_verify
from . import synthesis_records as records
from .evidence_identity import (
    Narrative,
    evidence_fingerprint,
    parse_statement,
    semantic_fingerprint,
)
from .evidence_sources import iter_sources
from .semantic_wire import UNRESOLVED_CONTEXT_REASON
from .synthesis_review import clear_run_blocker, set_run_blocker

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


def _inputs(engine, settings, run, user_id):
    with database_session(engine) as db:
        pending = [
            dict(id=row.fingerprint, anchor=row.anchor, mentions=row.mentions)
            for row in db.scalars(
                select(ledger.Evidence).filter_by(run_id=run.run_id, status="PENDING")
            )
        ]
    pending.sort(key=semantic_batches.order)
    if not pending:
        return []
    return _pending(engine, settings, run, user_id, pending)


def _pending(engine, settings, run, user_id, pending):
    rank = {
        (s["anchor"]["doc_id"], m["mention_id"]): i
        for i, s in enumerate(pending)
        for m in s["mentions"]
    }
    legacy = settings.stage2_verification_protocol == "legacy"
    stream = iter_sources(
        engine,
        settings,
        user_id=user_id,
        frozen=run.frozen,
        target=run.target,
        rank=rank,
        semantic_annotations=legacy,
        include_readonly_context=not legacy,
    )
    for row in pending:
        source = dict(id=row["id"], anchor=row["anchor"], mentions=[])
        for _ in row["mentions"]:
            item = next(stream, None)
            if item is None:
                raise ledger.invalid()
            mention, anchor, text = item
            if evidence_fingerprint(anchor, text) != row["id"]:
                raise ledger.invalid()
            source["text"] = text
            if mention.get("_source_kind"):
                source["source_kind"] = mention["_source_kind"]
            if mention.get("_table_header"):
                source["table_header"] = mention["_table_header"]
            if mention.get("_readonly_context"):
                source["readonly_context"] = mention["_readonly_context"]
            if mention.get("_section_title"):
                source["section_title"] = mention["_section_title"]
            if mention.get("_next_line") is not None:
                source["next_line"] = mention["_next_line"]
            if mention.get("_variant_title"):
                source["variant_title"] = mention["_variant_title"]
            if mention.get("_source_titles"):
                source["source_titles"] = mention["_source_titles"]
            if (
                legacy
                and mention.get("triage_category") == "SKIP_DISTILL"
                and not mention.get("statement_type")
            ):
                mention = dict(mention, statement_type="skip")
            source["mentions"].append(
                dict(
                    ledger.mention_context(mention),
                    normalized_term=mention.get("normalized_term"),
                    summary_claim=mention.get("summary_claim"),
                    unresolved_terms=mention.get("unresolved_terms"),
                )
            )
        yield source
    if next(stream, None) is not None:
        raise ledger.invalid()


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
        left = [semantic_extract.stage2_agreement(src, r) for r in primary[key]]
        left_keys = [k for k, _ in left]
        right_keys = [semantic_extract.stage2_agreement_key(src, r) for r in checked[key]]
        if (
            not left_keys
            or None in left_keys
            or None in right_keys
            or Counter(left_keys) != Counter(right_keys)
        ):
            issues[key] = "独立核验未能复现全部规则"
        else:
            verified[key] = [rule for _, rule in left]
    return verified, issues


def _verified_mentions(sources, metadata, issues):
    """Bind each accepted rule to one unambiguous mention in its frozen source."""
    bindings = {}
    for source in sources:
        key = source["id"]
        if key in issues:
            continue
        counts = Counter(m.get("mention_id") for m in source["mentions"])
        for fingerprint, link in metadata.get(key, {}).items():
            ids = link.get("mention_ids")
            if isinstance(ids, list) and len(ids) == 1:
                mid = ids[0]
                if isinstance(mid, str) and mid.strip() and counts[mid] == 1:
                    bindings[key, fingerprint] = mid
    return bindings


def _reduce_verified_rules(structured, journal, sources, metadata, issues, run):
    return semantic_reduce.reduce_rules_v2(
        structured,
        journal=journal,
        verified_mentions=_verified_mentions(sources, metadata, issues),
        # Only this path has a fenced, task-wide check before routing.
        defer_cross_target_refs=(
            run.source == "migration"
            and run.frozen.get("project_type") == "warehouse"
            and bool(run.task_id)
        ),
    )


def _links(rules, status, reason, metadata=None):
    return {
        key: [
            dict(
                rule=r.model_dump(),
                status=status,
                reason=reason,
                **(
                    metadata[key][semantic_fingerprint(r)]
                    if metadata is not None
                    else dict(mention_ids=semantic_extract.matching_ids(mentions, r))
                ),
            )
            for r in values
        ]
        for key, (values, mentions) in rules.items()
        if values
    }


def _apply_issue(item, reason, *, v2, deferred):
    """Keep resumable rules and persist already decided conflicts across budget stops."""
    item.reason = reason
    if reason == semantic_reduce._CONFLICT:
        if item.rules:
            item.status = "CONFLICTED"
            item.rules = [dict(link, status=item.status, reason=reason) for link in item.rules]
    elif (
        v2
        and reason not in (semantic_reduce._LIMIT, semantic_reduce._BUDGET)
        and not (deferred and item.status == "VERIFIED")
    ):
        item.status = "PENDING"
        item.rules = []


def _preload_evidence(db, run_id, rules, issues):
    """Keep this run's evidence live across the three transitions and ledger.change lookups."""
    stmt = select(ledger.Evidence).filter_by(run_id=run_id)
    return {
        row.fingerprint: row
        for keys in batched(rules | issues, 500)
        for row in db.scalars(stmt.where(ledger.Evidence.fingerprint.in_(keys)))
    }


def _save(
    engine,
    settings,
    run,
    calls,
    rules,
    issues,
    blocker,
    job,
    *,
    hit_batch_limit=False,
    progressed=False,
    metadata=None,
    representatives=None,
    reduce_blocked=None,
    incomplete_batch=False,
):
    from .synthesis_control import budget_available, enqueue
    from .synthesis_worker import finish, on_terminal, pause_requested

    with create_session_factory(engine).begin() as db:
        from .synthesis_locks import lock_run

        aggregate = (
            run.source == "migration"
            and not run.proposal_id
            and run.frozen.get("project_type") == "warehouse"
        )
        live = lock_run(
            db,
            run.run_id,
            completing=not aggregate,
            completing_rules=rules,
            completing_metadata=metadata,
        )
        if not live or live.version != run.version or live.phase != run.phase:
            raise ledger.invalid()
        user_id = records.authorize(db, live, settings, job)
        pausing = job is not None and pause_requested(db, live)
        fatal_blocker = blocker
        if hit_batch_limit and not blocker:
            if (
                settings.synthesis_auto_continue
                and live.continuation_count >= settings.synthesis_max_continuations
            ):
                message = "已达到自动续扫上限，仍有证据待人工续扫"
            else:
                count = settings.synthesis_map_batches_per_job
                message = f"已达到本次{count}批额度，仍有证据待续扫"
            blocker = dict(kind="budget", code="BATCH_LIMIT", message=message)
        if calls and calls.usage:
            live.usage = calls.usage
        db.flush()
        check_continuation = (
            job is not None and hit_batch_limit and settings.synthesis_auto_continue
        )
        evidence = _preload_evidence(db, live.run_id, rules, issues)
        newly_verified = False
        for status, reason in (
            ("EXTRACTED", "原文规则已提取"),
            ("VERIFIED", "独立核验一致"),
            ("MERGED", "已归并到候选规则"),
        ):
            eligible = {}
            transitions = []
            for key, values in rules.items():
                row = evidence.get(key)
                if row.status in ("CONFLICTED", "MERGED") or (
                    row.status == "VERIFIED" and status != "MERGED"
                ):
                    continue
                if status == "MERGED" and (key in issues or blocker or row.status != "VERIFIED"):
                    continue
                eligible[key] = values, row.mentions
                if check_continuation and status != "MERGED" and row.status != status:
                    transitions.append(row)
            if eligible:
                ledger.change(
                    db,
                    live,
                    _links(eligible, status, reason, metadata),
                    user_id=user_id,
                    expected_version=live.version,
                    settings=settings,
                )
                if any(item.status == status for item in transitions):
                    newly_verified = True
        if representatives:
            ledger.consolidate(db, live, representatives, user_id)
        live.version += 1
        for key, reason in issues.items():
            item = evidence.get(key)
            if item.status == "CONFLICTED" and "PHYSICAL_LEAK" not in reason:
                continue
            _apply_issue(
                item,
                reason,
                v2=metadata is not None,
                deferred=reduce_blocked is not None and reduce_blocked.get(key) == reason,
            )
            ledger._record(db, live, item, user_id)
        db.flush()
        del evidence
        has_sent = records.has_sent_batches(db, live.run_id)
        if (
            live.config.get("partial_quarantine_enabled") is True
            and not any(reason.startswith(UNRESOLVED_CONTEXT_REASON) for reason in issues.values())
            and not (fatal_blocker or hit_batch_limit or has_sent or pausing or incomplete_batch)
            and not records.unconfirmed_request_ids(db, live.run_id)
        ):
            from .synthesis_quarantine import quarantine_pending

            quarantine_pending(db, live, user_id, issues)
        stats = ledger.coverage(db, live.run_id, before_routing=True)
        clear_run_blocker(live)
        live.phase = "merged"
        conflicted = stats["by_status"]["CONFLICTED"] and any(
            row.rules
            for row in db.scalars(
                select(ledger.Evidence).filter_by(run_id=live.run_id, status="CONFLICTED")
            )
        )
        if blocker:
            set_run_blocker(live, **blocker)
        elif incomplete_batch or any(
            reason.endswith((" · INCOMPLETE", " · PHYSICAL_LEAK")) for reason in issues.values()
        ):
            set_run_blocker(
                live,
                kind="technical",
                code="EXTRACTION_INCOMPLETE",
                message="提取或独立核验不完整，请回读原文",
            )
        elif limit := next(
            (r for r in issues.values() if r in (semantic_reduce._LIMIT, semantic_reduce._BUDGET)),
            None,
        ):
            set_run_blocker(live, kind="budget", code="REDUCE_LIMIT", message=limit)
        elif conflicted:
            set_run_blocker(
                live,
                kind="conflict",
                code="RULE_CONFLICT",
                message="业务分歧 · 两阶段已核实双方原文，请核对范围、有效期和口径",
            )
        elif stats["blocked"]:
            set_run_blocker(
                live, kind="evidence", code="EVIDENCE_MISSING", message="仍有来源或规则待核实"
            )
        live.updated_at = _utc_now()
        can_auto_continue = (
            check_continuation
            and live.continuation_count < settings.synthesis_max_continuations
            and not issues
            and not stats["by_status"]["CONFLICTED"]
            and not pausing
            and not has_sent
            and budget_available(db, live)
            and (
                newly_verified
                or (progressed and records.has_durable_job_progress(db, live.run_id, job.job_id))
            )
        )
        if can_auto_continue:
            live.phase = "queued"
            clear_run_blocker(live)
            live.continuation_count += 1
            finish(db, job, live, continued=True)
            enqueue(db, live, user_id)
        elif job:
            if pausing and not has_sent and not fatal_blocker:
                live.phase = "paused"
            on_terminal(db, live, settings, user_id)
            finish(db, job, live)
    return live


def _load_frozen_texts(engine, settings, run, user_id, rows):
    if not rows:
        return {}
    ordered = sorted(rows, key=semantic_batches.order)
    return {
        source["id"]: source["text"] for source in _pending(engine, settings, run, user_id, ordered)
    }


def _map_batches(journal, sources):
    target = journal.calls.run.target
    models = journal.calls.models
    roots = journal.load_or_save_map_plan()
    guidance = bool(journal.config.get("target_guidance"))
    if roots is None:
        batches = semantic_verify.plan(
            target, sources, models, caps=journal.partition_caps, guidance=guidance
        )
        journal.load_or_save_map_plan([semantic_verify.root_manifest(b) for b in batches])
        return batches
    indexed = {s["id"]: s for s in sources}
    if [k for root in roots for k in root["inputs"]] != list(indexed):
        raise ledger.invalid()
    batches = []
    for root in roots:
        group = [indexed[k] for k in root["inputs"]]
        batch = semantic_verify.extract_batch(target, group, models[0], guidance=guidance)
        if (
            semantic_verify.root_manifest(batch) != root
            or len(group) > journal.partition_caps["extract"]
        ):
            raise ledger.invalid()
        batches.append(batch)
    return batches


def _collect_run_restriction_records(db, run):
    ancestor_ids = records.eligible_ancestor_run_ids(db, run)
    attempt_ids = set()
    verified_payloads = []
    for rec in db.scalars(
        select(records.BatchRecord).where(
            records.BatchRecord.run_id.in_(ancestor_ids),
            records.BatchRecord.stage.in_(("extract", "repair")),
        )
    ):
        attempt_ids.update(
            records.extract_attempt_restricted_identifiers(rec.attempts, strict=True)
        )
        if rec.state == "verified":
            if (
                not isinstance(rec.result, dict)
                or not rec.result
                or records.digest(rec.result) != rec.checksum
            ):
                raise ledger.invalid()
            verified_payloads.append(rec.result)
    return attempt_ids, verified_payloads


class _SemanticJournal(records.Journal):
    """Freeze the actual role model alongside each request, including validation retries."""

    def _begin(self, *args, protocol_attempt=None, **kwargs):
        model = next(m.model for m in self.calls.models if m.role == kwargs["role"])

        def identity(attempts):
            fields = protocol_attempt(attempts) if protocol_attempt else {}
            return {"model": model, **fields}

        return super()._begin(*args, protocol_attempt=identity, **kwargs)


def analyze(engine, settings, run_id, *, client=None, job=None):
    """Keep verified results across job leases and bounded Map allocations."""
    with create_session_factory(engine).begin() as db:
        from .synthesis_locks import lock_run

        run = lock_run(db, run_id)
        if not run or run.phase != ("queued" if job else "discovered"):
            raise ledger.invalid()
        user_id = records.authorize(db, run, settings, job)
        supplement = (
            db.scalar(
                select(records.Operation)
                .filter_by(run_id=run_id, action="supplement")
                .order_by(records.Operation.expected_version.desc())
                .limit(1)
            )
            if run.source == "migration"
            else None
        )
        hint = supplement.result["review"]["reason"] if supplement else None
        supplement_id = supplement.id if supplement else None
        ledger.require_new_verification_policy(settings)
        v2 = settings.stage2_verification_protocol == "semantic_v2"
        metadata = {} if v2 else None
        representatives = {}
        rules = {}
        conflicted_rules = {}
        discovered_restricted = set()
        verified_payloads = []
        frozen_rows = []
        existing_links = {}
        pending_keys = set()
        for item in db.scalars(select(ledger.Evidence).filter_by(run_id=run_id)):
            if item.status == "PENDING":
                pending_keys.add(item.fingerprint)
            if v2:
                frozen_rows.append(
                    dict(id=item.fingerprint, anchor=item.anchor, mentions=item.mentions)
                )
            if item.status in ("VERIFIED", "MERGED"):
                rules[item.fingerprint] = [parse_statement(link["rule"]) for link in item.rules]
            elif v2 and item.status == "CONFLICTED" and item.rules:
                conflicted_rules[item.fingerprint] = [
                    parse_statement(link["rule"]) for link in item.rules
                ]
            if v2 and item.status in ("VERIFIED", "MERGED", "CONFLICTED") and item.rules:
                existing_links[item.fingerprint] = item.rules
                metadata[item.fingerprint] = {
                    link["fingerprint"]: dict(
                        mention_ids=link["mention_ids"],
                        physical_evidence=link.get("physical_evidence", []),
                    )
                    for link in item.rules
                }
        if v2:
            attempt_ids, verified_payloads = _collect_run_restriction_records(db, run)
            discovered_restricted.update(attempt_ids)
    sources = (
        list(
            _pending(
                engine, settings, run, user_id, sorted(frozen_rows, key=semantic_batches.order)
            )
        )
        if v2 and frozen_rows
        else list(_inputs(engine, settings, run, user_id))
    )
    all_source_texts = None
    if v2:
        all_source_texts = {s["id"]: s["text"] for s in sources}
        for key, links in existing_links.items():
            discovered_restricted.update(
                semantic_verify.collect_restricted_from_links(
                    links, source_text=all_source_texts[key]
                )
            )
        for payload in verified_payloads:
            try:
                parsed_rec = semantic_verify.BatchSemanticExtractV2.model_validate(payload)
                discovered_restricted.update(
                    semantic_verify._batch_restricted(parsed_rec, source_texts=all_source_texts)
                )
            except (TypeError, ValueError) as exc:
                raise ledger.invalid() from exc
    issues = {}
    calls = None
    blocker = None
    hit_batch_limit = False
    incomplete_batch = False
    journal = None

    reduce_blocked = None
    durable_leaks = {}

    def persist_leaks(db, live):
        for key, reason in durable_leaks.items():
            item = db.get(ledger.Evidence, (live.run_id, key))
            if item.status in ("VERIFIED", "MERGED", "CONFLICTED"):
                item.status, item.rules, item.reason = "PENDING", [], reason
                ledger._record(db, live, item, user_id)

    def scrub_leaks(db=None, paused_run=None):
        if v2 and (rules or conflicted_rules):
            combined = {**conflicted_rules, **rules}
            for key, reason in semantic_verify.check_run_public_isolation(
                combined,
                metadata,
                extra_restricted=discovered_restricted,
                source_texts=all_source_texts,
            ).items():
                rules.pop(key, None)
                conflicted_rules.pop(key, None)
                issues[key] = reason
                if key in existing_links:
                    durable_leaks[key] = reason
        if paused_run is not None:
            persist_leaks(db, paused_run)

    def scrub_on_error(original):
        from .synthesis_worker import LEASE_LOST, check_guard_lease

        def authorization_failure(error):
            return error.code == LEASE_LOST or error.status_code in (401, 403)

        scrub_leaks()
        if not durable_leaks:
            return
        try:
            with create_session_factory(engine).begin() as db:
                live = lock_run(db, run_id)
                if not live or live.version != run.version or live.phase != run.phase:
                    raise ledger.invalid()
                records.authorize(db, live, settings, job)
                persist_leaks(db, live)
                if job:
                    db.flush()
                    check_guard_lease(db, job)
        except AppError as secondary:
            if not (authorization_failure(original) and authorization_failure(secondary)):
                raise

    try:
        if not pending_keys and not rules:
            scrub_leaks()
            return _save(
                engine,
                settings,
                run,
                None,
                {},
                issues,
                dict(kind="evidence", code="EVIDENCE_MISSING", message="没有待提取的可用证据"),
                job,
                metadata=metadata,
            )
        calls = semantic_batches.Calls(engine, settings, run, client, job)
        if v2:
            calls.policy.require_dual_verification()
        journal = _SemanticJournal(calls, job) if v2 else records.Journal(calls, job)
        journal.review_hint = hint
        journal.supplement_id = supplement_id
        if v2:
            journal.on_pause = scrub_leaks
        batches = (
            _map_batches(journal, sources)
            if v2
            else semantic_batches.plan(run.target, sources, calls.models, review_hint=hint)
        )
        for batch in batches:
            needed = pending_keys.intersection(s["id"] for s in batch.sources)
            if not needed:
                continue
            partial_issues = {}
            try:
                if v2:
                    updates = metadata.copy()
                    try:
                        verified, _ = semantic_verify.extract(
                            journal,
                            batch,
                            updates,
                            extra_restricted=discovered_restricted,
                            needed_keys=needed,
                            out_issues=partial_issues,
                        )
                    finally:
                        issues.update({k: v for k, v in partial_issues.items() if k in needed})
                    metadata.update({k: updates[k] for k in needed if k in verified})
                else:
                    verified, pending = journal.extract(batch, _extract)
                    issues.update({k: v for k, v in pending.items() if k in needed})
            except records.BatchLimit:
                hit_batch_limit = True
                break
            except BudgetError:
                raise
            except _FAILURES:
                # Wave nodes commit separately for replay. Only a completed extract can
                # supply the matching candidate and both roles' receipts for publication.
                incomplete_batch = True
                for k in needed:
                    issues.setdefault(k, "提取或独立核验不完整，请回读原文")
            else:
                rules.update({k: v for k, v in verified.items() if k in needed})
        scrub_leaks()
        if rules and not hit_batch_limit:
            model = calls.models[0]
            structured = {
                key: [r for r in values if not isinstance(r, Narrative)]
                for key, values in rules.items()
            }
            if v2 and structured:
                # Journal initialization restores the frozen revision on resumed jobs.
                if journal.config.get("reducer_revision") in semantic_reduce.EXCERPT_REVISIONS:
                    journal.source_texts = {
                        key: text
                        for key, text in (all_source_texts or {}).items()
                        if isinstance(text, str)
                    }
                representatives, review = _reduce_verified_rules(
                    structured, journal, sources, metadata, issues, run
                )
                merged = representatives
            elif not v2:
                merged, review = semantic_reduce.reduce_rules(
                    structured,
                    window=model.window,
                    model=model.model,
                    invoke=journal.reduce,
                    disable_thinking=getattr(model, "disable_thinking", False),
                )
            else:
                merged, review = {}, {}
            issues.update(review)
            for key, values in structured.items():
                if any(semantic_fingerprint(r) not in merged for r in values):
                    issues.setdefault(key, "归并未覆盖全部规则")
        calls.check()
    except semantic_reduce.ReducerProtocolError:
        blocker = dict(
            kind="technical",
            code="REDUCER_PROTOCOL_FAILED",
            message="归并响应未通过协议校验，请重试",
        )
    except semantic_batches.ModelPolicyChanged as exc:
        blocker = dict(kind="stale", code="MODEL_POLICY_CHANGED", message=str(exc))
    except records.StaleExecutionConfig as exc:
        blocker = dict(kind="technical", code="STALE_EXECUTION_CONFIG", message=str(exc))
    except BudgetError as exc:
        if isinstance(exc, semantic_reduce.ReduceBudgetError):
            reduce_blocked = exc.blocked
            issues.update(reduce_blocked)
        blocker = dict(
            kind="budget",
            code="BUDGET_EXHAUSTED",
            message="窗口、输出或累计预算不足，请核对未完成的批次",
        )
    except AppError as exc:
        if exc.code not in ("MODEL_POLICY_INVALID", "MODEL_WINDOW_UNKNOWN"):
            scrub_on_error(exc)
            raise
        blocker = dict(kind="technical", code=exc.code, message="平台模型不可用或归并未完成")
    except _FAILURES:
        blocker = dict(kind="technical", code="MODEL_FAILURE", message="平台模型不可用或归并未完成")
    scrub_leaks()
    try:
        return _save(
            engine,
            settings,
            run,
            calls,
            rules,
            issues,
            blocker,
            job,
            incomplete_batch=incomplete_batch,
            hit_batch_limit=hit_batch_limit and not blocker,
            progressed=bool(journal and journal.progressed),
            metadata=metadata,
            representatives=representatives,
            reduce_blocked=reduce_blocked,
        )
    except AppError as exc:
        scrub_on_error(exc)
        raise
