from .contracts import AuditDefect


def index_sources(rows, allowed, *, complete=True):
    keys = tuple(allowed)
    remaining = set(keys)
    if len(remaining) != len(keys):
        raise ValueError("来源缺失、重复或越界")
    by_id = {}
    for row in rows:
        if row.source_id not in remaining:
            raise ValueError("来源缺失、重复或越界")
        remaining.remove(row.source_id)
        by_id[row.source_id] = row
    if complete and remaining:
        raise ValueError("来源缺失、重复或越界")
    return by_id


def validate_coverage(sources, claims, coverage):
    rows = index_sources(coverage, sources)
    seen = set()
    for key, source in sources.items():
        row = rows[key]
        ids = {c.id for c in claims[key]}
        if (
            len(ids) != len(claims[key])
            or not seen.isdisjoint(ids)
            or len(ids) != len(row.rule_ids)
            or ids != set(row.rule_ids)
        ):
            raise ValueError("规则与来源映射不符")
        seen.update(ids)
        if not ids and not (row.pending_reason or row.exclusion_basis or "").strip():
            raise ValueError("缺少来源去向")
        mentions = {m["mention_id"] for m in source["mentions"]}
        linked = set()
        for claim in claims[key]:
            matches = claim.mention_ids
            if matches is None and len(mentions) == 1:
                matches = claim.mention_ids = list(mentions)
            unique = set(matches or ())
            if not unique or len(matches) != len(unique) or not unique <= mentions:
                raise ValueError("无效提及关联")
            linked.update(unique)
        if ids and linked != mentions:
            raise ValueError("提及覆盖不完整")


def validate_dispositions(
    inventory, verdict, *, allowed_claim_ids: set[str], require_complete=True
):
    defects = inventory_defects(inventory, verdict)
    if inventory and inventory.source_id != verdict.source_id:
        raise ValueError("来源关联不完整")
    if require_complete and len(verdict.dispositions) != (
        len(inventory.obligations) if inventory else 0
    ):
        raise ValueError("义务关联不完整")
    for row in verdict.dispositions:
        ids = set(row.claim_ids)
        if (
            len(ids) != len(row.claim_ids)
            or not ids <= allowed_claim_ids
            or (row.disposition == "COVERED" and not ids)
            or (row.disposition == "MISSING" and ids)
        ):
            raise ValueError("义务关联越界")
    if verdict.verdict == "PASS" and (
        defects or any(d.severity == "SUBSTANTIVE" for d in verdict.defects)
    ):
        raise ValueError("无效通过裁决")


def inventory_defects(inventory, verdict):
    obligations = inventory.obligations if inventory else ()
    expected = {o.id for o in obligations}
    actual = {d.obligation_id: d.disposition for d in verdict.dispositions}
    if (
        len(expected) != len(obligations)
        or len(actual) != len(verdict.dispositions)
        or not actual.keys() <= expected
    ):
        raise ValueError("义务引用重复或越界")
    return [
        AuditDefect(
            code="CONDITION_OMISSION" if actual.get(o.id) == "DISTORTED" else "MISSING_OBLIGATION",
            severity="SUBSTANTIVE",
            quote=o.source_span,
        )
        for o in obligations
        if actual.get(o.id) != "COVERED"
    ]
