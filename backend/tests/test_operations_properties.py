"""Cross-check S13 state transitions at the public operations and HTTP boundaries."""

import csv
import json
import urllib.error
from contextlib import nullcontext
from datetime import UTC, datetime
from io import StringIO
from itertools import chain, product
from secrets import token_urlsafe
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_agent_runners_and_probes import DIGEST_PI_V1, _setup_app
from test_chat_runs import BODY, setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_operations_admin import FakeInfraHealthChecker, _seed_user
from test_operations_audit import API
from test_traces import _queue_receipt
from test_traces import receiver as receiver

from semantica_agent.app import create_app
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine, database_session
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.chat import router
from semantica_agent.modules.chat.models import ChatRun
from semantica_agent.modules.iam.models import AuthAuditLog, IamUser
from semantica_agent.modules.operations import runners, traces, usecases
from semantica_agent.modules.operations.healthcheck import HttpInfraHealthChecker
from semantica_agent.modules.operations.probing import (
    HttpLiteLlmModelProber,
    RunnerVerificationResult,
)
from semantica_agent.modules.operations.runners import list_ready_runners_and_capabilities
from semantica_agent.request_budget import ModelBudget


def test_admin_routes_recheck_the_live_role_without_loading_project_memberships(
    migrated_settings_factory,
):
    config, _ = migrated_settings_factory()
    headers = _seed_user(config, user_id="ops", username="ops", role_id="admin")
    url = "/api/v1/admin/agent-runners"
    with TestClient(create_app(config), headers=headers) as client:
        engine = client.app.state.engine
        membership_reads = []

        def observe(conn, cursor, statement, params, context, many):
            if "project_members" in statement:
                membership_reads.append(statement)

        event.listen(engine, "before_cursor_execute", observe)
        try:
            for role in ("user", "maintainer", "admin", "user"):
                with Session(engine) as db, db.begin():
                    db.get(IamUser, "ops").role_id = role
                status = 200 if role == "admin" else 403
                assert client.get(url).status_code == status
                patch = client.patch(url + "/pi", json=dict(expected_version=1, enabled=False))
                assert patch.status_code == status
                assert client.get(API).status_code == status
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        assert not membership_reads


@pytest.mark.parametrize("message", ["unavailable", None])
def test_database_session_commits_only_explicit_writes_and_maps_only_sql_errors(
    migrated_settings_factory, message
):
    config, _ = migrated_settings_factory()
    engine = create_db_engine(config.database_url)
    insert_event = insert(AuthAuditLog).values(
        action="login", outcome="success", request_id="req", created_at=datetime.now(UTC)
    )
    domain = AppError(status_code=409, code="CONFLICT", message="retained")
    try:
        for mode in ("commit", "close", "rollback", "conflict", "duplicate"):
            expected_error = mode in ("conflict", "duplicate")
            error_type = IntegrityError if mode == "duplicate" and message is None else AppError
            with pytest.raises(error_type) if expected_error else nullcontext() as exc:
                with database_session(engine, message) as db:
                    assert not db.autoflush and not db.expire_on_commit
                    db.execute(insert_event.values(audit_id=mode))
                    if mode == "conflict":
                        raise domain
                    if mode == "duplicate":
                        db.execute(insert_event.values(audit_id="commit"))
                    if mode == "commit":
                        db.commit()
                    elif mode == "rollback":
                        db.rollback()
            if mode == "conflict":
                assert exc.value is domain
            if mode == "duplicate" and message is not None:
                error = exc.value
                assert (error.status_code, error.code, error.message) == (
                    503,
                    "SERVICE_NOT_READY",
                    "unavailable",
                )
                assert isinstance(error.__cause__, IntegrityError)
            with Session(engine) as db:
                assert (db.get(AuthAuditLog, mode) is not None) is (mode == "commit")
    finally:
        engine.dispose()


def test_http_health_failures_keep_the_probe_identity_and_scrub_diagnostics(monkeypatch):
    secret = token_urlsafe(24)
    probe = HttpInfraHealthChecker()
    attempts = []

    def unavailable(request, timeout):
        attempts.append(request.get_header("X-semantica-probe-resource"))
        raise error

    monkeypatch.setattr("urllib.request.urlopen", unavailable)
    for error, status in (
        (TimeoutError(secret), "unknown"),
        (urllib.error.URLError(TimeoutError(secret)), "unknown"),
        (OSError(secret), "unhealthy"),
        (urllib.error.URLError(secret), "unhealthy"),
        (urllib.error.HTTPError("https://test.invalid", 503, secret, {}, None), "unhealthy"),
    ):
        result = probe.probe_service(
            service_id="rerank", endpoint="https://test.invalid", secret=secret, params={}
        )
        assert not result.ok and result.status == status, type(error)
        assert result.test_resource_id == attempts[-1] and result.cleaned_up
        assert secret not in result.message and result.latency_ms >= 1


def test_blank_configuration_updates_distinguish_clearing_from_omission():
    """#85. Blank model slots clear a setting, while optional runner strings become null."""
    for pad, text in product(("", " ", "\t", "　"), ("", "example")):
        raw = pad + text + pad
        platform = usecases.UpdatePlatformSkConfigInput(default_verify_model=raw)
        assert platform.default_verify_model == text
        assert platform.model_fields_set == {"default_verify_model"}
        infra = usecases.UpdateInfraServiceInput(expected_version=1, endpoint=raw)
        assert infra.endpoint == text
        edit = runners.UpdateAgentRunnerInput(expected_version=1, display_name=raw)
        verify = runners.VerifyAgentRunnerInput(candidate_version=raw)
        probe = runners.ProbeModelCapabilityInput(gateway_base_url=raw)
        assert (
            edit.display_name
            == verify.candidate_version
            == probe.gateway_base_url
            == (text or None)
        )


def test_queue_requires_complete_bounded_receipt_for_every_batch(receiver):
    """#20. Replay both deployed response formats through a loopback HTTP collector."""
    receipt = json.dumps(_queue_receipt()).encode()
    for count, length, incomplete in product((0, 1, 32), (len(receipt), 8192, 8193), (False, True)):
        spans = [{"name": "synthetic"}] * count
        receiver.incomplete = incomplete
        for raw, rejected in ((receipt, 0), (b'{"partialSuccess":{"rejectedSpans":"1"}}', 1)):
            receiver.reply = raw.ljust(length)
            try:
                result = traces.export(receiver.endpoint, receiver.secret, spans, test_mode=True)
            except ValueError:
                result = None
            valid = not incomplete and length <= 8192 and rejected <= count
            assert result == (rejected if valid else None), (count, length, incomplete, rejected)


def test_plain_http_is_permitted_only_on_loopback_in_test_mode(receiver, monkeypatch):
    """#66. Check deliveries against the receiver as well as the exporter response."""
    for test_mode, count in product((False, True), (1, 31, 32)):
        before = len(receiver.samples)
        batch = [{"name": "synthetic"}] * count
        if test_mode:
            assert traces.export(receiver.endpoint, receiver.secret, batch, test_mode=True) == 0
        else:
            with pytest.raises(ValueError):
                traces.export(receiver.endpoint, receiver.secret, batch)
        assert len(receiver.samples) - before == (count if test_mode else 0)

    def no_connection(*args, **kwargs):
        pytest.fail("Ineligible collector reached the transport")

    monkeypatch.setattr("http.client.HTTPConnection", no_connection)
    for test_mode, host in product(
        (False, True), ("collector.invalid", "192.0.2.1", "[2001:db8::1]")
    ):
        with pytest.raises(ValueError):
            traces.export(
                f"http://{host}", receiver.secret, [{"name": "test"}], test_mode=test_mode
            )


def test_disabled_trace_delivery_never_recreates_offline_sqlite(migrated_settings_factory):
    """#66. Check batches at and beyond the transport boundary during an outage."""
    config, path = migrated_settings_factory()
    path.rename(path.with_suffix(".offline"))
    state = SimpleNamespace(settings=config, engine=create_db_engine(config.database_url))
    try:
        for size in (1, 31, 32, 33, 64):
            queue = traces.TraceQueue(state)
            queue.start()
            for i in range(size):
                queue.record({"name": f"synthetic-{i}"})
            queue.close()
            assert queue.dropped == size and not path.exists()
    finally:
        state.engine.dispose()


def test_membership_audit_matches_exact_initial_and_changed_roles(migrated_settings_factory):
    """#66. A member gets one audit record iff the role changes, including initial grants."""
    config, _ = migrated_settings_factory()
    headers = _seed_user(config, user_id="ops", username="ops", role_id="admin")
    _seed_user(config, user_id="peer", username="peer", role_id="user")
    project = "proj_roles"
    projects = "/api/v1/projects"
    members = f"{projects}/{project}/members"
    with TestClient(create_app(config), headers=headers) as client:
        previous = None
        transitions = product(("user", "maintainer", None), repeat=2)
        for index, role in enumerate(chain.from_iterable(transitions)):
            entries = [dict(user_id="peer", role_id=role)] if role else []
            if index == 0:
                payload = dict(
                    id=project, name="Roles", type="knowledge_only", initial_members=entries
                )
                reply = client.post(projects, json=payload)
            else:
                version = data(client.get(members))["members_version"]
                reply = client.put(members, json=dict(expected_version=version, members=entries))
            assert reply.is_success
            query = dict(
                target_id="peer", request_id=reply.headers["X-Request-Id"], project_id=project
            )
            events = data(client.get(API, params=query))["items"]
            expected = "role_changed"
            if role is None:
                expected = "revoked"
            elif previous is None:
                expected = "granted"
            actions = [] if role == previous else [f"project_member_{expected}"]
            assert [event["action"] for event in events] == actions, (previous, role)
            previous = role


def test_late_stream_errors_override_http_success(chat, monkeypatch):
    """#66. A 200 header cannot turn a later failed authorization check into a success."""
    client, _, path = setup(chat)
    response = client.post(path + "/messages", json=BODY)
    rid = response.headers["x-chat-run-id"]
    with Session(client.app.state.engine) as db, db.begin():
        row = db.get(ChatRun, rid)
        row.status = "running"
        after = row.seq
    spans = []
    monkeypatch.setattr(client.app.state.traces, "record", spans.append)
    authorize = router._reader

    def reader(*args):
        nonlocal reads
        reads += 1
        if reads >= stop:
            raise AppError(status_code=status, code="ACCESS_REVOKED", message="revoked")
        return authorize(*args)

    monkeypatch.setattr(router, "_reader", reader)
    for status, stop in product((401, 403, 404), (2, 3)):
        reads = 0
        result = client.get(f"{path}/runs/{rid}/events", params={"after": after})
        assert result.status_code == 200 and reads == stop and not result.text
        (root,) = [s for s in spans if s["traceId"] == result.headers["X-Langfuse-Trace-Id"]]
        assert root["status"]["code"] == 2, (status, stop)


def test_audit_pages_and_csv_pin_the_same_filtered_snapshot(migrated_settings_factory):
    """#66. Same-timestamp ties use the id, and backdated inserts invalidate both views."""
    config, _ = migrated_settings_factory()
    headers = _seed_user(config, user_id="ops", username="ops", role_id="admin")
    stamp = datetime(2026, 5, 1, tzinfo=UTC)
    with TestClient(create_app(config), headers=headers) as client:

        def append(key, category="iam"):
            with Session(client.app.state.engine) as db, db.begin():
                db.add(
                    AuthAuditLog(
                        audit_id=key,
                        category=category,
                        project_id="p1",
                        action="project_member_granted",
                        request_id="audit",
                        outcome="success",
                        created_at=stamp,
                        target_id=key,
                    )
                )

        for i in range(8):
            append(f"id{i}")
        append("unknown", "other")
        for size in (1, 3, 8, 9):
            query = dict(project_id="p1", page_size=size)
            page = data(client.get(API, params=query))
            query["cutoff"] = page["cutoff"]
            items = page["items"]
            for index in range(2, page["total_pages"] + 1):
                items += data(client.get(API, params=dict(query, page=index)))["items"]
            assert [r["audit_id"] for r in items] == [f"id{i}" for i in reversed(range(8))]
            csvfile = client.get(API + "/export", params=query)
            rows = list(csv.DictReader(StringIO(csvfile.content.decode("utf-8-sig"))))
            assert rows == [{k: v or "" for k, v in r.items()} for r in items]
        append("delayed")
        for url in (API, API + "/export"):
            result = client.get(url, params=query)
            assert result.status_code == 409 and result.json()["code"] == "AUDIT_SNAPSHOT_CHANGED"


def test_runner_requires_all_three_boolean_capabilities_and_preserves_metadata(
    migrated_settings_factory,
):
    """#35, #57. No truthy substitute can select a runner. Renaming preserves verified builds."""
    app, config, _, verifier, _ = _setup_app(migrated_settings_factory)
    headers = _seed_user(config, user_id="ops", username="ops", role_id="admin")
    url = "/api/v1/admin/agent-runners/pi"
    fields = ("streaming", "mcp_http", "tool_cancel")
    with TestClient(app, headers=headers) as client:
        for key, value in product(fields, ("true", 1, None, False)):
            capabilities = dict.fromkeys(fields, True) | {key: value}
            verifier.next_result = RunnerVerificationResult(True, "ready", True, True, capabilities)
            response = client.post(url + "/verify", json=dict(candidate_image_digest=DIGEST_PI_V1))
            assert not data(response)["runner"]["selectable"]
            assert not list_ready_runners_and_capabilities(app.state.engine, config)[0]
        row = data(client.post(url + "/verify", json={}))["runner"]
        assert row["selectable"]
        for enabled in (True, False, True):
            payload = dict(
                expected_version=row["version"], display_name="New name", enabled=enabled
            )
            row = data(client.patch(url, json=payload))
            ready, _ = list_ready_runners_and_capabilities(app.state.engine, config)
            assert row["handshake_verified"] and row["selectable"] is enabled
            assert row["active_image_digest"] == DIGEST_PI_V1
            assert [r.agent_id for r in ready] == (["pi"] if enabled else [])


def test_partial_model_edits_preserve_all_omitted_slots_and_gateway(migrated_settings_factory):
    """#85. For every subset of slots, editing only that subset preserves the rest."""
    config, _ = migrated_settings_factory()
    alt = "https://alt-gateway.internal.corp/v1"
    config.approved_litellm_base_urls = f"{config.default_litellm_base_url},{alt}"
    headers = _seed_user(config, user_id="ops", username="ops", role_id="admin")
    url = "/api/v1/admin/platform-sk"
    fields = ("default_distill_model", "default_verify_model", "secondary_verify_model")
    expected = dict(zip(fields, ("gen", "first", "second"), strict=True))
    with TestClient(create_app(config), headers=headers) as client:
        current = data(client.put(url, json=dict(expected, base_url=alt)))
        for i, flags in enumerate(product((False, True), repeat=3)):
            edits = {f: f"{f}{i}" for f, change in zip(fields, flags, strict=True) if change}
            payload = dict(edits, expected_version=current["version"])
            current = data(client.put(url, json=payload))
            expected.update(edits)
            assert {key: current[key] for key in fields} == expected
            assert current["base_url"] == alt
            assert current["verification_policy"]["quorum_required"] == 2
            assert client.put(url, json=payload).status_code == 409
            assert data(client.get(url)) == current


def test_runnable_catalog_matches_admin_filter_after_catalog_changes(migrated_settings_factory):
    """#57. Changes to the build catalog affect availability without deleting registrations."""
    app, config, *_ = _setup_app(migrated_settings_factory)
    headers = _seed_user(config, user_id="ops", username="ops", role_id="admin")
    url = "/api/v1/admin/agent-runners"
    catalog = config.chat_sandbox
    with TestClient(app, headers=headers) as client:
        for key in ("team", "other"):
            data(
                client.post(
                    url,
                    json=dict(
                        agent_id=key,
                        display_name=key,
                        npm_package="@team/agent",
                        pinned_version="1.0.0",
                        protocol_family="pi_rpc",
                    ),
                )
            )
        for key, image_digest in (("team", "sha256:" + "3" * 64), ("pi", DIGEST_PI_V1)):
            verified = client.post(
                f"{url}/{key}/verify", json=dict(candidate_image_digest=image_digest)
            )
            assert data(verified)["runner"]["selectable"]
        team = next(entry for entry in catalog.runner_images if entry.agent_id == "team")
        catalogs = [catalog, None, catalog.model_copy(update={"runner_images": ()})]
        for field, replacement in (
            ("agent_id", "other"),
            ("image", "test/team@sha256:" + "4" * 64),
            ("pinned_version", "1.0.1"),
            ("npm_package", "@team/different"),
            ("protocol_family", "openai_codex"),
        ):
            changed = team.model_copy(update={field: replacement})
            catalogs.append(catalog.model_copy(update={"runner_images": (changed,)}))
        other_version = team.model_copy(
            update={"pinned_version": "1.0.1", "image": "test/team@sha256:" + "5" * 64}
        )
        for versions in ((team, other_version), (other_version, team)):
            catalogs.append(catalog.model_copy(update={"runner_images": versions}))
        for allowed in [*catalogs, catalog]:
            config.chat_sandbox = allowed
            admin = data(client.get(url))
            ready, _ = list_ready_runners_and_capabilities(app.state.engine, config)
            assert [r["agent_id"] for r in admin["items"]] == [
                "pi",
                "claude",
                "codex",
                "other",
                "team",
            ]
            expected = []
            for row in admin["items"]:
                build = dict(
                    npm_package=row["npm_package"],
                    pinned_version=row["active_version"],
                    protocol_family=row["protocol_family"],
                    image_digest=row["active_image_digest"],
                )
                if allowed and allowed.resolve(row["agent_id"], build):
                    expected.append(row["agent_id"])
            assert admin["selectable_count"] == len(expected)
            assert [r.agent_id for r in ready] == expected
            assert [r.model_dump(mode="json") for r in ready] == [
                r for r in admin["items"] if r["selectable"]
            ]
            for key in ("pi", "team", "other", "unknown\x00"):
                selected = SimpleNamespace(agent_runner=key, model_id="missing")
                assert list_ready_runners_and_capabilities(
                    app.state.engine, config, selection=selected
                ) == ([r for r in ready if r.agent_id == key], [])


def test_policy_snapshot_preserves_independent_config_and_binding_states(migrated_settings_factory):
    from semantica_agent.modules.operations.model_policy import (
        build_verification_policy,
        read_policy_snapshot,
    )
    from semantica_agent.modules.operations.models import PlatformModelConfig

    settings, _ = migrated_settings_factory()
    headers = _seed_user(settings, user_id="ops", username="ops", role_id="admin")
    url = "/api/v1/admin/credentials/platform-sk"
    with TestClient(create_app(settings), headers=headers) as client:
        for configured in (False, True):
            if configured:
                data(client.get("/api/v1/admin/platform-sk"))
            for bound in (False, True):
                if bound:
                    data(client.put(url, json=dict(api_key=token_urlsafe(24))))
                else:
                    data(client.delete(url))
                with Session(client.app.state.engine) as db:
                    cfg = db.get(PlatformModelConfig, "default")
                    assert (cfg is not None) is configured
                    expected = build_verification_policy(cfg, cred_bound=bound, settings=settings)
                    for lock in (False, True):
                        assert read_policy_snapshot(db, settings, lock_read=lock) == expected


def test_model_slots_require_distinct_names_and_ordered_verifiers(migrated_settings_factory):
    """#85. Check every equality relation between the slots, including empty slots."""
    config, _ = migrated_settings_factory()
    headers = _seed_user(config, user_id="ops", username="ops", role_id="admin")
    url = "/api/v1/admin/platform-sk"
    with TestClient(create_app(config), headers=headers) as client:
        current = data(client.get(url))
        for slots in product(("", "a", "b", "c"), repeat=3):
            primary, first, second = slots
            result = client.put(
                url,
                json=dict(
                    default_distill_model=primary,
                    default_verify_model=first,
                    secondary_verify_model=second,
                    expected_version=current["version"],
                ),
            )
            configured = [name for name in slots if name]
            invalid = len(configured) != len(set(configured)) or (second and not first)
            if invalid:
                assert result.status_code == 422, slots
                assert data(client.get(url)) == current
            else:
                current = data(result)
                assert current["verification_policy"]["verifier_models"] == [
                    v for v in (first, second) if v
                ]


def test_platform_budget_summary_never_overstates_the_effective_input(migrated_settings_factory):
    """#80 and #85. Exercise each reserve at its boundary and each independent input cap."""
    config, _ = migrated_settings_factory()
    headers = _seed_user(config, user_id="ops", username="ops", role_id="admin")
    budgets = {}
    expected = {}
    for window, target, audit in product((999, 1000, 1001, 100000), (700, 80000), (None, 100)):
        model = f"model-{len(budgets)}"
        budgets[model] = ModelBudget(
            window=window,
            target_input=target,
            output=1200,
            synthesis_output=800,
            margin=200,
            audit_output=audit,
        )
        expected[model] = (
            max(0, min(64000, target, window - 1000)),
            max(0, min(64000, target, window - 300)) if audit else None,
        )
    config.platform_model_budgets = budgets
    with TestClient(create_app(config), headers=headers) as client:
        rows = data(client.get("/api/v1/admin/platform-sk"))["model_budgets"]
        assert {r["model"]: (r["input_limit"], r["audit_input_limit"]) for r in rows} == expected


def test_probe_result_matrix_distinguishes_unsupported_from_inconclusive(monkeypatch):
    """#35. Exercise all 4^5 vision and thinking outcomes without making model calls."""
    prober = HttpLiteLlmModelProber()
    levels = ("off", "low", "medium", "high")
    monkeypatch.setattr(prober, "_call_chat", lambda **kw: (next(responses), None))
    for results in product(("ok", "unsupported", "error", "timeout"), repeat=5):
        responses = iter(results)
        measured = prober.probe_model(base_url="https://tei.invalid", api_key="", model_id="test")
        vision = {"ok": "supported", "unsupported": "unsupported"}.get(results[0], "unknown")
        known = not {"error", "timeout"}.intersection(results[1:])
        supported = [
            level
            for level, result in zip(levels, results[1:], strict=True)
            if result == "ok" and known
        ]
        thinking = "unknown"
        if supported:
            thinking = "unsupported" if supported == ["off"] else "supported"
        assert (measured.vision_status, measured.thinking_status) == (vision, thinking)
        assert measured.thinking_levels == supported
        status = ["ok", "partial", "error"][(vision, thinking).count("unknown")]
        assert measured.probe_status == ("timeout" if "timeout" in results else status)


def test_only_intact_local_test_publications_can_skip_embedding_and_postgres(chat):
    """#109. A damaged local fixture must never be reported as a working remote deployment."""
    client, _, _ = setup(chat)
    pid = "kb_gamma"
    engine = client.app.state.engine
    with Session(engine) as db:
        release = db.get(CurrentRelease, pid).release_id
        original = json.loads(db.scalar(select(Build.manifest).filter_by(release_id=release)))
    local = original["index_config"]
    assert local["backend"] == "local"
    for changed, intact in product(({}, {"dim": 31}, {"model": "other"}), (True, False)):
        raw = json.dumps(dict(original, index_config=local | changed))
        with Session(engine) as db, db.begin():
            row = db.scalar(select(Build).filter_by(release_id=release))
            row.manifest = raw
            row.published_digest = digest(raw if intact else "stale")
        service = data(client.get("/api/v1/admin/infra/services"))
        profile = next(r for r in service["search_backends"] if r["project_id"] == pid)
        if intact and not changed:
            assert profile["backend"] == "postgresql" and not profile["error"]
            assert not profile["required_services"] and not profile["requires_rebuild"]
        else:
            assert profile["backend"] == "unknown" and profile["error"]


def test_inflight_probe_cannot_overwrite_a_rotated_service(migrated_settings_factory, monkeypatch):
    """#103. Rotate before or during a health check or an update that retains the secret."""
    app, config, *_ = _setup_app(migrated_settings_factory)
    headers = _seed_user(config, user_id="ops", username="ops", role_id="admin")
    checker = app.state.infra_health_checker = FakeInfraHealthChecker()
    url = "/api/v1/admin/infra/services"
    target = url + "/rerank"
    resolve, probe = usecases.resolve_credential_secret, checker.probe_service
    with TestClient(app, headers=headers) as client:
        version = 1
        endpoint_keys = {}

        def rotate():
            nonlocal version
            endpoint = f"https://rerank-{version}.invalid"
            endpoint_keys[endpoint] = token_urlsafe(24)
            body = dict(
                endpoint=endpoint, expected_version=version, access_secret=endpoint_keys[endpoint]
            )
            saved = data(client.put(target, json=body))
            version = saved["version"]
            return saved

        def before(*args, **kwargs):
            nonlocal latest
            latest = rotate()
            return resolve(*args, **kwargs)

        def during(**kwargs):
            nonlocal latest
            result = probe(**kwargs)
            if kwargs["endpoint"] == latest["endpoint"]:
                latest = rotate()
            return result

        latest = rotate()
        for check, early in product((True, False), repeat=2):
            with monkeypatch.context() as patch:
                if early:
                    patch.setattr(usecases, "resolve_credential_secret", before)
                else:
                    patch.setattr(checker, "probe_service", during)
                payload = dict(endpoint=latest["endpoint"], expected_version=version)
                reply = (
                    client.post(target + "/healthcheck")
                    if check
                    else client.put(target, json=payload)
                )
                assert (
                    reply.status_code == 409 and reply.json()["code"] == "CONFIG_VERSION_CONFLICT"
                )
            services = data(client.get(url))["items"]
            assert next(r for r in services if r["service_id"] == "rerank") == latest
            assert all(c["secret"] == endpoint_keys[c["endpoint"]] for c in checker.calls)
