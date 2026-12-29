"""Weekly meal plan (planner.py) with Claude's slot choices stubbed."""

import asyncio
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
    p = client.post("/api/plan/generate", json={"notes": "more fish"}).json()
    assert p["week_start"] == week and "more fish" in seen["ctx"]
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
