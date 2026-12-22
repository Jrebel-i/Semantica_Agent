"""Plan requests using the actual generator and verifier envelopes, before sending either."""

import json
from dataclasses import dataclass
from hashlib import sha256

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.operations.model_policy import resolve_model_policy
from semantica_agent.request_budget import BudgetError

from . import investigation, semantic_extract, synthesis
from .budget_ledger import Ledger


def encoded(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False).encode()


def order(source):
    def fields(m):
        return tuple(
            m.get(k) or ""
            for k in ("business_domain", "applicable_scope", "effective_from", "effective_to")
        )

    anchor = source["anchor"]
    return (
        min(map(fields, source["mentions"])),
        anchor["doc_id"],
        anchor["start_line"],
        anchor.get("start_offset") or 0,
        source["id"],
    )


@dataclass
class Batch:
    sources: list
    generate: bytes
    verify: bytes


_WIRE_SOURCE_FIELDS = frozenset({"id", "anchor", "text", "mentions"})


def _batch(target, sources, models, limit):
    wire_sources = [{k: v for k, v in s.items() if k in _WIRE_SOURCE_FIELDS} for s in sources]
    payload = dict(target=target, sources=wire_sources)
    comparison_ids = [s["id"] for s in sources if semantic_extract.is_comparison_row(s)]
    if comparison_ids:
        payload["comparison_source_ids"] = comparison_ids
    if len(encoded(wire_sources)) > limit:
        raise BudgetError("证据超出本批上限")
    # The response must at least reproduce the quotation and one rule per location.
    estimated_response_bytes = 200 + sum(
        max(1, len(s["mentions"])) * (550 + 2 * len(encoded(s["text"]))) for s in sources
    )
    minimum = 200 + sum(550 + 2 * len(encoded(s["text"])) for s in sources)
    requests = []
    for model in models:
        if model.window.configured_synthesis:
            pack_cap = min(
                model.window.response_byte_limit, max(16_000, model.window.output_reserve)
            )
            if estimated_response_bytes > pack_cap:
                raise BudgetError("模型响应超过配置的字节上限")
        elif minimum > model.window.output_reserve:
            raise BudgetError("输出预留不足以覆盖本批证据")
        requests.append(
            synthesis.serialize(
                model.window,
                model.model,
                semantic_extract.MAP_SYSTEM,
                payload,
                disable_thinking=getattr(model, "disable_thinking", False),
            )
        )
    return Batch(sources, *requests)


def plan(target, sources, models):
    """Ordinary targets take one window. Split targets keep a stable ordering and no gaps."""
    # Source order is fixed from the ledger before opening any document.
    ordered = iter(sources)
    buffered = []
    for source in ordered:
        buffered.append(source)
        try:
            whole = _batch(target, buffered, models, 12_000)
        except BudgetError:
            break
    else:
        if buffered:
            yield whole
        return
    from itertools import chain

    ordered = chain(buffered, ordered)
    current = None
    for source in ordered:
        if current:
            try:
                current = _batch(target, [*current.sources, source], models, 10_000)
                continue
            except BudgetError:
                yield current
        current = _batch(target, [source], models, 10_000)
    if current:
        yield current


def platform(engine, settings):
    if settings.stage2_verification_protocol != "legacy":
        raise AppError(
            status_code=412,
            code="MODEL_POLICY_INVALID",
            message="当前版本尚未启用 semantic_v2 二阶段多模型核验执行",
        )
    policy = resolve_model_policy(engine, settings, stage2=True, protocol_version="legacy")

    def platform_for(spec):
        return investigation._Platform(
            policy.base_url,
            spec.model,
            policy.config_version,
            policy.key,
            spec.window,
            spec.disable_thinking,
            spec.wire_limit,
        )

    return platform_for(policy.primary), platform_for(policy.verifiers[0])


def request_id(run_id, token, stage):
    return sha256(f"{run_id}:{token}:{stage}".encode()).hexdigest()


class Calls:
    """Keep model calls outside the transactions that publish verified results."""

    def __init__(self, engine, settings, run, client, job=None):
        self.job = job
        self.token = ""
        self.engine = engine
        self.settings = settings
        self.run = run
        self.client = client
        self.models = platform(engine, settings)
        self.received = False
        self.usage = {}

    def check(self):
        from .synthesis_records import authorize

        with create_session_factory(self.engine).begin() as db:
            from .synthesis_locks import lock_run

            live = lock_run(db, self.run.run_id)
            if not live or live.version != self.run.version:
                raise BudgetError("执行版本已变化")
            authorize(db, live, self.settings, self.job)
        if self.models != platform(self.engine, self.settings):
            raise BudgetError("平台模型配置已变化")

    def __call__(self, stage, request):
        self.check()
        model = self.models[stage == "verify"]
        length = model.window.check_synthesis(request)
        envelope = json.loads(request)
        expected_thinking = (
            {"type": "disabled"} if getattr(model, "disable_thinking", False) else None
        )
        if (envelope["model"], envelope["max_tokens"], envelope.get("thinking")) != (
            model.model,
            model.window.output_reserve,
            expected_thinking,
        ):
            raise BudgetError("请求与模型配置不一致")
        investigation._check_data(json.loads(envelope["messages"][-1]["content"]), model.key)
        # Map and Reduce calls are independent of the four-round investigation allowance.
        self.received = False
        key = request_id(self.run.run_id, self.token, stage)
        ledger = Ledger(self.engine, self.run.project_id, self.run.task_id, self.run.run_id, key)
        attempt = synthesis.Attempt(key, ledger)
        reserve = model.window.output_reserve
        try:
            with attempt.model(1, length, reserve, 90, batches=int(stage == "map")) as timeout:
                response = (
                    self.client
                    or investigation.HttpInvestigator(attempt, wire_limit=model.wire_limit)
                ).complete(
                    base_url=model.url,
                    model=model.model,
                    api_key=model.key,
                    request=request,
                    timeout=timeout,
                )
                self.received = True
                attempt.account(response, length, reserve)
                if not isinstance(response, dict):
                    raise ValueError("模型响应结构无效")
                if len(encoded(response)) > model.window.response_byte_limit:
                    raise BudgetError("模型响应超过配置的字节上限")
                investigation._check_data(response, model.key)
                ledger.left()
                return response
        finally:
            self.usage = ledger.snapshot()["concept"]
