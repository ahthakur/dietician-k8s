"""Weekly meal plan for the household (docs/weekly-deficit-plan.md, phase 4).

Claude picks which saved recipe goes in each meal slot and writes the prep-day schedule
(meal_engine.generate_week_plan). Everything with numbers is worked out here: each
person's portion per slot from their own budget for that day, how much of each recipe to
make, and one grocery list with combined quantities. Changing a slot rebuilds the grocery
list and keeps what was already ticked off.
"""

import logging
import math
import re
from datetime import date, timedelta

import db
import energy
import recipes
from tools import ToolError, get_user_today

logger = logging.getLogger("dietician.planner")

MEALS = ("breakfast", "lunch", "snack", "dinner")
DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
DEFAULT_PREFS = {"foods": "", "bake_day": 6, "meals": ["breakfast", "lunch", "dinner"], "routine": [], "skips": {}}
COOK_CAP = 60                     # minutes of fresh cooking a day; the cook/bake day doesn't count
# Routine items (chai, a post-workout shake) sit between meals at these points of the day.
WHEN = ("morning", "after_workout", "afternoon", "evening")
WHEN_LABEL = {"morning": "Morning", "after_workout": "After workout", "afternoon": "Afternoon", "evening": "Evening"}
DAY_ORDER = ("morning", "breakfast", "after_workout", "lunch", "afternoon", "snack", "dinner", "evening")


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


def set_routine(user_id, items):
    """The things this person has most days, outside the planned meals (chai, a post-workout shake).
    Each: name, calories, protein, fiber, days (0=Mon..6=Sun), when (one of WHEN)."""
    clean = []
    for it in (items or [])[:10]:
        name = str(it.get("name") or "").strip()[:60]
        if not name:
            continue
        days = sorted({int(d) for d in (it.get("days") or range(7)) if str(d).isdigit() and int(d) in range(7)})
        when = it.get("when") if it.get("when") in WHEN else "morning"
        try:
            cal, prot, fib = (max(0, min(float(it.get(k) or 0), lim)) for k, lim in
                              (("calories", 2000), ("protein", 200), ("fiber", 100)))
        except (TypeError, ValueError):
            raise ToolError(f"{name}: calories, protein and fiber must be numbers.")
        clean.append({"name": name, "calories": round(cal), "protein": round(prot, 1), "fiber": round(fib, 1),
                      "days": days or list(range(7)), "when": when})
    prefs = get_prefs(user_id)
    prefs["routine"] = clean
    db.set_plan_prefs(user_id, prefs)
    return clean


def _routine_ref(item):
    return "routine:" + re.sub(r"[^a-z0-9]+", "-", item["name"].lower()).strip("-")


def _routine_item(user_id, name):
    for it in get_prefs(user_id)["routine"]:
        if it["name"].lower() == (name or "").strip().lower():
            return it
    raise ToolError(f"{name!r} isn't in your routine.")


def _slot_ref(meal):
    return f"slot:{meal}"


def log_routine(user_id, name, day=None, for_meal=None):
    """Log a routine item (it's then ticked on the day plan). for_meal: it was had as that meal
    (e.g. chai for breakfast), so that meal is done too and the rest of the day re-balances."""
    it = _routine_item(user_id, name)
    day = day or get_user_today(user_id)
    if for_meal is not None and for_meal not in MEALS:
        raise ToolError("Unknown meal.")
    ref = _routine_ref(it)
    for e in db.get_food_log(day, user_id):
        refs = [x for x in (e.get("meal_ref") or "").split("|") if x]
        if ref in refs:              # already logged: just link it to the meal
            if for_meal and _slot_ref(for_meal) not in refs:
                db.set_meal_ref(user_id, e["id"], "|".join(refs + [_slot_ref(for_meal)]))
            return get_day(user_id, day)
    if for_meal:
        ref += "|" + _slot_ref(for_meal)
    db.add_food_log_entry(day, user_id, it["name"], it["calories"], it["protein"], it["fiber"], source="routine",
                          meal_ref=ref)
    return get_day(user_id, day)


def unlog_meal(user_id, day, meal):
    """Undo a meal on the day plan. A planned portion logged from the plan is deleted; food that was
    logged as this meal (chai for breakfast) stays in the food log, just no longer counted as the meal."""
    if meal not in MEALS:
        raise ToolError("Unknown meal.")
    changed = False
    for e in db.get_food_log(day, user_id):
        refs = [x for x in (e.get("meal_ref") or "").split("|") if x]
        mine = [x for x in refs if x == _slot_ref(meal) or (x.startswith("recipe:") and x.endswith(":" + meal))]
        if not mine:
            continue
        rest = [x for x in refs if x not in mine]
        if any(x.startswith("recipe:") for x in mine) and not rest:
            db.delete_food_log_entry(user_id, e["id"])
        else:
            db.set_meal_ref(user_id, e["id"], "|".join(rest))
        changed = True
    if not changed:
        raise ToolError(f"Nothing is logged for {meal}.")
    return get_day(user_id, day)


def skip_routine(user_id, name, day=None, skip=True):
    """Not having a routine item on a day (e.g. no gym, so no shake): its calories go back to the meals."""
    it = _routine_item(user_id, name)
    day = day or get_user_today(user_id)
    prefs = get_prefs(user_id)
    keep = {d: v for d, v in (prefs.get("skips") or {}).items() if d >= str(date.fromisoformat(day) - timedelta(days=14))}
    names = set(keep.get(day, []))
    (names.add if skip else names.discard)(it["name"])
    keep[day] = sorted(names)
    prefs["skips"] = {d: v for d, v in keep.items() if v}
    db.set_plan_prefs(user_id, prefs)
    return get_day(user_id, day)


def _household(user_id):
    return db.get_fridge_id(user_id)


def _week_dates(week_start):
    s = date.fromisoformat(week_start)
    return [str(s + timedelta(days=i)) for i in range(7)]


# ── Building the plan from Claude's choices ─────

_WEIGHT = re.compile(r"(\d+(?:\.\d+)?)\s*(kg|g|lbs?|oz)\b", re.I)
_TO_G = {"kg": 1000, "g": 1, "lb": 453.6, "lbs": 453.6, "oz": 28.35}


_NOT_KEY = {"organic", "fresh", "boneless", "skinless", "kirkland", "signature", "large", "small", "medium", "whole",
            "raw", "baby", "pack", "bag", "of", "and", "the", "lb", "lbs", "oz", "g", "kg"}


def _words(name):
    """Key words of an item name, singular, in order: 'Organic Boneless Skinless Chicken Thighs' -> [chicken, thigh]."""
    out = []
    for w in re.findall(r"[a-z]+", re.sub(r"\([^)]*\)", " ", (name or "").lower())):
        if w.endswith("ies") and len(w) > 4:
            w = w[:-3] + "y"
        elif w.endswith("oes") and len(w) > 4:
            w = w[:-2]
        elif w.endswith("s") and not w.endswith("ss") and len(w) > 3:
            w = w[:-1]
        if w not in _NOT_KEY and w not in out:
            out.append(w)
    return out


def same_item(grocery_name, fridge_name):
    """True if a fridge item is the grocery item: every key word of the grocery name is in it, and the
    fridge item's main word (its last, e.g. "bread" in "Honey Wheat Bread") is in the grocery name."""
    g, f = _words(grocery_name), _words(fridge_name)
    return bool(g) and bool(f) and set(g) <= set(f) and f[-1] in g


def tick_from_fridge(user_id, items):
    """Tick grocery items (this week's and next week's lists) that these new fridge items cover.
    Never unticks; an item whose fridge weight is known and short of what's needed stays on.
    Returns the names ticked."""
    hh = _household(user_id)
    this_week = week_start_of(get_user_today(user_id))
    ticked = []
    for ws in (this_week, str(date.fromisoformat(this_week) + timedelta(days=7))):
        stored = db.get_meal_plan(hh, ws)
        if not stored or not stored.get("grocery"):
            continue
        changed = False
        for g in stored["grocery"]:
            if g["checked"]:
                continue
            hits = [i for i in items if same_item(g["name"], i.get("name"))]
            if not hits:
                continue
            grams = [fridge_grams(i.get("quantity")) for i in hits]
            if g.get("grams") and all(x is not None for x in grams) and sum(grams) < g["grams"] * 0.9:
                continue
            g["checked"] = changed = True
            ticked.append(g["name"])
        if changed:
            db.set_grocery(hh, ws, stored["grocery"])
    return sorted(set(ticked))


def fridge_grams(quantity):
    """Grams in a fridge item's quantity text ("~4 lb (1.8 kg)" -> 1800), or None if it gives no weight.
    Prefers the metric figure; a leading "2 x" multiplies."""
    found = _WEIGHT.findall(quantity or "")
    if not found:
        return None
    metric = [(n, u) for n, u in found if u.lower() in ("kg", "g")]
    n, u = (metric or found)[0]
    mult = re.match(r"\s*~?\s*(\d+)\s*x\s", quantity or "", re.I)
    return round(float(n) * _TO_G[u.lower()] * (int(mult.group(1)) if mult else 1))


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
    fridge = {f["name"]: fridge_grams(f.get("quantity")) for f in db.get_fridge_items(db.get_fridge_id(user_id))}
    ticked = {g["name"].strip().lower(): g["checked"] for g in (previous or [])}
    out = []
    for key, it in items.items():
        grams = int(math.ceil(it["grams"] / 10) * 10) if it["grams"] else 0
        have = [g for f, g in fridge.items() if same_item(it["name"], f)]
        row = {"name": it["name"], "grams": grams, "aisle": it["aisle"], "recipes": it["recipes"],
               "amount": ", ".join(it["amounts"][:2])}
        in_fridge = bool(have)
        if have and grams and all(g is not None for g in have):
            row["have_grams"] = sum(have)                 # known amount: only enough of it counts as had
            in_fridge = row["have_grams"] >= grams * 0.9
        row["checked"] = bool(ticked.get(key)) or in_fridge    # a tick stays; anything in the fridge is ticked
        out.append(row)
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


def _batch_ids(plan, lib):
    """Dishes made ahead on the cook day: the plan's list, else those tagged bake/batch/sheet-pan."""
    if plan.get("batch") is not None:
        return set(plan["batch"])
    return {rid for rid, r in lib.items() if recipes.is_batch(r)}


def _fresh_minutes(slots, lib, batch):
    """Minutes of fresh cooking for a day's slots (each dish counted once)."""
    ids = {sl["recipe_id"] for sl in slots.values() if sl and sl.get("recipe_id") in lib}
    return sum(lib[i].get("cook_minutes") or 0 for i in ids if i not in batch)


def _recompute(plan, lib):
    """How much of each dish to make, which are batch-cooked, and fresh cooking minutes per day."""
    batch = _batch_ids(plan, lib)
    used = {}
    for slots in plan["meals"].values():
        for slot in slots.values():
            if slot and slot.get("recipe_id") in lib:
                used[slot["recipe_id"]] = used.get(slot["recipe_id"], 0) + sum(
                    p["fraction"] for p in slot.get("portions", {}).values())
    plan["recipes"] = [{"id": rid, "title": lib[rid]["title"], "scale": round(f, 2),
                        "servings_to_make": round(f * lib[rid]["servings"], 1), "batch": rid in batch,
                        "cook_minutes": lib[rid].get("cook_minutes") or 0} for rid, f in used.items()]
    bake = plan.get("bake_day", 6)
    plan["cook_minutes"] = {ds: (0 if date.fromisoformat(ds).weekday() == bake else _fresh_minutes(slots, lib, batch))
                            for ds, slots in plan["meals"].items()}


def assemble(user_id, dates, choice, prefs):
    """Turn Claude's slot choices for `dates` into stored plans with portions, scales and groceries.
    The days are merged into the week plan(s) they fall in; other days keep what they had. A
    week start string plans that whole week."""
    if isinstance(dates, str):
        dates = _week_dates(week_start_of(dates))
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
    batch = [refs.get(str(b)) if str(b) in refs else (int(b) if str(b).isdigit() else None)
             for b in (choice.get("batch") or [])]
    batch = [b for b in batch if b in lib]
    prep = [{"title": str(p.get("title") or "")[:120], "detail": str(p.get("detail") or "")[:600],
             "minutes": int(p.get("minutes") or 0) if str(p.get("minutes") or "0").isdigit() else 0}
            for p in (choice.get("prep") or []) if isinstance(p, dict) and p.get("title")][:30]
    weeks = []
    for ds in dates:
        if week_start_of(ds) not in weeks:
            weeks.append(week_start_of(ds))
    cache = {}
    for n, ws in enumerate(weeks):
        stored = _stored(user_id, ws, create=True)
        plan = stored["plan"]
        plan["members"] = [{"user_id": m["google_id"], "name": (m.get("name") or "").split(" ")[0]} for m in members]
        plan["bake_day"] = prefs["bake_day"]
        for ds in [d for d in dates if week_start_of(d) == ws]:
            day_choice = (choice.get("meals") or {}).get(DAY_NAMES[date.fromisoformat(ds).weekday()]) or {}
            plan["meals"][ds] = {}
            for meal in prefs["meals"]:
                pick = day_choice.get(meal)
                rid = refs.get(str(pick)) if str(pick) in refs else (int(pick) if str(pick).isdigit() else None)
                plan["meals"][ds][meal] = ({"recipe_id": rid, "title": lib[rid]["title"],
                                            "portions": _portions(members, lib[rid], meal, ds, cache)}
                                           if rid in lib else None)   # eating out, or nothing suitable
        if choice.get("batch") is not None:
            plan["batch"] = sorted(set(plan.get("batch") or []) | set(batch))
        notes = str(choice.get("notes") or "")[:1000]
        if n == 0:
            plan["notes"], week_prep = notes, prep
        else:
            week_prep = stored["prep"]
        _recompute(plan, lib)
        over = [f"{DAY_NAMES[date.fromisoformat(ds).weekday()].title()} ({mins} min)"
                for ds, mins in plan["cook_minutes"].items() if mins > COOK_CAP and ds in dates]
        if over and n == 0:
            plan["notes"] = (plan["notes"] + f" Over the {COOK_CAP}-minute cooking limit: {', '.join(over)}. "
                             "Swap a fresh dish for a batch one on those days.").strip()
        grocery = build_grocery(user_id, plan, stored["grocery"])
        db.save_meal_plan(hh, ws, plan, grocery, week_prep)
    return get_plan(user_id, weeks[0])


def clear_plan(user_id, start=None, days=None):
    """Empty the plan's meals on the chosen days (default: today). Logged food stays logged.
    A week left with no meals at all is removed, so the plan form shows again."""
    hh = _household(user_id)
    dates = plan_dates(user_id, start, days or 1)
    for ws in sorted({week_start_of(d) for d in dates}):
        stored = db.get_meal_plan(hh, ws)
        if not stored:
            continue
        plan = stored["plan"]
        for ds in dates:
            if ds in plan["meals"]:
                plan["meals"][ds] = {m: None for m in plan["meals"][ds]}
        if not any(sl for slots in plan["meals"].values() for sl in slots.values()):
            db.delete_meal_plan(hh, ws)
            continue
        lib = {r["id"]: r for r in db.list_recipes(hh)}
        _recompute(plan, lib)
        db.save_meal_plan(hh, ws, plan, build_grocery(user_id, plan, stored["grocery"]), stored["prep"])
    return get_plan(user_id, dates[0])


def planning_context(user_id, dates, notes=""):
    """What Claude needs to choose the days: library, people, budgets, events, preferences.
    dates: the days to plan (a week start string means that whole week)."""
    if isinstance(dates, str):
        dates = _week_dates(week_start_of(dates))
    hh = _household(user_id)
    prefs = get_prefs(user_id)
    members = db.get_household_members(user_id)
    bake_in = any(date.fromisoformat(d).weekday() == prefs["bake_day"] for d in dates)
    lines = [f"DAYS TO PLAN: {len(dates)} day{'s' if len(dates) > 1 else ''}, {dates[0]} to {dates[-1]}",
             f"MEALS TO PLAN EACH DAY: {', '.join(prefs['meals'])} (the household eats them together)",
             f"COOK/BAKE DAY: {DAY_NAMES[prefs['bake_day']].title()}"
             + ("" if bake_in else " (not one of these days: no batch bake, cook each day within the limit)"),
             f"FOOD PREFERENCES: {prefs['foods'] or 'not given'}"]
    if notes:
        lines.append(f"THIS WEEK'S REQUEST: {notes[:500]}")
    lines.append("PEOPLE (portions are sized per person by the app; you only choose dishes):")
    events = {}
    for m in members:
        uid = m["google_id"]
        budget = recipes.day_budget(uid, max(dates[0], get_user_today(uid)))
        lines.append(f"- {(m.get('name') or 'member').split(' ')[0]}: ~{budget} cal/day, protein target "
                     f"{m.get('protein_target', 0)} g")
        for ds, ev in energy.events_for(uid, dates[0], dates[-1]).items():
            events.setdefault(ds, set()).add(ev["label"])
    lines.append("DAYS (plan only these; use \"\" for every slot of the other weekdays):")
    for ds in dates:
        ev = f" (planned: {', '.join(sorted(events[ds]))})" if ds in events else ""
        lines.append(f"- {DAY_NAMES[date.fromisoformat(ds).weekday()]} {ds}{ev}")
    routine = [it["name"] for it in prefs["routine"]]
    if routine:
        lines.append(f"ALSO EATEN MOST DAYS, NOT FOR YOU TO PLAN: {', '.join(routine)}")
    fridge = db.get_fridge_items(db.get_fridge_id(user_id))
    if fridge:
        lines.append("IN THE FRIDGE (already bought; plan around these, amounts are estimates where marked ~):")
        # Items with no weight (a pack count, or nothing) are assumed to be enough for the week.
        lines += [f"- {f['name']}" + (f": {f['quantity']}" if fridge_grams(f.get("quantity")) else ": enough for the week")
                  + (f" [{f['category']}]" if f.get("category") not in (None, "", "other") else "") for f in fridge]
    lib = [r for r in db.list_recipes(hh) if not r.get("estimated")]
    lines.append(f"RECIPE LIBRARY ({len(lib)}): recipes tagged breakfast also work as a snack (the app sizes the portion).")
    for r in lib:
        ps = recipes.per_serving(r)
        ings = ", ".join(i["name"] for i in r["ingredients"][:12])
        mins = f"{r.get('cook_minutes')} min" if r.get("cook_minutes") else "time unknown"
        lines.append(f"- id {r['id']}: {r['title']} [{', '.join(r['tags'])}] {mins}, serves {r['servings']:g}, per serving "
                     f"{ps['calories']} cal / {ps['protein']} g protein / {ps['fiber']} g fiber. Ingredients: {ings}")
    return "\n".join(lines)


MAX_PLAN_DAYS = 7


def plan_dates(user_id, start=None, days=None, week_start=None):
    """The days to plan: `days` (1-7) from `start` (default today), or, with neither, the whole
    week containing week_start."""
    if start is None and days is None:
        return _week_dates(week_start_of(week_start or get_user_today(user_id)))
    try:
        d0 = date.fromisoformat(start or get_user_today(user_id))
    except ValueError:
        raise ToolError("start must be a date, YYYY-MM-DD.")
    n = max(1, min(int(days or 1), MAX_PLAN_DAYS))
    return [str(d0 + timedelta(days=i)) for i in range(n)]


async def generate(user_id, week_start=None, notes="", start=None, days=None):
    """Plan the chosen days (any 1-7 in a row) and merge them into the stored week plans."""
    import meal_engine
    dates = plan_dates(user_id, start, days, week_start)
    context = planning_context(user_id, dates, notes)
    lib_size = len([r for r in db.list_recipes(_household(user_id)) if not r.get("estimated")])
    choice = await meal_engine.generate_week_plan(context, lib_size)
    if not isinstance(choice, dict) or not choice.get("meals"):
        raise ToolError("Couldn't make a plan this time. Try again.")
    return assemble(user_id, dates, choice, get_prefs(user_id))


# Plan generation takes a minute or more (longer than a proxied request may stay open),
# so it runs in the background and the page polls.
PLAN_JOBS = {}


def start_generate(user_id, week_start=None, notes="", start=None, days=None):
    """Start making a plan. Returns the job to poll with plan_job()."""
    import asyncio
    import secrets
    for jid, j in PLAN_JOBS.items():       # one at a time per user: a second tap joins the first
        if j["user_id"] == user_id and j["status"] == "running":
            return plan_job(user_id, jid)
    job_id = secrets.token_urlsafe(8)
    PLAN_JOBS[job_id] = {"user_id": user_id, "status": "running", "plan": None, "error": None}
    asyncio.get_running_loop().create_task(_run_generate(job_id, week_start, notes, start, days))
    return plan_job(user_id, job_id)


async def _run_generate(job_id, week_start, notes, start=None, days=None):
    job = PLAN_JOBS[job_id]
    try:
        job["plan"] = await generate(job["user_id"], week_start, notes, start, days)
        job["status"] = "done"
    except ToolError as e:
        job["status"], job["error"] = "error", str(e)
    except Exception as e:
        logger.exception(f"Meal plan failed for {job['user_id']}: {e}")
        job["status"], job["error"] = "error", "Couldn't make a plan this time. Try again."


def plan_job(user_id, job_id):
    job = PLAN_JOBS.get(job_id)
    if not job or job["user_id"] != user_id:
        raise ToolError("No plan job with that id.")
    return {"job": job_id, "status": job["status"], "plan": job["plan"], "error": job["error"]}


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
        out["cook_minutes"] = (stored["plan"].get("cook_minutes") or {}).get(ds, 0)
        days.append(out)
    return {"week_start": week_start, "plan": {"days": days, "recipes": stored["plan"]["recipes"],
                                               "cook_cap": COOK_CAP,
                                               "notes": stored["plan"].get("notes", ""),
                                               "members": stored["plan"].get("members", []),
                                               "bake_day": stored["plan"].get("bake_day", 6)},
            "grocery": stored["grocery"], "prep": stored["prep"], "prefs": get_prefs(user_id)}


def _stored(user_id, week_start, create=False):
    week_start = week_start_of(week_start)
    stored = db.get_meal_plan(_household(user_id), week_start)
    if not stored and create:
        prefs = get_prefs(user_id)
        members = db.get_household_members(user_id)
        plan = {"meals": {ds: {m: None for m in prefs["meals"]} for ds in _week_dates(week_start)}, "batch": None,
                "notes": "", "bake_day": prefs["bake_day"], "recipes": [], "cook_minutes": {},
                "members": [{"user_id": m["google_id"], "name": (m.get("name") or "").split(" ")[0]} for m in members]}
        db.save_meal_plan(_household(user_id), week_start, plan, [], [])
        stored = db.get_meal_plan(_household(user_id), week_start)
    if not stored:
        raise ToolError("No meal plan for that week yet.")
    return stored


def set_slot(user_id, day, meal, recipe_id=None):
    """Change one meal in the plan (None = eating out / skip). Rebuilds the grocery list."""
    hh = _household(user_id)
    week_start = week_start_of(day)
    stored = _stored(user_id, week_start, create=True)
    if day not in stored["plan"]["meals"] or meal not in MEALS:
        raise ToolError("Unknown day or meal.")
    if recipe_id is None:
        stored["plan"]["meals"][day][meal] = None
    else:
        r = db.get_recipe(hh, int(recipe_id))
        if not r:
            raise ToolError(f"No recipe with id {recipe_id}.")
        members = db.get_household_members(user_id)
        # picked: chosen by someone, not just suggested by the week plan (Today shows those empty).
        stored["plan"]["meals"][day][meal] = {"recipe_id": r["id"], "title": r["title"], "picked": True,
                                              "portions": _portions(members, r, meal, day)}
    _recompute(stored["plan"], {r["id"]: r for r in db.list_recipes(hh)})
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
    d = get_day(user_id, day)
    slot = next((x for x in d["items"] if x["kind"] == "meal" and x["meal"] == meal), None)
    dish = slot and (slot.get("recipe") or slot.get("suggestion"))    # logging a suggestion takes it
    if not dish:
        raise ToolError("Nothing planned for that meal.")
    slot = {"recipe_id": dish["id"], "my_portion": slot["portion"]}
    p = slot["my_portion"]
    if p.get("grams"):
        return recipes.log_recipe_portion(user_id, slot["recipe_id"], grams=p["grams"], date=day, meal=meal)
    return recipes.log_recipe_portion(user_id, slot["recipe_id"], servings=max(0.1, p["servings"]), date=day, meal=meal)


# ── The day plan (Today screen) ─────────────────

def get_day(user_id, day=None):
    """One person's day: routine items and planned meals in order, what's logged, and portions.

    A dish the week plan chose is only a "suggestion" until someone picks it (set_slot) or logs
    it; until then the meal shows empty with the suggestion offered first.

    Portions of meals not yet eaten share what's left of the day's budget after everything
    logged and the routine items still to come, so an extra snack or a shake makes the rest
    of the day's portions smaller (within 50%-140% of normal)."""
    day = day or get_user_today(user_id)
    hh = _household(user_id)
    prefs = get_prefs(user_id)
    lib = {r["id"]: r for r in db.list_recipes(hh)}
    stored = db.get_meal_plan(hh, week_start_of(day))
    plan = stored["plan"] if stored else None
    slots = dict((plan or {}).get("meals", {}).get(day) or {})
    for m in prefs["meals"]:
        slots.setdefault(m, None)
    wd = date.fromisoformat(day).weekday()
    refs = db.get_meal_refs(user_id, day)
    totals = db.get_food_log_totals(day, user_id)
    budget = recipes.day_budget(user_id, day)
    skipped = set((prefs.get("skips") or {}).get(day, []))

    routine = []
    for it in prefs["routine"]:
        if wd not in it["days"]:
            continue
        routine.append({"kind": "routine", "key": _routine_ref(it), "when": it["when"], "label": WHEN_LABEL[it["when"]],
                        "name": it["name"], "calories": it["calories"], "protein": it["protein"], "fiber": it["fiber"],
                        "logged": _routine_ref(it) in refs, "skipped": it["name"] in skipped})
    routine_planned = sum(r["calories"] for r in routine if not r["skipped"])
    routine_to_come = sum(r["calories"] for r in routine if not r["skipped"] and not r["logged"])

    def meal_logged(m):
        return _slot_ref(m) in refs or any(x.startswith("recipe:") and x.endswith(":" + m) for x in refs)

    # What was had in place of a meal ("chai for breakfast"), shown on that meal's section.
    instead = {}
    for e in db.get_food_log(day, user_id):
        for x in (e.get("meal_ref") or "").split("|"):
            if x.startswith("slot:"):
                instead.setdefault(x[5:], []).append({"description": e["description"], "calories": e["calories"]})

    meals = [m for m in MEALS if m in slots]
    share = {m: recipes.MEAL_SHARE[m] for m in meals}
    open_meals = [m for m in meals if not meal_logged(m)]
    base = max(budget - routine_planned, 0)
    left = budget - totals["calories"] - routine_to_come
    normal = {m: base * share[m] / (sum(share.values()) or 1) for m in meals}
    target = {}
    for m in meals:
        t = left * share[m] / (sum(share[x] for x in open_meals) or 1) if m in open_meals else normal[m]
        target[m] = max(0.5 * normal[m], min(t, 1.4 * normal[m]))

    batch = _batch_ids(plan or {"batch": None}, lib)
    bake_day = wd == prefs["bake_day"] if not plan else wd == plan.get("bake_day", 6)
    members = [x for x in db.get_household_members(user_id) if x["google_id"] != user_id]
    items = []
    def chosen(m, sl):
        return bool(sl and (sl.get("picked") or f"recipe:{sl['recipe_id']}:{m}" in refs))
    for m in meals:
        sl = slots.get(m)
        r = lib.get(sl["recipe_id"]) if sl else None
        row = {"kind": "meal", "key": m, "meal": m, "label": m.title(), "logged": meal_logged(m),
               "target": round(target[m]), "recipe": None, "suggestion": None, "portion": None, "others": [],
               "had_instead": instead.get(m, [])}
        if r and not chosen(m, sl):
            row["suggestion"] = {**recipes.summary(r), "batch": r["id"] in batch}
            row["portion"] = recipes.portion_for(r, target[m])
        elif r:
            row["recipe"] = {**recipes.summary(r), "batch": r["id"] in batch}
            row["portion"] = recipes.portion_for(r, target[m])
            row["others"] = [{"name": (x.get("name") or "").split(" ")[0],
                              **recipes.portion_for(r, recipes.meal_target(x["google_id"], m, day))} for x in members]
        items.append(row)
    pos = {k: i for i, k in enumerate(DAY_ORDER)}
    items = sorted(routine + items, key=lambda x: pos[x["when"] if x["kind"] == "routine" else x["meal"]])
    fresh = 0 if bake_day else _fresh_minutes({m: sl for m, sl in slots.items() if chosen(m, sl)}, lib, batch)
    import photos
    photos.attach(hh, items=items)
    return {"date": day, "budget": budget, "eaten": totals, "left": round(budget - totals["calories"]),
            "items": items, "cook_minutes": fresh, "cook_cap": COOK_CAP, "bake_day": bake_day,
            "has_plan": bool(plan and any(slots.values())), "library_size": len(lib),
            "usable_recipes": len([r for r in lib.values() if not r.get("estimated")])}


def suggestion_target(user_id, day, meal=None):
    """Calories for a suggested dish: the day plan's portion for that meal if it's still to come,
    else whatever's left today after the planned meals and routine items still to come.
    Returns (calories, over_budget)."""
    d = get_day(user_id, day)
    slot = next((x for x in d["items"] if x["kind"] == "meal" and x["meal"] == meal), None)
    if slot and not slot["logged"]:
        return slot["target"], False
    to_come = sum(x["target"] for x in d["items"] if x["kind"] == "meal" and not x["logged"] and x is not slot)
    to_come += sum(x["calories"] for x in d["items"] if x["kind"] == "routine" and not x["logged"] and not x["skipped"])
    free = d["left"] - to_come
    return max(free, 100), free < 100


def meal_options(user_id, day, meal, limit=3):
    """Other recipes from the library that suit a meal slot and fit the day's cooking limit."""
    if meal not in MEALS:
        raise ToolError("Unknown meal.")
    d = get_day(user_id, day)
    hh = _household(user_id)
    lib = {r["id"]: r for r in db.list_recipes(hh)}
    stored = db.get_meal_plan(hh, week_start_of(day))
    batch = _batch_ids(stored["plan"] if stored else {"batch": None}, lib)
    slot = next((x for x in d["items"] if x["kind"] == "meal" and x["meal"] == meal), None)
    current = (slot or {}).get("recipe") or (slot or {}).get("suggestion") or {}
    target = (slot or {}).get("target") or recipes.meal_target(user_id, meal, day)
    others = {x["recipe"]["id"]: x["recipe"] for x in d["items"] if x["kind"] == "meal" and x.get("recipe")
              and x["meal"] != meal}
    used = sum(r["cook_minutes"] for rid, r in others.items() if not r["batch"])
    room = None if d["bake_day"] else COOK_CAP - used
    meal_tags = {"breakfast", "lunch", "dinner", "snack"}
    picks = []
    for r in lib.values():
        if r.get("estimated") or r["id"] == current.get("id"):
            continue
        tags = set(r["tags"])
        # Breakfast dishes (chia pots, wraps) double as snacks, for people who don't plan a breakfast.
        fits_meal = meal in tags or not (tags & meal_tags) or (meal == "snack" and tags & {"light", "dessert", "breakfast"})
        if not fits_meal:
            continue
        mins = 0 if r["id"] in batch or recipes.is_batch(r) else (r.get("cook_minutes") or 0)
        if room is not None and mins > room:
            continue
        protein_density = r["protein"] / r["calories"] if r["calories"] else 0
        picks.append(((meal in tags), protein_density, r, mins))
    picks.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return {"options": [{**recipes.summary(r), "minutes_today": mins, "portion": recipes.portion_for(r, target)}
                        for _, _, r, mins in picks[:limit]], "cook_room": room}
