"""Recover the last reviewed pending definition even after an intervening deletion."""

import json
import re
from datetime import date
from hashlib import sha256

import sqlglot
from sqlalchemy import select
from sqlglot import exp
from sqlglot.errors import SqlglotError

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation.models import DistillationRevision

from .models import ZoneCCommit
from .native import ontology_data
from .validator import load_strict_yaml


def dependencies_match(original, candidate):
    return list(original.get("depends_on_metrics", [])) == list(
        candidate.get("depends_on_metrics", [])
    )


CHECK_NAMES = {
    "formula_equivalence": "formula",
    "unit_equivalence": "unit",
    "scope_equivalence": "scope",
    "time_window_and_validity": "effective_window",
    "required_filters_equivalence": "required_filters",
    "exceptions_equivalence": "exceptions",
    "dependencies_equivalence": "dependencies",
    "null_and_rounding_semantics": "null_rounding",
}


def proof_digest(value):
    return sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    ).hexdigest()


def _intent(text):
    if re.search(r"比率|占比|比值|除以|比例|率$|\bratio\b", text, re.I):
        return "RATIO"
    patterns = {
        "AVG": r"平均|均值|\bavg\b",
        "MAX": r"最大|最高|\bmax\b",
        "MIN": r"最小|最低|\bmin\b",
        "COUNT": r"计数|笔数|次数|数量|总数|\bcount\b",
        "SUM": r"求和|汇总|总计|合计|\bsum\b",
    }
    matches = [name for name, pattern in patterns.items() if re.search(pattern, text, re.I)]
    if matches == ["COUNT"] and re.search("去重|distinct", text, re.I):
        return "COUNT_DISTINCT"
    return matches[0] if len(matches) == 1 else None


def reviewed_operand(formula):
    """Require a complete business label, never a substring such as 金额 in 支付金额."""
    text = re.split(r"[（(，,]", formula, maxsplit=1)[0].strip()
    return re.sub(
        r"^(?:去重)?(?:求和|汇总|总计|合计|平均|均值|最大|最高|最小|最低|计数|sum|avg|max|min|count)\s*",
        "",
        text,
        flags=re.I,
    ).strip()


_UNEXPLAINED_FORMULA = re.compile(
    r"[（()），,；;：:、+*/\-0-9<>!=]|减去|减|加上|加|乘以|乘|扣除|扣|剔除|剔|排除|排|"
    r"不(?!适用|限|固定)|非(?!空值)|未(?!核实|解决|绑定|知|指明|提供|明确|确认|声明|限定)|已|"
    r"只(?!数|均价|成本|价格|单价|重量|规格|装)|仅|(?<![不未期上下权无])限(?!文字说明)|"
    r"忽略(?!空值)|跳过|略过|舍弃|弃用|屏蔽|抹去|抹掉|作废|去掉|去除|除去|删去|删除|"
    r"赠品|免单|异常|无效|内部|外部|保留|退货|刷单|虚拟|冲销|红冲|"
    r"四舍五入|取整|舍入|小数|精度|精确到|"
    r"过滤|筛选|筛除|条件|须|需|必须|不得|禁止|严禁|"
    r"大于|小于|等于|超过|低于|高于|不少于|不超过|至少|最多|非零|非空|为(?:正|负|零|真|假|有效|空)|"
    r"正数|负数|才计入|才统计|才纳入|"
    r"有效|成功|失败|退款|取消|测试|再|后|看|且|或|"
    r"\b(?:minus|plus|less|times|exclud(?:e[ds]?|ing)|exclusion|except|without|omit(?:ted|ting)?|"
    r"skip(?:ped|ping)?|ignore[ds]?|ignoring|drop(?:ped|ping)?|internal|void|cancel(?:led|ed|ing)?|"
    r"refund(?:ed|s)?|round(?:ed|ing)?|precision|decimal|"
    r"only|where|filter|test|must|greater|positive|non[- ]?zero|valid|paid|active)\b",
    re.I,
)
_FORMULA_ADJUSTMENT = re.compile(
    r"减去|减|加上|加|乘以|乘|扣除|[+\-*]|\b(?:minus|plus|less|times)\b", re.I
)
_CLEAN_OPERAND = re.compile(r"^[A-Za-z_\u4e00-\u9fff]{1,12}$")
_RATIO_TOKEN = re.compile(r"除以|比率|占比|比值|比例|与|\bratio\b", re.I)


def _is_simple_formula(formula: str) -> bool:
    text = (formula or "").strip()
    if not text or _UNEXPLAINED_FORMULA.search(text):
        return False
    intent = _intent(text)
    if not intent:
        return False
    if intent == "RATIO":
        if re.fullmatch(r"(?:比率|占比|比值|比例|ratio)", text, re.I):
            return True
        if m := re.fullmatch(r"(.+?)(?:除以|与)(.+?)(?:的?(?:比率|占比|比值|比例))?", text):
            left, right = m.group(1).strip(), m.group(2).strip()
            return bool(
                _CLEAN_OPERAND.fullmatch(left)
                and _CLEAN_OPERAND.fullmatch(right)
                and not _RATIO_TOKEN.search(left)
                and not _RATIO_TOKEN.search(right)
            )
        return False
    operand = reviewed_operand(text)
    return not operand or (
        bool(_CLEAN_OPERAND.fullmatch(operand)) and not _RATIO_TOKEN.search(operand)
    )


def formula_matches(original, candidate, features=None):
    """Match the reviewed operation, column origins and additive roll-up semantics."""
    expression = candidate.get("expression")
    sql = expression.get("sql") if isinstance(expression, dict) else expression
    formula_text = original.get("business_formula") or ""
    intent = _intent(formula_text)
    bindings = candidate.get("bindings") or {}
    if (
        not intent
        or _FORMULA_ADJUSTMENT.search(formula_text)
        or (intent == "RATIO" and formula_text.count("除以") > 1)
        or not isinstance(sql, str)
        or not sql.strip()
    ):
        return False
    if isinstance(expression, dict) and expression.get("nonportable_dialects"):
        return False
    try:
        (root,) = sqlglot.parse(sql, read="doris")
    except (SqlglotError, ValueError, RecursionError):
        return False
    if not root or root.find(exp.Query, exp.Window, exp.Filter):
        return False
    if features and (
        features.incomplete
        or (
            features.is_pre_aggregated
            and candidate.get("required_filters")
            and (features.where_predicates or features.having_predicates)
        )
    ):
        return False

    def operand(node):
        node = node.unnest()
        if isinstance(node, exp.AggFunc) and len(node.expressions) == 0:
            fn = node.key.upper()
            col = node.this
            if isinstance(col, exp.Distinct) and len(col.expressions) == 1:
                fn += "_DISTINCT"
                col = col.expressions[0]
        else:
            fn = None
            col = node
        if not isinstance(col, exp.Column) or col.sql() not in bindings:
            return None
        physical = bindings[col.sql()].rsplit(".", 1)[-1].casefold()
        origin = features.metric_functions.get(physical) if features else None
        if origin:
            if not fn or (fn == "SUM" and origin in {"SUM", "COUNT"}):
                return origin
            return None
        if features and features.is_pre_aggregated and fn:
            return None
        return fn

    root = root.unnest()
    if intent == "RATIO":
        if not isinstance(root, exp.Div) or not all(operand(n) for n in (root.left, root.right)):
            return False
        deps = original.get("depends_on_metrics", [])
        if deps:
            return (
                all(isinstance(n.unnest(), exp.Agg) for n in (root.left, root.right))
                and [bindings[n.unnest().this.sql()] for n in (root.left, root.right)] == deps
            )
        return root.left != root.right
    return operand(root) == intent


def _na(value):
    return (
        isinstance(value, dict)
        and value.get("status") == "not_applicable"
        and isinstance(value.get("reason"), str)
        and bool(value["reason"].strip())
    )


_OBLIGATION_PATTERNS = {
    "required_filters": (
        r"只(?!数|均价|成本|价格|单价|重量|规格|装)|仅|(?<![不未期上下权无])限(?!文字说明)|"
        r"忽略(?!空值)|跳过|略过|舍弃|弃用|屏蔽|抹去|抹掉|作废|去掉|去除|除去|删去|删除|"
        r"赠品|免单|异常|无效|内部|外部|退货|刷单|虚拟|冲销|红冲|筛选|筛除|过滤|条件|限定|"
        r"须|需|必须|不得|禁止|严禁|大于|小于|等于|超过|低于|高于|不少于|不超过|至少|最多|"
        r"不(?!适用|限|固定)|非(?!空值)|"
        r"未(?!核实|解决|绑定|知|指明|提供|明确|确认|声明|限定)|已|"
        r"为(?:正|负|零|真|假|有效|空)|正数|负数|才计入|才统计|才纳入|[<>!=]|"
        r"\b(?:condition|filter|where|only|must|greater|less|skip(?:ped|ping)?|ignore[ds]?|"
        r"ignoring|drop(?:ped|ping)?|internal|void|cancel(?:led|ed|ing)?|refund(?:ed|s)?|"
        r"positive|non[- ]?zero|valid|paid|active)\b"
    ),
    "exceptions": (
        r"除外|剔除|排除|不(?!适用|限|固定)|非(?!空值)|扣除|去除|去掉|除去|删去|删除|"
        r"忽略(?!空值)|跳过|略过|舍弃|弃用|屏蔽|抹去|抹掉|作废|赠品|免单|异常|无效|"
        r"内部|外部|退货|刷单|虚拟|冲销|红冲|例外|测试|"
        r"\b(?:exception|exclud\w*|skip(?:ped|ping)?|ignore[ds]?|ignoring|omit(?:ted|ting)?|"
        r"internal|void|cancel(?:led|ed|ing)?|refund(?:ed|s)?)\b"
    ),
    "time_window": r"每日|每月|每周|近\d+|本月|本年|累计|滚动|自然月|自然日|自然年",
    "effective_from": r"生效|有效期|effective_from",
    "effective_to": r"截止|失效|有效期|effective_to",
    "precision": r"保留.{0,4}位|四舍五入|取整|舍入|小数|精度|精确到|precision|round|decimal",
    "rounding": r"四舍五入|取整|舍入|round",
}


def _physical_missing_only(reason: str) -> bool:
    from ..distillation.sql_variant_admission import MISSING_PHYSICAL_CODES

    if all(code in MISSING_PHYSICAL_CODES for code in re.split(r"[、,，;；\s]+", reason)):
        return True
    return bool(
        re.fullmatch(
            r"(?:缺少可核验的物理绑定或执行条件|物理字段未(?:核实|绑定)|"
            r"(?:尚缺|尚无|缺少)(?:结算|物理|数据)?来源|"
            r"缺少物理(?:表|列|粒度)(?:[/、](?:物理)?(?:表|列|粒度))*|"
            r"固定快照缺少(?:所需)?(?:物理绑定|来源表)(?:，保留业务证据待后续绑定|，待补充绑定后方可取数)?|"
            r"尚未取得完整的物理粒度证明，当前只能解释业务口径)。?",
            reason,
        )
    )


def _obligations(original):
    """Resolve mandatory fields before legacy defaults can mark them inapplicable."""
    reason = (original.get("pending_reason") or "").strip()
    required = set()
    if reason and not _physical_missing_only(reason):
        required = {
            key for key, pattern in _OBLIGATION_PATTERNS.items() if re.search(pattern, reason, re.I)
        } or {"unresolved"}
    embedded = " ".join(
        (original.get(field) or "").strip() for field in ("business_formula", "scope")
    ).strip()
    if embedded:
        for key in ("time_window", "effective_from", "effective_to", "precision", "rounding"):
            if re.search(_OBLIGATION_PATTERNS[key], embedded, re.I):
                required.add(key)
    for key in (*_OBLIGATION_PATTERNS, "conditions"):
        value = original.get(key)
        if value and value != "不适用" and not _na(value):
            required.add(key)
    return required


def _condition_requirements(original):
    formula = (original.get("business_formula") or "").strip()
    scope = (original.get("scope") or "").strip()
    text = f"{formula} {scope}".strip()
    unexplained_formula = bool(formula) and not _is_simple_formula(formula)
    unexplained_scope = bool(re.search(r"[（()），,；;：:]", scope))
    exclusion = bool(
        unexplained_formula
        or unexplained_scope
        or re.search(
            _OBLIGATION_PATTERNS["exceptions"] + r"|退款|取消|"
            r"\b(?:exclud(?:e[ds]?|ing)|exclusion|except|without|omit(?:ted|ting)?)\b",
            text,
            re.I,
        )
    )
    filtering = bool(
        unexplained_formula
        or unexplained_scope
        or re.search(
            _OBLIGATION_PATTERNS["required_filters"] + r"|有效|已支付|已成交|已完成",
            text,
            re.I,
        )
    )
    mandatory = _obligations(original)
    return {
        "exceptions": exclusion or "exceptions" in mandatory,
        "required_filters": exclusion
        or filtering
        or bool({"conditions", "required_filters"} & mandatory),
    }


def equivalence_checks(original, candidate, *, pre_aggregated=False, features=None):
    """Compare independent business attestations. Physical eligibility is a separate gate."""

    def same(*keys):
        return all(
            k in original
            and k in candidate
            and original[k] is not None
            and (not isinstance(original[k], str) or bool(original[k].strip()))
            and (
                not isinstance(original[k], dict)
                or k in ("expression", "bindings")
                or _na(original[k])
            )
            and type(original[k]) is type(candidate[k])
            and (original[k] == candidate[k] or (_na(original[k]) and _na(candidate[k])))
            for k in keys
        )

    try:
        start, end = (
            None if _na(original.get(k)) else date.fromisoformat(original.get(k))
            for k in ("effective_from", "effective_to")
        )
        valid = not start or not end or start <= end
    except (TypeError, ValueError):
        valid = False

    mandatory = _obligations(original)
    conditions = _condition_requirements(original)

    def condition_matches(key):
        values = original.get(key)
        if key == "required_filters" and "conditions" in mandatory:
            obligations = original.get("conditions")
            if not isinstance(obligations, list) or not obligations or not isinstance(values, list):
                return False
            if any(not isinstance(v, str) or not v.strip() or v not in values for v in obligations):
                return False
        return same(key) and (
            not conditions[key]
            or (
                isinstance(values, list)
                and bool(values)
                and all(isinstance(v, str) and v.strip() for v in values)
            )
        )

    formula = (
        formula_matches(original, candidate, features)
        and same("business_formula", "bindings")
        and ("expression" not in original or same("expression"))
    )
    checks = {
        "formula_equivalence": (
            formula
            and "unresolved" not in mandatory
            and not pre_aggregated
            and original.get("metric_variants", []) == candidate.get("metric_variants", []),
            "公式、表达式和字段来源" if not pre_aggregated else "汇总表不得重复聚合或套用上游过滤",
        ),
        "unit_equivalence": (same("unit"), "计量单位"),
        "scope_equivalence": (same("scope", "entity"), "业务范围与实体"),
        "time_window_and_validity": (
            valid
            and same("time_window", "effective_from", "effective_to")
            and (
                "time_window" not in mandatory
                or (original["time_window"] != "不适用" and not _na(original["time_window"]))
            )
            and ("effective_from" not in mandatory or start is not None)
            and ("effective_to" not in mandatory or end is not None),
            "统计窗口与有效期",
        ),
        "required_filters_equivalence": (condition_matches("required_filters"), "必选过滤条件"),
        "exceptions_equivalence": (condition_matches("exceptions"), "例外与排除"),
        "dependencies_equivalence": (
            same("depends_on_metrics") and dependencies_match(original, candidate),
            "依赖标识及顺序",
        ),
        "null_and_rounding_semantics": (
            same("null_handling", "rounding", "precision")
            and all(
                original[key] != "不适用" and not _na(original[key])
                for key in mandatory & {"precision", "rounding"}
            ),
            "空值、舍入与精度",
        ),
    }
    exclusions = {
        "time_window_and_validity": ("time_window", "effective_from", "effective_to"),
        "null_and_rounding_semantics": ("null_handling", "rounding", "precision"),
    }
    return {
        key: dict(
            fields={
                field: candidate[field]
                for field in exclusions.get(key, ())
                if _na(original.get(field)) and _na(candidate.get(field))
            },
            status="verified" if ok else "unverified",
            passed=ok,
            detail=label + ("一致" if ok else "未通过核验"),
        )
        for key, (ok, label) in checks.items()
    }


def expression_columns(sql):
    try:
        (root,) = sqlglot.parse(sql, read="doris")
    except (SqlglotError, ValueError, RecursionError):
        return set()
    return {c.sql() for c in root.find_all(exp.Column)} if root else set()


def derived_bindings(view, path, deps):
    bindings = {}
    for dep in deps:
        entry = view["evidence"].get(dep, {})
        payload = entry.get("payload", {})
        if entry.get("file_path") == path and payload.get("dataset"):
            dataset = payload["dataset"].rsplit(".", 1)[-1]
            bindings[f"{dataset}.{payload['name']}"] = dep
    return bindings


def reviewed_expectations(original, entity, bindings):
    """Only infer defaults supported by a bare aggregate and the reviewed definition."""
    expected = dict(original, entity=entity, bindings=bindings)
    for key, required in _condition_requirements(original).items():
        if not required:
            expected.setdefault(key, [])
    for key in ("depends_on_metrics", "metric_variants"):
        expected.setdefault(key, [])
    expected.setdefault("null_handling", "忽略空值")
    # Explicit exclusions are admissible only when neither the reviewed formula nor
    # the supported SQL operation imposes a corresponding transformation.
    text = " ".join(original.get(k) or "" for k in ("business_formula", "scope"))
    mandatory = _obligations(original)
    for key, pattern in [
        ("time_window", r"每日|每月|每周|近\d+|本月|本年|累计|滚动"),
        ("effective_from", r"生效|起始"),
        ("effective_to", r"截止|失效"),
        ("rounding", r"舍入|取整|四舍五入"),
        ("precision", _OBLIGATION_PATTERNS["precision"]),
    ]:
        if key not in original and key not in mandatory and not re.search(pattern, text):
            expected[key] = dict(
                status="not_applicable", reason="已审定义未限定，简单聚合未引入此变换"
            )
    return expected


def _current_binding_proof(db, view, path, payload, blocked, bundles):
    from ..warehouse.lineage_features import published_features

    evidence = view["evidence"]
    dataset = payload.get("dataset")
    if not dataset:
        return derived_bindings(view, path, payload.get("depends_on_metrics", [])), None

    def eligible(ref):
        entry = evidence.get(ref, {})
        return (
            ref not in blocked
            and ref not in view.get("quarantine", {})
            and entry.get("sql_eligible")
            and entry.get("file_path") == path
            and entry.get("batch_id") == view["b_version"]
        )

    ds_ref = "dataset:" + dataset
    if not eligible(ds_ref):
        return {}, None
    ds = evidence[ds_ref]
    table = ds.get("payload", {}).get("source")
    if (
        not table
        or ds.get("table_ref") != table
        or "table:" + table in blocked
        or "table:" + table in view.get("quarantine", {})
    ):
        return {}, None
    if table not in bundles:
        bundles[table] = published_features(db, view, {table}).get(table)
    if not bundles[table]:
        return {}, None
    features, columns = bundles[table]
    bindings = {}
    for name in expression_columns(payload["expression"]["sql"]):
        ref = f"field:{dataset}.{name}"
        if not eligible(ref):
            return {}, None
        field = evidence[ref]
        column = field.get("column")
        expression = field.get("payload", {}).get("expression", {})
        if (
            field.get("table_ref") != table
            or column not in columns
            or expression.get("sql") != column
            or expression.get("nonportable_dialects")
        ):
            return {}, None
        bindings[name] = f"{table}.{column}"
    return bindings, features


def verified_fact(revision, ref, payload, *, batch, manifest, original=None, current=None):
    from ..distillation.usecases import verify_review_evidence

    if not revision or not batch or revision.b_snapshot_ref != batch:
        return False
    verify_review_evidence(revision)
    facts = json.loads(revision.impact_summary_json).get("semantic_diff_facts", {})
    fact = next(
        (f for f in facts.get("items", []) if f["ref"] == ref and f["change"] == "promoted"), None
    )
    if not fact or not fact.get("proof_source_sha256"):
        return False
    source = json.loads(revision.decision_rationale)["proof"]
    if current is not None:
        bindings, features = current
        if (
            not bindings
            or bindings != source["bindings"]
            or not dependencies_match(source["original"], payload)
            or not formula_matches(source["original"], dict(payload, bindings=bindings), features)
        ):
            return False
    checks = fact.get("equivalence_checks") or {}
    return (
        proof_digest(source) == fact["proof_source_sha256"]
        and source["original"]["ref"] == ref
        and (original is None or source["original"] == original)
        and source["batch_id"] == revision.b_snapshot_ref
        and bool(manifest)
        and source["manifest_sha256"] == manifest
        and proof_digest(payload["expression"]["sql"]) == fact.get("candidate_expression_sha256")
        and set(checks) == set(CHECK_NAMES.values())
        and all(c.get("status") == "verified" and c.get("passed") is True for c in checks.values())
    )


def reviewed_revision(db, pid, review):
    if not review:
        return None
    revision = db.scalar(
        select(DistillationRevision).filter_by(
            project_id=pid, proposal_id=review["proposal_id"], revision=review["revision"]
        )
    )
    return revision if revision and revision.evidence_sha256 == review["evidence_sha256"] else None


def upstream_verified(db, view, refs, blocked):
    """Walk the entire published DAG. A cycle or an unavailable parent fails closed."""
    seen = set()
    active = set()

    def visit(ref):
        if ref in seen:
            return True
        entry = view["evidence"].get(ref, {})
        if (
            ref in active
            or ref in blocked
            or ref in view.get("quarantine", {})
            or not entry.get("sql_eligible")
            or not entry.get("file_path")
            or not entry.get("payload", {}).get("expression", {}).get("sql")
            or entry.get("batch_id") != view["b_version"]
        ):
            return False
        active.add(ref)
        payload = entry["payload"]
        for dep in set(payload.get("depends_on_metrics", [])) | set(
            payload.get("expression_dependencies", [])
        ):
            if not visit(dep):
                return False
        active.remove(ref)
        seen.add(ref)
        return True

    if not all(visit(ref) for ref in refs):
        return False
    pid = view["project_id"]
    bundles = {}
    for ref in seen:
        review = view.get("asset_reviews", {}).get(ref)
        if not review:
            return False
        entry = view["evidence"][ref]
        payload = entry["payload"]
        if not verified_fact(
            reviewed_revision(db, pid, review),
            ref,
            payload,
            batch=view["b_version"],
            manifest=view["manifest_sha256"],
            current=_current_binding_proof(db, view, entry["file_path"], payload, blocked, bundles),
        ):
            return False
    return True


def promotion_verified(db, pid, ref, original, payload, revision, view):
    """One gate for review, Git and publication, including split promotions."""
    from ..builds.impacts import active_blocks
    from ..distillation.evolution_models import ProjectEvolutionPolicy

    # Legacy local S17.3 definitions predate the evolution policy and omit both
    # business dimensions. PostgreSQL releases always require the frozen facts.
    if (
        db.get_bind().dialect.name == "sqlite"
        and not _obligations(original)
        and bool(_CLEAN_OPERAND.fullmatch((original.get("business_formula") or "").strip()))
        and not _UNEXPLAINED_FORMULA.search(original["business_formula"])
        and not original.get("unit")
        and not original.get("scope")
        and not _intent(original["business_formula"])
        and not any(
            re.search(pattern, original["business_formula"], re.I)
            for pattern in _OBLIGATION_PATTERNS.values()
        )
        and not db.get(ProjectEvolutionPolicy, pid)
    ):
        return True
    if not view or not verified_fact(
        revision,
        ref,
        payload,
        batch=view["b_version"],
        manifest=view["manifest_sha256"],
        original=original,
    ):
        return False
    if not dependencies_match(original, payload):
        return False
    deps = original.get("depends_on_metrics", [])
    return not deps or upstream_verified(db, view, deps, active_blocks(db, view))


def pending_history(session, project_id, refs):
    from semantica_agent.modules.distillation.usecases import reviewed_files

    wanted = set(refs)
    if not wanted:
        return {}
    c, r = ZoneCCommit, DistillationRevision
    rows = (
        select(c, r)
        .outerjoin(
            r,
            (r.project_id == c.project_id)
            & (r.proposal_id == c.proposal_id)
            & (r.revision == c.revision),
        )
        .where(c.project_id == project_id, c.file_path.startswith("ontology/"))
        .order_by(c.created_at.desc(), c.commit_id.desc())
        .execution_options(yield_per=32)
    )
    found = {}
    for commit, revision in session.execute(rows):
        if not revision or revision.manifest_sha256 != commit.manifest_sha256:
            raise AppError.conflict("ONTOLOGY_HISTORY_INVALID", "无法核验本体历史审批修订")
        files, _ = reviewed_files(revision)
        file = next((f for f in files if f["file_path"] == commit.file_path), None)
        if not file or file["content_sha256"] != commit.content_sha256:
            raise AppError.conflict("ONTOLOGY_HISTORY_INVALID", "本体历史文件与审批摘要不符")
        if file["operation"] == "delete":
            continue
        doc = load_strict_yaml(file["yaml_content"])
        for item in ontology_data(doc).get("pending_metrics", []):
            if item["ref"] in wanted:
                found[item["ref"]] = item
                wanted.remove(item["ref"])
        if not wanted:
            break
    return found
