"""Only the runner manifest and RPCs known to the current release reach kubectl."""

import json
import runpy
from pathlib import Path
from uuid import uuid4

import pytest

from semantica_agent.modules.chat.sandbox import _manifest, _mount_inputs, _name

IMAGE = "test/pi@sha256:" + "a" * 64
EXTRA = "registry.invalid:5000/claude@sha256:" + "b" * 64
CREATE = ["create", "-f", "-"]
NS = "isolated-sessions"
NAME = _name("trial")
MANAGER = Path(__file__).resolve().parents[2] / "deploy/runner/manager/server.py"


@pytest.fixture
def gate():
    validate = runpy.run_path(str(MANAGER))["validate"]

    def request(args, body=None, images=IMAGE):
        return validate(["--context", "session", "--namespace", NS, *args], body, NS, images)

    return request


@pytest.mark.parametrize("inputs", [False, True])
def test_only_exact_runner_manifest_is_admitted(gate, inputs):
    pod = _manifest(NAME, IMAGE)
    pod["metadata"]["annotations"] = {"semantica.io/attempt": uuid4().hex}
    if inputs:
        _mount_inputs(pod["spec"])
    args = ["create", "-f", "-"]
    assert json.loads(gate(args, pod)) == pod
    for field, value in (
        ("automountServiceAccountToken", True),
        ("hostNetwork", True),
        ("serviceAccountName", "other"),
        ("volumes", []),
    ):
        with pytest.raises(ValueError):
            gate(args, {**pod, "spec": {**pod["spec"], field: value}})
    pod["spec"]["containers"][0]["image"] = "other"
    with pytest.raises(ValueError):
        gate(args, pod)


@pytest.mark.parametrize("image", [IMAGE, EXTRA])
@pytest.mark.parametrize("inputs", [False, True])
def test_approved_images_require_the_entire_matching_manifest(gate, image, inputs):
    allowed = {IMAGE, EXTRA}
    pod = _manifest(NAME, image)
    pod["metadata"]["annotations"] = {"semantica.io/attempt": uuid4().hex}
    if inputs:
        _mount_inputs(pod["spec"])
    assert gate(CREATE, pod, allowed) == json.dumps(pod, sort_keys=True).encode()
    container = pod["spec"]["containers"][-1]
    if inputs:
        container["image"] = EXTRA if image == IMAGE else IMAGE
        with pytest.raises(ValueError, match="^Unapproved runner specification$"):
            gate(CREATE, pod, allowed)
        container["image"] = image
    container["command"] = ["sh"]
    with pytest.raises(ValueError, match="^Unapproved runner specification$"):
        gate(CREATE, pod, allowed)


@pytest.mark.parametrize("bad", ["", "pi:latest", IMAGE[:-1], IMAGE.replace("pi", "*"), None])
def test_invalid_allowlist_entry_blocks_even_an_approved_request(gate, bad):
    pod = _manifest(NAME, IMAGE)
    pod["metadata"]["annotations"] = {"semantica.io/attempt": uuid4().hex}
    with pytest.raises(ValueError, match="^Unapproved runner specification$"):
        gate(CREATE, pod, [IMAGE, bad])


@pytest.mark.parametrize("image", [IMAGE.replace("pi", "other"), EXTRA, "pi:latest", None])
def test_single_image_requires_exact_reference(gate, image):
    pod = _manifest(NAME, image)
    pod["metadata"]["annotations"] = {"semantica.io/attempt": uuid4().hex}
    with pytest.raises(ValueError, match="^Unapproved runner specification$"):
        gate(CREATE, pod)


def test_commands_cannot_switch_scope_or_execute_arbitrary_programs(gate):
    rpc = ["exec", "-i", NAME, "-c", "pi", "--", "python", "-I", "/opt/pi_runner.py"]
    assert gate(rpc) is None
    assert gate(["get", "networkpolicies", "-o", "json"]) is None
    for args in (
        rpc + ["extra"],
        rpc[:6] + ["sh"],
        ["get", "secrets"],
        ["delete", "pod", "other", "--ignore-not-found", "--wait=false"],
        ["get", "pods", "-l", "app=semantica-pi", "-o", "json", "-A"],
        ["--namespace", "other", *rpc],
    ):
        with pytest.raises(ValueError):
            gate(args)


def test_only_manager_receives_credentials_and_rbac_is_confined_to_sessions():
    render = runpy.run_path(str(MANAGER.with_name("render.py")))["render"]
    plan = render("app", NS, IMAGE, IMAGE)
    account, role, binding, config = plan["resources"]
    assert not account["automountServiceAccountToken"]
    assert role["metadata"]["namespace"] == binding["metadata"]["namespace"] == NS
    assert binding["subjects"][0]["namespace"] == "app"
    assert {r for rule in role["rules"] for r in rule["resources"]} == {
        "pods",
        "pods/exec",
        "networkpolicies",
    }
    assert config["immutable"]
    spec = plan["patch"]["spec"]["template"]["spec"]
    assert not spec["automountServiceAccountToken"]
    assert [
        c["name"]
        for c in spec["containers"]
        for m in c["volumeMounts"]
        if m["name"] == "manager-auth"
    ] == ["session-manager"]
    with pytest.raises(ValueError):
        render(NS, NS, IMAGE, IMAGE)
    with pytest.raises(ValueError):
        render("app", NS, IMAGE, "pi:latest")


@pytest.mark.parametrize(
    "raw,approved",
    [
        (None, {IMAGE}),
        (f", {EXTRA},,{EXTRA}", {IMAGE, EXTRA}),
        (json.dumps(["", EXTRA, IMAGE]), {IMAGE, EXTRA}),
        (f"{EXTRA},pi:latest", set()),
        (f"{EXTRA},registry.example.com/app:v1@sha256:{'a' * 64}", set()),
        (f"{EXTRA},registry.example.com/@sha256:{'a' * 64}", set()),
        (json.dumps([EXTRA, None]), set()),
        ("[", set()),
    ],
)
def test_handler_forwards_only_configured_runner_images(tmp_path, monkeypatch, raw, approved):
    import socket

    module = runpy.run_path(str(MANAGER))
    handler = module["Handler"]
    stub = tmp_path / "kubectl"
    stub.write_text("#!/bin/sh\ncat\n")
    stub.chmod(0o700)
    monkeypatch.setitem(handler.handle.__globals__, "KUBECTL", str(stub))
    monkeypatch.setenv("SESSION_NS", NS)
    monkeypatch.setenv("RUNNER_IMAGE", IMAGE)
    monkeypatch.delenv("ADDITIONAL_RUNNER_IMAGES", raising=False)
    if raw is not None:
        monkeypatch.setenv("ADDITIONAL_RUNNER_IMAGES", raw)
    for image in (IMAGE, EXTRA, EXTRA.replace("claude", "other")):
        pod = _manifest(NAME, image)
        pod["metadata"]["annotations"] = {"semantica.io/attempt": uuid4().hex}
        _mount_inputs(pod["spec"])
        argv = ["--context", "session", "--namespace", NS, *CREATE]
        client, server = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with client, server, (tmp_path / "output").open("w+b") as output:
            socket.send_fds(client, [json.dumps([argv, pod]).encode()], [output.fileno()] * 2)
            if image in approved:
                handler(server, None, module["Manager"])
                output.seek(0)
                assert json.load(output) == pod
            else:
                with pytest.raises(ValueError, match="^Unapproved runner specification$"):
                    handler(server, None, module["Manager"])


@pytest.mark.parametrize(
    "args",
    [
        ["get", "networkpolicies", "-o", "json"],
        ["get", "pods", "-l", "app=semantica-pi", "-o", "json"],
        ["get", "pod", NAME, "-o", "json"],
        ["delete", "pod", NAME, "--ignore-not-found", "--wait=false"],
        ["wait", "--for=condition=Ready", "pod/" + NAME, "--timeout=60s"],
        ["exec", "-i", NAME, "-c", "pi", "--", "python", "-I", "/opt/pi_runner.py"],
        ["exec", "-i", NAME, "-c", "inputs", "--", "python", "-I", "/opt/pi_runner.py", "stage"],
        ["exec", "-i", NAME, "-c", "pi", "--", "python", "-I", "/opt/analyze_result.py"],
    ],
)
def test_non_create_commands_survive_broken_image_env(tmp_path, monkeypatch, args):
    import socket

    module = runpy.run_path(str(MANAGER))
    handler = module["Handler"]
    stub = tmp_path / "kubectl"
    stub.write_text("#!/bin/sh\necho ok\n")
    stub.chmod(0o700)
    monkeypatch.setitem(handler.handle.__globals__, "KUBECTL", str(stub))
    monkeypatch.setenv("SESSION_NS", NS)
    monkeypatch.delenv("RUNNER_IMAGE", raising=False)
    monkeypatch.setenv("ADDITIONAL_RUNNER_IMAGES", "[broken")
    argv = ["--context", "session", "--namespace", NS, *args]
    client, server = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with client, server, (tmp_path / "output").open("w+b") as output:
        socket.send_fds(client, [json.dumps([argv, None]).encode()], [output.fileno()] * 2)
        handler(server, None, module["Manager"])
        assert client.recv(1) == b"1"


@pytest.mark.parametrize("capacity", [1, 2, 4, 12])
def test_disconnect_stops_exec_and_busy_exec_allows_delete(tmp_path, monkeypatch, capacity):
    import os
    import select
    import socket
    import threading
    from contextlib import ExitStack

    module = runpy.run_path(str(MANAGER))
    manager = module["Manager"]
    handler = module["Handler"]
    stub = tmp_path / "kubectl"
    stub.write_text('#!/bin/sh\nif [ "$5" = exec ]; then echo started; exec sleep 4; fi\n')
    stub.chmod(0o700)
    monkeypatch.setitem(handler.handle.__globals__, "KUBECTL", str(stub))
    monkeypatch.setenv("SESSION_NS", NS)
    monkeypatch.setenv("RUNNER_IMAGE", IMAGE)
    monkeypatch.setattr(manager, "slots", threading.BoundedSemaphore(capacity))
    # AF_UNIX names have a small byte limit, independent of the user's TMPDIR.
    monkeypatch.chdir(tmp_path)
    path = "manager.sock"

    def send(args, output):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        client.settimeout(2)
        client.connect(path)
        packet = json.dumps([["--context", "session", "--namespace", NS, *args], None])
        socket.send_fds(client, [packet.encode()], [output, output])
        return client

    with manager(path, handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        r, w = os.pipe()
        try:
            rpc = ["exec", "-i", NAME, "-c", "pi", "--", "python", "-I", "/opt/pi_runner.py"]
            with ExitStack() as clients:
                for _ in range(capacity):
                    clients.enter_context(send(rpc, w))
                    assert select.select([r], [], [], 2)[0]
                    assert os.read(r, 64) == b"started\n"
                with send(rpc, w) as overflow:
                    assert overflow.recv(1) == b""
                with send(
                    ["delete", "pod", NAME, "--ignore-not-found", "--wait=false"], w
                ) as cancel:
                    assert cancel.recv(1) == b"1"
            os.close(w)
            w = -1
            assert select.select([r], [], [], 2)[0]
            assert not os.read(r, 1)
        finally:
            server.shutdown()
            thread.join()
            os.close(r)
            if w >= 0:
                os.close(w)
