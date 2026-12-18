"""Allow-listed projection of one release-bound, currently visible chat turn."""

import hmac
import json
import re
import unicodedata

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents.parser import ParsedLine, scan_sensitive_content

from . import journal
from .models import ChatEvent, RunEvent, SharePreview

_POLICY = "chat-share-v1"


def unsafe():
    return AppError(
        status_code=422, code="CHAT_SHARE_UNSAFE", message="本轮没有可安全分享的完整摘要"
    )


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
    events = []
    for row in db.scalars(
        select(ChatEvent)
        .where(ChatEvent.run_id == run.run_id, ChatEvent.seq <= run.seq)
        .order_by(ChatEvent.seq)
    ):
        data = row.payload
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
        events.append(RunEvent(event=row.event, data=data))
    return journal.visible_events(db, run, events, settings=settings, for_share=True)


def _limitations(fields):
    from ..builds.impacts import LABELS

    allowed = (
        *LABELS.values(),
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


def _summarize(events, run):
    names = {}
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
                if c["zone"] == "C" and not re.fullmatch(
                    r"(?:metric|concept|entity|topic):[\w.-]+", ref
                ):
                    continue
                visible.add(ref)
                if c.get("share_redacted"):
                    raise unsafe()
                visibility.append(
                    [
                        ref,
                        c.get("id"),
                        c.get("doc_id"),
                        c.get("version_id"),
                        c.get("share_detail_refs"),
                        c.get("quarantine_reasons"),
                    ]
                )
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
        option = next((o for o in options if o.get("key") == selected_key), None)
        if not option or option.get("evidence_ref") not in visible or _physical(option):
            raise unsafe()
        card = run.clarification if isinstance(run.clarification, dict) else None
        if card is None or card.get("selected") != selected_key:
            raise unsafe()
        card_options = card.get("options")
        if not isinstance(card_options, list):
            raise unsafe()
        card_option = next(
            (o for o in card_options if isinstance(o, dict) and o.get("key") == selected_key),
            None,
        )
        if card_option is None or _physical(card_option):
            raise unsafe()
        selected_c_refs = [option["evidence_ref"]]
        raw_selected_refs = card_option.get("selected_refs")
        if raw_selected_refs is not None:
            if not isinstance(raw_selected_refs, list):
                raise unsafe()
            for item_ref in raw_selected_refs:
                if not isinstance(item_ref, str):
                    raise unsafe()
                if re.fullmatch(r"(?:metric|concept|entity|topic):[\w.-]+", item_ref):
                    if item_ref not in visible:
                        raise unsafe()
                    selected_c_refs.append(item_ref)
        selected_c_refs = list(dict.fromkeys(selected_c_refs))
        refs = list(dict.fromkeys([*refs, *selected_c_refs])) if plan else selected_c_refs
        scope = [option.get("title") or option.get("label"), *scope]
        restrictions.extend(_limitations(selected))
        restrictions.extend(_limitations(option))
        restrictions.extend(_limitations(card_option))
    if legacy_restricted and not plan and not selected:
        restrictions.append("暂不可取数")
    for ref in refs:
        restrictions.extend(by_ref.get(ref, []))
    labels = scope or list(names.values())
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
