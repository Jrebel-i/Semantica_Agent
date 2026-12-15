"""Deliver one Parquet file to an ephemeral pod without credentials or model access."""

import json
import shutil
import subprocess
from threading import Timer
from uuid import uuid4


def analysis_pipe(self, name, header, stream):
    command = [
        *self.command,
        "exec",
        "-i",
        name,
        "-c",
        "pi",
        "--",
        "python",
        "-I",
        "/opt/analyze_result.py",
    ]
    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as proc:
        timer = Timer(300, proc.kill)
        timer.start()
        try:
            proc.stdin.write(json.dumps(header).encode() + b"\n")
            shutil.copyfileobj(stream, proc.stdin, 65536)
            proc.stdin.close()
            payload = proc.stdout.read(1 << 20)
            if len(payload) >= 1 << 20 or proc.wait(timeout=5):
                raise RuntimeError
            return json.loads(payload)
        finally:
            timer.cancel()
            proc.kill()


def run(runtime, attempt, header, stream, authorize):
    from .sandbox import _manifest, _name, network_policy

    name = _name(attempt)
    image = authorize()
    if not image:
        raise RuntimeError
    (policy,) = runtime._call("get", "networkpolicies", "-o", "json")["items"]
    if policy["spec"] != network_policy(runtime.app_namespace)["spec"]:
        raise RuntimeError
    spec = _manifest(name, image)
    tag = uuid4().hex
    spec["metadata"]["annotations"] = {"semantica.io/attempt": tag}
    created = False
    try:
        try:
            runtime._call("create", "-f", "-", body=spec)
            created = True
        except Exception:
            pod = runtime._call("get", "pod", name, "-o", "json")
            created = pod["metadata"].get("annotations", {}).get("semantica.io/attempt") == tag
            raise
        runtime._call("wait", "--for=condition=Ready", "pod/" + name, "--timeout=60s")
        if authorize() != image:
            raise RuntimeError
        return runtime.analysis_pipe(name, header, stream)
    finally:
        if created:
            runtime._delete(name)
