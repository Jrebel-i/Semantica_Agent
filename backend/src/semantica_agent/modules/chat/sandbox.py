import asyncio
import json
import logging
import re
import subprocess
from collections.abc import Callable, Generator, Iterator
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Event, Lock, Timer
from uuid import uuid4

from .pi_runner import context_sha256, events, turn_files


@dataclass(frozen=True)
class SandboxRequest:
    run_id: str
    session_id: str
    user_id: str
    project_id: str
    release_id: str
    backend: str
    model_id: str
    thinking_level: str | None
    question: str = field(repr=False)
    mcp_token: str = field(repr=False)
    model_token: str = field(repr=False)
    attachments: tuple[dict, ...] = field(default=(), repr=False)
    skills: tuple[dict, ...] = field(default=(), repr=False)
    agent_runner: str = "pi"
    runner_build: dict | None = None


def network_policy(app_namespace: str) -> dict:
    """Pre-provision once in a dedicated session namespace. Reject additive allows."""

    def peer(ns, labels):
        return {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": ns}},
            "podSelector": {"matchLabels": labels},
        }

    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": "semantica-pi"},
        "spec": {
            "podSelector": {"matchLabels": {"app": "semantica-pi"}},
            "policyTypes": ["Ingress", "Egress"],
            "egress": [
                {
                    "to": [peer(app_namespace, {"app": "semantica-model-proxy"})],
                    "ports": [{"protocol": "TCP", "port": 443}],
                },
                {
                    "to": [peer("kube-system", {"k8s-app": "kube-dns"})],
                    "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
                },
            ],
        },
    }


def _name(run_id: str) -> str:
    return "pi-" + sha256(run_id.encode()).hexdigest()[:48]


def _manifest(name: str, image: str) -> dict:
    probe = {"exec": {"command": ["/usr/local/bin/semantica-runner-health"]}, "periodSeconds": 5}
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "labels": {"app": "semantica-pi"}},
        "spec": {
            "restartPolicy": "Never",
            "activeDeadlineSeconds": 600,
            "terminationGracePeriodSeconds": 2,
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 10002,
                "runAsGroup": 10002,
                "fsGroup": 10002,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": "pi",
                    "workingDir": "/workspace",
                    "image": image,
                    "command": ["sleep", "600"],
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "privileged": False,
                        "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "startupProbe": probe,
                    "readinessProbe": probe,
                    "livenessProbe": probe,
                    "resources": {
                        "requests": {"cpu": "100m", "memory": "128Mi", "ephemeral-storage": "64Mi"},
                        "limits": {"cpu": "1", "memory": "768Mi", "ephemeral-storage": "512Mi"},
                    },
                    "volumeMounts": [
                        {"name": "workspace", "mountPath": "/workspace"},
                        {
                            "name": "rules",
                            "mountPath": "/workspace/AGENTS.md",
                            "subPath": "AGENTS.md",
                            "readOnly": True,
                        },
                        {"name": "rules", "mountPath": "/etc/semantica", "readOnly": True},
                        {"name": "tmp", "mountPath": "/tmp"},
                    ],
                }
            ],
            "volumes": [
                {"name": "workspace", "emptyDir": {"sizeLimit": "384Mi"}},
                {"name": "rules", "configMap": {"name": "semantica-agent-rules"}},
                {"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}},
            ],
        },
    }


def _mount_inputs(spec: dict):
    pi = spec["containers"][0]
    writer = {
        "name": "inputs",
        "workingDir": "/workspace",
        "image": pi["image"],
        "command": ["sleep", "600"],
        "securityContext": {**pi["securityContext"], "runAsUser": 10003},
        "resources": {
            "requests": {"cpu": "10m", "memory": "32Mi", "ephemeral-storage": "1Mi"},
            "limits": {"cpu": "250m", "memory": "128Mi", "ephemeral-storage": "16Mi"},
        },
        "volumeMounts": [],
    }
    for name, path in (("attachments", "attachments"), ("skills", "skills/personal")):
        spec["volumes"].append({"name": name, "emptyDir": {"medium": "Memory", "sizeLimit": "8Mi"}})
        mount = {"name": name, "mountPath": "/workspace/" + path}
        writer["volumeMounts"].append(mount)
        pi["volumeMounts"].append({**mount, "readOnly": True})
    spec["containers"].append(writer)


class PodSandbox:
    """One disposable pi pod per turn. Authorization and retrieval stay in the gateway."""

    def __init__(
        self,
        *,
        context: str,
        namespace: str,
        app_namespace: str,
        image: str,
        runner_images=(),
        admit: Callable[[SandboxRequest], bool],
    ):
        if (
            not context.strip()
            or namespace == app_namespace
            or namespace == "default"
            or not all(
                re.fullmatch(r"[a-z][a-z0-9-]{0,61}[a-z0-9]", n) for n in (namespace, app_namespace)
            )
            or not re.fullmatch(r"[a-z0-9./:_-]+@sha256:[0-9a-f]{64}", image)
        ):
            raise ValueError("Invalid sandbox configuration")
        self.command = ["kubectl", "--context", context, "--namespace", namespace]
        self.app_namespace = app_namespace
        from semantica_agent.config import ChatSandboxSettings

        self.settings = ChatSandboxSettings(
            context=context,
            namespace=namespace,
            app_namespace=app_namespace,
            image=image,
            runner_images=runner_images,
        )
        self.image = image
        self.admit = admit
        self._active: dict[str, Event] = {}
        self._lock = Lock()

    def _call(self, *args: str, body: dict | None = None):
        result = subprocess.run(
            [*self.command, *args],
            input=json.dumps(body) if body else None,
            capture_output=True,
            text=True,
            check=True,
            timeout=65,
        )
        if args[0] == "get":
            return json.loads(result.stdout)

    def analysis_pipe(self, name, header, stream):
        from .analysis_pod import analysis_pipe

        return analysis_pipe(self, name, header, stream)

    def _execute(self, name: str, payload: dict, *, stage: bool = False) -> Iterator[dict]:
        with subprocess.Popen(
            [
                *self.command,
                "exec",
                "-i",
                name,
                "-c",
                "inputs" if stage else "pi",
                "--",
                "python",
                "-I",
                "/opt/pi_runner.py",
                *(["stage"] if stage else []),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process:
            timer = Timer(600, process.kill)
            timer.start()
            try:
                process.stdin.write(json.dumps(payload).encode() + b"\n")
                process.stdin.close()
                while line := process.stdout.readline(1 << 20):
                    if not line.endswith(b"\n"):
                        raise RuntimeError
                    yield json.loads(line)
                if process.wait(timeout=5) != 0:
                    raise RuntimeError
            finally:
                timer.cancel()
                process.kill()

    def _delete(self, name: str):
        self._call("delete", "pod", name, "--ignore-not-found", "--wait=false")

    def reap(self):
        pods = self._call("get", "pods", "-l", "app=semantica-pi", "-o", "json")
        cutoff = datetime.now(UTC) - timedelta(minutes=12)
        for pod in pods["items"]:
            meta = pod["metadata"]
            if (
                re.fullmatch(r"pi-[0-9a-f]{48}", meta["name"])
                and meta.get("labels", {}).get("app") == "semantica-pi"
                and re.fullmatch(
                    "[0-9a-f]{32}", meta.get("annotations", {}).get("semantica.io/attempt", "")
                )
                and datetime.fromisoformat(meta["creationTimestamp"]) < cutoff
            ):
                self._delete(meta["name"])

    async def maintain(self):
        while True:
            try:
                await asyncio.to_thread(self.reap)
            except Exception:
                logging.getLogger(__name__).warning("Sandbox cleanup unavailable; retrying")
            await asyncio.sleep(60)

    def cancel(self, run_id: str):
        with self._lock:
            if stopped := self._active.get(run_id):
                stopped.set()
        # Deterministic name also covers a stop handled by another gateway replica.
        self._delete(_name(run_id))

    def stream(self, request: SandboxRequest) -> Generator[dict, dict | None, None]:
        # Freeze mutable file dictionaries before admission and I/O.
        request = deepcopy(request)
        name = _name(request.run_id)
        stopped = Event()
        with self._lock:
            if request.run_id in self._active:
                raise RuntimeError("Duplicate sandbox run")
            self._active[request.run_id] = stopped
        created = False
        try:
            if (
                not request.mcp_token
                or not request.model_token
                or not all(
                    re.fullmatch(r"[a-zA-Z0-9_-]+", v) for v in (request.run_id, request.project_id)
                )
                or self.admit(request) is not True
            ):
                raise RuntimeError
            (policy,) = self._call("get", "networkpolicies", "-o", "json")["items"]
            if policy["spec"] != network_policy(self.app_namespace)["spec"] or stopped.is_set():
                raise RuntimeError
            image = self.settings.resolve(request.agent_runner, request.runner_build)
            if request.agent_runner == "pi" and request.runner_build is None:
                image = self.image
            if not image:
                raise RuntimeError
            manifest = _manifest(name, image)
            digest = None
            if request.attachments or request.skills:
                files = turn_files(request.attachments, request.skills)
                inputs = {"attachments": request.attachments, "skills": request.skills}
                encoded = json.dumps(inputs)
                for token in (request.mcp_token, request.model_token):
                    if token in encoded or any(token.encode() in raw for raw in files.values()):
                        raise RuntimeError
                digest = context_sha256(request.attachments, request.skills)
                _mount_inputs(manifest["spec"])
            attempt = uuid4().hex
            manifest["metadata"]["annotations"] = {"semantica.io/attempt": attempt}
            try:
                self._call("create", "-f", "-", body=manifest)
            except Exception:
                pod = self._call("get", "pod", name, "-o", "json")
                created = (
                    pod["metadata"].get("annotations", {}).get("semantica.io/attempt") == attempt
                )
                raise
            created = True
            self._call("wait", "--for=condition=Ready", "pod/" + name, "--timeout=60s")
            if stopped.is_set():
                raise RuntimeError
            if digest:
                if self.admit(request) is not True or list(
                    self._execute(name, inputs, stage=True)
                ) != [{"staged": digest}]:
                    raise RuntimeError
                if stopped.is_set():
                    raise RuntimeError
            yield {"type": "ready"}
            if stopped.is_set():
                raise RuntimeError
            evidence = yield {"type": "search"}
            if (
                stopped.is_set()
                or not isinstance(evidence, dict)
                or self.admit(request) is not True
            ):
                raise RuntimeError
            payload = {
                "base_url": f"https://semantica-model-proxy.{self.app_namespace}.svc"
                f"/internal/chat/projects/{request.project_id}/runs/{request.run_id}/model/v1",
                "token": request.model_token,
                "model": request.model_id,
                "protocol_family": (request.runner_build or {}).get("protocol_family", "pi_rpc"),
                "question": request.question,
                "evidence": evidence,
            }
            if digest:
                payload["context_sha256"] = digest
                payload["attachments"] = [
                    {k: v for k, v in a.items() if k != "content_b64"} for a in request.attachments
                ]
                payload["skills"] = [{**s, "files": list(s["files"])} for s in request.skills]
            records = self._execute(name, payload)
            for event in _frames(events(records), request, bool(evidence.get("b_zone_tables"))):
                if stopped.is_set():
                    raise RuntimeError
                yield event
        except Exception:
            raise RuntimeError("Sandbox unavailable or interrupted") from None
        finally:
            try:
                if created:
                    self._delete(name)
            finally:
                with self._lock:
                    del self._active[request.run_id]
        if stopped.is_set():
            raise RuntimeError("Sandbox interrupted")
        yield {"type": "completed"}


def for_gateway(
    engine, *, context: str, namespace: str, app_namespace: str, image: str, runner_images=()
) -> PodSandbox:
    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.operations.models import AgentRunner
    from semantica_agent.modules.operations.runners import _is_runner_selectable, active_build

    from .grants import verify

    factory = create_session_factory(engine)

    def admit(request: SandboxRequest) -> bool:
        with factory() as db:
            run = verify(db, request.mcp_token, "mcp", request.project_id, request.run_id)
            manifest = getattr(run, "context_manifest", None)
            if manifest or request.attachments or request.skills:
                if not manifest or manifest.get("sha256") != context_sha256(
                    request.attachments, request.skills
                ):
                    return False
            runner = db.get(AgentRunner, request.agent_runner)
            if not runner or not _is_runner_selectable(runner):
                return False
            build = active_build(runner)
            resolved = runtime.settings.resolve(request.agent_runner, build)
            return (
                run.agent_runner == request.agent_runner
                and run.runner_build == request.runner_build
                and bool(resolved)
                and (
                    build == request.runner_build
                    or (request.runner_build is None and resolved == image)
                )
                and run.content == request.question
                and all(
                    getattr(run, key) == getattr(request, key)
                    for key in (
                        "session_id",
                        "user_id",
                        "release_id",
                        "backend",
                        "model_id",
                        "thinking_level",
                    )
                )
            )

    runtime = PodSandbox(
        runner_images=runner_images,
        context=context,
        namespace=namespace,
        app_namespace=app_namespace,
        image=image,
        admit=admit,
    )
    return runtime


def _frames(parts: Iterator[dict], request: SandboxRequest, physical: bool) -> Iterator[dict]:
    """Hold partial delimiters and grants across arbitrary RPC chunk boundaries."""
    marker = "<sql>"
    secrets = (request.model_token, request.mcp_token)
    pending = ""
    sql = False
    length = 0
    for part in parts:
        length += len(part["text"])
        if length > 65536:
            raise RuntimeError
        pending += part["text"]
        if sql:
            continue
        if any(secret in pending for secret in secrets):
            raise RuntimeError
        if marker in pending:
            if not physical:
                raise RuntimeError
            text, pending = pending.split(marker, 1)
            sql = True
        else:
            keep = max(
                (
                    k
                    for value in (*secrets, marker)
                    for k in range(1, min(len(pending) + 1, len(value)))
                    if pending.endswith(value[:k])
                ),
                default=0,
            )
            end = len(pending) - keep
            text, pending = pending[:end], pending[end:]
        if text:
            yield {"type": "text", "text": text}
    if sql:
        candidate, closing, tail = pending.partition("</sql>")
        if not closing or tail.strip() or any(secret in candidate for secret in secrets):
            raise RuntimeError
        yield {"type": "sql", "sql": candidate}
    elif pending:
        yield {"type": "text", "text": pending}
