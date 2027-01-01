"""Day plan (planner.get_day), routine items, meal options, bulk recipe import and plan-aware chat."""

import asyncio
import json

import pytest

import db
import meal_engine
import planner
import recipes
import tools
from conftest import login
from tools import ToolError
from test_recipes import BAKE, OATS

SALAD = {"title": "Harissa feta chickpea egg salad", "servings": 4, "cook_minutes": 30, "tags": ["lunch", "high-protein"],
         "ingredients": [{"name": "eggs", "grams": 480, "aisle": "dairy", "calories": 690, "protein": 60},
                         {"name": "chickpeas", "grams": 480, "aisle": "pantry", "calories": 560, "protein": 35, "fiber": 30}]}
SHAKE = {"name": "Whey isolate (20 g)", "calories": 75, "protein": 18, "days": [0, 1, 2, 3, 4, 5], "when": "after_workout"}
CHAI = {"name": "Chai", "calories": 90, "protein": 3, "when": "morning"}


@pytest.fixture
def day():
    """alice and bob share a household; a plan for today with lunch and dinner."""
    db.set_fridge_group("alice", "home1")
    db.set_fridge_group("bob", "home1")
    planner.set_prefs("alice", meals=["lunch", "snack", "dinner"])
    salad = recipes.save_recipe("alice", SALAD)["id"]
    bake = recipes.save_recipe("alice", {**BAKE, "cook_minutes": 50})["id"]
    oats = recipes.save_recipe("alice", {**OATS, "cook_minutes": 5, "tags": ["snack", "breakfast"]})["id"]
    today = tools.get_user_today("alice")
    planner.set_slot("alice", today, "lunch", salad)          # no plan yet: set_slot creates one
    planner.set_slot("alice", today, "dinner", bake)
    return today, salad, bake, oats


def meal(d, m):
    return next(x for x in d["items"] if x["kind"] == "meal" and x["meal"] == m)


def test_day_lists_routine_and_meals_in_order(day):
    today, salad, bake, oats = day
    planner.set_routine("alice", [SHAKE, CHAI])
    d = planner.get_day("alice", today)
    order = [x.get("meal") or x["when"] for x in d["items"]]
    wd = __import__("datetime").date.fromisoformat(today).weekday()
    expected = ["morning"] + (["after_workout"] if wd < 6 else []) + ["lunch", "snack", "dinner"]
    assert order == expected
    assert meal(d, "lunch")["recipe"]["title"].startswith("Harissa") and meal(d, "snack")["recipe"] is None
    # bake is tagged bake (batch): 0 minutes on the day; the salad is cooked fresh
    assert d["cook_minutes"] == (0 if d["bake_day"] else 30)
    assert meal(d, "dinner")["others"][0]["calories"] > 0          # bob's portion of the same dish


def test_logging_extra_food_shrinks_the_meals_still_to_come(day):
    today = day[0]
    before = planner.get_day("alice", today)
    db.add_food_log_entry(today, "alice", "cookies", 400, 4)
    after = planner.get_day("alice", today)
    assert meal(after, "lunch")["portion"]["calories"] < meal(before, "lunch")["portion"]["calories"]
    assert meal(after, "dinner")["portion"]["calories"] < meal(before, "dinner")["portion"]["calories"]
    db.add_food_log_entry(today, "alice", "feast", 5000, 4)
    floor = planner.get_day("alice", today)
    assert meal(floor, "lunch")["portion"]["calories"] >= 0.5 * meal(before, "lunch")["portion"]["calories"] - 2


def test_routine_log_and_skip(day):
    today = day[0]
    planner.set_routine("alice", [CHAI])
    base = planner.get_day("alice", today)
    planner.skip_routine("alice", "chai", today)
    skipped = planner.get_day("alice", today)
    assert meal(skipped, "dinner")["portion"]["calories"] > meal(base, "dinner")["portion"]["calories"]
    planner.skip_routine("alice", "Chai", today, skip=False)
    d = planner.log_routine("alice", "Chai", today)
    d = planner.log_routine("alice", "Chai", today)                 # twice is still one entry
    assert next(x for x in d["items"] if x["kind"] == "routine")["logged"] and d["eaten"]["calories"] == 90
    with pytest.raises(ToolError):
        planner.log_routine("alice", "beer", today)


def test_options_fit_the_meal_and_cooking_limit(day):
    today, salad, bake, oats = day
    opts = planner.meal_options("alice", today, "snack")["options"]
    assert [o["id"] for o in opts] == [oats] and opts[0]["portion"]["calories"] > 0
    recipes.update_recipe("alice", oats, {"cook_minutes": 45})       # 30 (salad) + 45 > 60
    d = planner.get_day("alice", today)
    opts = planner.meal_options("alice", today, "snack")["options"]
    assert opts == [] or d["bake_day"]
    recipes.update_recipe("alice", oats, {"estimated": True, "cook_minutes": 5})
    assert planner.meal_options("alice", today, "snack")["options"] == []     # estimated recipes aren't offered


def test_log_planned_meal_uses_adjusted_portion(day):
    today = day[0]
    db.add_food_log_entry(today, "alice", "cookies", 300, 3)
    want = meal(planner.get_day("alice", today), "lunch")["portion"]["calories"]
    out = planner.log_planned_meal("alice", today, "lunch")
    assert abs(out["logged"]["calories"] - want) <= 3
    assert meal(planner.get_day("alice", today), "lunch")["logged"]


def test_assemble_flags_days_over_the_cooking_limit(day):
    today, salad, bake, oats = day
    long = recipes.save_recipe("alice", {**SALAD, "title": "Slow curry", "cook_minutes": 90, "tags": ["dinner"]})["id"]
    week = planner.week_start_of(today)
    meals = {d: {"lunch": salad, "dinner": long} for d in planner.DAY_NAMES}
    p = planner.assemble("alice", week, {"meals": meals, "batch": [], "notes": ""}, planner.get_prefs("alice"))
    assert "60-minute cooking limit" in p["plan"]["notes"]
    assert p["plan"]["days"][0]["cook_minutes"] == 120 and p["plan"]["days"][6]["cook_minutes"] == 0   # Sunday bake day


def test_import_and_save_dedupes_and_flags_estimates(client, monkeypatch):
    login(client, "alice")
    async def fake(text="", image_b64="", media_type=""):
        return {"recipes": [dict(SALAD), {**OATS, "estimated": True}], "error": None}
    monkeypatch.setattr(meal_engine, "extract_recipes", fake)
    monkeypatch.setattr(recipes, "fetch_page_text", lambda url: "page text " * 30)
    import server
    monkeypatch.setattr(server, "ANTHROPIC_API_KEY", "test")
    r = client.post("/api/recipes/import-save", json={"url": "https://mealfinder.app/recipes/x"}).json()
    assert [x["status"] for x in r["results"]] == ["saved", "estimated"]
    again = client.post("/api/recipes/import-save", json={"url": "https://mealfinder.app/recipes/x"}).json()
    assert again["results"][0]["status"] == "exists"
    by_text = client.post("/api/recipes/import-save", json={"text": "two recipes"}).json()
    assert {x["status"] for x in by_text["results"]} == {"exists"}
    saved = recipes.list_recipes("alice")["recipes"]
    assert any(x["estimated"] for x in saved) and any("mealfinder.app/recipes/x" in x["source"] for x in saved)


def test_pdf_chunks_overlap_pages(monkeypatch):
    class Page:
        def __init__(self, t): self.t = t
        def extract_text(self): return self.t
    class Reader:
        def __init__(self, f): self.pages = [Page(f"page{i} " + "x" * 4000) for i in range(5)]
    import pypdf
    monkeypatch.setattr(pypdf, "PdfReader", Reader)
    chunks = recipes._pdf_chunks(b"%PDF")
    assert len(chunks) >= 2 and all("page" in c for c in chunks)
    assert chunks[1].startswith(chunks[0].split("\n\n")[-1][:10])     # previous chunk's last page repeated


def test_pdf_import_job_saves_recipes(client, monkeypatch):
    login(client, "alice")
    import server
    monkeypatch.setattr(server, "ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(recipes, "_pdf_chunks", lambda b: ["chunk1", "chunk2"])
    async def fake(text="", image_b64="", media_type=""):
        return {"recipes": [dict(SALAD)] if text == "chunk1" else [dict(SALAD), dict(OATS)], "error": None}
    monkeypatch.setattr(meal_engine, "extract_recipes", fake)
    job = client.post("/api/recipes/import-pdf", files={"file": ("book.pdf", b"%PDF", "application/pdf")}).json()
    for _ in range(50):
        st = client.get(f"/api/recipes/import-pdf/{job['id']}").json()
        if st["status"] == "done":
            break
        asyncio.run(asyncio.sleep(0.02))
    assert st["status"] == "done" and st["done"] == 2
    assert sorted(x["status"] for x in st["results"]) == ["exists", "saved", "saved"]
    login(client, "bob")
    assert client.get(f"/api/recipes/import-pdf/{job['id']}").status_code == 404


@pytest.fixture
def claude(monkeypatch):
    import server
    monkeypatch.setattr(server, "ANTHROPIC_API_KEY", "test")
    calls, replies = [], []
    async def fake(prompt, system="", max_tokens=1500, history=None, timeout=60, **kw):
        calls.append(("\n".join(system) if isinstance(system, list) else system) + "\n" + prompt)
        return replies.pop(0)
    monkeypatch.setattr(meal_engine, "_call_claude", fake)
    return calls, replies


def test_chat_logs_routine_and_reports_adjusted_meals(client, claude, day):
    calls, replies = claude
    today, salad, bake, oats = day
    login(client, "alice")
    planner.set_routine("alice", [{**SHAKE, "days": list(range(7)), "calories": 300}])
    replies.append(json.dumps({"type": "log", "routine": "Whey isolate (20 g)"}))
    r = client.post("/api/chat", json={"message": "had my whey", "date": today}).json()
    assert "TODAY'S PLAN" in calls[0] and "RECIPE LIBRARY (3)" in calls[0]
    assert r["type"] == "log" and r["message"].startswith("Logged Whey isolate (20 g).")
    assert next(x for x in r["day"]["items"] if x["kind"] == "routine")["logged"]
    replies.append(json.dumps({"type": "log", "description": "big muffin", "calories": 450, "protein": 6, "fiber": 1}))
    r = client.post("/api/chat", json={"message": "had a muffin", "date": today}).json()
    assert "Rest of today adjusted" in r["message"] and "dinner" in r["message"]


def test_chat_swaps_shows_day_and_suggests_cards(client, claude, day):
    calls, replies = claude
    today, salad, bake, oats = day
    login(client, "alice")
    replies.append(json.dumps({"type": "swap", "date": today, "meal": "dinner", "recipe_id": salad, "message": "Done."}))
    r = client.post("/api/chat", json={"message": "salad for dinner", "date": today}).json()
    assert r["type"] == "swap" and meal(r["day"], "dinner")["recipe"]["id"] == salad
    replies.append(json.dumps({"type": "show_day", "date": "2030-01-01", "message": "Here it is."}))
    assert client.post("/api/chat", json={"message": "plan for then", "date": today}).json()["date"] == "2030-01-01"
    replies.append(json.dumps({"type": "suggest", "message": "Try these.", "recipe_ids": [oats, 9999]}))
    r = client.post("/api/chat", json={"message": "snack idea", "date": today}).json()
    assert [c["id"] for c in r["recipes"]] == [oats] and r["recipes"][0]["portion"]["calories"] > 0


def test_breakfast_recipes_are_offered_as_snacks(day):
    today = day[0]
    pot = recipes.save_recipe("alice", {**OATS, "title": "Chia pot", "cook_minutes": 5, "tags": ["breakfast"]})["id"]
    ids = [o["id"] for o in planner.meal_options("alice", today, "snack", limit=5)["options"]]
    assert pot in ids
    assert pot not in [o["id"] for o in planner.meal_options("alice", today, "dinner", limit=5)["options"]]


def test_suggestion_cards_use_the_snack_portion_and_what_is_left(client, claude, day):
    calls, replies = claude
    today, salad, bake, oats = day
    login(client, "alice")
    snack = meal(planner.get_day("alice", today), "snack")["target"]
    replies.append(json.dumps({"type": "suggest", "message": "Try this.", "recipe_ids": [oats], "meal": "snack"}))
    r = client.post("/api/chat", json={"message": "quick snack at 4pm?", "date": today}).json()
    assert abs(r["recipes"][0]["portion"]["calories"] - snack) <= 1 and not r["recipes"][0]["over_budget"]
    # after the snack is logged and the day is eaten up, a further snack is sized from what's left (min 100)
    planner.set_slot("alice", today, "snack", oats)
    planner.log_planned_meal("alice", today, "snack")
    db.add_food_log_entry(today, "alice", "big lunch out", 3000, 40)
    replies.append(json.dumps({"type": "suggest", "message": "Small one.", "recipe_ids": [oats], "meal": "snack"}))
    r = client.post("/api/chat", json={"message": "another snack?", "date": today}).json()
    assert r["recipes"][0]["portion"]["calories"] == 100 and r["recipes"][0]["over_budget"]


def test_no_cook_detection_and_prompt_marker(client, claude, day):
    calls, replies = claude
    today = day[0]
    dip = recipes.save_recipe("alice", {**OATS, "title": "Avocado dip", "steps": ["Blend everything.", "Chill."]})["id"]
    hot = recipes.save_recipe("alice", {**OATS, "title": "Hot porridge", "steps": ["Simmer the oats for 5 minutes."]})["id"]
    assert recipes.summary(db.get_recipe("home1", dip))["no_cook"] and not recipes.summary(db.get_recipe("home1", hot))["no_cook"]
    login(client, "alice")
    replies.append(json.dumps({"type": "chat", "message": "ok"}))
    client.post("/api/chat", json={"message": "snack I don't have to cook?", "date": today})
    lib = calls[-1].split("RECIPE LIBRARY (")[1]
    assert f"{dip}: Avocado dip" in lib and "NO-COOK" in lib.split(f"{dip}: Avocado dip")[1].split("\n")[0]
    assert "NO-COOK" not in lib.split(f"{hot}: Hot porridge")[1].split("\n")[0]


def test_chai_for_lunch_replaces_the_meal_and_undo_keeps_the_food(client, claude, day):
    calls, replies = claude
    today, salad, bake, oats = day
    login(client, "alice")
    planner.set_routine("alice", [{**CHAI, "days": list(range(7))}])
    dinner_before = meal(planner.get_day("alice", today), "dinner")["portion"]["calories"]
    replies.append(json.dumps({"type": "log", "routine": CHAI["name"], "for_meal": "lunch"}))
    r = client.post("/api/chat", json={"message": "had chai for lunch", "date": today}).json()
    assert r["message"].startswith(f"Logged {CHAI['name']} as your lunch.")
    lunch = meal(r["day"], "lunch")
    assert lunch["logged"] and lunch["had_instead"][0]["description"] == CHAI["name"]
    assert next(x for x in r["day"]["items"] if x["kind"] == "routine")["logged"]
    assert meal(r["day"], "dinner")["portion"]["calories"] > dinner_before      # lunch was light: more for dinner
    # undo: lunch is open again, the chai stays logged
    d = client.post("/api/day/unlog", json={"date": today, "meal": "lunch"}).json()
    assert not meal(d, "lunch")["logged"] and meal(d, "lunch")["had_instead"] == []
    assert next(x for x in d["items"] if x["kind"] == "routine")["logged"]
    assert len(db.get_food_log(today, "alice")) == 1
    assert client.post("/api/day/unlog", json={"date": today, "meal": "lunch"}).status_code == 400


def test_food_for_a_meal_and_undo_of_a_planned_portion(client, claude, day):
    calls, replies = claude
    today, salad, bake, oats = day
    login(client, "alice")
    replies.append(json.dumps({"type": "log", "description": "wrap", "calories": 400, "protein": 20, "fiber": 4,
                               "for_meal": "dinner"}))
    r = client.post("/api/chat", json={"message": "had a wrap instead of dinner", "date": today}).json()
    assert "as your dinner." in r["message"] and meal(r["day"], "dinner")["had_instead"][0]["description"] == "wrap"
    assert "for_meal" in calls[-1]                     # the prompt explains it
    # bob's dinner is untouched: replacing a meal is per person
    assert not meal(planner.get_day("bob", today), "dinner")["logged"]
    # a planned portion logged from the plan is deleted on undo
    planner.log_planned_meal("alice", today, "lunch")
    assert meal(planner.get_day("alice", today), "lunch")["logged"]
    d = planner.unlog_meal("alice", today, "lunch")
    assert not meal(d, "lunch")["logged"]
    assert [e["description"] for e in db.get_food_log(today, "alice")] == ["wrap"]
    # someone else's entries are never touched
    with pytest.raises(ToolError):
        planner.unlog_meal("bob", today, "dinner")


def test_food_with_no_meal_goes_to_snack(client, claude, day):
    calls, replies = claude
    today, salad, bake, oats = day
    login(client, "alice")
    replies.append(json.dumps({"type": "log", "description": "apple", "calories": 90, "protein": 0, "fiber": 4}))
    r = client.post("/api/chat", json={"message": "had an apple", "date": today}).json()
    assert "as your snack." in r["message"] and meal(r["day"], "snack")["had_instead"][0]["description"] == "apple"
    # a photo logged with a chosen meal is linked to it
    client.post("/api/food-log", json={"date": today, "description": "toast", "calories": 150, "protein": 5,
                                       "source": "photo", "meal": "lunch"})
    assert meal(planner.get_day("alice", today), "lunch")["had_instead"][0]["description"] == "toast"


def test_week_plan_dishes_are_suggestions_until_picked(day):
    today, salad, bake, oats = day
    hh = db.get_fridge_id("alice")
    stored = db.get_meal_plan(hh, planner.week_start_of(today))
    for sl in stored["plan"]["meals"][today].values():        # as Plan my week leaves them
        if sl:
            sl.pop("picked", None)
    db.save_meal_plan(hh, planner.week_start_of(today), stored["plan"], stored["grocery"], stored["prep"])
    d = planner.get_day("alice", today)
    lunch = meal(d, "lunch")
    assert lunch["recipe"] is None and lunch["suggestion"]["id"] == salad and lunch["portion"]
    assert d["cook_minutes"] == 0                             # nothing chosen, nothing to cook yet
    planner.set_slot("bob", today, "dinner", bake)            # picking it (anyone in the house) chooses it
    assert meal(planner.get_day("alice", today), "dinner")["recipe"]["id"] == bake
    planner.log_planned_meal("alice", today, "lunch")         # logging the suggestion takes it too
    lunch = meal(planner.get_day("alice", today), "lunch")
    assert lunch["logged"] and lunch["recipe"]["id"] == salad
