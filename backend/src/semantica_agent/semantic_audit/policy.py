from .contracts import QuorumDecision
from .coverage import index_sources, inventory_defects


def evaluate_quorum(
    source_ids,
    audits_by_verifier,
    *,
    required_verifiers,
    inventories_by_verifier=None,
    deterministic_defects_by_source=None,
) -> QuorumDecision:
    sources = set(source_ids)
    roles = tuple(required_verifiers)
    if not 1 <= len(roles) <= 2 or len(set(roles)) != len(roles):
        raise ValueError("需要一至两个独立核验角色")
    defects = {s: list((deterministic_defects_by_source or {}).get(s, ())) for s in sources}
    hints = {s: [] for s in sources}
    blocked, repair = set(), set()
    inventories = {
        role: index_sources((inventories_by_verifier or {}).get(role, []), sources, complete=False)
        for role in roles
    }
    high_risk = set().union(*inventories.values())
    for role in roles:
        response = audits_by_verifier.get(role)
        votes = index_sources(response.verdicts, sources, complete=False) if response else {}
        for key in sources:
            vote = votes.get(key)
            inventory = inventories[role].get(key)
            if not vote or (key in high_risk and not inventory):
                blocked.add(key)
                continue
            if vote.verdict in ("FAIL_BLOCKING", "INCOMPLETE"):
                blocked.add(key)
            if vote.verdict == "FAIL_REPAIRABLE":
                repair.add(key)
            defects[key].extend(vote.defects)
            defects[key].extend(inventory_defects(inventory, vote))
            hints[key].extend(vote.repair_hints)
    repair.update(
        key for key, items in defects.items() if any(d.severity == "SUBSTANTIVE" for d in items)
    )
    return QuorumDecision(
        frozenset(sources - blocked - repair),
        frozenset(repair - blocked),
        frozenset(blocked),
        defects,
        hints,
    )
