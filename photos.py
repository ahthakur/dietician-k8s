"""Pictures on the day: which photo to show for a food log entry, a routine item or a planned meal.

A recipe's picture is its photo, else Claude's drawing (recipes.py). Foods that aren't recipes
(chai, a protein shake) can have a photo by name, saved from snap-a-plate; any later entry whose
description names that food shows it ("Masala chai with milk (1 cup)" matches "masala chai")."""

import re
from urllib.parse import quote

import db
import recipes
from tools import ToolError

_PARENS = re.compile(r"\([^)]*\)")
_QTY = re.compile(r"^\s*(\d+([.,/]\d+)?\s*(x|g|kg|ml|l|cups?|tbsp|tsp|pieces?|slices?|bowls?|glass(es)?|mugs?)?\s+)+")


def name_key(name):
    """'Masala Chai (1 cup)' -> 'masala chai'."""
    s = _PARENS.sub(" ", (name or "").lower())
    s = _QTY.sub("", s)
    s = re.sub(r"[^a-z\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()[:60]


def food_image_url(key, version):
    return f"/api/food-photo/{quote(key)}?v={version}"


def match_food(description, index):
    """The food photo whose name appears as whole words in the description (longest name wins)."""
    d = f" {name_key(description)} "
    best = None
    for key, (_label, version) in index.items():
        if key and f" {key} " in d and (best is None or len(key) > len(best[0])):
            best = (key, version)
    return food_image_url(*best) if best else ""


def recipe_image_url(rid, versions):
    img = versions.get(rid) or {}
    kind = "photo" if "photo" in img else ("art" if "art" in img else None)
    return f"/api/recipes/{rid}/image/{kind}?v={img[kind]}" if kind else ""


def _recipe_ref_id(meal_ref):
    for ref in (meal_ref or "").split("|"):
        m = re.fullmatch(r"recipe:(\d+)(:\w+)?", ref)
        if m:
            return int(m.group(1))
    return None


def attach(household_id, entries=None, items=None):
    """Add an "image" URL ("" if none) to food log entries and day-plan items, in place."""
    versions = db.recipe_image_versions(household_id)
    index = db.food_image_index(household_id)
    for e in entries or []:
        rid = _recipe_ref_id(e.get("meal_ref"))
        e["image"] = (recipe_image_url(rid, versions) if rid else "") or match_food(e.get("description"), index)
    for it in items or []:
        if it.get("kind") == "routine":
            it["image"] = match_food(it.get("name"), index)
        elif it.get("recipe") or it.get("suggestion"):
            it["image"] = recipe_image_url((it.get("recipe") or it["suggestion"])["id"], versions)
        for h in it.get("had_instead") or []:
            h["image"] = match_food(h.get("description"), index)


def save_food_photo(user_id, name, data):
    key = name_key(name)
    if not key:
        raise ToolError("Give the food a name.")
    if not data or len(data) > recipes.MAX_PHOTO:
        raise ToolError("Photo must be under 2 MB.")
    mime = recipes._image_type(data)
    if not mime:
        raise ToolError("That isn't a JPEG, PNG or WebP photo.")
    db.set_food_image(recipes._household(user_id), key, (name or "").strip()[:60], mime, data)
    v = db.food_image_index(recipes._household(user_id))[key][1]
    return {"name": key, "image": food_image_url(key, v)}


def get_food_photo(user_id, key):
    img = db.get_food_image(recipes._household(user_id), key)
    if not img:
        raise ToolError("No food photo with that name.")
    return img


def delete_food_photo(user_id, key):
    if not db.delete_food_image(recipes._household(user_id), key):
        raise ToolError("No food photo with that name.")
    return {"deleted": key}
