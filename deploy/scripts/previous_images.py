"""Extract only rollback references from a namespaced, read-only kubectl response."""

import json
import re
import sys

OBJECTS = {
    "semantica-api": "Deployment",
    "semantica-worker": "Deployment",
    "semantica-app-config": "ConfigMap",
}


def pinned(image):
    if isinstance(image, str) and re.fullmatch(
        r"[a-z0-9][a-z0-9./:_-]*@sha256:[a-f0-9]{64}", image
    ):
        if re.fullmatch(r"[a-z0-9][a-z0-9._-]*", image.partition("@")[0].rsplit("/", 1)[-1]):
            return image
    return None


def _manager_images(raw, default):
    if not isinstance(raw, str):
        return [None]
    try:
        entries = json.loads(raw) if raw.lstrip().startswith("[") else raw.split(",")
    except ValueError:
        return [None]
    images = []
    for entry in entries:
        if not isinstance(entry, str):
            images.append(None)
        elif entry.strip() and entry.strip() != default:
            images.append(pinned(entry.strip()))
    return images


def previous_images(response):
    items = response["items"] if response["kind"] == "List" else [response]
    if not isinstance(items, list):
        raise ValueError
    objects = {}
    for item in items:
        name = item["metadata"]["name"]
        if name in objects or OBJECTS[name] != item["kind"]:
            raise ValueError
        objects[name] = item

    complete = len(objects) == len(OBJECTS) and all(
        len({o["metadata"].get("annotations", {}).get(key) for o in items}) == 1
        for key in ("semantica.io/run-id", "semantica.io/git-sha")
    )
    images, sources = {}, {}
    config = objects.get("semantica-app-config", {}).get("data", {})
    if "SEMANTICA_RUNNER_IMAGE_DIGEST" in config:
        sources["configmap"] = pinned(config["SEMANTICA_RUNNER_IMAGE_DIGEST"])
    box = config.get("SEMANTICA_CHAT_SANDBOX")
    manager_images = []
    for role in ("api", "worker"):
        workload = objects.get(f"semantica-{role}")
        if not workload:
            images[role] = None
            continue
        containers = workload["spec"]["template"]["spec"]["containers"]
        named = {c["name"]: c for c in containers}
        if not named or len(named) != len(containers):
            raise ValueError
        main = named.get(role)
        if not main:
            complete = False
            # Retain an unambiguous legacy reference, never guess from sidecar order.
            main = containers[0] if len(containers) == 1 and "session-manager" not in named else {}
        image = main["image"] if main else None
        if main and not re.fullmatch(r"[a-zA-Z0-9.\[\]/:_-]+(?:@sha256:[a-f0-9]{64})?", image):
            raise ValueError
        images[role] = image
        if role == "api":
            env = {e["name"]: e.get("value", "") for e in main.get("env", [])}
            box = env.get("SEMANTICA_CHAT_SANDBOX", box)
            if "session-manager" in named:
                env = {e["name"]: e.get("value") for e in named["session-manager"].get("env", [])}
                sources["session_manager"] = pinned(env.get("RUNNER_IMAGE"))
                manager_images = _manager_images(
                    env.get("ADDITIONAL_RUNNER_IMAGES", ""), sources["session_manager"]
                )
                complete &= box is not None and not named["session-manager"].get("envFrom")

    additional = []
    if box is not None:
        try:
            settings = json.loads(box)
            sources["chat_sandbox"] = pinned(settings["image"])
            additional = [pinned(i["image"]) for i in settings.get("runner_images", [])]
        except (ValueError, TypeError, KeyError, AttributeError):
            sources["chat_sandbox"] = None

    if manager_images:
        additional = list(dict.fromkeys([*additional, *manager_images]))
    refs = set(sources.values())
    runner = refs.pop() if len(refs) == 1 else None
    complete &= bool(runner and "configmap" in sources and not additional)
    complete &= bool(pinned(images["api"]) and images["api"] == images["worker"])
    return {
        "previous_api_image": images["api"],
        "previous_worker_image": images["worker"],
        "previous_runner_image": runner,
        "previous_runner_sources": sources,
        "previous_additional_runner_images": additional,
        "previous_image_status": "declared" if complete else "manual" if objects else "absent",
    }


if __name__ == "__main__":
    try:
        # kubectl emits zero bytes when every named GET is 404. The caller checks pipefail.
        raw = sys.stdin.buffer.read()
        report = previous_images(json.loads(raw) if raw else {"kind": "List", "items": []})
    except (ValueError, TypeError, KeyError, AttributeError):
        sys.exit(1)
    if report["previous_image_status"] == "manual":
        print("[semantica-release] Verify previous image group manually.", file=sys.stderr)
    print(json.dumps(report))
