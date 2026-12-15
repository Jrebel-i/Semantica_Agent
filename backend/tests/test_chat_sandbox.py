import json
from dataclasses import replace
from secrets import token_hex

import pytest

from semantica_agent.modules.chat import sandbox

IMAGE = "registry.invalid/pi@sha256:" + "a" * 64
REQ = sandbox.SandboxRequest(
    "r1", "s1", "alice", "p1", "v1", "pg", "model#claude", None, "定义？", token_hex(), token_hex()
)


class Cluster:
    def __init__(self):
        self.created = []
        self.deleted = []
        self.inputs = []
        self.policies = [sandbox.network_policy("app")]
        self.events = [
            dict(type="response", command="prompt", success=True),
            dict(
                type="message_update",
                assistantMessageEvent=dict(type="thinking_delta", delta="私有"),
            ),
            dict(
                type="message_update", assistantMessageEvent=dict(type="text_delta", delta="中文")
            ),
            dict(type="agent_end", messages=[{"role": "assistant", "stopReason": "stop"}]),
        ]

    def call(self, *args, body=None):
        if args[0] == "get":
            return {"items": self.policies}
        if args[0] == "create":
            self.created.append(body)
        if args[0] == "delete":
            self.deleted.append(args[2])

    def execute(self, name, payload):
        self.inputs.append(payload)
        yield from self.events


@pytest.fixture
def pod():
    cluster = Cluster()
    runtime = sandbox.PodSandbox(
        context="test", namespace="sessions", app_namespace="app", image=IMAGE, admit=lambda r: True
    )
    runtime._call = cluster.call
    runtime._execute = cluster.execute
    return runtime, cluster


def test_isolation_and_first_search(pod):
    runtime, cluster = pod
    stream = runtime.stream(REQ)
    assert next(stream) == {"type": "ready"}
    manifest = cluster.created[0]
    spec = manifest["spec"]
    assert spec["automountServiceAccountToken"] is False
    assert spec["activeDeadlineSeconds"] <= 600
    (container,) = spec["containers"]
    assert container["image"] == IMAGE
    assert container["securityContext"]["readOnlyRootFilesystem"]
    assert container["securityContext"]["capabilities"]["drop"] == ["ALL"]
    assert set(container["resources"]["limits"]) == {"cpu", "memory", "ephemeral-storage"}
    assert spec["volumes"][0]["emptyDir"]["sizeLimit"]
    assert container["volumeMounts"][1]["readOnly"]
    assert next(stream) == {"type": "search"}
    assert not cluster.inputs
    assert stream.send({"hits": ["口径"]}) == {"type": "text", "text": "中文"}
    assert list(stream) == [{"type": "completed"}]
    assert cluster.deleted == [manifest["metadata"]["name"]]
    (payload,) = cluster.inputs
    assert payload["evidence"] == {"hits": ["口径"]}
    assert payload["token"] == REQ.model_token
    assert REQ.mcp_token not in str(payload)
    for secret in (REQ.model_token, REQ.mcp_token, REQ.question):
        assert secret not in str(manifest) + repr(REQ)


@pytest.mark.parametrize(
    "risk", ["no_policy", "extra_allow", "wrong_selector", "revoked", "empty_token"]
)
def test_admission_fails_before_creation(pod, risk):
    runtime, cluster = pod
    request = REQ
    if risk == "no_policy":
        cluster.policies.clear()
    if risk == "extra_allow":
        cluster.policies.append({"spec": {"egress": [{}]}})
    if risk == "wrong_selector":
        cluster.policies[0]["spec"]["podSelector"] = {}
    if risk == "revoked":
        runtime.admit = lambda r: False
    if risk == "empty_token":
        request = replace(REQ, model_token="")
    with pytest.raises(RuntimeError):
        next(runtime.stream(request))
    assert not cluster.created


def test_cancel_scoped_to_run_even_while_waiting_for_evidence(pod):
    runtime, cluster = pod
    a = runtime.stream(REQ)
    b = runtime.stream(replace(REQ, run_id="r2", user_id="bob", session_id="s2"))
    assert next(a) == next(b) == {"type": "ready"}
    names = [pod["metadata"]["name"] for pod in cluster.created]
    assert names[0] != names[1]
    assert next(a) == {"type": "search"}
    runtime.cancel("r1")
    assert names[0] in cluster.deleted and names[1] not in cluster.deleted
    with pytest.raises(RuntimeError):
        a.send({"hits": ["迟到"]})
    assert not cluster.inputs
    b.close()
    assert names[1] in cluster.deleted


@pytest.mark.parametrize(
    "bad",
    [
        [],
        [{"type": "response", "success": False}],
        [{"type": "agent_end", "messages": [{"role": "assistant", "stopReason": "error"}]}],
        [{"type": "tool_execution_start"}],
    ],
)
def test_rpc_failure_never_completes(pod, bad):
    runtime, cluster = pod
    cluster.events = bad
    stream = runtime.stream(REQ)
    next(stream)
    next(stream)
    with pytest.raises(RuntimeError):
        stream.send({"hits": ["证据"]})
    assert cluster.deleted


def test_wait_failure_cleans_up_and_redacts(pod, monkeypatch):
    runtime, cluster = pod

    def call(*args, **kwargs):
        if args[0] == "wait":
            raise ValueError(REQ.model_token)
        return cluster.call(*args, **kwargs)

    monkeypatch.setattr(runtime, "_call", call)
    with pytest.raises(RuntimeError) as err:
        next(runtime.stream(REQ))
    assert REQ.model_token not in str(err.value)
    assert cluster.deleted == [cluster.created[0]["metadata"]["name"]]


def test_split_sql_frame_and_echoed_model_grant(pod):
    runtime, cluster = pod

    def chunks(*pieces):
        cluster.events[1:-1] = [
            dict(type="message_update", assistantMessageEvent=dict(type="text_delta", delta=text))
            for text in pieces
        ]
        stream = runtime.stream(REQ)
        next(stream)
        next(stream)
        yield stream.send({"b_zone_tables": [{"table_fqn": "a.b.c"}]})
        yield from stream

    assert list(chunks("说明<sq", "l>SELECT 1</s", "ql>")) == [
        {"type": "text", "text": "说明"},
        {"type": "sql", "sql": "SELECT 1"},
        {"type": "completed"},
    ]
    frames = []
    with pytest.raises(RuntimeError):
        frames.extend(chunks("说明" + REQ.model_token[:9], REQ.model_token[9:]))
    assert frames == [{"type": "text", "text": "说明"}]


def test_real_pipe_protocol_with_local_pi_stub(tmp_path):
    import os
    import subprocess
    import sys

    from semantica_agent.modules.chat import pi_runner

    stub = tmp_path / "pi"
    stub.write_text(f"""#!{sys.executable}
import json,os,sys
assert '--no-tools' in sys.argv and '--no-session' in sys.argv
payload=json.loads(input())
assert payload['type']=='prompt' and '说明' in payload['message']
assert os.environ['SEMANTICA_MODEL_TOKEN'] not in str(payload)+str(sys.argv)
assert 'OTHER_CREDENTIAL' not in os.environ
for event in {Cluster().events!r}:
    print(json.dumps(event),flush=True)
""")
    stub.chmod(0o700)
    result = subprocess.run(
        [sys.executable, "-I", pi_runner.__file__],
        input=json.dumps(
            {
                "base_url": "https://proxy.invalid/v1",
                "model": REQ.model_id,
                "token": REQ.model_token,
                "question": "说明",
                "evidence": {"hits": ["口径"]},
            }
        ),
        text=True,
        capture_output=True,
        check=True,
        env={"PATH": str(tmp_path) + ":" + os.environ["PATH"], "OTHER_CREDENTIAL": token_hex()},
        timeout=5,
        cwd=tmp_path,
    )
    assert list(pi_runner.events(map(json.loads, result.stdout.splitlines()))) == [
        {"type": "text", "text": "中文"}
    ]
    assert REQ.model_token not in (tmp_path / ".pi/agent/models.json").read_text()


@pytest.mark.parametrize(
    "config", [{"namespace": "app"}, {"image": "registry.invalid/pi:latest"}, {"context": ""}]
)
def test_rejects_unbound_cluster_or_image(config):
    with pytest.raises(ValueError):
        sandbox.PodSandbox(
            **(
                dict(
                    context="test",
                    namespace="sessions",
                    app_namespace="app",
                    image=IMAGE,
                    admit=lambda r: True,
                )
                | config
            )
        )


def test_gateway_checks_active_build_and_turn_on_each_admission(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from semantica_agent.db import engine
    from semantica_agent.modules.chat import grants

    runner = SimpleNamespace(
        enabled=True,
        readiness_status="ready",
        handshake_verified=True,
        active_version="0.52.3",
        npm_package="@mariozechner/pi-coding-agent",
        protocol_family="pi_rpc",
        active_image_digest=IMAGE.partition("@")[2],
    )
    run = SimpleNamespace(**vars(REQ), content=REQ.question)
    db = SimpleNamespace(get=lambda table, key: runner)
    monkeypatch.setattr(engine, "create_session_factory", lambda e: lambda: nullcontext(db))
    monkeypatch.setattr(grants, "verify", lambda *args: run)
    runtime = sandbox.for_gateway(
        object(), context="test", namespace="sessions", app_namespace="app", image=IMAGE
    )
    assert runtime.admit(REQ)
    assert not runtime.admit(replace(REQ, release_id="v2"))
    runner.active_image_digest = "sha256:" + "b" * 64
    assert not runtime.admit(REQ)


def test_stop_during_last_rpc_frame_cannot_complete(pod):
    runtime, cluster = pod
    stream = runtime.stream(REQ)
    next(stream)
    next(stream)
    assert stream.send({"hits": ["口径"]})["type"] == "text"
    runtime.cancel(REQ.run_id)
    with pytest.raises(RuntimeError):
        next(stream)


def test_failed_create_does_not_delete_existing_pod(pod):
    runtime, cluster = pod

    def conflict(*args, **kwargs):
        if args[0] == "create":
            raise RuntimeError("already exists")
        return cluster.call(*args, **kwargs)

    runtime._call = conflict
    with pytest.raises(RuntimeError):
        next(runtime.stream(REQ))
    assert not cluster.deleted


def test_unknown_create_reconciles_only_owned_pod(pod):
    runtime, cluster = pod

    def timeout(*args, **kwargs):
        if args[0] == "create":
            cluster.call(*args, **kwargs)
            raise TimeoutError
        if args[:2] == ("get", "pod"):
            return cluster.created[0]
        return cluster.call(*args, **kwargs)

    runtime._call = timeout
    with pytest.raises(RuntimeError):
        next(runtime.stream(REQ))
    assert cluster.deleted == [cluster.created[0]["metadata"]["name"]]


def test_restart_reaps_only_expired_managed_pods(pod):
    runtime, cluster = pod
    from copy import deepcopy
    from datetime import UTC, datetime

    stream = runtime.stream(REQ)
    next(stream)
    expired = deepcopy(cluster.created[0])
    expired["metadata"]["creationTimestamp"] = "2000-01-01T00:00:00Z"
    unrelated = deepcopy(expired)
    unrelated["metadata"]["name"] = "pi-unrelated"
    fresh = deepcopy(expired)
    fresh["metadata"]["creationTimestamp"] = datetime.now(UTC).isoformat()
    fresh["metadata"]["name"] = "pi-" + "1" * 48

    def listing(*args, **kwargs):
        if args[:2] == ("get", "pods"):
            return {"items": [expired, unrelated, fresh]}
        return cluster.call(*args, **kwargs)

    runtime._call = listing
    runtime.reap()
    assert cluster.deleted == [expired["metadata"]["name"]]
    stream.close()
