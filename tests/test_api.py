"""The HTTP API, called over HTTP semantics with a real database behind it."""

import os
import re
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import httpx2
import pytest
from support import call, drive, effects, make_engine, script, toolbox_gateway
from test_approvals import GUARDED, MESSAGE

from agent_harness.api import create_app

TOKEN = "test-token"


@pytest.fixture
async def client(store):
    app = create_app(store, agents={"scripted"}, token=TOKEN)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://api.test",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as client:
        yield client


@pytest.fixture
async def engine(store, toolbox_db):
    async with toolbox_gateway(toolbox_db) as gateway:
        yield make_engine(store, gateway, policies=GUARDED)


async def submit(client, *calls):
    response = await client.post("/runs", json={"agent": "scripted", "input": script(*calls)})
    assert response.status_code == 202, response.text
    return response.json()["id"]


async def test_every_route_but_health_needs_the_token(client):
    paths = client._transport.app.openapi()["paths"]
    routes = [(method, path) for path, methods in paths.items() for method in methods]
    assert len(routes) == 18
    for headers in ({"Authorization": ""}, {"Authorization": "Bearer wrong"}):
        for method, path in routes:
            url = path.replace("{run_id}", str(uuid4())).replace("{approval_id}", str(uuid4()))
            url = url.replace("{conversation_id}", str(uuid4()))
            response = await client.request(method, url, headers=headers, json={})
            assert response.status_code == (200 if path == "/health" else 401), (method, path)


def test_api_refuses_to_start_without_a_token(store):
    with pytest.raises(ValueError):
        create_app(store, agents={"scripted"}, token="")


@pytest.fixture
async def local_client(store):
    app = create_app(store, agents={"scripted"}, token=None)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
    ) as client:
        yield client


@pytest.mark.parametrize(
    "headers",
    [
        {},  # a program such as curl
        {"Origin": "http://127.0.0.1:8000", "Sec-Fetch-Site": "same-origin"},  # the chat page
        {"Host": "localhost:8000", "Origin": "http://localhost:8000"},
        {"Host": "[::1]:8000", "Sec-Fetch-Site": "none"},
    ],
)
async def test_without_a_token_this_machine_is_let_in(local_client, headers):
    assert (await local_client.get("/runs", headers=headers)).status_code == 200
    body = {"agent": "scripted", "input": script()}
    assert (await local_client.post("/runs", json=body, headers=headers)).status_code == 202


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Origin": "http://127.0.0.1:9999"},  # another program's page on this machine
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Host": "evil.example:8000", "Origin": "http://evil.example:8000"},  # DNS rebinding
        {"Host": "127.0.0.1.evil.example"},
        {"Host": "[broken"},
    ],
)
async def test_without_a_token_other_sites_are_refused(local_client, headers):
    paths = local_client._transport.app.openapi()["paths"]
    routes = [(method, path) for path, methods in paths.items() for method in methods]
    for method, path in routes:
        url = re.sub(r"{\w+}", str(uuid4()), path)
        response = await local_client.request(method, url, headers=headers, json={})
        assert response.status_code == (200 if path == "/health" else 403), (method, path)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ([], "HARNESS_API_TOKEN"),
        (["--no-token", "--host", "0.0.0.0"], "only works on this machine"),
    ],
)
def test_api_command_never_opens_up_by_accident(arguments, message):
    environment = {k: v for k, v in os.environ.items() if k != "HARNESS_API_TOKEN"}
    environment["HARNESS_DATABASE_URL"] = "postgresql://127.0.0.1:1/unused"
    done = subprocess.run(
        [Path(sys.executable).with_name("agent-harness"), "api", *arguments],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 1
    assert message in done.stderr


async def test_submit_run_and_inspect(client, engine):
    run_id = await submit(client, call("kv_set", key="a", value="1"))
    assert (await client.get(f"/runs/{run_id}")).json()["status"] == "queued"
    await drive(engine, run_id)
    run = (await client.get(f"/runs/{run_id}")).json()
    assert (run["status"], run["result"]) == ("succeeded", [{"ok": True}])
    (step,) = (await client.get(f"/runs/{run_id}/steps")).json()
    assert (step["tool"], step["status"]) == ("kv_set", "succeeded")
    assert [attempt["status"] for attempt in step["attempts"]] == ["succeeded"]


async def test_repeated_submission_makes_one_run(client):
    body = {"agent": "scripted", "input": script()}
    headers = {"Idempotency-Key": "k1"}
    first = await client.post("/runs", json=body, headers=headers)
    again = await client.post("/runs", json=body, headers=headers)
    assert first.json()["id"] == again.json()["id"]
    changed = await client.post("/runs", json={**body, "max_steps": 5}, headers=headers)
    assert changed.status_code == 409


async def test_approve(client, engine, toolbox_db):
    run_id = await submit(client, MESSAGE)
    await drive(engine, run_id)
    (approval,) = (await client.get("/approvals")).json()
    assert approval["arguments"] == {"text": "hi"}
    assert (await client.get(f"/runs/{run_id}")).json()["approval"] == approval

    url = f"/approvals/{approval['id']}"
    assert (await client.post(url, json={"decision": "approve"})).status_code == 200
    assert (await client.post(url, json={"decision": "approve"})).status_code == 200
    assert (await client.post(url, json={"decision": "reject"})).status_code == 409
    await drive(engine, run_id)
    assert (await client.get(f"/runs/{run_id}")).json()["status"] == "succeeded"
    assert effects(toolbox_db) == ["hi"]


async def test_reject(client, engine, toolbox_db):
    run_id = await submit(client, MESSAGE)
    await drive(engine, run_id)
    (approval,) = (await client.get("/approvals")).json()
    answer = {"decision": "reject", "note": "no"}
    assert (await client.post(f"/approvals/{approval['id']}", json=answer)).status_code == 200
    await drive(engine, run_id)
    (step,) = (await client.get(f"/runs/{run_id}/steps")).json()
    assert (step["approval"], step["status"]) == ("rejected", "failed")
    assert step["outcome"]["note"] == "no"
    assert effects(toolbox_db) == []


async def test_cancel_resolve_and_list(client):
    run_id = await submit(client)
    assert (
        await client.post(f"/runs/{run_id}/resolve", json={"action": "retry"})
    ).status_code == 409
    assert (await client.post(f"/runs/{run_id}/cancel")).json()["status"] == "cancelled"
    assert (await client.post(f"/runs/{run_id}/cancel")).status_code == 409
    other = await submit(client)
    assert [run["id"] for run in (await client.get("/runs")).json()] == [other, run_id]
    queued = await client.get("/runs", params={"status": "queued"})
    assert [run["id"] for run in queued.json()] == [other]


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        ("GET", f"/runs/{uuid4()}", None, 404),
        ("GET", f"/runs/{uuid4()}/steps", None, 404),
        ("POST", f"/runs/{uuid4()}/cancel", None, 404),
        ("POST", f"/runs/{uuid4()}/resolve", {"action": "retry"}, 404),
        ("POST", f"/approvals/{uuid4()}", {"decision": "approve"}, 404),
        ("GET", "/runs/not-an-id", None, 422),
        ("GET", "/runs?limit=9999", None, 422),
        ("POST", "/runs", {"agent": "nobody", "input": 1}, 422),
        ("POST", "/runs", {"agent": "scripted", "input": 1, "max_steps": 0}, 422),
        ("POST", f"/approvals/{uuid4()}", {"decision": "maybe"}, 422),
    ],
)
async def test_bad_requests(client, method, path, body, status):
    response = await client.request(method, path, json=body)
    assert response.status_code == status, response.text
