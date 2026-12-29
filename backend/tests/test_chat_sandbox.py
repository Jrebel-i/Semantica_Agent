import json
from dataclasses import replace
from secrets import token_hex

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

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
        self.staged = []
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

    def execute(self, name, payload, *, stage=False):
        if stage:
            self.staged.append(payload)
            yield {"staged": sandbox.context_sha256(**payload)}
            return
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
        yield stream.send(
            {"can_generate_sql": True, "sql_context": {"datasets": {"ds": {"table_fqn": "a.b.c"}}}}
        )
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


@given(st.sets(st.integers(0, 98)))
@example({5, 8})
def test_frame_partition_preserves_text_and_one_sql(cuts):
    source = "中文说明<sql>SELECT 1</sql>"
    cuts = sorted({0, len(source), *(c % len(source) for c in cuts)})
    chunks = (dict(text=source[a:b]) for a, b in zip(cuts, cuts[1:], strict=False))
    *parts, sql = sandbox._frames(chunks, REQ, True)
    assert all(frame["type"] == "text" for frame in parts)
    assert "".join(frame["text"] for frame in parts) == "中文说明"
    assert sql == {"type": "sql", "sql": "SELECT 1"}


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
instructions=payload['message'].split('\\n',1)[0]
assert payload['type']=='prompt' and '说明' in payload['message']
assert '正文禁止使用三反引号代码块' in instructions and '```' not in instructions
assert (
    '不得出现独立的英文单词 '
    'select、with、insert、update、delete、drop、alter、create、merge、truncate'
    in instructions
)
assert '单反引号行内格式' in instructions
assert '上述限制仅适用于正文。本轮仅解释知识，不输出 SQL。' in instructions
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


@pytest.mark.parametrize("protocol_family", ["openai_codex", "anthropic_claude"])
@pytest.mark.parametrize("can_generate_sql", [False, True])
def test_prompt_prose_guardrail_reaches_cli_runners_and_preserves_sql_rule(
    monkeypatch, protocol_family, can_generate_sql
):
    from semantica_agent.modules.chat import cli_bridge, pi_runner

    captured = {}

    def fake_run(payload, prompt):
        captured["payload"] = payload
        captured["prompt"] = prompt

    monkeypatch.setattr(cli_bridge, "run", fake_run)
    evidence = (
        {"hits": ["口径"], "sql_context": {"metric": "m1"}, "can_generate_sql": True}
        if can_generate_sql
        else {"hits": ["口径"]}
    )
    question = "请解释 ```示例``` 对应的公式"
    pi_runner.run(
        {
            "protocol_family": protocol_family,
            "base_url": "https://proxy.invalid/v1",
            "model": REQ.model_id,
            "token": REQ.model_token,
            "question": question,
            "evidence": evidence,
        }
    )
    instructions, body = captured["prompt"]["message"].split("\n", 1)
    assert "正文禁止使用三反引号代码块" in instructions
    assert "```" not in instructions
    assert (
        "不得出现独立的英文单词 "
        "select、with、insert、update、delete、drop、alter、create、merge、truncate" in instructions
    )
    assert "单反引号行内格式" in instructions
    assert "上述限制仅适用于正文。" in instructions
    if can_generate_sql:
        assert "<sql>候选语句</sql>" in instructions
    else:
        assert "本轮仅解释知识，不输出 SQL。" in instructions
    assert json.loads(body)["question"] == question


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

    from semantica_agent.core.errors import AppError
    from semantica_agent.db import engine
    from semantica_agent.modules.chat import analysis, grants, router

    runner = SimpleNamespace(
        enabled=True,
        readiness_status="ready",
        handshake_verified=True,
        protocol_capabilities_json=json.dumps(
            dict(streaming=True, mcp_http=True, tool_cancel=True)
        ),
        active_version="0.52.3",
        npm_package="@mariozechner/pi-coding-agent",
        protocol_family="pi_rpc",
        active_image_digest=IMAGE.partition("@")[2],
    )
    run = SimpleNamespace(**vars(REQ), content=REQ.question)
    locks = []

    def get_runner(table, key, *, with_for_update=False):
        assert key == REQ.agent_runner
        locks.append(with_for_update)
        return runner

    db = SimpleNamespace(get=get_runner)
    monkeypatch.setattr(engine, "create_session_factory", lambda e: lambda: nullcontext(db))
    monkeypatch.setattr(grants, "verify", lambda *args: run)
    runtime = sandbox.for_gateway(
        object(), context="test", namespace="sessions", app_namespace="app", image=IMAGE
    )
    state = SimpleNamespace(settings=SimpleNamespace(chat_sandbox=runtime.settings))
    assert router._build(db, state.settings, "pi")["image_digest"] == runner.active_image_digest
    assert analysis._image(db, state) == IMAGE
    assert runtime.admit(REQ)
    assert locks == [True, False, False]
    assert not runtime.admit(replace(REQ, release_id="v2"))
    scoped = replace(REQ, skills=(_skill(),))
    assert not runtime.admit(scoped)
    run.context_manifest = {"sha256": sandbox.context_sha256(scoped.attachments, scoped.skills)}
    assert runtime.admit(scoped)
    assert not runtime.admit(REQ)
    assert not runtime.admit(replace(scoped, skills=(_skill(**{"SKILL.md": "同名其他用户"}),)))
    run.context_manifest = None
    for field, value in (
        ("enabled", False),
        ("handshake_verified", False),
        ("readiness_status", "pending"),
        ("protocol_capabilities_json", "{}"),
        ("active_version", "0.0.0"),
        ("active_image_digest", "sha256:" + "b" * 64),
    ):
        with monkeypatch.context() as context:
            context.setattr(runner, field, value)
            with pytest.raises(AppError) as caught:
                router._build(db, state.settings, "pi")
            assert caught.value.code == "CHAT_RUNNER_UNAVAILABLE"
            assert analysis._image(db, state) is None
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


@pytest.mark.parametrize("analysis", [False, True])
@pytest.mark.parametrize("ownership", ["current", "other", "unknown"])
def test_unknown_create_reconciles_only_owned_pod(pod, ownership, analysis):
    runtime, cluster = pod

    def timeout(*args, **kwargs):
        if args[0] == "create":
            cluster.call(*args, **kwargs)
            raise TimeoutError
        if args[:2] == ("get", "pod"):
            if ownership != "current":
                annotations = {"semantica.io/attempt": "another"} if ownership == "other" else {}
                return {"metadata": {"annotations": annotations}}
            return cluster.created[0]
        return cluster.call(*args, **kwargs)

    runtime._call = timeout
    with pytest.raises(TimeoutError if analysis else RuntimeError):
        if analysis:
            runtime.run_analysis("analysis", {}, None, lambda: IMAGE)
        else:
            next(runtime.stream(REQ))
    expected = [cluster.created[0]["metadata"]["name"]] if ownership == "current" else []
    assert cluster.deleted == expected


@pytest.mark.parametrize("current", [None, "repo/pi@sha256:" + "b" * 64])
def test_analysis_delivery_rechecks_original_image(pod, current):
    runtime, cluster = pod
    images = iter([IMAGE, current])
    runtime.analysis_pipe = lambda *args: pytest.fail("stale image received the file")
    with pytest.raises(RuntimeError):
        runtime.run_analysis("analysis", {}, None, lambda: next(images))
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


def _attachment(data=b"private memo", name="note.txt", media="text/plain", key="a1"):
    from base64 import b64encode
    from hashlib import sha256

    return dict(
        attachment_id=key,
        filename=name,
        size_bytes=len(data),
        media_type=media,
        sha256=sha256(data).hexdigest(),
        content_b64=b64encode(data).decode(),
    )


def _skill(**extra):
    from hashlib import sha256

    files = {"SKILL.md": "本轮偏好", **extra}
    digest = "|".join(f"{k}:{sha256(v.encode()).hexdigest()}" for k, v in sorted(files.items()))
    return dict(
        skill_id="s1",
        name="排版",
        version=2,
        files=files,
        content_sha256=sha256(digest.encode()).hexdigest(),
    )


def test_turn_context_isolated_from_manifests_and_next_turn(pod):
    runtime, cluster = pod
    request = replace(REQ, attachments=(_attachment(),), skills=(_skill(),))
    stream = runtime.stream(request)
    assert next(stream) == {"type": "ready"}
    spec = cluster.created[0]["spec"]
    assert len(spec["containers"]) == 2
    pi, writer = spec["containers"]
    for secret in ("本轮偏好", request.attachments[0]["content_b64"], "排版", "note.txt"):
        assert secret not in str(spec) + repr(request)
    for volume in writer["volumeMounts"]:
        assert not volume.get("readOnly")
        assert any(m["name"] == volume["name"] and m["readOnly"] for m in pi["volumeMounts"])
        assert any(
            v["name"] == volume["name"] and v["emptyDir"]["medium"] == "Memory"
            for v in spec["volumes"]
        )
    stream.close()
    later = runtime.stream(replace(REQ, run_id="other"))
    next(later)
    assert len(cluster.created[-1]["spec"]["containers"]) == 1
    later.close()


@pytest.mark.parametrize(
    "request_data",
    [
        dict(attachments=(_attachment(name="../note.txt"),)),
        dict(attachments=(_attachment(data=b"a" * 262145),)),
        dict(attachments=(_attachment(data=b"\xff"),)),
        dict(attachments=(_attachment() | {"size_bytes": 1},)),
        dict(attachments=(_attachment() | {"content_b64": "!"},)),
        dict(attachments=(_attachment() | {"sha256": "0" * 64},)),
        dict(attachments=(_attachment(name="x.png", media="image/png"),)),
        dict(attachments=tuple(_attachment(key=f"a{i}") for i in range(6))),
        dict(skills=(_skill(**{"../.pi/extensions/evil.js": "evil"}),)),
        dict(skills=(_skill() | {"files": {"SKILL.md": "changed"}},)),
        dict(skills=(_skill() | {"skill_id": "../bob"},)),
        dict(skills=(_skill(**{"a": "x" * 262144}),)),
    ],
)
def test_invalid_context_is_rejected_before_provisioning(pod, request_data):
    runtime, cluster = pod
    with pytest.raises(RuntimeError):
        next(runtime.stream(replace(REQ, **request_data)))
    assert not cluster.created


def test_local_writer_to_pi_roundtrip_png_text_and_passive_skill(tmp_path, pod):
    import os
    import subprocess
    import sys
    from base64 import b64decode

    from semantica_agent.modules.chat import pi_runner

    png = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
        "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    runtime, cluster = pod
    skill = _skill(**{"scripts/demo.py": "open('ran','w').close()"})
    image = _attachment(b64decode(png), "chart.png", "image/png", "a2")
    request = replace(REQ, attachments=(_attachment(), image), skills=(skill,))
    stream = runtime.stream(request)
    next(stream)
    next(stream)
    stream.send({"hits": ["证据"]})
    stream.close()
    command = [sys.executable, "-I", pi_runner.__file__]

    def invoke(payload, *args):
        return subprocess.run(
            [*command, *args],
            cwd=tmp_path,
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            timeout=5,
            env={"PATH": str(tmp_path) + ":" + os.environ["PATH"]},
        )

    (inputs,) = cluster.staged
    assert request.model_token not in str(inputs)
    result = invoke(inputs, "stage")
    assert json.loads(result.stdout) == {"staged": sandbox.context_sha256(**inputs)}
    assert invoke(inputs, "stage").returncode != 0
    script = tmp_path / "skills/personal/s1/scripts/demo.py"
    assert script.stat().st_mode & 0o777 == 0o440
    stub = tmp_path / "pi"
    stub.write_text(f"""#!{sys.executable}
import json,sys
assert '--no-tools' in sys.argv and '--no-skills' in sys.argv and '--no-extensions' in sys.argv
payload=json.loads(input())
assert 'private memo' in payload['message'] and '本轮偏好' in payload['message']
assert payload['images']==[dict(type='image',data='{png}',mimeType='image/png')]
print(json.dumps(dict(type="message_start",message=payload)))
for event in {Cluster().events!r}:
    print(json.dumps(event),flush=True)
""")
    stub.chmod(0o700)
    (prompt,) = cluster.inputs
    assert "private memo" not in str(prompt) and png not in str(prompt)
    script.chmod(0o600)
    script.write_text("modified")
    assert invoke(prompt).returncode != 0
    assert not (tmp_path / ".pi").exists()
    script.write_text(skill["files"]["scripts/demo.py"])
    script.chmod(0o440)
    result = invoke(prompt)
    assert result.returncode == 0
    assert not (tmp_path / "ran").exists()
    assert "private memo" not in result.stdout and png not in result.stdout
    provider = json.loads((tmp_path / ".pi/agent/models.json").read_text())["providers"][
        "semantica"
    ]
    assert "image" in provider["models"][0]["input"]


@pytest.mark.parametrize("mode", ["digest", "cancel", "denied"])
def test_mount_failure_never_announces_ready_and_reaps(pod, mode):
    runtime, cluster = pod

    def stage(name, payload, *, stage):
        if mode == "cancel":
            runtime.cancel(REQ.run_id)
        yield {"staged": "wrong" if mode == "digest" else sandbox.context_sha256(**payload)}

    runtime._execute = stage
    if mode == "denied":
        runtime.admit = lambda req: not cluster.created
    with pytest.raises(RuntimeError):
        next(runtime.stream(replace(REQ, skills=(_skill(),))))
    assert cluster.deleted[-1] == cluster.created[0]["metadata"]["name"]
    assert not cluster.inputs


def test_rejects_grant_nested_in_personal_context(pod):
    runtime, cluster = pod
    with pytest.raises(RuntimeError):
        next(runtime.stream(replace(REQ, skills=(_skill(**{"notes.txt": REQ.model_token}),))))
    assert not cluster.created


@pytest.mark.parametrize(
    "extra",
    [
        {"docs": "file", "docs/format.md": "conflict"},
        {"超" * 86: "too long"},
        {"/".join(["a" * 220] * 20): "too long"},
        {"level/" * 1200 + "demo.txt": "too deep"},
    ],
)
def test_skill_must_be_representable_as_a_directory(extra):
    with pytest.raises(ValueError):
        sandbox.turn_files([], [_skill(**extra)])
