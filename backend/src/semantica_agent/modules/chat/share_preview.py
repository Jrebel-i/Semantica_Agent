"""Allow-listed projection of one release-bound, currently visible chat turn."""

import hmac
import json
import re
import unicodedata

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents.parser import ParsedLine, scan_sensitive_content

from . import journal
from .models import SharePreview

_POLICY = "chat-share-v2"
# Pending metrics also use metric:. Only structured business refs without free-form
# prose or rule scope/exception clauses are summarized into share snapshots (S10).
_C_REF = re.compile(r"(?:metric|concept|entity|topic|scenario):[\w.-]+")
# Field order is part of the preview digest.
_VISIBILITY = ("ref", "id", "doc_id", "version_id", "share_detail_refs", "quarantine_reasons")


def unsafe():
    return AppError.invalid("CHAT_SHARE_UNSAFE", "本轮没有可安全分享的完整摘要")


def _physical(data):
    return isinstance(data, dict) and (
        data.get("request_type") == "physical_check"
        or data.get("physical_scope") is not None
        or data.get("physical_check") is True
    )


def _visible(db, run, settings):
    from ..query.execution import Execution
    from ..query.plans import QueryPlan, web_slot
    from ..query.targets import physical_scope

    slot = web_slot(run.session_id, run.message_id)
    plan = db.get(QueryPlan, slot)
    if (
        physical_scope(run.content)
        or run.content.strip().startswith("独立物理核查")
        or _physical(run.clarification)
        or _physical(run.context_manifest)
        or (plan and _physical(plan.validation))
        or any(
            _physical(v)
            for v in db.scalars(select(Execution.validation).where(Execution.slot == slot))
        )
    ):
        raise unsafe()
    events = journal.stored_events(db, run)
    for event in events:
        data = event.data
        # Reject physical intent even if public_summary later removes an obsolete plan.
        if (
            _physical(data)
            or _physical(data.get("plan_summary"))
            or any(
                data.get(k, getattr(run, k)) != getattr(run, k)
                for k in ("release_id", "run_id", "session_id", "message_id")
            )
        ):
            raise unsafe()
    cache = {}
    visible = journal.visible_events(db, run, events, cache, settings=settings, for_share=True)
    release = cache.get((run.project_id, run.release_id))
    if not release:
        raise unsafe()
    if release.a_frozen and journal.document_answer(db, run):
        raise unsafe()
    return visible


def _limitations(fields):
    # Historical previews can contain these retired build diagnostics.
    allowed = (
        "业务口径冲突",
        "必要例外未落实",
        "指标废弃",
        "项目来源已撤回",
        "证据损坏或授权失效",
        "B1 缺列",
        "B1 类型漂移",
        "B2 血缘变化",
        "B3 加工变化",
        "物理依赖失效",
        "粒度声明失效",
        "关联证明失效",
        "影响范围待人工复核",
        "分母为零",
        "分母为零时不返回数值",
        "暂不可取数",
        "证据不足",
        "待绑定",
        "依赖失效",
        "口径受损",
    )
    for key in ("limitations", "restrictions", "quarantine_reasons"):
        values = fields.get(key, [])
        if not isinstance(values, list):
            raise unsafe()
        for reason in values:
            if reason not in allowed:
                raise unsafe()
            yield reason
    if fields.get("quarantine_reasons") or fields.get("quarantined"):
        yield "口径已隔离"
        yield "暂不可取数"
    if fields.get("execution_restricted") or fields.get("can_generate_sql") is False:
        yield "暂不可取数"
    if fields.get("gap_id"):
        yield "证据不足"
        yield "暂不可取数"
        yield from (label for label in allowed if label in fields.get("reason", ""))


def _choice(options, key):
    if not isinstance(key, str) or not key or not isinstance(options, list):
        raise unsafe()
    if not all(isinstance(o, dict) for o in options):
        raise unsafe()
    matches = [o for o in options if o.get("key") == key]
    if len(matches) != 1 or _physical(matches[0]):
        raise unsafe()
    return matches[0]


def _summarize(events, run):
    names = {}
    labels_by_ref: dict[str, list[str]] = {}
    visibility = []
    visible = set()
    restrictions = []
    by_ref: dict[str, list[str]] = {}
    legacy_restricted = False
    plan = None
    scope = []
    selected = None
    options = []
    for event in events:
        data = event.data
        if event.event == "tool.result":
            # Older producers recorded a turn-wide execution refusal on the search result.
            legacy_restricted |= data.get("execution_restricted") is True
            for c in data.get("citations", []):
                if c.get("release_id") != run.release_id or c.get("zone") not in ("A", "C"):
                    continue
                ref = c.get("ref")
                if not isinstance(ref, str):
                    continue
                if c["zone"] == "C" and not _C_REF.fullmatch(ref):
                    continue
                visible.add(ref)
                if c.get("share_redacted"):
                    raise unsafe()
                visibility.append([c.get(field) for field in _VISIBILITY])
                if c["zone"] == "C":
                    # Legacy excerpts cannot prove which limitations were mandatory.
                    name = c.get("display_name")
                    if (
                        not isinstance(name, str)
                        or not name.strip()
                        or not isinstance(c.get("limitations"), list)
                    ):
                        raise unsafe()
                    names[ref] = name
                    ref_labels = labels_by_ref.setdefault(ref, [])
                    if name not in ref_labels:
                        ref_labels.append(name)
                    by_ref.setdefault(ref, []).extend(_limitations(c))
        elif event.event == "hitl.clarification":
            options = data.get("options", [])
        elif event.event == "plan.proposed":
            selected = data
        elif event.event == "sql.validated":
            plan = data.get("plan_summary")
            if (
                not plan
                or plan["release_id"] != run.release_id
                or not plan["target_refs"]
                or not plan["target_names"]
                or not set(plan["target_refs"]) <= names.keys()
            ):
                raise unsafe()
            scope = plan["target_names"]
            restrictions.extend(_limitations(data))
        elif event.event in ("gap.reported", "run.completed"):
            restrictions.extend(_limitations(data))
    refs = list(plan["target_refs"]) if plan else list(names)
    if selected:
        selected_key = selected.get("selected_option_key")
        card = run.clarification
        if not isinstance(card, dict) or card.get("selected") != selected_key:
            raise unsafe()
        option = _choice(options, selected_key)
        card_option = _choice(card.get("options"), selected_key)
        ref = option.get("evidence_ref")
        if not isinstance(ref, str) or ref != card_option.get("evidence_ref"):
            raise unsafe()
        if not plan:
            refs = []
        refs.append(ref)
        extra = card_option.get("selected_refs")
        if extra is not None:
            if not isinstance(extra, list) or not all(isinstance(r, str) for r in extra):
                raise unsafe()
            refs.extend(r for r in extra if _C_REF.fullmatch(r))
        if not set(refs) <= visible:
            raise unsafe()
        scope = [option.get("title") or option.get("label"), *scope]
        for fields in (selected, option, card_option):
            restrictions.extend(_limitations(fields))
    if legacy_restricted and not plan and not selected:
        restrictions.append("暂不可取数")
    for ref in dict.fromkeys(refs):
        restrictions.extend(by_ref.get(ref, []))
    labels = scope or [label for ref in names for label in labels_by_ref[ref]]
    if not labels or (run.clarification and not selected):
        raise unsafe()
    originals = {
        unicodedata.normalize("NFKC", value.strip())
        for value in (
            run.content,
            "".join(e.data.get("delta", "") for e in events if e.event == "message.delta"),
        )
    }
    for label in labels:
        if (
            not isinstance(label, str)
            or not re.fullmatch(r"[\w ·（）：:()、%-]+", label)
            or not re.search(r"[^\W\d_]", label)
            or len(label) > 160
        ):
            raise unsafe()
        _safe(label, originals)
    topic = "、".join(dict.fromkeys(labels))
    question = f"本轮关于{topic}的口径和限制是什么？"
    answer = ("本轮选定口径为" if scope else "本轮依据为") + topic + "。"
    if restrictions:
        answer += "，".join(dict.fromkeys(restrictions)) + "。"
    if len(question) > 160 or len(answer) > 400:
        raise unsafe()
    return _safe(question, originals), _safe(answer, originals), visibility


def generate(db, run, settings):
    question, answer, visible = _summarize(_visible(db, run, settings), run)
    binding = json.dumps(
        [
            _POLICY,
            run.user_id,
            run.project_id,
            run.session_id,
            run.message_id,
            run.release_id,
            question,
            answer,
            visible,
        ],
        ensure_ascii=False,
    ).encode()
    digest = hmac.new(settings.auth_secret_key.encode(), binding, "sha256").hexdigest()
    return SharePreview(
        question_summary=question,
        answer_summary=answer,
        release_id=run.release_id,
        preview_digest=digest,
    )


def _safe(value, originals):
    text = unicodedata.normalize("NFKC", value)
    if (
        not text.isprintable()
        or text in originals
        or text.count(":") >= 2
        or re.search(r"(姓名|工号|客户编号|身份证|手机号|账号)\s*:", text)
        or scan_sensitive_content([ParsedLine(1, text, "summary")])
        or re.search(r"[^,]+,[^,]+,\s*\d", text)
        or re.search(
            r"(?i)https?:|www\.|[\\/@`|=<>\[\]{}]|[a-z0-9_-]{20,}|\d{7,}|"
            r"bearer\s|sk-|token|secret|密钥|口令|密码|凭据|"
            r"(?<![a-z])(?:sql|select|insert|update|delete|drop|alter|create|merge|truncate)(?![a-z])|"
            r"\.(?:csv|png|md|txt|xlsx|zip|parquet|pdf|json)(?![a-z])",
            text,
        )
    ):
        raise unsafe()
    return value
