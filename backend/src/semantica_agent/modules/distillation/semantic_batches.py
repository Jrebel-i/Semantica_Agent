"""Plan requests using the actual generator and verifier envelopes, before sending either."""

import json
from dataclasses import dataclass
from hashlib import sha256

from semantica_agent.db.engine import create_session_factory
from semantica_agent.request_budget import BudgetError

from . import investigation, semantic_extract, synthesis
from .budget_ledger import Ledger
from .evidence_sources import reauthorize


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


def _batch(target, sources, models, limit):
    payload = dict(target=target, sources=sources)
    if len(encoded(sources)) > limit:
        raise BudgetError("证据超出本批上限")
    # The response must at least reproduce the quotation and one rule per location.
    minimum = 200 + sum(550 + 2 * len(encoded(s["text"])) for s in sources)
    requests = []
    for model in models:
        if minimum > model.window.output_reserve:
            raise BudgetError("输出预留不足以覆盖本批证据")
        requests.append(
            synthesis.serialize(model.window, model.model, semantic_extract.MAP_SYSTEM, payload)
        )
    return Batch(sources, *requests)


def plan(target, sources, models):
    """Ordinary targets take one window. Split targets keep a stable ordering and no gaps."""
    ordered = sorted(sources, key=order)
    if not ordered:
        return
    if len(ordered) <= 20:
        try:
            whole = _batch(target, ordered, models, 12_000)
        except BudgetError:
            pass
        else:
            yield whole
            return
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
    return (
        investigation._platform(engine, settings),
        investigation._platform(engine, settings, verify=True),
    )


class Calls:
    """Keep model calls outside the transactions that publish verified results."""

    def __init__(self, engine, settings, run, client):
        self.engine = engine
        self.settings = settings
        self.run = run
        self.client = client
        self.models = platform(engine, settings)
        self.count = 0
        self.usage = {}

    def check(self):
        with create_session_factory(self.engine)() as db:
            reauthorize(
                db, user_id=self.run.user_id, frozen=self.run.frozen, settings=self.settings
            )
        if self.models != platform(self.engine, self.settings):
            raise BudgetError("平台模型配置已变化")

    def __call__(self, stage, request):
        self.check()
        model = self.models[stage == "verify"]
        length = model.window.check_synthesis(request)
        envelope = json.loads(request)
        if (envelope["model"], envelope["max_tokens"]) != (
            model.model,
            model.window.output_reserve,
        ):
            raise BudgetError("请求与模型配置不一致")
        investigation._check_data(json.loads(envelope["messages"][-1]["content"]), model.key)
        # Map and Reduce calls are independent of the four-round investigation allowance.
        self.count += 1
        key = sha256(f"{self.run.run_id}:{stage}:{self.count}".encode()).hexdigest()
        ledger = Ledger(self.engine, self.run.project_id, self.run.task_id, self.run.run_id, key)
        attempt = synthesis.Attempt(key, ledger)
        reserve = model.window.output_reserve
        try:
            with attempt.model(1, length, reserve, 30, batches=int(stage == "map")) as timeout:
                response = (self.client or investigation.HttpInvestigator(attempt)).complete(
                    base_url=model.url,
                    model=model.model,
                    api_key=model.key,
                    request=request,
                    timeout=timeout,
                )
                attempt.account(response, length, reserve)
                if not isinstance(response, dict) or len(encoded(response)) > reserve:
                    raise BudgetError("响应超出预留")
                investigation._check_data(response, model.key)
                ledger.left()
                return response
        finally:
            self.usage = ledger.snapshot()["concept"]
