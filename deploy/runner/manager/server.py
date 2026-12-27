"""Linux sidecar for the bounded PodSandbox command set. No TCP listener."""

import contextlib
import json
import os
import re
import select
import socket
import socketserver
import subprocess
import threading
import time
from collections.abc import Collection
from pathlib import Path

from semantica_agent.modules.chat.sandbox import _manifest, _mount_inputs

SOCKET = "/run/session/manager.sock"
LIMIT = 32768
CREATE = ["create", "-f", "-"]
UNAPPROVED = "Unapproved runner specification"
PINNED = re.compile(r"[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}")
REPO_NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")
KUBECTL = "/usr/local/bin/kubectl"


def _is_pinned(image) -> bool:
    return (
        isinstance(image, str)
        and bool(PINNED.fullmatch(image))
        and bool(REPO_NAME.fullmatch(image.partition("@")[0].rsplit("/", 1)[-1]))
    )


def _commands(name):
    rpc = ["exec", "-i", name, "-c"]
    python = ["--", "python", "-I"]
    return (
        ["get", "networkpolicies", "-o", "json"],
        ["get", "pods", "-l", "app=semantica-pi", "-o", "json"],
        ["get", "pod", name, "-o", "json"],
        ["delete", "pod", name, "--ignore-not-found", "--wait=false"],
        ["wait", "--for=condition=Ready", "pod/" + name, "--timeout=60s"],
        [*rpc, "pi", *python, "/opt/pi_runner.py"],
        [*rpc, "inputs", *python, "/opt/pi_runner.py", "stage"],
        [*rpc, "pi", *python, "/opt/analyze_result.py"],
    )


def _runner_images():
    raw = os.environ.get("ADDITIONAL_RUNNER_IMAGES", "").strip()
    try:
        extra = json.loads(raw) if raw.startswith("[") else raw.split(",")
    except ValueError as exc:
        raise ValueError(UNAPPROVED) from exc
    images = {os.environ.get("RUNNER_IMAGE", "")}
    for item in extra:
        if not isinstance(item, str):
            raise ValueError(UNAPPROVED)
        if ref := item.strip():
            images.add(ref)
    return images


def validate(argv, body, namespace, image: str | Collection[str]):
    if argv[:4] != ["--context", "session", "--namespace", namespace]:
        raise ValueError("Unexpected target")
    args = argv[4:]
    if args == CREATE:
        meta = body["metadata"]
        name = meta["name"]
        attempt = meta["annotations"]["semantica.io/attempt"]
        if not re.fullmatch("pi-[0-9a-f]{48}", name) or not re.fullmatch("[0-9a-f]{32}", attempt):
            raise ValueError("Invalid session identity")
        allowed = (image,) if isinstance(image, str) else image
        if not all(_is_pinned(i) for i in allowed):
            raise ValueError(UNAPPROVED)
        spec = body.get("spec")
        containers = spec.get("containers") if isinstance(spec, dict) else None
        if not isinstance(containers, list) or len(containers) not in (1, 2):
            raise ValueError(UNAPPROVED)
        matched = containers[0].get("image") if isinstance(containers[0], dict) else None
        if not isinstance(matched, str) or matched not in allowed:
            raise ValueError(UNAPPROVED)
        expected = _manifest(name, matched)
        expected["metadata"]["annotations"] = {"semantica.io/attempt": attempt}
        if len(containers) == 2:
            _mount_inputs(expected["spec"])
        canonical = json.dumps(expected, sort_keys=True)
        if json.dumps(body, sort_keys=True) != canonical:
            raise ValueError(UNAPPROVED)
        return canonical.encode()
    name = args[2].removeprefix("pod/") if len(args) > 2 else ""
    if not re.fullmatch("pi-[0-9a-f]{48}", name):
        name = "pi-" + "0" * 48
    if args not in _commands(name) or body is not None:
        raise ValueError("Unsupported command")
    return None


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        sock = self.request
        sock.settimeout(5)
        # Pass the original pipes directly to kubectl so large Parquet streams
        # and interactive RPC never need to be buffered by the broker.
        with contextlib.ExitStack() as stack:
            packet, fds, flags, _ = socket.recv_fds(sock, LIMIT, 2)
            for fd in fds:
                stack.callback(os.close, fd)
            if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or len(fds) != 2:
                return
            argv, body = json.loads(packet)
            images = _runner_images() if argv[4:] == CREATE else ()
            data = validate(argv, body, os.environ["SESSION_NS"], images)
            # Recovery must remain available while every execution slot is busy.
            slots = self.server.cleanup if argv[4] == "delete" else self.server.slots
            if not slots.acquire(blocking=False):
                return
            stack.callback(slots.release)
            with subprocess.Popen(
                [KUBECTL, *argv],
                stdin=fds[0] if data is None else subprocess.PIPE,
                stdout=fds[1],
                stderr=subprocess.DEVNULL,
            ) as proc:
                try:
                    if argv[4] == "exec":
                        deadline = time.monotonic() + 610
                        while proc.poll() is None:
                            if (
                                time.monotonic() >= deadline
                                or select.select([sock], [], [], 0.1)[0]
                            ):
                                return
                    else:
                        proc.communicate(data, timeout=65)
                finally:
                    if proc.poll() is None:
                        proc.kill()
            sock.sendall(b"1" if proc.returncode == 0 else b"0")


class Manager(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    socket_type = socket.SOCK_SEQPACKET
    daemon_threads = True
    slots = threading.BoundedSemaphore(12)
    cleanup = threading.BoundedSemaphore(4)
    connections = threading.BoundedSemaphore(24)

    def process_request_thread(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()

    def handle_error(self, request, client_address):
        print("Session manager request failed", flush=True)


if __name__ == "__main__":
    os.umask(0o077)
    Path(SOCKET).unlink(missing_ok=True)
    with Manager(SOCKET, Handler) as server:
        server.serve_forever()
