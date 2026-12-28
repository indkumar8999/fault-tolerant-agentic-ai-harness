"""The routes behind the chat page, and the rules that keep the page safe."""

import re
from importlib.resources import files

import httpx2
import pytest
from support import drive, make_engine, toolbox_gateway
from test_api import TOKEN, client  # noqa: F401 - a fixture
from test_approvals import GUARDED
from test_conversations import Talker

from agent_harness.api import PAGE_FILES, create_app
from agent_harness.compaction import CompactionSettings

UI = files("agent_harness").joinpath("ui")


@pytest.mark.parametrize("path", PAGE_FILES)
async def test_page_files_need_no_token_but_are_locked_down(client, path):  # noqa: F811
    response = await client.get(path, headers={"Authorization": ""})
    assert response.status_code == 200
    policy = response.headers["content-security-policy"]
    assert "default-src 'none'" in policy
    assert "frame-ancestors 'none'" in policy  # nobody can overlay the Approve button
    assert "unsafe" not in policy
    assert response.headers["x-content-type-options"] == "nosniff"


def test_page_never_builds_html_from_text():
    """Replies and tool results are untrusted, so they must only ever be shown as text."""
    script = UI.joinpath("app.js").read_text()
    banned = r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function"
    assert not re.search(banned, script)
    page = UI.joinpath("index.html").read_text()
    assert not re.search(r"<script(?![^>]*\bsrc=)|\son\w+=|\sstyle=", page)
    assert not re.search(r"https?://", page + script)  # nothing is loaded from elsewhere


async def test_only_chat_agents_are_offered(store):
    app = create_app(store, agents={"a", "scripted"}, token=TOKEN, chat_agents=["a"])
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://api.test",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as chat_client:
        assert (await chat_client.get("/agents")).json() == ["a"]


async def test_conversation_list(client, store, toolbox_db):  # noqa: F811
    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(store, gateway, agents={"a": Talker()}, policies=GUARDED)
        older, newer, empty = [await store.create_conversation("a") for _ in range(3)]
        await drive(engine, await store.send_message(newer, "hello"))
        await drive(engine, await store.send_message(older, "first"))
        await drive(engine, await store.send_message(older, "send hi"))
        await store.send_message(older, "queued behind the approval")
    listed = (await client.get("/conversations")).json()
    assert [item["id"] for item in listed] == [str(older), str(newer), str(empty)]
    assert [item["title"] for item in listed] == ["first", "hello", None]
    assert [item["turns"] for item in listed] == [3, 1, 0]
    assert [item["current_status"] for item in listed] == ["paused", "succeeded", None]


async def test_conversation_detail(client, store, toolbox_db):  # noqa: F811
    settings = CompactionSettings(strategy="summarize", trigger_tokens=60, keep_recent_steps=1)
    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(
            store, gateway, agents={"a": Talker()}, policies=GUARDED, compaction={"a": settings}
        )
        chat, other = [await store.create_conversation("a") for _ in range(2)]
        await drive(engine, await store.send_message(other, "send secret"))
        for text in ("add x " + "z" * 200, "hello " + "z" * 200, "send hi"):
            await drive(engine, await store.send_message(chat, text))

    url = f"/conversations/{chat}/detail"
    detail = (await client.get(url)).json()
    first, second, third = detail["turns"]
    assert [step["tool"] for step in first["steps"]] == ["counter_add"]
    assert [attempt["status"] for attempt in first["steps"][0]["attempts"]] == ["succeeded"]
    assert second["reply"].startswith("re: hello")
    assert sum(len(turn["compactions"]) for turn in detail["turns"]) >= 1
    assert third["approval"]["arguments"] == {"text": "hi"}  # and not the other chat's
    assert first["approval"] is None
    assert "secret" not in str(detail)

    newest = (await client.get(url, params={"limit": 2})).json()["turns"]
    assert [turn["turn"] for turn in newest] == [2, 3]
    blank = await store.create_conversation("a")
    assert (await client.get(f"/conversations/{blank}/detail")).json()["turns"] == []
