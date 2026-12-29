"""Household recipe library (docs/weekly-deficit-plan.md, phase 3).

Recipes belong to the household (the resolved fridge ID), so a couple sharing a fridge
shares recipes. Macros are summed from the ingredients. Portions are worked out per
person from their own calorie budget: same dish, different amounts. Weighing the
finished dish once (cooked_weight_g) turns a portion into grams on a kitchen scale.

Like the other tool functions, everything takes the caller's user_id first and raises
tools.ToolError for bad input.
"""

import ipaddress
import json
import re
import socket
from datetime import date as _date
from html import unescape
from urllib.parse import urlparse

import db
import energy
from tools import ToolError, _day_summary, _resolve_date, get_user_today

AISLES = ("produce", "protein", "dairy", "grains", "bakery", "pantry", "spices", "frozen", "other")
TAGS = ("breakfast", "lunch", "dinner", "snack", "bake", "batch", "sheet-pan", "high-protein", "high-fiber",
        "light", "vegetarian", "chicken", "fish", "goat", "egg", "dessert", "no-cook")
HEAT = re.compile(r"\b(oven|bake|baked|baking|roast|grill|fry|fried|saut[eé]|simmer|boil|steam|microwave|air[- ]?fry|"
                  r"toast|hob|pan|skillet|stove|heat|cook the|cooked through|preheat)\b", re.I)
# Share of a day's budget for each meal; 10% is left for snacks and drinks.
MEAL_SHARE = {"breakfast": 0.25, "lunch": 0.30, "dinner": 0.35, "snack": 0.10}
MAX_INGREDIENTS = 40


def _f(value, lo, hi, field):
    try:
        n = float(value or 0)
    except (TypeError, ValueError):
        raise ToolError(f"{field} must be a number.")
    if not lo <= n <= hi:
        raise ToolError(f"{field} {n:g} is out of range ({lo}–{hi}).")
    return n


def clean_recipe(draft):
    """Validate a recipe from an import, the website or the connector. Returns the fields to store."""
    if not isinstance(draft, dict):
        raise ToolError("recipe must be an object.")
    title = (draft.get("title") or "").strip()[:120]
    if not title:
        raise ToolError("recipe needs a title.")
    raw_ings = draft.get("ingredients") or []
    if not isinstance(raw_ings, list) or not raw_ings:
        raise ToolError("recipe needs at least one ingredient.")
    if len(raw_ings) > MAX_INGREDIENTS:
        raise ToolError(f"at most {MAX_INGREDIENTS} ingredients.")
    ings = []
    for i in raw_ings:
        if isinstance(i, str):
            i = {"name": i}
        name = (i.get("name") or "").strip()[:80]
        if not name:
            continue
        aisle = (i.get("aisle") or "other").strip().lower()
        ings.append({
            "name": name,
            "amount": (str(i.get("amount") or "")).strip()[:40],
            "grams": round(_f(i.get("grams"), 0, 10000, f"{name} grams")),
            "aisle": aisle if aisle in AISLES else "other",
            "calories": round(_f(i.get("calories"), 0, 10000, f"{name} calories")),
            "protein": round(_f(i.get("protein"), 0, 500, f"{name} protein"), 1),
            "fiber": round(_f(i.get("fiber"), 0, 200, f"{name} fiber"), 1),
        })
    if not ings:
        raise ToolError("recipe needs at least one named ingredient.")
    steps = [str(x).strip()[:600] for x in (draft.get("steps") or []) if str(x).strip()][:40]
    tags = []
    for t in draft.get("tags") or []:
        t = str(t).strip().lower().replace(" ", "-")
        if t in TAGS and t not in tags:
            tags.append(t)
    totals = {k: sum(i[k] for i in ings) for k in ("calories", "protein", "fiber")}
    if not totals["calories"]:
        # No per-ingredient macros (e.g. a hand-typed recipe): accept whole-recipe totals.
        totals = {"calories": _f(draft.get("calories"), 0, 30000, "calories"),
                  "protein": _f(draft.get("protein"), 0, 2000, "protein"),
                  "fiber": _f(draft.get("fiber"), 0, 500, "fiber")}
    if totals["calories"] <= 0:
        raise ToolError("recipe needs calories, per ingredient or in total.")
    return {
        "title": title,
        "source": (draft.get("source") or "").strip()[:300],
        "servings": _f(draft.get("servings") or 4, 1, 50, "servings"),
        "ingredients": ings,
        "steps": steps,
        "tags": tags,
        "calories": round(totals["calories"]),
        "protein": round(totals["protein"], 1),
        "fiber": round(totals["fiber"], 1),
        "cooked_weight_g": _f(draft.get("cooked_weight_g"), 0, 30000, "cooked_weight_g"),
        "notes": (draft.get("notes") or "").strip()[:1000],
        "cook_minutes": round(_f(draft.get("cook_minutes"), 0, 600, "cook_minutes")),
        # Amounts guessed by Claude because the source gave none: not planned until confirmed or fixed.
        "estimated": 1 if draft.get("estimated") else 0,
    }


def _household(user_id):
    return db.get_fridge_id(user_id)


def _get(user_id, recipe_id):
    r = db.get_recipe(_household(user_id), int(recipe_id))
    if not r:
        raise ToolError(f"No recipe with id {recipe_id}.")
    return r


def per_serving(r):
    s = r["servings"] or 1
    return {"calories": round(r["calories"] / s), "protein": round(r["protein"] / s, 1),
            "fiber": round(r["fiber"] / s, 1)}


def day_budget(user_id, day):
    """A person's calorie budget for a day: the live budget for today and later days,
    or (for a past day) burn minus the usual daily share of the deficit."""
    today = get_user_today(user_id)
    if today <= day:
        # Seen from today, so later days include events and what's already eaten this week.
        w = energy.week_summary(user_id, today)
        x = next((x for x in w["days"] if x["date"] == day and "budget" in x), None)
        if x:
            return x["budget"]
    w = energy.week_summary(user_id, day)
    if w["today"]:
        return w["today"]["budget"]
    return (db.get_user(user_id) or {}).get("calories_max", 2000)   # vacation day


def meal_target(user_id, meal, day=None):
    """Calories one person should aim for at a meal, from that day's budget."""
    day = day or get_user_today(user_id)
    return round(day_budget(user_id, day) * MEAL_SHARE.get(meal, MEAL_SHARE["dinner"]))


def portion_for(r, calories):
    """How much of recipe `r` gives `calories`: fraction, servings and (if weighed) grams."""
    fraction = calories / r["calories"] if r["calories"] else 0
    out = {"calories": round(calories), "fraction": round(fraction, 3),
           "servings": round(fraction * (r["servings"] or 1), 2),
           "protein": round(fraction * r["protein"], 1), "fiber": round(fraction * r["fiber"], 1)}
    if r.get("cooked_weight_g"):
        out["grams"] = int(round(fraction * r["cooked_weight_g"] / 5) * 5)
    return out


def household_portions(user_id, r, meal="dinner", day=None):
    """Each household member's portion of recipe `r` for a meal."""
    return [{"user_id": m["google_id"], "name": (m.get("name") or "").split(" ")[0],
             **portion_for(r, meal_target(m["google_id"], meal, day))}
            for m in db.get_household_members(user_id)]


def _public(r, user_id=None, meal=None):
    out = {k: r[k] for k in ("id", "title", "source", "servings", "ingredients", "steps", "tags", "calories",
                             "protein", "fiber", "cooked_weight_g", "notes", "cook_minutes")}
    out["estimated"] = bool(r.get("estimated"))
    out["per_serving"] = per_serving(r)
    if user_id:
        out["portions"] = household_portions(user_id, r, meal or _default_meal(r))
    return out


def _default_meal(r):
    return next((t for t in ("breakfast", "lunch", "dinner", "snack") if t in r["tags"]), "dinner")


# ── Tool functions ──────────────────────────────

def list_recipes(user_id, query=None, tag=None):
    rs = db.list_recipes(_household(user_id))
    q = (query or "").strip().lower()
    if q:
        rs = [r for r in rs if q in r["title"].lower() or any(q in i["name"].lower() for i in r["ingredients"])]
    if tag:
        rs = [r for r in rs if tag in r["tags"]]
    return {"recipes": [summary(r) for r in rs]}


def summary(r):
    return {"id": r["id"], "title": r["title"], "tags": r["tags"], "servings": r["servings"],
            "per_serving": per_serving(r), "weighed": bool(r["cooked_weight_g"]),
            "cook_minutes": r.get("cook_minutes") or 0, "estimated": bool(r.get("estimated")),
            "source": r.get("source") or "", "no_cook": no_cook(r), "batch": is_batch(r),
            "ingredients_text": ", ".join(i.get("name", "") for i in r.get("ingredients") or [])}


def no_cook(r):
    """Made without any heat (assembled, mixed or chilled): tagged no-cook, or no heat words in the steps."""
    if "no-cook" in r["tags"]:
        return True
    text = " ".join(r.get("steps") or []) + " " + r["title"]
    return bool(r.get("steps")) and not HEAT.search(text)


def is_batch(r):
    """Made ahead on the cook day and eaten as leftovers (0 minutes on the day)."""
    return any(t in r["tags"] for t in ("bake", "batch", "sheet-pan"))


def get_recipe(user_id, recipe_id, meal=None):
    return _public(_get(user_id, recipe_id), user_id, meal)


def save_recipe(user_id, recipe):
    fields = clean_recipe(recipe)
    rid = db.add_recipe(_household(user_id), user_id, **fields)
    return get_recipe(user_id, rid)


def update_recipe(user_id, recipe_id, changes):
    current = _get(user_id, recipe_id)
    merged = {**current, **{k: v for k, v in (changes or {}).items() if v is not None}}
    fields = clean_recipe(merged)
    db.update_recipe(_household(user_id), int(recipe_id), **fields)
    return get_recipe(user_id, recipe_id)


def set_cooked_weight(user_id, recipe_id, grams, batches=1):
    """Weight of the finished dish. If the recipe was scaled (e.g. made 2x on prep day),
    pass batches=2: the weight is stored per single recipe."""
    g = _f(grams, 1, 60000, "grams")
    b = _f(batches or 1, 0.25, 10, "batches")
    _get(user_id, recipe_id)
    db.update_recipe(_household(user_id), int(recipe_id), cooked_weight_g=round(g / b))
    return get_recipe(user_id, recipe_id)


def delete_recipe(user_id, recipe_id):
    if not db.delete_recipe(_household(user_id), int(recipe_id)):
        raise ToolError(f"No recipe with id {recipe_id}.")
    return {"deleted": int(recipe_id)}


def log_recipe_portion(user_id, recipe_id, grams=None, servings=None, date=None, source="recipe", meal=None):
    """Log a portion of a recipe by weight (needs the cooked weight) or by servings.
    `meal` marks which planned meal it was (meal_ref recipe:<id>:<meal>)."""
    r = _get(user_id, recipe_id)
    day = _resolve_date(user_id, date)
    if grams:
        if not r["cooked_weight_g"]:
            raise ToolError("Weigh the finished dish first (set_cooked_weight), or log by servings.")
        g = _f(grams, 1, r["cooked_weight_g"] * 10, "grams")
        fraction, label = g / r["cooked_weight_g"], f"{g:g} g"
    elif servings:
        sv = _f(servings, 0.1, r["servings"] * 10, "servings")
        fraction, label = sv / r["servings"], f"{sv:g} serving" + ("" if sv == 1 else "s")
    else:
        raise ToolError("Give grams or servings.")
    db.add_food_log_entry(day, user_id, f"{r['title']} ({label})"[:120], round(fraction * r["calories"]),
                          round(fraction * r["protein"]), round(fraction * r["fiber"]), source=source,
                          meal_ref=f"recipe:{r['id']}" + (f":{meal}" if meal in MEAL_SHARE else ""))
    return {"logged": {"recipe_id": r["id"], "portion": label, "calories": round(fraction * r["calories"])},
            "day": _day_summary(user_id, day)}


# ── Fetching a recipe page ──────────────────────

MAX_PAGE_BYTES = 2_000_000


def _public_host(host):
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise ToolError(f"Couldn't find {host}.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ToolError("That address isn't allowed.")


def fetch_page_text(url, fetch=None):
    """Recipe text from a web page: markdown if the site offers it, schema.org Recipe JSON-LD
    if present, else the visible text.

    Only public http(s) hosts; redirects are followed manually so each hop is checked.
    `fetch(url) -> (status, headers, body_bytes)` is injectable for tests.
    """
    import httpx

    def default_fetch(u):
        with httpx.Client(timeout=10, follow_redirects=False,
                          headers={"User-Agent": "Mozilla/5.0 (recipe import)",
                                   # Some recipe sites serve clean markdown on request (mealfinder.app does).
                                   "Accept": "text/markdown, text/html;q=0.9, */*;q=0.8"}) as c:
            with c.stream("GET", u) as resp:
                body = b""
                for chunk in resp.iter_bytes():
                    body += chunk
                    if len(body) > MAX_PAGE_BYTES:
                        break
                return resp.status_code, resp.headers, body

    fetch = fetch or default_fetch
    for _ in range(4):
        p = urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            raise ToolError("Use an http(s) link.")
        _public_host(p.hostname)
        status, headers, body = fetch(url)
        if status in (301, 302, 303, 307, 308) and headers.get("location"):
            url = str(httpx.URL(url).join(headers["location"]))
            continue
        if status != 200:
            raise ToolError(f"The page answered {status}.")
        break
    else:
        raise ToolError("Too many redirects.")
    html = body.decode("utf-8", errors="replace")
    if "markdown" in (headers.get("content-type") or "").lower() or "text/plain" in (headers.get("content-type") or ""):
        if len(html.strip()) < 200:
            raise ToolError("Couldn't find a recipe on that page. Paste the recipe text or a screenshot instead.")
        return "Page text from " + url + ":\n" + html[:20000]
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        found = _find_recipe_ld(data)
        if found:
            return "schema.org Recipe from " + url + ":\n" + json.dumps(found)[:20000]
    text = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    text = unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) < 200:
        raise ToolError("Couldn't find a recipe on that page. Paste the recipe text or a screenshot instead.")
    return "Page text from " + url + ":\n" + text[:20000]


def _find_recipe_ld(data):
    if isinstance(data, list):
        for x in data:
            r = _find_recipe_ld(x)
            if r:
                return r
    elif isinstance(data, dict):
        t = data.get("@type")
        if t == "Recipe" or (isinstance(t, list) and "Recipe" in t):
            return {k: data.get(k) for k in ("name", "recipeYield", "recipeIngredient", "recipeInstructions",
                                             "nutrition", "author", "totalTime") if data.get(k)}
        if "@graph" in data:
            return _find_recipe_ld(data["@graph"])
    return None


# ── Importing many recipes ──────────────────────

def _existing(user_id):
    """Titles and source links already in the library, to skip duplicates."""
    rs = db.list_recipes(_household(user_id))
    titles = {_norm_title(r["title"]): r for r in rs}
    links = {u: r for r in rs for u in re.findall(r"https?://\S+", r.get("source") or "")}
    return titles, links


def _norm_title(t):
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def _save_draft(user_id, draft, source_url, seen):
    """Save one extracted draft unless it's already in the library. Returns a result row."""
    if source_url and source_url not in (draft.get("source") or ""):
        draft["source"] = ((draft.get("source") or "").strip() + " · " + source_url).strip(" ·")
    key = _norm_title(draft.get("title"))
    if key in seen:
        r = seen[key]
        return {"status": "exists", "title": r["title"], "id": r["id"]}
    try:
        fields = clean_recipe(draft)
    except ToolError as e:
        return {"status": "failed", "title": draft.get("title") or "", "error": str(e)}
    rid = db.add_recipe(_household(user_id), user_id, **fields)
    r = db.get_recipe(_household(user_id), rid)
    seen[key] = r
    return {"status": "estimated" if fields["estimated"] else "saved", "title": r["title"], "id": rid,
            "recipe": summary(r)}


async def import_and_save(user_id, url=None, text=None):
    """Import every recipe in a link or a pasted text straight into the library.
    Returns {"results": [{"status": saved|estimated|exists|failed, "title", "id"?, "error"?}]}."""
    import asyncio
    import meal_engine
    titles, links = _existing(user_id)
    if url:
        url = url.strip()
        if url in links:
            r = links[url]
            return {"results": [{"status": "exists", "title": r["title"], "id": r["id"]}]}
        text = await asyncio.to_thread(fetch_page_text, url)
    if not (text or "").strip():
        raise ToolError("Paste recipe text or a link.")
    out = await meal_engine.extract_recipes(text=text)
    if not out["recipes"]:
        raise ToolError(out.get("error") or "Couldn't find a recipe there.")
    return {"results": [_save_draft(user_id, d, url, titles) for d in out["recipes"]]}


# Cookbook PDFs are read in the background; the page polls the job.
JOBS = {}
PDF_CHUNK_CHARS = 9000
MAX_PDF_PAGES = 400


def _pdf_chunks(pdf_bytes):
    """Page text grouped into chunks; each chunk repeats the previous chunk's last page so a
    recipe split across the boundary is complete in one of them (duplicates are skipped by title)."""
    import io
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        pages = [(p.extract_text() or "") for p in reader.pages[:MAX_PDF_PAGES]]
    except Exception:
        raise ToolError("Couldn't open that PDF.")
    if sum(len(p.strip()) for p in pages) < 200:
        raise ToolError("That PDF has no readable text (it may be scanned images). Use screenshots instead.")
    chunks, cur, size = [], [], 0
    for page in pages:
        if cur and size + len(page) > PDF_CHUNK_CHARS:
            chunks.append("\n\n".join(cur))
            cur, size = [cur[-1]], len(cur[-1])
        cur.append(page)
        size += len(page)
    if cur:
        chunks.append("\n\n".join(cur))
    return chunks


def start_pdf_import(user_id, pdf_bytes, name=""):
    """Start reading a cookbook PDF. Returns the job id to poll with pdf_job()."""
    import asyncio
    import secrets
    chunks = _pdf_chunks(pdf_bytes)
    job_id = secrets.token_urlsafe(8)
    JOBS[job_id] = {"user_id": user_id, "name": name[:100], "total": len(chunks), "done": 0,
                    "results": [], "status": "running"}
    asyncio.get_running_loop().create_task(_run_pdf(job_id, chunks))
    return pdf_job(user_id, job_id)


async def _run_pdf(job_id, chunks):
    import asyncio
    import meal_engine
    job = JOBS[job_id]
    titles, _ = _existing(job["user_id"])
    source = job["name"] or "cookbook PDF"
    sem = asyncio.Semaphore(3)

    async def one(chunk):
        async with sem:
            try:
                out = await meal_engine.extract_recipes(text=chunk)
                for d in out["recipes"]:
                    d["source"] = d.get("source") or source
                    job["results"].append(_save_draft(job["user_id"], d, None, titles))
            except Exception as e:
                job["results"].append({"status": "failed", "title": "", "error": str(e)[:200]})
            job["done"] += 1

    await asyncio.gather(*(one(c) for c in chunks))
    job["status"] = "done"


def pdf_job(user_id, job_id):
    job = JOBS.get(job_id)
    if not job or job["user_id"] != user_id:
        raise ToolError("No recipe import with that id.")
    return {"id": job_id, **{k: job[k] for k in ("name", "total", "done", "status", "results")}}
