"""Claude API cost recording (usage.py) and prompt caching in meal_engine._call_claude."""

import asyncio

import httpx
import pytest

import db
import meal_engine
import usage
from conftest import login


class Resp:
    status_code = 200

    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


@pytest.fixture
def fake_api(monkeypatch):
    sent = []

    async def post(self, url, json=None, headers=None):
        sent.append(json)
        return Resp({"stop_reason": "end_turn", "content": [{"type": "text", "text": '{"type": "chat", "message": "hi"}'}],
                     "usage": {"input_tokens": 100, "output_tokens": 200,
                               "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 5000}})
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return sent


def test_cost_math():
    u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000,
         "cache_creation_input_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000}
    assert usage.cost("claude-sonnet-5-5", u) == pytest.approx(2 + 10 + 2.5 + 0.2)
    assert usage.cost("claude-sonnet-5-5", {"input_tokens": 10}) == pytest.approx(0.00002)


def test_cached_call_marks_system_and_history(fake_api):
    usage.current_user.set("alice")
    history = [{"role": "user", "content": "had eggs"}, {"role": "assistant", "content": "Logged"}]
    asyncio.run(meal_engine._call_claude("CONTEXT\n\nUSER MESSAGE: hi", system=["rules", "library"],
                                         history=history, purpose="chat", cache=True))
    body = fake_api[0]
    assert [b["text"] for b in body["system"]] == ["rules", "library"]
    assert all(b["cache_control"] == {"type": "ephemeral"} for b in body["system"])
    msgs = body["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[1]["content"][-1]["cache_control"] == {"type": "ephemeral"}    # end of the history
    assert "cache_control" not in msgs[2]["content"][0]                         # the new message changes every time
    rows = db.get_api_usage("alice")
    assert len(rows) == 1 and rows[0]["purpose"] == "chat" and rows[0]["cache_read_tokens"] == 5000
    assert rows[0]["cost"] == pytest.approx(usage.cost("claude-sonnet-5-5", {
        "input_tokens": 100, "output_tokens": 200, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 5000}))


def test_history_ending_with_user_turn_keeps_new_message_separate(fake_api):
    asyncio.run(meal_engine._call_claude("new", history=[{"role": "user", "content": "old"}], cache=True))
    msgs = fake_api[0]["messages"]
    assert len(msgs) == 1 and [b["text"] for b in msgs[0]["content"]] == ["old", "new"]
    assert "cache_control" in msgs[0]["content"][0] and "cache_control" not in msgs[0]["content"][1]


def test_uncached_call_unchanged(fake_api):
    asyncio.run(meal_engine._call_claude("hi", system="sys", purpose="grocery"))
    body = fake_api[0]
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert "cache_control" not in body["system"][0]


def test_chat_route_records_cost_for_the_user(client, fake_api, monkeypatch):
    import server
    monkeypatch.setattr(server, "ANTHROPIC_API_KEY", "test")
    login(client, "alice")
    r = client.post("/api/chat", json={"message": "how am I doing?"})
    assert r.status_code == 200, r.text
    body = fake_api[-1]
    assert "USER MESSAGE: how am I doing?" in body["messages"][-1]["content"][-1]["text"]
    assert "TODAY'S CALORIE BUDGET" not in body["system"][0]["text"]     # changing numbers stay out of the cache
    u = client.get("/api/usage?days=7").json()
    assert u["calls"] == 1 and u["features"][0]["purpose"] == "chat" and u["total_cost"] > 0
    assert u["saved_by_cache"] > 0
    login(client, "bob")
    assert client.get("/api/usage").json()["calls"] == 0
