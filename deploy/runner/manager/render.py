"""Render namespace resources and an API strategic merge patch without secrets."""

import hashlib
import json
import re
import sys
from pathlib import Path


def render(app, sessions, manager_image, runner_image, additional_runner_images=()):
    if app == sessions or "default" in (app, sessions):
        raise ValueError("Use distinct non-default namespaces")
    for ns in (app, sessions):
        if not re.fullmatch("[a-z][a-z0-9-]{0,61}[a-z0-9]", ns):
            raise ValueError("Invalid namespace")
    extra = additional_runner_images
    if isinstance(extra, str):
        extra = json.loads(extra) if extra.lstrip().startswith("[") else extra.split(",")
    additional = {}
    for item in extra:
        if not isinstance(item, str):
            raise ValueError("Require pinned images")
        ref = item.strip()
        if ref and ref != runner_image:
            additional[ref] = None
    for image in (manager_image, runner_image, *additional):
        if (
            not isinstance(image, str)
            or not re.fullmatch("[a-z0-9][a-z0-9./:_-]*@sha256:[a-f0-9]{64}", image)
            or not re.fullmatch("[a-z0-9][a-z0-9._-]*", image.partition("@")[0].rsplit("/", 1)[-1])
        ):
            raise ValueError("Require pinned images")
    name = "semantica-session-manager"
    group = "rbac.authorization.k8s.io"
    meta = dict(namespace=sessions, name=name)
    sa = dict(
        apiVersion="v1",
        kind="ServiceAccount",
        metadata=dict(namespace=app, name=name),
        automountServiceAccountToken=False,
    )
    role = dict(
        apiVersion=group + "/v1",
        kind="Role",
        metadata=meta,
        rules=[
            dict(
                apiGroups=[""],
                resources=["pods"],
                verbs=["create", "delete", "get", "list", "watch"],
            ),
            dict(apiGroups=[""], resources=["pods/exec"], verbs=["create", "get"]),
            dict(apiGroups=["networking.k8s.io"], resources=["networkpolicies"], verbs=["list"]),
        ],
    )
    binding = dict(
        apiVersion=group + "/v1",
        kind="RoleBinding",
        metadata=meta,
        roleRef=dict(apiGroup=group, kind="Role", name=name),
        subjects=[dict(kind="ServiceAccount", namespace=app, name=name)],
    )
    auth = "/run/manager-auth"
    cfg = {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": "session",
        "clusters": [
            dict(
                name="local",
                cluster={
                    "server": "https://kubernetes.default.svc",
                    "certificate-authority": auth + "/ca.crt",
                },
            )
        ],
        "contexts": [
            dict(name="session", context=dict(cluster="local", user="manager", namespace=sessions))
        ],
        "users": [dict(name="manager", user=dict(tokenFile=auth + "/token"))],
    }
    files = {f: Path(__file__).with_name(f).read_text() for f in ("client.py", "server.py")}
    files["config"] = json.dumps(cfg)
    rev = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()[:12]
    config = dict(
        apiVersion="v1",
        kind="ConfigMap",
        immutable=True,
        metadata=dict(namespace=app, name=name + "-" + rev),
        data=files,
    )
    volumes = [
        dict(
            name="session-code", configMap=dict(name=config["metadata"]["name"], defaultMode=0o555)
        ),
        dict(name="session-socket", emptyDir=dict(medium="Memory", sizeLimit="1Mi")),
        dict(name="manager-tmp", emptyDir=dict(sizeLimit="64Mi")),
        dict(
            name="manager-auth",
            projected=dict(
                defaultMode=0o440,
                sources=[
                    dict(serviceAccountToken=dict(path="token", expirationSeconds=3600)),
                    dict(
                        configMap=dict(
                            name="kube-root-ca.crt", items=[dict(key="ca.crt", path="ca.crt")]
                        )
                    ),
                ],
            ),
        ),
    ]
    socket = dict(name="session-socket", mountPath="/run/session")
    box = dict(context="session", namespace=sessions, app_namespace=app, image=runner_image)
    api = dict(
        name="api",
        env=[dict(name="SEMANTICA_CHAT_SANDBOX", value=json.dumps(box))],
        volumeMounts=[
            dict(**socket, readOnly=True),
            dict(
                name="session-code",
                mountPath="/usr/local/bin/kubectl",
                subPath="client.py",
                readOnly=True,
            ),
        ],
    )
    env = dict(
        HOME="/tmp",
        KUBECONFIG="/opt/session/config",
        SESSION_NS=sessions,
        RUNNER_IMAGE=runner_image,
        ADDITIONAL_RUNNER_IMAGES=json.dumps(list(additional)),
    )
    manager = dict(
        name="session-manager",
        image=manager_image,
        command=["/app/backend/.venv/bin/python", "-IB", "/opt/session/server.py"],
        env=[dict(name=k, value=v) for k, v in env.items()],
        securityContext=dict(
            runAsNonRoot=True,
            runAsUser=10001,
            readOnlyRootFilesystem=True,
            allowPrivilegeEscalation=False,
            capabilities=dict(drop=["ALL"]),
        ),
        resources=dict(
            requests=dict(cpu="25m", memory="64Mi"), limits=dict(cpu="1", memory="512Mi")
        ),
        volumeMounts=[
            socket,
            dict(name="manager-tmp", mountPath="/tmp"),
            dict(name="session-code", mountPath="/opt/session", readOnly=True),
            dict(name="manager-auth", mountPath=auth, readOnly=True),
        ],
        readinessProbe={
            "exec": {"command": ["test", "-S", "/run/session/manager.sock"]},
            "periodSeconds": 5,
        },
    )
    patch = dict(
        spec=dict(
            template=dict(
                spec=dict(
                    serviceAccountName=name,
                    automountServiceAccountToken=False,
                    volumes=volumes,
                    containers=[api, manager],
                )
            )
        )
    )
    return dict(resources=[sa, role, binding, config], patch=patch)


if __name__ == "__main__":
    print(json.dumps(render(*sys.argv[1:])))
