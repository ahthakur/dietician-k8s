"""
Personal Dietician — Meal Engine
Chat-based: parses user intent, logs food, generates recipes on demand.
"""

from __future__ import annotations
from typing import Optional, List

import json
import re
import logging
import httpx

import energy
import usage
from datetime import date, timedelta
from config import (
    ANTHROPIC_API_KEY, WORKOUTS, SOCIAL_DAYS,
    SOCIAL_DRINK_CALORIES, CUISINE_PREFERENCE,
)
from db import (
    get_fridge_items, get_fridge_id, get_food_log_totals, get_recent_dishes,
    log_meal_to_history, was_weekly_protein_used, mark_weekly_protein_used,
    get_user, get_workout, get_latest_workout,
    get_recent_chat, get_drinks_range, is_drink,
)

logger = logging.getLogger("dietician.meal_engine")

API_URL = "https://api.anthropic.com/v1/messages"
MODEL = "claude-sonnet-5-5"


def _as_turns(history, prompt):
    """Earlier chat messages + the new one as alternating user/assistant turns, starting with user."""
    turns = []
    for m in list(history or []) + [{"role": "user", "content": prompt}]:
        role = "assistant" if m.get("role") == "assistant" else "user"
        text = (m.get("content") or "").strip()
        if not text:
            continue
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"] += "\n" + text
        else:
            turns.append({"role": role, "content": text})
    while turns and turns[0]["role"] != "user":
        turns.pop(0)
    return turns


# The model may think before answering, and thinking counts against max_tokens.
THINKING_ROOM = 2000


def _reply_text(data):
    """The reply's text. The model may put a thinking block before the text block."""
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    if not text.strip():
        raise ValueError(f"Claude returned no text (stop_reason: {data.get('stop_reason')})")
    return text


CACHE = {"type": "ephemeral"}     # 5-minute prompt cache: reads cost 0.1x, writes 1.25x


def _history_blocks(history):
    """Earlier chat turns as content blocks, the last one marked as a cache breakpoint so the next
    message re-reads the conversation from the cache instead of paying for it again."""
    turns = []
    for t in _as_turns(history, ""):
        turns.append({"role": t["role"], "content": [{"type": "text", "text": t["content"]}]})
    if turns:
        turns[-1]["content"][-1]["cache_control"] = CACHE
    return turns


def _messages(history, prompt, cache):
    if not cache:
        return _as_turns(history, prompt)
    turns = _history_blocks(history)
    block = {"type": "text", "text": prompt}
    if turns and turns[-1]["role"] == "user":
        turns[-1]["content"].append(block)
    else:
        turns.append({"role": "user", "content": [block]})
    return turns


def _system(system, cache):
    """System prompt as blocks. A list of strings is several blocks, each a cache breakpoint
    (most stable first), so a change to a later block still re-uses the earlier ones."""
    parts = system if isinstance(system, list) else [system]
    blocks = [{"type": "text", "text": p} for p in parts if p]
    if cache:
        for b in blocks[-3:]:          # the API allows 4 breakpoints; one is kept for the history
            b["cache_control"] = CACHE
    return blocks


async def _post(body, purpose, timeout):
    headers = {
        "Content-Type": "application/json",
        "x-api-key": ANTHROPIC_API_KEY,
        "anthropic-version": "2023-06-01",
    }
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(API_URL, json=body, headers=headers)
        if resp.status_code >= 400:
            logger.error("Claude API %s for %s: %s", resp.status_code, purpose, resp.text[:500])
        resp.raise_for_status()
        data = resp.json()
    usage.record(purpose, body["model"], data)
    return data


async def _call_claude(prompt: str, system="", max_tokens: int = 1500, history=None, timeout: float = 60,
                       schema: dict = None, purpose: str = "other", cache: bool = False, effort: str = None) -> str:
    """Reply text. With schema, the API holds the reply to that JSON schema (structured outputs).
    With cache, the system prompt and earlier turns are cached (worth it for prompts sent again
    within 5 minutes: chat, recipe imports, plan retries)."""
    body = {"model": MODEL, "max_tokens": max_tokens + THINKING_ROOM, "messages": _messages(history, prompt, cache)}
    if system:
        body["system"] = _system(system, cache)
    if schema or effort:
        body["output_config"] = {}
    if schema:
        body["output_config"]["format"] = {"type": "json_schema", "schema": schema}
    if effort:
        body["output_config"]["effort"] = effort      # low/medium/high: less thinking costs less
    data = await _post(body, purpose, timeout)
    if schema and data.get("stop_reason") != "end_turn":
        # Cut off (max_tokens) or the schema couldn't be met: the JSON is not usable.
        raise ValueError(f"Claude stopped early (stop_reason: {data.get('stop_reason')})")
    return _reply_text(data)


async def _call_claude_vision(image_b64: str, media_type: str, prompt: str, max_tokens: int = 2000,
                              purpose: str = "photo") -> str:
    body = {
        "model": MODEL, "max_tokens": max_tokens + THINKING_ROOM,
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": image_b64}},
            {"type": "text", "text": prompt},
        ]}],
    }
    data = await _post(body, purpose, 60)
    return _reply_text(data)


def _plan_context(user_id, plan_date):
    """TODAY'S PLAN and RECIPE LIBRARY sections for the chat prompt."""
    import planner
    import recipes
    try:
        d = planner.get_day(user_id, str(plan_date))
    except Exception:
        logger.exception("day plan for chat failed")
        return "", ""
    lines = [f"TODAY'S PLAN ({d['date']}), cooking {d['cook_minutes']}/{d['cook_cap']} min:"]
    for it in d["items"]:
        state = "logged" if it["logged"] else ("skipped" if it.get("skipped") else "to come")
        if it["kind"] == "routine":
            lines.append(f"- ROUTINE {it['label']}: {it['name']} ({it['calories']} cal) [{state}]")
        elif it.get("recipe"):
            p = it["portion"]
            lines.append(f"- {it['label']}: {it['recipe']['title']} (recipe {it['recipe']['id']}), your portion "
                         f"{p['calories']} cal / {p['protein']} g protein [{state}]")
        elif it.get("suggestion"):
            lines.append(f"- {it['label']}: not chosen yet; the week plan suggests {it['suggestion']['title']} "
                         f"(recipe {it['suggestion']['id']}), about {it['target']} cal [{state}]")
        else:
            lines.append(f"- {it['label']}: nothing planned, about {it['target']} cal [{state}]")
    lib = [r for r in db_list_recipes(user_id) if not r.get("estimated")][:120]
    lib_lines = [f"RECIPE LIBRARY ({len(lib)}):"] + [
        f"- {r['id']}: {r['title']} [{', '.join(r['tags'])}] {r.get('cook_minutes') or '?'} min"
        f"{', NO-COOK' if recipes.no_cook(r) else ''}, "
        f"{recipes.per_serving(r)['calories']} cal/serving, {recipes.per_serving(r)['protein']} g protein"
        for r in lib]
    if not lib:
        lib_lines.append("(empty: the user hasn't added recipes yet)")
    return "\n".join(lines), "\n".join(lib_lines)


def db_list_recipes(user_id):
    import db
    return db.list_recipes(db.get_fridge_id(user_id))


def week_context(user_id, plan_date):
    """Plain-text summary of the week for prompts: deficit so far, budgets ahead, events."""
    try:
        w = energy.week_summary(user_id, str(plan_date))
    except Exception:
        logger.exception("week summary failed for chat prompt")
        return ""
    lines = [f"WEEK ({w['week_start']} to {w['week_end']}): goal {w['goal']} cal deficit"
             + (f" + {w['carried']} carried from last week" if w["carried"] else "")
             + f". Banked so far: {w['banked']}. Still needed: {w['still_needed']} over {w['days_left']} days."]
    for x in w["days"]:
        name = date.fromisoformat(x["date"]).strftime("%a")
        if x.get("vacation"):
            lines.append(f"- {name}: vacation")
        elif "budget" in x:
            ev = f", planned: {x['event']['label']} (+{x['event']['calories']})" if x.get("event") else ""
            lines.append(f"- {name}: budget {x['budget']}{ev}")
        elif x.get("untracked"):
            lines.append(f"- {name}: left out of the week (not tracked)")
        else:
            lines.append(f"- {name}: ate {x['eaten'] if x.get('logged') else 'not logged'}, burned {x['burn']}")
    return "\n".join(lines)


def _morning_after(user_id, plan_date):
    y = str(plan_date - timedelta(days=1))
    ev = energy.events_for(user_id, y, y).get(y)
    return bool(get_drinks_range(user_id, y, y)) or bool(ev and is_drink(ev["label"]))


def _day_budget(user_id, plan_date, user):
    """Today's calorie budget from the weekly deficit; falls back to the profile's daily calories."""
    try:
        t = energy.week_summary(user_id, str(plan_date))["today"]
        if t:
            return t["budget"]
    except Exception:
        logger.exception("week budget failed for chat prompt")
    return user["calories_max"]


async def process_chat_message(user_id: str, message: str, plan_date: Optional[date] = None) -> dict:
    """Main chat handler. Determines intent and responds accordingly."""
    if plan_date is None:
        plan_date = date.today()

    user = get_user(user_id)
    if not user:
        return {"type": "chat", "message": "Please log in to use the dietician."}

    totals = get_food_log_totals(str(plan_date), user_id)
    budget = _day_budget(user_id, plan_date, user)
    remaining_cal = budget - totals["calories"]
    remaining_prot = user["protein_target"] - totals["protein"]
    remaining_fiber = user["fiber_target"] - totals["fiber"]

    dow = plan_date.weekday()
    is_social = dow in SOCIAL_DAYS

    # Resolve workout: DB > previous day > config default
    today_str = str(plan_date)
    workout = get_workout(user_id, today_str)
    if not workout:
        prev = get_latest_workout(user_id, today_str)
        if prev:
            workout = prev
        else:
            workout = WORKOUTS.get(dow)

    fridge = get_fridge_items(get_fridge_id(user_id))
    fridge_desc = ", ".join([f"{f['name']}" + (f" ({f['quantity']})" if f.get('quantity') else "") for f in fridge]) if fridge else "empty"

    workout_info = f"Workout today: {workout['label']}" if workout else "Rest day"
    social_info = ""
    morning_after = ("\nYESTERDAY HAD DRINKS: favour water, high protein, high fiber and less salt today. "
                     "There's no real 'cleanse'; a lighter day pays back the week. A 1-3 lb jump on the "
                     "scale today is water, not fat.") if _morning_after(user_id, plan_date) else ""

    plan_text, library_text = _plan_context(user_id, plan_date)

    context = f"""CURRENT CONTEXT (from the app, not written by the user)
TODAY'S CALORIE BUDGET: {budget} cal (from the weekly 3,500 cal deficit goal, includes activity), {user['protein_target']}g protein, {user['fiber_target']}g fiber
CONSUMED SO FAR TODAY: {totals['calories']} cal, {totals['protein']}g protein, {totals['fiber']}g fiber
REMAINING: ~{remaining_cal} cal, ~{remaining_prot}g protein, ~{remaining_fiber}g fiber
{workout_info}{social_info}{morning_after}
{week_context(user_id, plan_date)}
GOAL: lose 1 lb a week (3,500 cal weekly deficit) without giving up normal life. Over budget one day is fine: the
other days of the week make up for it. Today's date: {plan_date.isoformat()} ({plan_date.strftime('%A')}).
{plan_text}
FRIDGE INVENTORY: {fridge_desc}"""

    # The instructions and recipe library change rarely, so they are cached; the numbers above
    # change with every message and go with it, after the cached part.
    instructions = f"""You are a personal dietician assistant for {user['name']}. Each user message comes with
CURRENT CONTEXT from the app (today's budget, what's been eaten, TODAY'S PLAN, the fridge): use the latest one.

You handle these types of messages:

TYPE 1 - FOOD LOGGING: The user describes what they ate.
Examples: "had eggs and toast", "protein shake", "2 rotis with dal", "chicken salad for lunch"
For these, respond with ONLY this JSON (no other text):
{{"type": "log", "description": "short food name, under 50 chars", "calories": 450, "protein": 35, "fiber": 5, "carbs": 40, "fat": 15}}
If it is one of the ROUTINE items in TODAY'S PLAN (e.g. "had my shake"), respond {{"type": "log", "routine": "exact routine item name"}} instead.
If it is a planned meal from TODAY'S PLAN eaten as planned (e.g. "had the lunch"), respond {{"type": "log", "meal": "lunch"}} instead.
If the user says it was (or replaced) one of the meals ("chai for breakfast", "had a wrap instead of lunch",
"skipped dinner and had toast"), add "for_meal": "breakfast" | "lunch" | "snack" | "dinner" to the food or
routine log, e.g. {{"type": "log", "routine": "Chai", "for_meal": "breakfast"}}. That meal is then done and the
rest of the day re-balances. Food with no meal mentioned is logged as a snack, so leave for_meal out then.

TYPE 2 - MEAL IDEAS: The user asks for food suggestions.
Examples: "what should I make for dinner?", "lunch ideas", "need a high protein snack"
For these, respond with ONLY this JSON (no other text):
{{"type": "suggest", "message": "one short sentence", "recipe_ids": [12, 7], "meal": "snack"}}
Pick 1-3 recipe ids from RECIPE LIBRARY; the app shows them as cards with the user's portion sized to what's left
today, so don't state portion sizes yourself. "meal": which meal it's for (breakfast, lunch, snack or dinner); a
time between meals (e.g. 4pm) or "something small" is a snack. Breakfast recipes work as snacks.
- "no cook" / "no cooking": only NO-COOK recipes (mixed, assembled or chilled; no oven, hob or microwave).
- "quick": 15 minutes or less.
Only if the library has nothing suitable, leave recipe_ids empty and give 2-3 short ideas in the message (one
line each, with rough calories), e.g. Greek yoghurt with berries, a protein shake, fruit with cottage cheese.

TYPE 5 - CHANGE THE PLAN: The user wants a different dish for a planned meal ("something lighter for dinner",
"swap lunch for the egg salad", "we're eating out tonight").
Respond {{"type": "swap", "date": "YYYY-MM-DD", "meal": "dinner", "recipe_id": 12, "message": "one short sentence"}}
using a RECIPE LIBRARY id, or "recipe_id": null for eating out / skipping that meal.

TYPE 6 - SHOW A DAY: The user asks for a day's plan ("meal plan for tomorrow", "what's for dinner Friday").
Respond {{"type": "show_day", "date": "YYYY-MM-DD", "message": "one short sentence"}}. The app shows that day's
meal sections. If there's no plan yet, say so and suggest "Plan my week" on the Week tab.

TYPE 4 - PLANNING AN EVENT: The user mentions plans ahead that mean eating or drinking more on a day.
Examples: "drinks on Friday", "we're going out for dinner Saturday", "party tomorrow night"
For these, respond with ONLY this JSON (no other text):
{{"type": "plan_event", "date": "YYYY-MM-DD", "label": "Drinks", "calories": 600, "message": "short reply saying how the rest of the week adjusts"}}
calories is the EXTRA above a normal day: ~450 for 2-3 drinks, ~800 for a night out, ~1000 for a restaurant dinner with drinks.

TYPE 3 - GENERAL CHAT: Questions about nutrition, progress, or anything else.
Examples: "how am I doing today?", "am I getting enough protein?", "what foods are high in fiber?"
For these, respond with ONLY this JSON (no other text):
{{"type": "chat", "message": "your helpful response, under 80 words, no long lists unless asked"}}

RULES:
- For logging, be realistic with portion estimates. A typical home-cooked serving, not restaurant sized.
- Keep the description concise — just the food name and key details, under 50 characters.
- Keep every message short and easy to read on a phone. Never write a whole day's menu as text.
- Weekdays allow at most 60 minutes of cooking in total (the cook/bake day doesn't count).
- Protein shake = 100 cal, 25g protein, 0g fiber, unless the routine says otherwise.
- Always respond with valid JSON only, no markdown fences, no extra text."""

    history = get_recent_chat(user_id, str(plan_date))
    raw = await _call_claude(f"{context}\n\nUSER MESSAGE: {message}", system=[instructions, library_text],
                             history=history, max_tokens=2500, purpose="chat", cache=True)
    return parse_chat_reply(raw)


def parse_chat_reply(raw):
    """The chat reply as a dict. Tolerates text around the JSON and a reply cut off mid-message,
    so the person never sees raw JSON."""
    cleaned = raw.replace("```json", "").replace("```", "").strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            out = json.loads(cleaned[start:end + 1])
            if isinstance(out, dict) and out.get("type"):
                return out
        except json.JSONDecodeError:
            pass
    if start < 0:
        return {"type": "chat", "message": cleaned}
    # Broken JSON: pull out the type and as much of the message as there is.
    kind = re.search(r'"type"\s*:\s*"(\w+)"', cleaned)
    msg = re.search(r'"message"\s*:\s*"((?:[^"\\]|\\.)*)', cleaned, re.S)
    kind = kind.group(1) if kind and kind.group(1) in ("suggest", "chat") else "chat"
    if not msg:
        return {"type": "chat", "message": "Sorry, I lost my train of thought. Please ask again."}
    body = re.sub(r'\\u?[0-9a-fA-F]{0,3}$|\\$', "", msg.group(1))
    try:
        text = json.loads(f'"{body}"')
    except json.JSONDecodeError:
        text = body.replace("\\n", "\n").replace('\\"', '"')
    return {"type": kind, "message": text.strip()}


async def generate_meal_ideas(user_id: str, meal_type: str = "dinner", servings: int = 2, cuisine: str = "", plan_date: Optional[date] = None) -> list:
    if plan_date is None:
        plan_date = date.today()

    user = get_user(user_id)
    if not user:
        return []

    totals = get_food_log_totals(str(plan_date), user_id)
    budget = _day_budget(user_id, plan_date, user)
    remaining_cal = budget - totals["calories"]
    remaining_prot = user["protein_target"] - totals["protein"]
    remaining_fiber = user["fiber_target"] - totals["fiber"]

    fridge = get_fridge_items(get_fridge_id(user_id))
    fridge_desc = ", ".join([f"{f['name']}" + (f" ({f['quantity']})" if f.get('quantity') else "") for f in fridge]) if fridge else "empty"

    cuisine_line = f"CUISINE: {cuisine}" if cuisine and cuisine.lower() != "surprise me" else f"CUISINE: {CUISINE_PREFERENCE} (but variety is welcome)"

    prompt = f"""Generate exactly 3 {meal_type} recipe ideas for {servings} {'person' if servings == 1 else 'people'}.

REMAINING MACROS TODAY: ~{remaining_cal} cal, ~{remaining_prot}g protein, ~{remaining_fiber}g fiber
{cuisine_line}
FRIDGE INVENTORY (strongly prefer these ingredients): {fridge_desc}

Each recipe should be practical (under 30 min), use fridge ingredients when possible, and include clear step-by-step cooking instructions.

Return ONLY valid JSON array, no markdown fences:
[
  {{
    "name": "Recipe Name",
    "cook_time_min": 20,
    "calories": 450,
    "protein": 35,
    "fiber": 8,
    "ingredients": ["400g chicken breast", "1 cup rice", "2 tbsp soy sauce"],
    "fridge_ingredients": ["chicken breast", "rice"],
    "steps": [
      {{"text": "Cut chicken into bite-sized pieces and season with salt and pepper", "timer_seconds": 0}},
      {{"text": "Heat oil in a pan over medium-high heat and cook chicken for 6 minutes until golden", "timer_seconds": 360}},
      {{"text": "Add sauce and simmer for 3 minutes", "timer_seconds": 180}}
    ]
  }}
]

RULES:
- Each step must have "text" (clear instruction) and "timer_seconds" (0 if no wait, otherwise the seconds for that step)
- Only set timer_seconds > 0 for steps that involve waiting (cooking, simmering, boiling, baking, resting, marinating)
- Prep steps like chopping, mixing, seasoning should have timer_seconds: 0
- Keep step text concise but complete
- Scale ingredient quantities for {servings} {'person' if servings == 1 else 'people'}
- "fridge_ingredients" lists which ingredients come from the fridge inventory above (use the fridge item names)
- Macros are per serving (per person)"""

    raw = await _call_claude(prompt, max_tokens=3000, purpose="meal_ideas")
    cleaned = raw.replace("```json", "").replace("```", "").strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        return []


async def generate_custom_recipe(user_id: str, query: str, servings: int = 2) -> list:
    user = get_user(user_id)
    fridge = get_fridge_items(get_fridge_id(user_id)) if user else []
    fridge_desc = ", ".join([f"{f['name']}" + (f" ({f['quantity']})" if f.get('quantity') else "") for f in fridge]) if fridge else "empty"

    prompt = f"""Generate a detailed recipe for: {query}
Scaled for {servings} {'person' if servings == 1 else 'people'}.

FRIDGE INVENTORY (note which ingredients are available): {fridge_desc}

Return ONLY valid JSON array with exactly 1 recipe, no markdown fences:
[
  {{
    "name": "Recipe Name",
    "cook_time_min": 20,
    "calories": 450,
    "protein": 35,
    "fiber": 8,
    "ingredients": ["400g chicken breast", "1 cup rice"],
    "fridge_ingredients": ["chicken breast", "rice"],
    "steps": [
      {{"text": "Step instruction here", "timer_seconds": 0}},
      {{"text": "Cook for 5 minutes", "timer_seconds": 300}}
    ]
  }}
]

RULES:
- Each step must have "text" and "timer_seconds" (0 if no wait, otherwise seconds)
- Only set timer_seconds > 0 for steps involving waiting (cooking, boiling, steeping, simmering)
- Keep step text concise but complete
- Scale quantities for {servings} {'person' if servings == 1 else 'people'}
- "fridge_ingredients" lists which ingredients match the fridge inventory
- Macros are per serving
- If the request is for a drink (tea, chai, coffee, smoothie, etc.), still provide full steps and reasonable macros"""

    raw = await _call_claude(prompt, max_tokens=2000, purpose="custom_recipe")
    cleaned = raw.replace("```json", "").replace("```", "").strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        return []


async def analyze_food_photo(image_b64: str, media_type: str, library=None, note="") -> dict:
    """Analyze a photo of food to estimate calories, protein, and fiber. library: [(id, title)] of
    the household's recipes, so Claude can say which one the plate is ("recipe_id"). note: what
    the person typed with the photo, trusted over the picture for items, amounts and cooking."""
    prompt = """Look at this food photo and estimate the nutritional content.
Identify the dish/items, estimate portion size, and provide calorie, protein, and fiber estimates.
Be realistic about portion sizes.

Return ONLY valid JSON, no markdown fences:
{
  "description": "Short food name, under 50 chars",
  "items": ["item 1 (estimated quantity, e.g. 2 pieces, 1 cup, 200g)", "item 2 (quantity)"],
  "estimated_calories": 450,
  "estimated_protein": 35,
  "estimated_fiber": 5,
  "estimated_carbs": 40,
  "estimated_fat": 18,
  "confidence": "medium",
  "notes": "Any relevant notes about portion sizes assumed"
}

IMPORTANT: In the "items" array, always include the estimated quantity/portion for each item (e.g. "Rice (1.5 cups)", "Chicken curry (200g)", "Naan (2 pieces)"). This helps the user verify your assumptions."""
    if (note or "").strip():
        prompt += ("\n\nThe person who ate it wrote this with the photo. Trust it over the picture for what is on "
                   "the plate, the amounts and how it was cooked (oil, ghee, butter, sugar), use their names for the "
                   "items, and use the photo for anything they didn't say:\n\"\"\"" + note.strip()[:1000] + "\"\"\"")
    if library:
        prompt += ("\n\nThe household cooks these recipes. If the plate is clearly one of them, add "
                   '"recipe_id": its id (a number) to the JSON; otherwise "recipe_id": null.\n'
                   + "\n".join(f"- {rid}: {title}" for rid, title in library[:150]))
    raw = await _call_claude_vision(image_b64, media_type, prompt, purpose="food_photo")
    cleaned = raw.replace("```json", "").replace("```", "").strip()
    return json.loads(cleaned)


async def analyze_fridge_photo(image_b64: str, media_type: str) -> List[dict]:
    """Use Claude Vision to identify food items in a fridge photo with estimated quantities."""
    prompt = """Identify every food item in this fridge/pantry photo.
For each item, estimate the quantity you can see.
Be specific with item names.
Categorize each item as one of: produce, dairy, protein, pantry, frozen, beverages, other.

Return ONLY valid JSON, no markdown fences:
[
  {"name": "eggs", "quantity": "about 8", "category": "protein"},
  {"name": "milk", "quantity": "half gallon", "category": "dairy"},
  {"name": "spinach", "quantity": "1 bag", "category": "produce"}
]"""
    raw = await _call_claude_vision(image_b64, media_type, prompt, purpose="fridge_photo")
    cleaned = raw.replace("```json", "").replace("```", "").strip()
    items = json.loads(cleaned)
    result = []
    for i in items:
        if isinstance(i, dict):
            result.append({
                "name": str(i.get("name", "")).strip(),
                "quantity": str(i.get("quantity", "")).strip(),
                "category": str(i.get("category", "other")).strip(),
            })
        elif isinstance(i, str):
            result.append({"name": i.strip(), "quantity": "", "category": "other"})
    return [r for r in result if r["name"]]


async def analyze_receipt_photo(image_b64: str, media_type: str) -> dict:
    """Analyze a grocery receipt photo to extract purchased items."""
    prompt = """Analyze this grocery store receipt. Extract every food item (skip non-food like paper towels).
Translate abbreviated names to clear names.
Categorize each item as one of: produce, dairy, protein, pantry, frozen, beverages, other.

The quantity is used to plan meals, so give an AMOUNT, not a count of packs:
- Meat, fish and loose produce: a weight, e.g. "2.4 lb (1.1 kg)". If the receipt prints the weight or a
  price per lb, use it. If it only prints a price (common at Costco and other warehouse stores), estimate the
  weight from the price and the store's usual pack size and per-lb price, and start it with "~",
  e.g. "~4 lb (1.8 kg)". A count of 2 packs doubles it.
- Counted produce (bananas, onions, cucumbers): the count and about how much it weighs, e.g. "8 (~1.6 kg)".
- Packaged goods: the pack size, e.g. "1 gal", "2 x 8 oz", "24 oz loaf".
Always include the metric weight or volume in brackets when you give lb or oz.
Return ONLY valid JSON, no markdown fences:
{
  "store": "Store name or unknown",
  "items": [
    {"name": "Organic Boneless Skinless Chicken Thighs", "quantity": "~4 lb (1.8 kg)", "price": "27.99", "category": "protein"}
  ],
  "total": "45.67",
  "date": "2026-04-22"
}"""
    raw = await _call_claude_vision(image_b64, media_type, prompt, max_tokens=4000, purpose="receipt_photo")
    cleaned = raw.replace("```json", "").replace("```", "").strip()
    return json.loads(cleaned)


async def generate_grocery_list(user_id: str, week_start_date: Optional[date] = None) -> dict:
    if week_start_date is None:
        week_start_date = date.today()

    user = get_user(user_id)
    user_name = user["name"] if user else "User"
    cal_target = user["calories_max"] if user else 2000
    protein_target = user["protein_target"] if user else 150

    fridge = get_fridge_items(get_fridge_id(user_id))
    fridge_names = [f["name"] for f in fridge]

    prompt = f"""You are a personal dietician creating a weekly grocery list for {user_name}.
DAILY TARGETS: {cal_target} cal, {protein_target}g protein.
Daily protein shakes. High fiber foods needed (lentils, vegetables, whole grains).
CUISINE PREFERENCE: {CUISINE_PREFERENCE}
CURRENTLY IN FRIDGE: {', '.join(fridge_names) if fridge_names else 'Empty'}
Generate a practical grocery list organized by category with quantities for one person for the week.
Return ONLY valid JSON:
{{
  "categories": [
    {{"name": "Proteins", "items": ["Chicken breast (2 lbs)", "Paneer (400g)"]}},
    {{"name": "Vegetables", "items": ["Spinach (2 bunches)"]}}
  ],
  "notes": "Shopping tips"
}}"""

    raw = await _call_claude(prompt, max_tokens=2000, purpose="grocery")
    cleaned = raw.replace("```json", "").replace("```", "").strip()
    return json.loads(cleaned)


# ── Recipe import ───────────────────────────────

RECIPE_SCHEMA_PROMPT = """Turn the recipe(s) in the input into JSON for a calorie-tracking recipe library. The
input may hold one recipe or several (pasted captions, cookbook pages). Respond with ONLY this JSON (no markdown
fences, no extra text):
{"recipes": [
 {"title": "...", "source": "creator or site name", "servings": 4, "cook_minutes": 45, "amounts_given": true,
  "ingredients": [{"name": "rolled oats", "amount": "45 g", "grams": 45, "aisle": "grains",
                   "calories": 170, "protein": 6, "fiber": 4.5}],
  "steps": ["..."], "tags": ["breakfast", "high-protein"], "notes": "storage, oven temp, swaps"}
]}

Rules:
- Strip emojis from titles and ingredient names.
- cook_minutes: total time from starting to eating, including oven time (a 40-minute bake with 10 minutes of
  chopping is 50). No-cook dishes (shakes, overnight oats, salads from ready ingredients) are their prep time, 0-10.
- amounts_given: true if the input states quantities for the main ingredients; false if you had to guess them
  (still give your best estimate).
- grams: weight of the ingredient as used (convert cups, spoons, pieces and ml to grams).
- calories/protein/fiber: for that ingredient amount, from standard nutrition data (USDA-style). Be accurate;
  these numbers set people's portions. If the recipe states nutrition, make the totals agree with it.
- aisle: one of produce, protein, dairy, grains, bakery, pantry, spices, frozen, other.
- tags: only from breakfast, lunch, dinner, snack, bake, batch, sheet-pan, high-protein, high-fiber, light,
  vegetarian, chicken, fish, goat, egg, dessert, no-cook. Use bake/batch for dishes made in bulk that keep 3-4
  days, and no-cook for dishes made without any heat (overnight oats, chia pots, dips, salads from ready ingredients).
- servings: as stated; otherwise your best estimate.
- Skip anything that isn't a recipe (intros, tips, indexes). A recipe cut off at the end of the input: skip it.
- If there is no recipe in the input, respond {"recipes": [], "error": "short reason"}."""


def _parse_recipe_json(raw):
    cleaned = raw.replace("```json", "").replace("```", "").strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("no JSON in reply")
    return json.loads(cleaned[start:end + 1])


def _drafts(data):
    """List of recipe drafts from a reply, with estimated set when amounts were guessed."""
    items = data.get("recipes") if isinstance(data.get("recipes"), list) else ([data] if data.get("title") else [])
    out = []
    for d in items:
        if isinstance(d, dict) and d.get("title"):
            d["estimated"] = d.get("amounts_given") is False
            out.append(d)
    return out


async def extract_recipes(text: str = "", image_b64: str = "", media_type: str = "") -> dict:
    """Recipe drafts (not saved) from pasted text, page text or a photo: {"recipes": [...], "error": ...}."""
    if image_b64:
        raw = await _call_claude_vision(image_b64, media_type, RECIPE_SCHEMA_PROMPT
                                        + "\n\nThe recipe is in the image (a screenshot, card or cookbook page).",
                                        max_tokens=4000, purpose="recipe_import")
    else:
        raw = await _call_claude(text[:30000], system=RECIPE_SCHEMA_PROMPT, max_tokens=12000, timeout=240,
                                 purpose="recipe_import", cache=True)
    data = _parse_recipe_json(raw)
    return {"recipes": _drafts(data), "error": data.get("error")}


async def extract_recipe(text: str = "", image_b64: str = "", media_type: str = "") -> dict:
    """The first recipe draft, or {"error": ...}."""
    out = await extract_recipes(text, image_b64, media_type)
    return out["recipes"][0] if out["recipes"] else {"error": out.get("error") or "No recipe found."}


# ── Weekly meal plan ────────────────────────────

WEEK_PLAN_PROMPT = """You plan home cooking for the DAYS TO PLAN (one day up to a week) for a household trying to
lose 1 lb a week each without feeling deprived. They cook mostly once a week (the cook/bake day) and eat together. The app sizes each person's
portion from their own calorie budget, so you only choose WHICH dish goes in each meal slot.

Respond with this JSON:
{"meals": {"monday": {"breakfast": "", "lunch": "7", "snack": "", "dinner": "9"}, "tuesday": {...}, ... "sunday": {...}},
 "batch": ["7", "9"],
 "prep": [{"title": "Bake the chicken traybake", "detail": "what to do, oven temp, what can share the oven",
           "minutes": 45}],
 "new_recipes": [],
 "notes": "one or two sentences on the plan"}

Rules:
- Each meal slot is a recipe id as a string ("7"), a new recipe's ref ("new1"), or "" for no dish.
- Plan exactly the meals listed under MEALS TO PLAN for each of the DAYS; use "" for the other meal slots, and
  for every slot of the weekdays that aren't among the DAYS.
- Keep prep details and notes short (one or two sentences each).
- "batch": ids of the dishes made in bulk on the cook day and eaten as leftovers. Every other dish is cooked fresh
  on the day it's eaten and costs its cook_minutes that day.
- COOKING LIMIT: fresh cooking on any day except the cook day must total at most {cap} minutes (each recipe's
  minutes are in the library). Lean on batch dishes and quick recipes (shakes, overnight oats, salads) to fit.
- Use recipe ids from the library. Over a week use 3-6 different dishes and repeat them; for a day or two, fewer.
  Prefer dishes that share ingredients so the grocery list stays short.
- If the cook day isn't one of the DAYS, there's no batch bake: leave "batch" empty, keep each day's cooking within
  the limit (a dish cooked one day can be eaten again the next), and make "prep" the cooking for those days.
- Put bakes and batch dishes on the cook day's prep. Cooked food keeps about 4 days in the fridge: in the prep
  steps, say which portions to freeze for later in the week (Thursday on), or suggest a short midweek top-up.
- IN THE FRIDGE lists what the household already bought, with amounts. Build the week, and the cook day's bake
  above all, around it: choose recipes that use those proteins and fresh produce before they spoil, and enough
  of them to use the amounts bought (1.8 kg of chicken thighs is about two batches of a recipe with 900 g; an item
  marked "enough for the week" has as much as the plan needs). In
  the prep steps, say which fridge items go into which dish and how much. Fish and fresh produce first: they
  keep the shortest. Don't plan around snacks, drinks or condiments in the fridge.
- Respect food preferences. Favour high-protein, high-fiber dishes; on a day after drinks favour light,
  high-protein, high-fiber dishes.
- A meal slot with a planned night out or dinner out: use "" for that slot.
- prep: the cook-day schedule in order (what first, what shares the oven, cooling, dividing and storing), 4-10 steps.
- If the library has fewer than {need} suitable recipes, add new ones to "new_recipes" (same format as below,
  plus "ref": "new1", "new2"...) and use the ref string in "meals". Otherwise leave new_recipes empty.
  New recipe format: {"ref": "new1", "title": "...", "servings": 4,
   "ingredients": [{"name": "...", "amount": "...", "grams": 0, "aisle": "produce|protein|dairy|grains|bakery|pantry|spices|frozen|other",
                    "calories": 0, "protein": 0, "fiber": 0}],
   "steps": ["..."], "tags": ["dinner", "bake", "high-protein"], "cook_minutes": 30}
  Give accurate per-ingredient calories/protein/fiber (standard nutrition data)."""


COOK_CAP_MINUTES = 60


# A recipe id ("12"), a new recipe's ref ("new1"), or "" for no dish. Plain strings: the API allows
# at most 16 fields with more than one type in a schema on this model, and a week has 28 slots.
_SLOT = {"type": "string"}
_MEAL_NAMES = ("breakfast", "lunch", "snack", "dinner")
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _obj(props, required=None):
    return {"type": "object", "properties": props, "required": list(required or props), "additionalProperties": False}


_NUM = {"type": "number"}
WEEK_PLAN_SCHEMA = _obj({
    "meals": _obj({d: _obj({m: _SLOT for m in _MEAL_NAMES}) for d in _DAYS}),
    "batch": {"type": "array", "items": {"type": "string"}},
    "prep": {"type": "array", "items": _obj({"title": {"type": "string"}, "detail": {"type": "string"},
                                              "minutes": {"type": "integer"}})},
    "new_recipes": {"type": "array", "items": _obj({
        "ref": {"type": "string"}, "title": {"type": "string"}, "servings": _NUM,
        "ingredients": {"type": "array", "items": _obj({
            "name": {"type": "string"}, "amount": {"type": "string"}, "grams": _NUM,
            "aisle": {"type": "string", "enum": ["produce", "protein", "dairy", "grains", "bakery", "pantry",
                                                 "spices", "frozen", "other"]},
            "calories": _NUM, "protein": _NUM, "fiber": _NUM})},
        "steps": {"type": "array", "items": {"type": "string"}},
        "tags": {"type": "array", "items": {"type": "string"}},
        "cook_minutes": {"type": "integer"}})},
    "notes": {"type": "string"},
})


async def generate_week_plan(context: str, library_size: int) -> dict:
    need = 4
    prompt = WEEK_PLAN_PROMPT.replace("{need}", str(need)).replace("{cap}", str(COOK_CAP_MINUTES))
    budget = 12000 if library_size < need else 6000
    last = None
    for attempt in range(2):        # one retry: a cut-off or failed reply is rare and usually works the second time
        try:
            raw = await _call_claude(context, system=prompt, max_tokens=budget, timeout=240,
                                     schema=WEEK_PLAN_SCHEMA, purpose="week_plan", cache=True)
            return _parse_recipe_json(raw)
        except (ValueError, json.JSONDecodeError) as e:
            last = e
            logger.warning("Week plan reply unusable (attempt %d): %s", attempt + 1, e)
    raise last


# ── Recipe pictures ─────────────────────────────

DRAW_PROMPT = """Draw a thumbnail illustration of a dish for a recipe card in a food app.

Respond with only the SVG code, starting with <svg and ending with </svg>.
- viewBox="0 0 400 300". Fill the whole canvas with a soft background (solid colour or a gentle gradient)
  that suits the dish.
- Flat, modern vector illustration, like a food-delivery app's menu art: simple shapes, a few shades per
  colour, soft shadows made with low-opacity shapes. Appetising, warm, clean.
- Show the dish as it is served: in the right vessel (bowl, plate, glass jar, tray bake dish, wrap, bagel,
  baked potato...), seen from a 3/4 angle or straight above, centred and large, with its key ingredients
  recognisable (colours and shapes of the main ones listed).
- Use only path, circle, ellipse, rect, polygon, polyline, line, g, linearGradient and radialGradient.
  No text or letters, no <image>, no fonts, no CSS, no scripts, no filters.
- Keep it under 12,000 characters."""


async def draw_recipe(r) -> str:
    """SVG text for a recipe's thumbnail (cleaned by recipes.clean_svg before it's stored)."""
    ings = ", ".join(i.get("name", "") for i in (r.get("ingredients") or [])[:12])
    prompt = f"Dish: {r['title']}\nKey ingredients: {ings}\nTags: {', '.join(r.get('tags') or [])}"
    return await _call_claude(prompt, system=DRAW_PROMPT, max_tokens=5000, timeout=120,
                              purpose="recipe_art", cache=True, effort="low")
