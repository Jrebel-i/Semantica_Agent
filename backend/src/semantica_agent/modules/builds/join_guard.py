"""Runtime checks are subtractive. Only a new reviewed publication can add a path."""

from collections import defaultdict

from semantica_agent.modules.semantics.join_proofs import report_for

from .diff import _walk


def join_blocks(session, project, inputs, *, actor_user_id, permission):
    proofs = inputs.get("join_proofs", {})
    if not proofs:
        return {}
    edges = defaultdict(set)
    for ref, item in inputs["evidence"].items():
        for key in item["sources"]:
            edges[key].add(ref)
    current = proofs
    if (project.git_head or "empty_tree") != inputs["c_commit"]:
        from semantica_agent.modules.semantics.ledger import _current_files, analyze
        from semantica_agent.modules.semantics.validator import load_zone_c

        docs = {
            path: load_zone_c(path, row.yaml_content)
            for path, row in _current_files(session, project.project_id).items()
            if row.layer == "semantic"
        }
        assets = analyze(
            session, project, docs, inputs["b_version"], include_yaml=False,
            actor_user_id=actor_user_id, grain_permission=permission,
        )
        current = {k: a.join_proof for k, a in assets.items() if a.join_proof}
    disabled = {}
    for ref, proof in proofs.items():
        try:
            scope = proof["scope"]
            if (
                current.get(ref) != proof
                or scope["project_id"] != project.project_id
                or (
                    scope["batch_id"] != inputs["b_version"]
                    or scope["ref"] != ref
                    or scope["source_sha256"] != inputs["manifest_sha256"]
                )
            ):
                raise ValueError("已审关联或数据来源已变化")
            report = report_for(session, scope, proof["report_sha256"])
            if any(proof[k] != v for k, v in report.items()):
                raise ValueError("关联证明摘要不符")
        except ValueError as exc:
            for target in _walk(edges, [ref]):
                disabled.setdefault(target, []).append((ref, proof["report_sha256"], str(exc)))
    return disabled
