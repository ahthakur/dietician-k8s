"""Weekly meal plan (planner.py) with Claude's slot choices stubbed."""

import asyncio
import time
from datetime import date, timedelta

import pytest

import db
import meal_engine
import planner
import recipes
import tools
from conftest import login
from tools import ToolError
from test_recipes import BAKE, OATS


@pytest.fixture
def household():
    db.set_fridge_group("alice", "home1")
    db.set_fridge_group("bob", "home1")
    db.update_user_targets("bob", 1500, 110, 30, tdee=1800)
    oats = recipes.save_recipe("alice", OATS)["id"]
    bake = recipes.save_recipe("alice", BAKE)["id"]
    week = planner.week_start_of(tools.get_user_today("alice"))
    return oats, bake, week


def choice(oats, bake, extra=None):
    days = {d: {"breakfast": oats, "lunch": bake, "dinner": bake} for d in planner.DAY_NAMES}
    days["friday"]["dinner"] = None                              # dinner out
    return {"meals": days, "prep": [{"title": "Bake traybake", "detail": "200C, 40 min", "minutes": "40"}],
            "notes": "Batch week.", **(extra or {})}


def test_assemble_sizes_portions_scales_recipes_and_builds_grocery(household):
    oats, bake, week = household
    db.add_fridge_item(db.get_fridge_id("alice"), "Rolled oats", "grains")
    p = planner.assemble("alice", week, choice(oats, bake), planner.get_prefs("alice"))
    days = p["plan"]["days"]
    assert len(days) == 7 and days[4]["meals"]["dinner"] is None
    stored = db.get_meal_plan("home1", week)["plan"]
    monday_lunch = stored["meals"][week]["lunch"]["portions"]
    assert monday_lunch["alice"]["calories"] > monday_lunch["bob"]["calories"]   # same dish, sized per person
    scale = {r["id"]: r["scale"] for r in p["plan"]["recipes"]}
    total_bake = sum(s["lunch"]["portions"][u]["fraction"] + (s["dinner"]["portions"][u]["fraction"] if s["dinner"] else 0)
                     for s in stored["meals"].values() for u in ("alice", "bob"))
    assert scale[bake] == round(total_bake, 2)
    g = {x["name"]: x for x in p["grocery"]}
    assert g["chicken thigh"]["grams"] >= round(800 * total_bake) and g["chicken thigh"]["aisle"] == "protein"
    assert [x["aisle"] for x in p["grocery"]] == sorted((x["aisle"] for x in p["grocery"]),
                                                        key=recipes.AISLES.index)
    assert g["rolled oats"]["checked"] is True and g["berries"]["checked"] is False     # already in the fridge
    assert p["prep"] == [{"title": "Bake traybake", "detail": "200C, 40 min", "minutes": 40}]


def test_unknown_ids_are_dropped_and_new_recipes_saved(household):
    oats, bake, week = household
    new = {"ref": "new1", "title": "Branzino sheet pan", "servings": 2, "tags": ["dinner", "fish"],
           "ingredients": [{"name": "branzino", "grams": 600, "aisle": "protein", "calories": 600, "protein": 110}]}
    c = choice(oats, bake, {"new_recipes": [new]})
    c["meals"]["monday"]["dinner"] = "new1"
    c["meals"]["tuesday"]["dinner"] = 9999
    p = planner.assemble("alice", week, c, planner.get_prefs("alice"))
    assert p["plan"]["days"][0]["meals"]["dinner"]["title"] == "Branzino sheet pan"
    assert p["plan"]["days"][1]["meals"]["dinner"] is None
    assert any(r["title"] == "Branzino sheet pan" for r in db.list_recipes("home1"))


def test_set_slot_keeps_grocery_ticks_and_log_planned_meal(household):
    oats, bake, week = household
    planner.assemble("alice", week, choice(oats, bake), planner.get_prefs("alice"))
    planner.check_grocery("alice", week, "berries", True)
    p = planner.set_slot("bob", week, "dinner", oats)        # household member edits the shared plan
    assert next(g for g in p["grocery"] if g["name"] == "berries")["checked"] is True
    with pytest.raises(ToolError):
        planner.check_grocery("alice", week, "caviar", True)
    today = tools.get_user_today("alice")
    out = planner.log_planned_meal("alice", today, "breakfast")
    assert out["logged"]["recipe_id"] == oats
    d = next(x for x in planner.get_plan("alice", today)["plan"]["days"] if x["date"] == today)
    assert d["meals"]["breakfast"]["logged"] is True and d["meals"]["lunch"]["logged"] is False
    assert planner.get_plan("bob", today)["plan"]["days"][0]["meals"]["breakfast"] is not None
    with pytest.raises(ToolError):
        planner.set_slot("alice", week, "brunch", oats)


def test_plans_are_private_to_the_household(household):
    oats, bake, week = household
    planner.assemble("alice", week, choice(oats, bake), planner.get_prefs("alice"))
    db.set_fridge_group("bob", "")
    assert planner.get_plan("bob", week)["plan"] is None
    with pytest.raises(ToolError):
        planner.set_slot("bob", week, "lunch", oats)


def test_context_lists_library_people_and_events(household):
    oats, bake, week = household
    planner.set_prefs("alice", foods="mostly vegetarian, chicken, branzino", bake_day=6)
    tools.plan_event("alice", "Drinks", 600, str(date.fromisoformat(week) + timedelta(days=4)))
    ctx = planner.planning_context("alice", week, "lighter week please")
    assert "COOK/BAKE DAY: Sunday" in ctx and "branzino" in ctx and "lighter week please" in ctx
    assert f"id {oats}: High Protein Overnight Oats" in ctx and "(planned: Drinks)" in ctx
    assert "- Alice:" in ctx and "- Bob:" in ctx
    with pytest.raises(ToolError):
        planner.set_prefs("alice", bake_day=7)


def test_plan_routes(client, household, monkeypatch):
    oats, bake, week = household
    import server
    monkeypatch.setattr(server, "ANTHROPIC_API_KEY", "test")
    seen = {}

    async def fake(context, library_size):
        seen["ctx"] = context
        return choice(oats, bake)
    monkeypatch.setattr(meal_engine, "generate_week_plan", fake)
    login(client, "alice")
    assert client.get("/api/plan").json()["plan"] is None
    j = client.post("/api/plan/generate", json={"notes": "more fish"}).json()
    for _ in range(50):
        if j["status"] != "running":
            break
        time.sleep(0.05)
        j = client.get(f"/api/plan/generate/{j['job']}").json()
    assert j["status"] == "done", j
    p = j["plan"]
    assert p["week_start"] == week and "more fish" in seen["ctx"]
    login(client, "bob")
    assert client.get(f"/api/plan/generate/{j['job']}").status_code == 404
    login(client, "alice")
    assert client.put("/api/plan/grocery", json={"week_start": week, "name": "berries", "checked": True}).status_code == 200
    assert client.put("/api/plan/slot", json={"date": week, "meal": "lunch", "recipe_id": None}).json()["plan"]["days"][0]["meals"]["lunch"] is None
    assert client.put("/api/plan/prefs", json={"bake_day": 6, "foods": "veg"}).json()["foods"] == "veg"
    assert client.post("/api/plan/log", json={"date": week, "meal": "lunch"}).status_code == 400


def test_init_db_moves_old_meal_plans_table(tmp_path, monkeypatch):
    import sqlite3
    import db
    path = str(tmp_path / "old.db")
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE meal_plans (id INTEGER PRIMARY KEY, plan_date TEXT, meal_slot TEXT, recipe_json TEXT)")
    c.execute("INSERT INTO meal_plans (plan_date, meal_slot, recipe_json) VALUES ('2026-01-01', 'dinner', '{}')")
    c.commit(); c.close()
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db()
    db.init_db()  # second start is a no-op
    c = sqlite3.connect(path)
    assert "household_id" in [r[1] for r in c.execute("PRAGMA table_info(meal_plans)")]
    assert c.execute("SELECT count(*) FROM meal_plans_legacy").fetchone()[0] == 1


def test_week_plan_uses_schema_and_retries(monkeypatch):
    calls = []

    async def fake(prompt, system="", max_tokens=0, timeout=0, schema=None, **kw):
        calls.append(schema)
        if len(calls) == 1:
            return '{"meals": {"monday": {"lunch": 1, "dinner": "oops}'   # cut off / invalid
        return '{"meals": {}, "batch": [], "prep": [], "new_recipes": [], "notes": "ok"}'
    monkeypatch.setattr(meal_engine, "_call_claude", fake)
    out = asyncio.run(meal_engine.generate_week_plan("ctx", 10))
    assert out["notes"] == "ok" and len(calls) == 2
    assert calls[0] is meal_engine.WEEK_PLAN_SCHEMA


def test_week_plan_schema_is_strict():
    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(meal_engine.WEEK_PLAN_SCHEMA)
    days = meal_engine.WEEK_PLAN_SCHEMA["properties"]["meals"]["properties"]
    assert set(days) == set(planner.DAY_NAMES) and set(days["monday"]["properties"]) == set(planner.MEALS)


def test_call_claude_sends_schema_and_rejects_cut_off(monkeypatch):
    import httpx
    sent = {}

    class Resp:
        status_code = 200
        def __init__(self, data): self.data = data
        def raise_for_status(self): pass
        def json(self): return self.data

    replies = [{"stop_reason": "max_tokens", "content": [{"type": "text", "text": "{"}]},
               {"stop_reason": "end_turn", "content": [{"type": "thinking", "thinking": ""},
                                                       {"type": "text", "text": "{}"}]}]

    async def post(self, url, json=None, headers=None):
        sent.update(json)
        return Resp(replies.pop(0))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    schema = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
    with pytest.raises(ValueError, match="max_tokens"):
        asyncio.run(meal_engine._call_claude("hi", schema=schema))
    assert sent["output_config"] == {"format": {"type": "json_schema", "schema": schema}}
    assert asyncio.run(meal_engine._call_claude("hi", schema=schema)) == "{}"


def test_week_plan_schema_within_api_limits():
    # Claude 5.5 and earlier: at most 16 fields with union types (anyOf / type lists) and 24 optional ones.
    unions, optional = [], []

    def walk(node, path="$"):
        if isinstance(node, dict):
            if "anyOf" in node or isinstance(node.get("type"), list):
                unions.append(path)
            if node.get("type") == "object":
                optional.extend(k for k in node["properties"] if k not in node["required"])
            for k, v in node.items():
                walk(v, f"{path}.{k}")
        elif isinstance(node, list):
            for v in node:
                walk(v, path)
    walk(meal_engine.WEEK_PLAN_SCHEMA)
    assert len(unions) <= 16 and len(optional) <= 24, (unions, optional)


def test_fridge_amounts_reach_the_plan_and_the_grocery_list():
    import planner
    assert planner.fridge_grams("~4 lb (1.8 kg)") == 1800
    assert planner.fridge_grams("2 x 8 oz") == 454
    assert planner.fridge_grams("8 (~1.6 kg)") == 1600
    assert planner.fridge_grams("1") is None
    db.add_fridge_items_bulk(db.get_fridge_id("alice"), [
        {"name": "Chicken thighs", "quantity": "~4 lb (1.8 kg)", "category": "protein"},
        {"name": "Spinach", "quantity": "1", "category": "produce"}])
    ctx = planner.planning_context("alice", "2026-12-28")
    assert "IN THE FRIDGE" in ctx and "- Chicken thighs: ~4 lb (1.8 kg) [protein]" in ctx
    assert "- Spinach: enough for the week [produce]" in ctx           # a pack count, no weight


def test_grocery_counts_how_much_is_in_the_fridge():
    import planner
    rid = recipes.save_recipe("alice", {"title": "Thigh bake", "servings": 4, "tags": ["dinner"], "ingredients": [
        {"name": "Chicken thighs", "amount": "1 kg", "grams": 1000, "aisle": "protein", "calories": 1800,
         "protein": 180, "fiber": 0}], "steps": ["Bake"]})["id"]
    plan = {"meals": {"2026-12-28": {"dinner": {"recipe_id": rid, "portions": {"alice": {"fraction": 2.0}}}}}}
    fid = db.get_fridge_id("alice")
    db.add_fridge_items_bulk(fid, [{"name": "Chicken thighs", "quantity": "~4 lb (1.8 kg)", "category": "protein"}])
    row = planner.build_grocery("alice", plan)[0]
    assert row["grams"] == 2000 and row["have_grams"] == 1800 and row["checked"]        # 90% is enough
    db.add_fridge_items_bulk(fid, [{"name": "Chicken thighs", "quantity": "1 lb (450 g)", "category": "protein"}])
    row = planner.build_grocery("alice", plan)[0]
    assert row["have_grams"] == 450 and not row["checked"]


def test_receipt_items_tick_the_grocery_list(client):
    import planner
    assert planner.same_item("chicken thighs", "Organic Boneless Skinless Chicken Thighs")
    assert planner.same_item("tomatoes", "Roma Tomato")
    assert not planner.same_item("coconut milk", "Whole Milk")
    assert planner.same_item("butter", "Irish Butter")
    assert not planner.same_item("honey", "Honey Wheat Bread")           # the bread isn't honey
    rid = recipes.save_recipe("alice", {"title": "Thigh bake", "servings": 4, "tags": ["dinner"], "ingredients": [
        {"name": "Chicken thighs", "amount": "1 kg", "grams": 1000, "aisle": "protein", "calories": 1800, "protein": 180, "fiber": 0},
        {"name": "Green beans", "amount": "300 g", "grams": 300, "aisle": "produce", "calories": 90, "protein": 5, "fiber": 8},
        {"name": "Lemon", "amount": "1", "grams": 0, "aisle": "produce", "calories": 15, "protein": 0, "fiber": 1}],
        "steps": ["Bake"]})["id"]
    today = tools.get_user_today("alice")
    planner.set_slot("alice", today, "dinner", rid)
    assert not any(g["checked"] for g in planner.get_plan("alice", today)["grocery"])
    login(client, "alice")
    r = client.post("/api/fridge/bulk", json={"source": "receipt", "store": "Costco", "items": [
        {"name": "Organic Boneless Skinless Chicken Thighs", "quantity": "1", "category": "protein"},
        {"name": "Organic Green Beans", "quantity": "10 g", "category": "produce"},     # weighed, not enough
        {"name": "Bananas", "quantity": "7", "category": "produce"}]}).json()
    assert r["grocery_ticked"] == ["Chicken thighs"]
    got = {g["name"]: g["checked"] for g in planner.get_plan("alice", today)["grocery"]}
    assert got == {"Chicken thighs": True, "Green beans": False, "Lemon": False}
    # the Claude-app tool ticks too
    assert tools.add_fridge_items("alice", [{"name": "Lemons"}])["grocery_ticked"] == ["Lemon"]


def test_plan_a_few_days_across_weeks_and_clear(household):
    from datetime import date, timedelta
    oats, bake, week = household
    sunday = str(date.fromisoformat(week) + timedelta(days=6))
    monday = str(date.fromisoformat(week) + timedelta(days=7))
    ctx = planner.planning_context("alice", [sunday, monday])
    assert "DAYS TO PLAN: 2 days" in ctx and f"- sunday {sunday}" in ctx and "- tuesday" not in ctx
    # Sunday is the bake day here; a Tuesday-only plan says there's no bake
    tue = str(date.fromisoformat(week) + timedelta(days=1))
    assert "no batch bake" in planner.planning_context("alice", [tue])
    # a week already planned keeps its other days
    planner.assemble("alice", week, choice(oats, bake), planner.get_prefs("alice"))
    c = choice(oats, oats)                                   # everything oats this time
    p = planner.assemble("alice", [sunday, monday], c, planner.get_prefs("alice"))
    days = {d["date"]: d for d in p["plan"]["days"]}
    assert days[sunday]["meals"]["lunch"]["recipe_id"] == oats
    assert days[week]["meals"]["lunch"]["recipe_id"] == bake            # Monday of this week untouched
    nxt = planner.get_plan("alice", monday)["plan"]["days"]
    assert nxt[0]["meals"]["lunch"]["recipe_id"] == oats and nxt[1]["meals"]["lunch"] is None
    # clearing: one day, then the whole of next week (its plan goes, so the form shows again)
    p = planner.clear_plan("alice", sunday, 1)
    assert all(v is None for v in {d["date"]: d for d in p["plan"]["days"]}[sunday]["meals"].values())
    assert planner.clear_plan("alice", monday, 7)["plan"] is None
    assert planner.plan_dates("alice", tue, 30)[-1] == str(date.fromisoformat(tue) + timedelta(days=6))   # 7 at most
