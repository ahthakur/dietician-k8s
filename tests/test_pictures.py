"""Recipe pictures: Claude's drawings (cleaned SVG) and the user's own photos."""

import time

import pytest

import db
import meal_engine
import recipes
from conftest import login
from tools import ToolError

DISH = {"title": "Chicken Korma Tray Bake", "servings": 4, "tags": ["dinner", "bake"], "steps": ["Bake."],
        "ingredients": [{"name": "chicken", "grams": 500, "calories": 800, "protein": 120, "fiber": 0}]}
GOOD_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 300" width="400"><defs><linearGradient id="g">'
            '<stop offset="0" stop-color="#fa0"/></linearGradient></defs><rect width="400" height="300" fill="url(#g)"/>'
            '<circle cx="200" cy="150" r="80" fill="#fff"/></svg>')
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 200


def test_clean_svg_keeps_drawing_and_drops_anything_active():
    evil = ('Here you go: <svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
            'viewBox="0 0 400 300" onload="alert(1)"><script>alert(1)</script><foreignObject><div>x</div></foreignObject>'
            '<image href="https://evil.example/x.png"/><a href="javascript:alert(1)"><rect width="1" height="1"/></a>'
            '<rect width="400" height="300" fill="url(https://evil.example/f)" style="fill:red"/>'
            '<circle cx="1" cy="1" r="1" fill="url(#ok)"/></svg> enjoy')
    out = recipes.clean_svg(evil)
    for bad in ("script", "onload", "foreignObject", "image", "href", "evil", "style", "javascript", "<a"):
        assert bad not in out, bad
    assert out.startswith("<svg") and 'fill="url(#ok)"' in out and 'preserveAspectRatio="xMidYMid slice"' in out
    assert "<rect" in out and 'viewBox="0 0 400 300"' in out
    with pytest.raises(ValueError):
        recipes.clean_svg('<!DOCTYPE svg [<!ENTITY x "y">]><svg xmlns="http://www.w3.org/2000/svg">&x;</svg>')
    with pytest.raises(ValueError):
        recipes.clean_svg("no picture today")


def test_recipe_list_draws_missing_pictures_and_serves_them(client, monkeypatch):
    import server
    monkeypatch.setattr("config.ANTHROPIC_API_KEY", "test")
    drawn = []

    async def fake_draw(r):
        drawn.append(r["title"])
        return GOOD_SVG
    monkeypatch.setattr(meal_engine, "draw_recipe", fake_draw)
    login(client, "alice")
    rid = recipes.save_recipe("alice", DISH)["id"]
    client.get("/api/recipes")
    for _ in range(50):
        r = client.get("/api/recipes").json()["recipes"][0]
        if r["image"]:
            break
        time.sleep(0.05)
    assert drawn == ["Chicken Korma Tray Bake"] and r["has_art"] and r["image"].startswith(f"/api/recipes/{rid}/image/art?v=")
    img = client.get(r["image"])
    assert img.status_code == 200 and img.headers["content-type"].startswith("image/svg+xml")
    assert "sandbox" in img.headers["content-security-policy"] and b"<circle" in img.content
    client.get("/api/recipes")
    assert drawn == ["Chicken Korma Tray Bake"]          # drawn once only
    login(client, "bob")                                  # another household can't see it
    assert client.get(r["image"]).status_code == 404


def test_photo_replaces_the_drawing_and_is_checked(client):
    login(client, "alice")
    rid = recipes.save_recipe("alice", DISH)["id"]
    db.set_recipe_image("alice", rid, "art", "image/svg+xml", GOOD_SVG.encode())
    bad = client.post(f"/api/recipes/{rid}/photo", files={"file": ("x.jpg", b"<svg/>", "image/jpeg")})
    assert bad.status_code == 400
    r = client.post(f"/api/recipes/{rid}/photo", files={"file": ("x.jpg", JPEG, "image/jpeg")}).json()
    assert r["has_photo"] and "/image/photo?v=1" in r["image"]
    assert client.get(r["image"]).content == JPEG
    r = client.post(f"/api/recipes/{rid}/photo", files={"file": ("x.jpg", JPEG, "image/jpeg")}).json()
    assert "/image/photo?v=2" in r["image"]                # new version, new URL
    r = client.delete(f"/api/recipes/{rid}/photo").json()
    assert not r["has_photo"] and "/image/art?" in r["image"]
    login(client, "bob")
    assert client.post(f"/api/recipes/{rid}/photo", files={"file": ("x.jpg", JPEG, "image/jpeg")}).status_code == 404
    with pytest.raises(ToolError):
        recipes.set_photo("alice", rid, b"\xff\xd8\xff" + b"0" * (recipes.MAX_PHOTO + 1))


def test_deleting_a_recipe_deletes_its_pictures():
    rid = recipes.save_recipe("alice", DISH)["id"]
    db.set_recipe_image("alice", rid, "photo", "image/jpeg", JPEG)
    recipes.delete_recipe("alice", rid)
    assert db.get_recipe_image("alice", rid, "photo") is None


def test_food_names_match_log_descriptions():
    import photos
    assert photos.name_key("Masala Chai (1 cup)") == "masala chai"
    assert photos.name_key("2 cups masala chai") == "masala chai"
    idx = {"masala chai": ("Masala chai", 3), "chai": ("Chai", 1), "egg": ("Egg", 1)}
    assert photos.match_food("Masala chai with milk and sugar (1 cup)", idx) == "/api/food-photo/masala%20chai?v=3"
    assert photos.match_food("Ginger chai", idx) == "/api/food-photo/chai?v=1"
    assert photos.match_food("Eggplant curry", idx) == ""          # whole words only


def test_snap_photo_saved_for_a_food_shows_on_later_entries(client):
    login(client, "alice")
    r = client.post("/api/food-photo", data={"name": "Masala chai"}, files={"file": ("p.jpg", JPEG, "image/jpeg")})
    assert r.status_code == 200 and r.json()["name"] == "masala chai"
    assert client.get(r.json()["image"]).content == JPEG
    day = "2026-12-29"
    client.post("/api/food-log", json={"date": day, "description": "Masala chai with milk (1 cup)", "calories": 100,
                                       "protein": 3, "source": "photo", "meal": "breakfast"})
    t = client.get(f"/api/today?client_date={day}").json()
    assert t["entries"][0]["image"].startswith("/api/food-photo/masala%20chai")
    import planner
    b = next(x for x in planner.get_day("alice", day)["items"] if x.get("meal") == "breakfast")
    assert b["logged"] and b["had_instead"][0]["image"].startswith("/api/food-photo/")
    login(client, "bob")                                   # not bob's household
    assert client.get(r.json()["image"]).status_code == 404
    assert client.post("/api/food-photo", data={"name": "!!"}, files={"file": ("p.jpg", JPEG, "image/jpeg")}).status_code == 400


def test_photo_analysis_suggests_the_matching_recipe(client, monkeypatch):
    import server
    monkeypatch.setattr(server, "ANTHROPIC_API_KEY", "test")
    login(client, "alice")
    rid = recipes.save_recipe("alice", DISH)["id"]
    seen = {}

    async def fake(b64, mt, library=None, note=""):
        seen["library"], seen["note"] = library, note
        return {"description": "Korma", "estimated_calories": 500, "recipe_id": rid}
    monkeypatch.setattr(server, "analyze_food_photo", fake)
    a = client.post("/api/photo/food", files={"file": ("p.jpg", JPEG, "image/jpeg")}).json()["analysis"]
    assert a["recipe_match"] == {"id": rid, "title": DISH["title"]} and (rid, DISH["title"]) in seen["library"]
    # details typed with the photo reach the analysis
    client.post("/api/photo/food", data={"note": "2 rotis, 1 tsp ghee"}, files={"file": ("p.jpg", JPEG, "image/jpeg")})
    assert seen["note"] == "2 rotis, 1 tsp ghee"

    async def fake2(b64, mt, library=None, note=""):
        return {"description": "Toast", "estimated_calories": 200, "recipe_id": 99999}
    monkeypatch.setattr(server, "analyze_food_photo", fake2)
    assert client.post("/api/photo/food", files={"file": ("p.jpg", JPEG, "image/jpeg")}).json()["analysis"]["recipe_match"] is None


def test_write_my_own_recipe_is_marked_as_yours(client, monkeypatch):
    import server
    monkeypatch.setattr(server, "ANTHROPIC_API_KEY", "test")

    async def fake(text="", image_b64="", media_type=""):
        return {"recipes": [{**DISH, "title": "Mona's dal"}], "error": None}
    monkeypatch.setattr(meal_engine, "extract_recipes", fake)
    login(client, "alice")
    r = client.post("/api/recipes/import-save", json={"text": "Mona's dal, 200 g toor dal...", "own": True}).json()
    assert db.get_recipe("alice", r["results"][0]["id"])["source"] == "Your recipe"
