"""In-app chat (/api/chat) with the Claude call stubbed out."""

import json

import pytest

import db
import meal_engine
from conftest import login

DAY = "2027-01-04"   # a Monday


@pytest.fixture
def claude(monkeypatch):
    import server
    monkeypatch.setattr(server, "ANTHROPIC_API_KEY", "test")
    calls, replies = [], []

    async def fake(prompt, system="", max_tokens=1500, history=None, **kw):
        # "system" here is everything Claude sees besides the history: the cached system blocks
        # plus the context sent with the message.
        sys_text = "\n".join(system) if isinstance(system, list) else system
        calls.append({"prompt": prompt, "system": sys_text + "\n" + prompt,
                      "turns": meal_engine._as_turns(history, prompt)})
        return replies.pop(0)
    monkeypatch.setattr(meal_engine, "_call_claude", fake)
    return calls, replies


def test_chat_keeps_the_conversation_and_week_context(client, claude):
    calls, replies = claude
    login(client, "alice")
    replies += [json.dumps({"type": "chat", "message": "Try paneer."}),
                json.dumps({"type": "chat", "message": "About 300 cal."})]
    client.post("/api/chat", json={"message": "dinner idea?", "date": DAY})
    client.post("/api/chat", json={"message": "how many calories is that?", "date": DAY})
    assert [t["role"] for t in calls[1]["turns"]] == ["user", "assistant", "user"]
    assert calls[1]["turns"][1]["content"] == "Try paneer."
    assert "WEEK (2027-01-04 to 2027-01-10)" in calls[0]["system"] and "budget" in calls[0]["system"]


def test_chat_plans_an_event(client, claude):
    calls, replies = claude
    login(client, "alice")
    replies.append(json.dumps({"type": "plan_event", "date": "2027-01-08", "label": "Drinks",
                               "calories": 600, "message": "Set aside 600 for Friday."}))
    r = client.post("/api/chat", json={"message": "drinks friday", "date": DAY}).json()
    assert r["type"] == "plan_event" and r["message"] == "Set aside 600 for Friday."
    assert db.get_events_range("alice", "2027-01-08", "2027-01-08")["2027-01-08"]["calories"] == 600
    replies.append(json.dumps({"type": "plan_event", "date": "someday", "label": "Drinks", "calories": 600}))
    assert "couldn't plan" in client.post("/api/chat", json={"message": "drinks", "date": DAY}).json()["message"]


def test_morning_after_note_in_prompt(client, claude):
    calls, replies = claude
    login(client, "alice")
    db.add_food_log_entry("2027-01-03", "alice", "3 beers", 450, 3)
    replies.append(json.dumps({"type": "chat", "message": "ok"}))
    client.post("/api/chat", json={"message": "what should I eat?", "date": DAY})
    assert "YESTERDAY HAD DRINKS" in calls[0]["system"]


def test_turns_start_with_user_and_merge_repeats():
    turns = meal_engine._as_turns([{"role": "assistant", "content": "hi"}, {"role": "user", "content": "a"},
                                   {"role": "user", "content": "b"}], "c")
    assert turns == [{"role": "user", "content": "a\nb\nc"}]


def test_reply_text_skips_thinking_block():
    from meal_engine import _reply_text
    data = {"content": [{"type": "thinking", "thinking": "", "signature": "x"},
                        {"type": "text", "text": '{"type": "chat", "message": "hi"}'}],
            "stop_reason": "end_turn"}
    assert _reply_text(data) == '{"type": "chat", "message": "hi"}'


def test_reply_text_without_text_raises():
    import pytest
    from meal_engine import _reply_text
    with pytest.raises(ValueError):
        _reply_text({"content": [{"type": "thinking", "thinking": ""}], "stop_reason": "max_tokens"})


def test_parse_chat_reply_cut_off_message():
    from meal_engine import parse_chat_reply
    raw = '{"type": "suggest", "message": "Plan for Wednesday:\\n\\nBREAKFAST: chilla, about 470 cal.\\n\\nLUNCH: chicken cur'
    out = parse_chat_reply(raw)
    assert out["type"] == "suggest"
    assert out["message"].startswith("Plan for Wednesday:\n\nBREAKFAST")
    assert "{" not in out["message"] and "\\n" not in out["message"]


def test_parse_chat_reply_text_around_json_and_plain_text():
    from meal_engine import parse_chat_reply
    assert parse_chat_reply('Sure!\n{"type": "chat", "message": "hi"}') == {"type": "chat", "message": "hi"}
    assert parse_chat_reply("just words") == {"type": "chat", "message": "just words"}
    assert parse_chat_reply('{"type":"log","description":"eggs","calories":150,"protein":12,"fiber":0}')["type"] == "log"
