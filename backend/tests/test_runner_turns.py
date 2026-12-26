import io
import json

import pytest
from hypothesis import given
from hypothesis import strategies as st
from test_chat_runs import BODY, events, setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_cli_bridge import answer
from test_personal_model_pool import GENERAL, RUNNERS, choose

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.chat.cli_bridge import read_text
from semantica_agent.modules.chat.models import ChatRun

RUNNERS_BY_FAMILY = [
    ("pi", "pi_rpc"),
    ("claude", "anthropic_claude"),
    ("codex", "openai_codex"),
    ("team", "pi_rpc"),
]


def test_empty_finish_reason_is_an_intermediate_delta_only():
    prefix = answer("已", "") + answer("出票", "")
    done = b"data: [DONE]\n"
    assert read_text(io.BytesIO(prefix + answer("") + done)) == "已出票"
    with pytest.raises(ValueError):
        read_text(io.BytesIO(prefix + done))


@given(st.lists(st.text(min_size=1, max_size=12), min_size=1, max_size=10), st.integers(0, 9))
def test_only_single_candidate_deltas_can_finish(parts, position):
    frames = [answer(part, None) for part in parts]
    end = answer("") + b"data: [DONE]\n"
    emitted = []
    assert read_text(io.BytesIO(b"".join(frames) + end), emitted.append) == "".join(parts)
    assert emitted == parts
    index = position % len(frames)
    frame = json.loads(frames[index][6:])
    frame["choices"].append(dict(frame["choices"][0], index=1))
    frames[index] = b"data: " + json.dumps(frame).encode() + b"\n\n"
    emitted.clear()
    with pytest.raises(ValueError):
        read_text(io.BytesIO(b"".join(frames) + end), emitted.append)
    assert emitted == parts[:index]


@pytest.mark.parametrize("agent,family", RUNNERS_BY_FAMILY)
def test_runner_turn(chat, agent, family):
    client, runtime, path = setup(chat)
    if agent == "team":
        data(
            client.post(
                RUNNERS,
                json=dict(
                    agent_id=agent,
                    display_name="Team",
                    npm_package="@team/agent",
                    pinned_version="1.0.0",
                    protocol_family=family,
                    enabled=True,
                ),
            )
        )
        data(
            client.post(
                RUNNERS + "/team/verify", json={"candidate_image_digest": "sha256:" + "3" * 64}
            )
        )
    data(choose(client, agent, [GENERAL]))
    frames = events(
        client.post(path + "/messages", json=dict(BODY, agent_runner=agent, model_id=GENERAL))
    )
    assert frames[2]["citations"] and frames[-1]["run_id"]
    (req,) = runtime.requests
    assert req.agent_runner == agent and req.runner_build["protocol_family"] == family
    with create_session_factory(client.app.state.engine)() as db:
        run = db.get(ChatRun, req.run_id)
        assert run.runner_build == req.runner_build and run.status == "completed"


def test_unapproved_build_or_missing_cancel_preserves_previous(chat):
    from test_agent_runners_and_probes import DIGEST_PI_V1
    from test_chat_sessions import API, KB

    from semantica_agent.config import ChatSandboxSettings
    from semantica_agent.modules.operations.probing import RunnerVerificationResult

    client, _ = chat
    verifier = client.app.state.agent_runner_verifier
    old = next(i for i in data(client.get(RUNNERS))["items"] if i["agent_id"] == "pi")
    candidate = "sha256:" + "e" * 64
    client.app.state.settings.chat_sandbox = ChatSandboxSettings(
        context="test",
        app_namespace="app",
        namespace="sessions",
        image="repo/pi@" + DIGEST_PI_V1,
        runner_images=[
            dict(
                agent_id="pi",
                npm_package=old["npm_package"],
                pinned_version="1.0.0",
                protocol_family="pi_rpc",
                image="repo/pi@" + candidate,
            )
        ],
    )
    url = RUNNERS + "/pi/verify"
    calls = len(verifier.calls)
    assert (
        client.post(
            url, json=dict(candidate_version="1.0.1", candidate_image_digest=candidate)
        ).status_code
        == 422
    )
    assert len(verifier.calls) == calls
    verifier.next_result = RunnerVerificationResult(
        True, "ready", True, True, dict(streaming=True, mcp_http=True, tool_cancel="false")
    )
    result = data(
        client.post(url, json=dict(candidate_version="1.0.0", candidate_image_digest=candidate))
    )
    assert result["verification_status"] == "failed"
    row = result["runner"]
    assert row["active_image_digest"] == DIGEST_PI_V1 and row["selectable"]
    data(client.post(API, json=KB))
    data(client.patch(RUNNERS + "/pi", json=dict(enabled=False, expected_version=row["version"])))
    assert client.post(API, json=KB).status_code == 422


@pytest.mark.parametrize("agent,family", RUNNERS_BY_FAMILY)
def test_pod_version_and_cancellation(agent, family):
    from dataclasses import replace

    from test_chat_sandbox import IMAGE, REQ, Cluster

    from semantica_agent.config import RunnerImage
    from semantica_agent.modules.chat import sandbox

    image = "repo/" + agent + "@sha256:" + "f" * 64
    entry = RunnerImage(
        agent_id=agent,
        npm_package="@team/" + agent,
        pinned_version="1.0.0",
        protocol_family=family,
        image=image,
    )
    req = replace(REQ, agent_runner=agent, runner_build=entry.build())
    pod = sandbox.PodSandbox(
        context="test",
        app_namespace="app",
        namespace="sessions",
        image=IMAGE,
        runner_images=[entry],
        admit=lambda _: True,
    )
    cluster = Cluster()
    pod._call = cluster.call
    pod._execute = cluster.execute
    for key in entry.build():
        with pytest.raises(RuntimeError):
            next(pod.stream(replace(req, runner_build={**entry.build(), key: "changed"})))
    assert not cluster.created
    stream = pod.stream(req)
    assert next(stream) == dict(type="ready")
    assert cluster.created[0]["spec"]["containers"][0]["image"] == image
    assert next(stream) == dict(type="search")
    assert stream.send({"hits": ["知识"]})["type"] == "text"
    assert cluster.inputs[0]["protocol_family"] == family
    pod.cancel(req.run_id)
    with pytest.raises(RuntimeError):
        next(stream)
    assert cluster.deleted


def test_old_incomplete_capabilities_or_removed_build_are_hidden(chat):
    from test_chat_sessions import API, KB

    from semantica_agent.modules.operations.models import AgentRunner

    client, _ = chat
    state = client.app.state
    with create_session_factory(state.engine).begin() as db:
        db.get(AgentRunner, "pi").protocol_capabilities_json = "{}"
    assert client.post(API, json=KB).status_code == 422
    assert choose(client, "pi", [GENERAL]).status_code == 422
    state.settings.chat_sandbox = None
    assert choose(client, "codex", [GENERAL]).status_code == 422
    assert client.post(RUNNERS + "/codex/verify", json={}).status_code == 422


def test_rename_does_not_reset_status(chat):
    client, _ = chat
    row = next(i for i in data(client.get(RUNNERS))["items"] if i["agent_id"] == "pi")
    changed = data(
        client.patch(
            RUNNERS + "/pi",
            json=dict(
                display_name="pi new",
                expected_version=row["version"],
                candidate_image_digest=row["active_image_digest"],
            ),
        )
    )
    assert changed["candidate_status"] == "ready"
