"""Weekly meal plan for the household (docs/weekly-deficit-plan.md, phase 4).

Claude picks which saved recipe goes in each meal slot and writes the prep-day schedule
(meal_engine.generate_week_plan). Everything with numbers is worked out here: each
person's portion per slot from their own budget for that day, how much of each recipe to
make, and one grocery list with combined quantities. Changing a slot rebuilds the grocery
list and keeps what was already ticked off.
"""

import math
from datetime import date, timedelta

import db
import energy
import recipes
from tools import ToolError, get_user_today

MEALS = ("breakfast", "lunch", "dinner")
DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
DEFAULT_PREFS = {"foods": "", "bake_day": 6, "meals": list(MEALS)}


def week_start_of(day):
    d = date.fromisoformat(day)
    return str(d - timedelta(days=d.weekday()))


def get_prefs(user_id):
    return {**DEFAULT_PREFS, **db.get_plan_prefs(user_id)}


def set_prefs(user_id, foods=None, bake_day=None, meals=None):
    prefs = get_prefs(user_id)
    if foods is not None:
        prefs["foods"] = str(foods).strip()[:500]
    if bake_day is not None:
        if bake_day not in range(7):
            raise ToolError("bake_day must be 0 (Monday) to 6 (Sunday).")
        prefs["bake_day"] = bake_day
    if meals is not None:
        meals = [m for m in MEALS if m in meals]
        if not meals:
            raise ToolError("Plan at least one meal a day.")
        prefs["meals"] = meals
    db.set_plan_prefs(user_id, prefs)
    return prefs


def _household(user_id):
    return db.get_fridge_id(user_id)


def _week_dates(week_start):
    s = date.fromisoformat(week_start)
    return [str(s + timedelta(days=i)) for i in range(7)]


# ── Building the plan from Claude's choices ─────

def build_grocery(user_id, plan, previous=None):
    """Combined ingredient list for the week from the slots and members' portions.

    A recipe's ingredients scale with the share of the recipe everyone eats across the
    week. Items already in the fridge start ticked; ticks on an earlier list are kept.
    """
    hh = _household(user_id)
    use = {}                                    # recipe_id -> fraction of the recipe eaten in the week
    for slots in plan["meals"].values():
        for slot in slots.values():
            if slot and slot.get("recipe_id"):
                use[slot["recipe_id"]] = use.get(slot["recipe_id"], 0) + sum(
                    p["fraction"] for p in slot.get("portions", {}).values())
    items = {}
    for rid, frac in use.items():
        r = db.get_recipe(hh, rid)
        if not r:
            continue
        for ing in r["ingredients"]:
            key = ing["name"].strip().lower()
            it = items.setdefault(key, {"name": ing["name"], "grams": 0, "aisle": ing["aisle"], "recipes": [],
                                        "amounts": []})
            it["grams"] += ing["grams"] * frac
            if r["title"] not in it["recipes"]:
                it["recipes"].append(r["title"])
            if ing["amount"] and not ing["grams"]:
                it["amounts"].append(ing["amount"])
    fridge = {f["name"].strip().lower() for f in db.get_fridge_items(db.get_fridge_id(user_id))}
    ticked = {g["name"].strip().lower(): g["checked"] for g in (previous or [])}
    out = []
    for key, it in items.items():
        grams = int(math.ceil(it["grams"] / 10) * 10) if it["grams"] else 0
        out.append({"name": it["name"], "grams": grams, "aisle": it["aisle"], "recipes": it["recipes"],
                    "amount": ", ".join(it["amounts"][:2]),
                    "checked": ticked.get(key, any(key in f or f in key for f in fridge))})
    order = {a: i for i, a in enumerate(recipes.AISLES)}
    return sorted(out, key=lambda g: (order.get(g["aisle"], 99), g["name"].lower()))


def _target(uid, meal, day, cache):
    """recipes.meal_target, with each person's day budget computed once per request."""
    if (uid, day) not in cache:
        cache[(uid, day)] = recipes.day_budget(uid, day)
    return round(cache[(uid, day)] * recipes.MEAL_SHARE[meal])


def _portions(members, r, meal, day, cache=None):
    cache = {} if cache is None else cache
    return {m["google_id"]: recipes.portion_for(r, _target(m["google_id"], meal, day, cache)) for m in members}


def assemble(user_id, week_start, choice, prefs):
    """Turn Claude's slot choices into a stored plan with portions, scales and groceries."""
    hh = _household(user_id)
    members = db.get_household_members(user_id)
    lib = {r["id"]: r for r in db.list_recipes(hh)}
    # New recipes Claude proposed (library too small) are saved so the plan can point at them.
    refs = {}
    for nr in choice.get("new_recipes") or []:
        try:
            fields = recipes.clean_recipe({**nr, "source": nr.get("source") or "Suggested by Claude"})
        except ToolError:
            continue
        rid = db.add_recipe(hh, user_id, **fields)
        lib[rid] = db.get_recipe(hh, rid)
        if nr.get("ref"):
            refs[str(nr["ref"])] = rid
    meals, cache = {}, {}
    for i, ds in enumerate(_week_dates(week_start)):
        day_choice = (choice.get("meals") or {}).get(DAY_NAMES[i]) or {}
        meals[ds] = {}
        for meal in prefs["meals"]:
            pick = day_choice.get(meal)
            rid = refs.get(str(pick)) if str(pick) in refs else (int(pick) if str(pick).isdigit() else None)
            if rid not in lib:
                meals[ds][meal] = None          # eating out, or nothing suitable
                continue
            r = lib[rid]
            meals[ds][meal] = {"recipe_id": rid, "title": r["title"], "portions": _portions(members, r, meal, ds, cache)}
    used = {}
    for slots in meals.values():
        for slot in slots.values():
            if slot:
                used[slot["recipe_id"]] = used.get(slot["recipe_id"], 0) + sum(
                    p["fraction"] for p in slot["portions"].values())
    plan = {
        "meals": meals,
        "recipes": [{"id": rid, "title": lib[rid]["title"], "scale": round(f, 2),
                     "servings_to_make": round(f * lib[rid]["servings"], 1)} for rid, f in used.items()],
        "notes": str(choice.get("notes") or "")[:1000],
        "members": [{"user_id": m["google_id"], "name": (m.get("name") or "").split(" ")[0]} for m in members],
        "bake_day": prefs["bake_day"],
    }
    prep = [{"title": str(p.get("title") or "")[:120], "detail": str(p.get("detail") or "")[:600],
             "minutes": int(p.get("minutes") or 0) if str(p.get("minutes") or "0").isdigit() else 0}
            for p in (choice.get("prep") or []) if isinstance(p, dict) and p.get("title")][:30]
    previous = (db.get_meal_plan(hh, week_start) or {}).get("grocery")
    grocery = build_grocery(user_id, plan, previous)
    db.save_meal_plan(hh, week_start, plan, grocery, prep)
    return get_plan(user_id, week_start)


def planning_context(user_id, week_start, notes=""):
    """What Claude needs to choose the week: library, people, budgets, events, preferences."""
    hh = _household(user_id)
    prefs = get_prefs(user_id)
    members = db.get_household_members(user_id)
    lines = [f"WEEK: {week_start} (Monday) to {_week_dates(week_start)[-1]}",
             f"MEALS TO PLAN EACH DAY: {', '.join(prefs['meals'])} (the household eats them together)",
             f"COOK/BAKE DAY: {DAY_NAMES[prefs['bake_day']].title()}",
             f"FOOD PREFERENCES: {prefs['foods'] or 'not given'}"]
    if notes:
        lines.append(f"THIS WEEK'S REQUEST: {notes[:500]}")
    lines.append("PEOPLE (portions are sized per person by the app; you only choose dishes):")
    events = {}
    for m in members:
        uid = m["google_id"]
        budget = recipes.day_budget(uid, max(week_start, get_user_today(uid)))
        lines.append(f"- {(m.get('name') or 'member').split(' ')[0]}: ~{budget} cal/day, protein target "
                     f"{m.get('protein_target', 0)} g")
        for ds, ev in energy.events_for(uid, week_start, _week_dates(week_start)[-1]).items():
            events.setdefault(ds, set()).add(ev["label"])
    lines.append("DAYS:")
    for i, ds in enumerate(_week_dates(week_start)):
        ev = f" (planned: {', '.join(sorted(events[ds]))})" if ds in events else ""
        lines.append(f"- {DAY_NAMES[i]} {ds}{ev}")
    lib = db.list_recipes(hh)
    lines.append(f"RECIPE LIBRARY ({len(lib)}):")
    for r in lib:
        ps = recipes.per_serving(r)
        ings = ", ".join(i["name"] for i in r["ingredients"][:12])
        lines.append(f"- id {r['id']}: {r['title']} [{', '.join(r['tags'])}] serves {r['servings']:g}, per serving "
                     f"{ps['calories']} cal / {ps['protein']} g protein / {ps['fiber']} g fiber. Ingredients: {ings}")
    return "\n".join(lines)


async def generate(user_id, week_start=None, notes=""):
    import meal_engine
    week_start = week_start_of(week_start or get_user_today(user_id))
    context = planning_context(user_id, week_start, notes)
    choice = await meal_engine.generate_week_plan(context, len(db.list_recipes(_household(user_id))))
    if not isinstance(choice, dict) or not choice.get("meals"):
        raise ToolError("Couldn't make a plan this time. Try again.")
    return assemble(user_id, week_start, choice, get_prefs(user_id))


# ── Reading and changing a plan ─────────────────

def get_plan(user_id, week_start=None):
    """The household's plan for a week, with this user's live portion for each slot
    (budgets change during the week) and whether it's been logged."""
    week_start = week_start_of(week_start or get_user_today(user_id))
    hh = _household(user_id)
    stored = db.get_meal_plan(hh, week_start)
    if not stored:
        return {"week_start": week_start, "plan": None, "prefs": get_prefs(user_id)}
    lib = {r["id"]: r for r in db.list_recipes(hh)}
    today = get_user_today(user_id)
    days, cache = [], {}
    for ds, slots in stored["plan"]["meals"].items():
        refs = db.get_meal_refs(user_id, ds)
        out = {"date": ds, "meals": {}}
        for meal, slot in slots.items():
            if not slot or slot["recipe_id"] not in lib:
                out["meals"][meal] = None
                continue
            r = lib[slot["recipe_id"]]
            mine = recipes.portion_for(r, _target(user_id, meal, ds, cache)) if ds >= today else \
                slot["portions"].get(user_id)
            out["meals"][meal] = {"recipe_id": r["id"], "title": r["title"], "my_portion": mine,
                                  "weighed": bool(r["cooked_weight_g"]),
                                  "logged": f"recipe:{r['id']}:{meal}" in refs}
        days.append(out)
    return {"week_start": week_start, "plan": {"days": days, "recipes": stored["plan"]["recipes"],
                                               "notes": stored["plan"].get("notes", ""),
                                               "members": stored["plan"].get("members", []),
                                               "bake_day": stored["plan"].get("bake_day", 6)},
            "grocery": stored["grocery"], "prep": stored["prep"], "prefs": get_prefs(user_id)}


def _stored(user_id, week_start):
    stored = db.get_meal_plan(_household(user_id), week_start_of(week_start))
    if not stored:
        raise ToolError("No meal plan for that week yet.")
    return stored


def set_slot(user_id, day, meal, recipe_id=None):
    """Change one meal in the plan (None = eating out / skip). Rebuilds the grocery list."""
    hh = _household(user_id)
    week_start = week_start_of(day)
    stored = _stored(user_id, week_start)
    if day not in stored["plan"]["meals"] or meal not in MEALS:
        raise ToolError("Unknown day or meal.")
    if recipe_id is None:
        stored["plan"]["meals"][day][meal] = None
    else:
        r = db.get_recipe(hh, int(recipe_id))
        if not r:
            raise ToolError(f"No recipe with id {recipe_id}.")
        members = db.get_household_members(user_id)
        stored["plan"]["meals"][day][meal] = {"recipe_id": r["id"], "title": r["title"],
                                              "portions": _portions(members, r, meal, day)}
    grocery = build_grocery(user_id, stored["plan"], stored["grocery"])
    db.save_meal_plan(hh, week_start, stored["plan"], grocery, stored["prep"])
    return get_plan(user_id, week_start)


def check_grocery(user_id, week_start, name, checked):
    stored = _stored(user_id, week_start)
    key = (name or "").strip().lower()
    hit = False
    for g in stored["grocery"]:
        if g["name"].strip().lower() == key:
            g["checked"] = bool(checked)
            hit = True
    if not hit:
        raise ToolError(f"{name!r} isn't on the list.")
    db.set_grocery(_household(user_id), week_start_of(week_start), stored["grocery"])
    return {"grocery": stored["grocery"]}


def log_planned_meal(user_id, day, meal):
    """Log this user's portion of a planned meal: by grams if the dish was weighed, else servings."""
    plan = get_plan(user_id, day)
    d = next((x for x in (plan["plan"] or {}).get("days", []) if x["date"] == day), None)
    slot = (d or {}).get("meals", {}).get(meal)
    if not slot:
        raise ToolError("Nothing planned for that meal.")
    p = slot["my_portion"]
    if p.get("grams"):
        return recipes.log_recipe_portion(user_id, slot["recipe_id"], grams=p["grams"], date=day, meal=meal)
    return recipes.log_recipe_portion(user_id, slot["recipe_id"], servings=max(0.1, p["servings"]), date=day, meal=meal)
