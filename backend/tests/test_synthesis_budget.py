"""S16 complete request limits and shared tool reservations."""

import pytest

from semantica_agent.request_budget import BudgetError, ModelBudget


def test_synthesis_preserves_smaller_deployment_caps_and_separate_s04_check():
    large = ModelBudget(window=200000, output=32000, margin=1000)
    assert large.output_reserve == 8000 and large.input_limit == 40000
    assert large.check_synthesis(b"a" * 40000) == 40000
    with pytest.raises(BudgetError):
        large.check_synthesis(b"a" * 40001)
    assert large.check(b"a" * 40001) == 40001
    small = ModelBudget(window=12000, output=2000, margin=1000)
    assert small.input_limit == 9000 and small.output_reserve == 2000
    assert small.version != large.version and small.version == small.model_copy().version
    assert small.check_synthesis(("证" * 3000).encode()) == 9000
    with pytest.raises(BudgetError):
        small.check_synthesis(("证" * 3001).encode())
    tuned = ModelBudget(window=200000, output=8000, margin=1000, target_input=99000)
    assert tuned.input_limit == 64000
    assert tuned.model_copy(update={"target_input": 1000}).input_limit == 1000
    with pytest.raises(BudgetError):
        ModelBudget(window=10, output=9, margin=2).check_synthesis(b"x")


def test_parallel_reads_hold_shared_window_until_round_ends():
    from concurrent.futures import ThreadPoolExecutor

    from semantica_agent.modules.distillation.synthesis import Round

    limits = ModelBudget(window=6000, output=500, margin=500)
    pool = Round(limits, loaded=1000, mandatory=500, growth=500)

    def take(i):
        try:
            return pool.reserve(str(i), 2000)
        except BudgetError:
            return 0

    with ThreadPoolExecutor(4) as threads:
        sizes = list(threads.map(take, range(4)))
    assert sorted(sizes) == [0, 0, 1000, 2000]
    key = str(sizes.index(2000))
    with pytest.raises(BudgetError):
        pool.consume(key, 2001)
    assert take(5) == 0
    pool.consume(key, 1500)
    assert take(6) == 500
    with pytest.raises(BudgetError):
        pool.consume(key, 0)
    with pytest.raises(BudgetError):
        pool.reserve(key, 100)


def test_payload_includes_wrappers_and_parallel_tool_replies():
    import json

    from semantica_agent.modules.distillation.synthesis import serialize

    model = ModelBudget(window=200000, output=14000, margin=500)
    data = dict(sources=["证据" * 120, "\\n" * 100])
    full = serialize(model, "local", "system", data)
    assert json.loads(full)["max_tokens"] == 8000
    assert len(full) > len(json.dumps(data, ensure_ascii=False).encode())
    with pytest.raises(BudgetError):
        serialize(
            model.model_copy(update=dict(target_input=len(full) - 1)), "local", "system", data
        )
    with pytest.raises(BudgetError):
        serialize(model, "local", "system", dict(sources=["x" * 21000] * 2))


def test_unknown_model_usage_keeps_reserved_amount_and_blocks_replay():
    from semantica_agent.modules.distillation.synthesis import Attempt

    class Store:
        items = {}

        def reserve(self, key, **amounts):
            if key in self.items:
                raise BudgetError("replayed")
            self.items[key] = amounts
            return 4

        def settle(self, key, **charges):
            self.items[key]["settled"] = charges

    store = Store()
    attempt = Attempt("job", store)
    with attempt.model(1, 4000, 2000, 10) as timeout:
        assert timeout == 4
    assert store.items["job/model/1"]["settled"] == {}
    with pytest.raises(BudgetError), Attempt("job", store).model(1, 4000, 2000, 10):
        pytest.fail("must not repeat a reserved call")
    with attempt.tool(1):
        pass
    assert store.items["job/tool/1"]["settled"] == dict(input_tokens=0, output_tokens=0)


def test_opt_in_synthesis_profile_preserves_legacy_version_and_validates_bounds():
    import hashlib

    legacy = ModelBudget(window=200000, output=32000, margin=1000)
    expected_legacy = hashlib.sha256(
        b"s16-v1:utf8_bytes:40000:8000:"
        b'{"window":200000,"output":32000,"margin":1000,"target_input":40000}'
    ).hexdigest()
    assert legacy.version == expected_legacy
    assert not legacy.configured_synthesis
    assert legacy.response_byte_limit == 65_536
    assert legacy.reduce_payload_limit == 12_000

    configured = ModelBudget(
        window=262144,
        output=65536,
        margin=8192,
        target_input=64000,
        synthesis_output=16000,
        synthesis_response_bytes=131072,
        synthesis_reduce_bytes=48000,
    )
    assert configured.configured_synthesis
    assert configured.output_reserve == 16000
    assert configured.response_byte_limit == 131072
    assert configured.reduce_payload_limit == 48000
    assert configured.input_limit == 64000
    assert (
        configured.version
        == hashlib.sha256(
            b"s16-v2:utf8_bytes:64000:16000:131072:48000:"
            b'{"window":262144,"output":65536,"margin":8192,"target_input":64000,'
            b'"synthesis_output":16000,"synthesis_response_bytes":131072,"synthesis_reduce_bytes":48000}'
        ).hexdigest()
    )
    assert not configured.configured_audit
    assert configured.audit_output_reserve == 16000
    assert configured.audit_response_byte_limit == 131072
    audit = ModelBudget(
        **configured.model_dump(exclude_none=True),
        audit_output=1024,
        audit_response_bytes=12000,
        audit_target_input=9000,
    )
    assert audit.configured_audit and audit.audit_input_limit == 9000
    assert (
        audit.version
        == hashlib.sha256(
            (
                "s16-v3:utf8_bytes:64000:16000:131072:48000:9000:1024:12000:"
                + audit.model_dump_json(exclude={"omit_temperature"})
            ).encode()
        ).hexdigest()
    )
    assert (
        ModelBudget(window=4000, output=3000, margin=500, audit_output=1000).audit_input_limit
        == 2500
    )
    for change in (
        dict(audit_output=32001),
        dict(output=500, audit_output=501),
        dict(audit_response_bytes=1048577),
        dict(audit_target_input=64001),
    ):
        with pytest.raises(ValueError):
            ModelBudget(**(dict(window=90000, output=40000, margin=1000) | change))

    with pytest.raises(ValueError):
        ModelBudget(window=200000, output=8000, margin=1000, synthesis_output=16000)
    with pytest.raises(ValueError):
        ModelBudget(window=200000, output=65536, margin=1000, synthesis_output=32001)
    with pytest.raises(ValueError):
        ModelBudget(window=200000, output=65536, margin=1000, synthesis_response_bytes=1_048_577)
    with pytest.raises(ValueError):
        ModelBudget(window=200000, output=65536, margin=1000, synthesis_reduce_bytes=64_001)


def test_omit_temperature_budget_and_serialization():
    import json

    from semantica_agent.modules.distillation import synthesis
    from semantica_agent.modules.documents.migrator import (
        serialize_request,
        serialize_semantic_request,
    )

    base = ModelBudget(window=200000, output=32000, margin=8192)
    omitted = ModelBudget(window=200000, output=32000, margin=8192, omit_temperature=True)
    assert base.version != omitted.version

    s1_base = json.loads(
        serialize_semantic_request(
            model="model-a", budget=base, system_prompt="sys", payload={"k": 1}
        )
    )
    s1_omitted = json.loads(
        serialize_semantic_request(
            model="model-a", budget=omitted, system_prompt="sys", payload={"k": 1}
        )
    )
    assert s1_base["temperature"] == 0 and "temperature" not in s1_omitted

    legacy_omitted = json.loads(serialize_request("generate", "model-a", omitted, lines=[]))
    assert "temperature" not in legacy_omitted

    s2_base = json.loads(synthesis.serialize(base, "model-a", "sys", {"k": 1}))
    s2_omitted = json.loads(synthesis.serialize(omitted, "model-a", "sys", {"k": 1}))
    assert s2_base["temperature"] == 0 and "temperature" not in s2_omitted
