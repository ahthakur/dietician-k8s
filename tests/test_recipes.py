"""Household recipe library (recipes.py) and its routes."""

import pytest

import db
import meal_engine
import recipes
import tools
from conftest import login
from tools import ToolError

OATS = {
    "title": "High Protein Overnight Oats", "source": "Adam Hoad", "servings": 1,
    "ingredients": [
        {"name": "rolled oats", "amount": "45 g", "grams": 45, "aisle": "grains", "calories": 170, "protein": 6, "fiber": 4.5},
        {"name": "0% Greek yogurt", "amount": "200 g", "grams": 200, "aisle": "dairy", "calories": 118, "protein": 20, "fiber": 0},
        {"name": "berries", "amount": "80 g", "grams": 80, "aisle": "produce", "calories": 40, "protein": 1, "fiber": 4},
    ],
    "steps": ["Mix in a jar.", "Refrigerate overnight."], "tags": ["Breakfast", "high protein", "nonsense"],
}
BAKE = {"title": "Chicken & veg traybake", "servings": 4, "tags": ["dinner", "bake"],
        "ingredients": [{"name": "chicken thigh", "grams": 800, "aisle": "protein", "calories": 1300, "protein": 190},
                        {"name": "vegetables", "grams": 1000, "aisle": "produce", "calories": 300, "protein": 12, "fiber": 25}]}


def share_household():
    db.set_fridge_group("alice", "home1")
    db.set_fridge_group("bob", "home1")


def test_clean_recipe_totals_and_tags():
    r = recipes.clean_recipe(OATS)
    assert (r["calories"], r["protein"], r["fiber"]) == (328, 27, 8.5)
    assert r["tags"] == ["breakfast", "high-protein"]
    for bad in ({}, {"title": "x"}, {"title": "x", "ingredients": [{"name": "a", "grams": -1, "calories": 5}]},
                {"title": "x", "ingredients": [{"name": "a"}]}):
        with pytest.raises(ToolError):
            recipes.clean_recipe(bad)
    # Whole-recipe totals are accepted when ingredients have none.
    assert recipes.clean_recipe({"title": "x", "ingredients": ["oats"], "calories": 900})["calories"] == 900


def test_recipes_are_shared_by_household_and_hidden_from_others():
    rid = recipes.save_recipe("alice", OATS)["id"]
    with pytest.raises(ToolError):
        recipes.get_recipe("bob", rid)                  # different household
    with pytest.raises(ToolError):
        recipes.delete_recipe("bob", rid)
    share_household()
    rid2 = recipes.save_recipe("alice", BAKE)["id"]
    assert recipes.get_recipe("bob", rid2)["title"] == BAKE["title"]
    assert [r["title"] for r in recipes.list_recipes("bob", tag="bake")["recipes"]] == [BAKE["title"]]
    assert recipes.list_recipes("bob", query="CHICKEN")["recipes"][0]["id"] == rid2


def test_portions_are_sized_per_person_and_in_grams_once_weighed():
    share_household()
    db.update_user_targets("bob", 1500, 110, 30, tdee=1800)     # smaller budget than alice (TDEE 2300)
    rid = recipes.save_recipe("alice", BAKE)["id"]
    r = recipes.get_recipe("alice", rid, "dinner")
    by = {p["user_id"]: p for p in r["portions"]}
    assert by["alice"]["calories"] > by["bob"]["calories"]
    assert by["alice"]["calories"] == round(recipes.meal_target("alice", "dinner"))
    assert "grams" not in by["alice"]
    r = recipes.set_cooked_weight("alice", rid, 1400)
    a = next(p for p in r["portions"] if p["user_id"] == "alice")
    assert a["grams"] == int(round(a["calories"] / 1600 * 1400 / 5) * 5)


def test_log_portion_by_grams_or_servings():
    rid = recipes.save_recipe("alice", BAKE)["id"]
    with pytest.raises(ToolError):
        recipes.log_recipe_portion("alice", rid, grams=300)  # not weighed yet
    out = recipes.log_recipe_portion("alice", rid, servings=1)
    assert out["logged"]["calories"] == 400
    recipes.set_cooked_weight("alice", rid, 1600)
    out = recipes.log_recipe_portion("alice", rid, grams=320)
    assert out["logged"]["calories"] == 320
    entries = out["day"]["entries"]
    assert {e["description"] for e in entries} == {"Chicken & veg traybake (1 serving)", "Chicken & veg traybake (320 g)"}
    with pytest.raises(ToolError):
        recipes.log_recipe_portion("alice", rid)


def test_fetch_page_text_prefers_json_ld_and_blocks_private_hosts(monkeypatch):
    dns = {"example.com": "93.184.216.34", "localhost": "127.0.0.1"}
    monkeypatch.setattr(recipes.socket, "getaddrinfo",
                        lambda host, port: [(None, None, None, None, (dns.get(host, host), 0))])
    page = b"""<html><script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"WebPage"},
      {"@type":"Recipe","name":"Oats","recipeIngredient":["45g oats"],"recipeYield":"1"}]}</script><p>hi</p></html>"""
    seen = []

    def fake(url):
        seen.append(url)
        if url.endswith("/r"):
            return 301, {"location": "/oats"}, b""
        return 200, {}, page
    text = recipes.fetch_page_text("https://example.com/r", fetch=fake)
    assert seen == ["https://example.com/r", "https://example.com/oats"]
    assert text.startswith("schema.org Recipe") and "45g oats" in text
    md = "Overnight oats (1 serving): 45g rolled oats, 200g Greek yogurt. " * 5
    text = recipes.fetch_page_text("https://example.com/md",
                                   fetch=lambda u: (200, {"content-type": "text/markdown; charset=utf-8"}, md.encode()))
    assert text.startswith("Page text from https://example.com/md") and "45g rolled oats" in text
    for bad in ("ftp://example.com/x", "http://127.0.0.1/x", "http://localhost/x", "http://10.0.0.5/x"):
        with pytest.raises(ToolError):
            recipes.fetch_page_text(bad, fetch=fake)
    with pytest.raises(ToolError):        # redirect into a private address is refused too
        recipes.fetch_page_text("https://example.com/r2",
                                fetch=lambda u: (302, {"location": "http://192.168.1.1/"}, b"") if "r2" in u else fake(u))


def test_import_and_crud_routes(client, monkeypatch):
    import server
    monkeypatch.setattr(server, "ANTHROPIC_API_KEY", "test")

    async def fake_extract(text="", image_b64="", media_type=""):
        return dict(OATS) if "oats" in text else {"error": "No recipe found."}
    monkeypatch.setattr(meal_engine, "extract_recipe", fake_extract)
    login(client, "alice")
    r = client.post("/api/recipes/import", json={"text": "45g oats, yogurt..."})
    draft = r.json()["draft"]
    assert draft["calories"] == 328 and db.list_recipes("alice") == []    # not saved until confirmed
    assert client.post("/api/recipes/import", json={"text": "hello"}).status_code == 400
    rid = client.post("/api/recipes", json=draft).json()["id"]
    assert client.put(f"/api/recipes/{rid}", json={"servings": 2}).json()["per_serving"]["calories"] == 164
    assert client.put(f"/api/recipes/{rid}/cooked-weight", json={"grams": 330}).json()["cooked_weight_g"] == 330
    assert client.post(f"/api/recipes/{rid}/log", json={"grams": 165}).json()["logged"]["calories"] == 164
    login(client, "bob")
    assert client.get(f"/api/recipes/{rid}").status_code == 404
    assert client.delete(f"/api/recipes/{rid}").status_code == 404
    login(client, "alice")
    assert client.delete(f"/api/recipes/{rid}").status_code == 200
