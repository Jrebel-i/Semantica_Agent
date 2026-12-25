from .contracts import AuditDefect


def index_sources(rows, allowed, *, complete=True):
    by_id = {r.source_id: r for r in rows}
    if (
        len(by_id) != len(rows)
        or by_id.keys() - set(allowed)
        or (complete and set(allowed) != by_id.keys())
    ):
        raise ValueError("来源缺失、重复或越界")
    return by_id


def validate_coverage(sources, claims, coverage):
    rows = index_sources(coverage, sources)
    seen = set()
    for key, source in sources.items():
        row = rows[key]
        ids = [c.id for c in claims[key]]
        if (
            len(ids) != len(set(ids))
            or seen.intersection(ids)
            or sorted(row.rule_ids) != sorted(ids)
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
            if not matches or len(matches) != len(set(matches)) or not set(matches) <= mentions:
                raise ValueError("无效提及关联")
            linked.update(matches)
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
    expected = [o.id for o in inventory.obligations] if inventory else []
    actual = {d.obligation_id: d.disposition for d in verdict.dispositions}
    if (
        len(set(expected)) != len(expected)
        or len(actual) != len(verdict.dispositions)
        or actual.keys() - set(expected)
    ):
        raise ValueError("义务引用重复或越界")
    return [
        AuditDefect(
            code="CONDITION_OMISSION" if actual.get(o.id) == "DISTORTED" else "MISSING_OBLIGATION",
            severity="SUBSTANTIVE",
            quote=o.source_span,
        )
        for o in (inventory.obligations if inventory else [])
        if actual.get(o.id) != "COVERED"
    ]
