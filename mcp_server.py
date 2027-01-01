"""MCP endpoint for the dietician pal (phase 3 of docs/mcp-agent-plan.md).

Exposes the functions in tools.py over Streamable HTTP at /mcp. The caller's
user_id comes only from the verified bearer token (AccessToken.subject), never from
tool arguments.

Auth: mcp_auth.py is the OAuth authorization server (Google sign-in + consent),
plugged in through the SDK's auth_server_provider. The SDK serves the OAuth endpoints
and protected-resource metadata, and answers unauthenticated /mcp requests with
401 + WWW-Authenticate.
"""

import logging
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver.exceptions import ToolError as MCPToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

import mcp_auth
import planner
import recipes
import tools
from config import BASE_URL

logger = logging.getLogger("dietician.mcp")

MCP_PATH = "/mcp"
RESOURCE_URL = mcp_auth.RESOURCE_URL

INSTRUCTIONS = """Dietician tools for one person's food diary, macro targets (calories,
protein, fiber), workouts, weight and shared household fridge. Never guess the user's
numbers: fetch them. Calories, protein and fiber you pass in are your own estimates;
the server stores them as given. Dates are YYYY-MM-DD and default to today in the
user's timezone."""


# ── Auth ─────────────────────────────────────────

def _user_id() -> str:
    tok = get_access_token()
    if not tok or not tok.subject:
        # The auth middleware should make this unreachable.
        raise MCPToolError("Not authenticated.")
    return tok.subject


def _call(fn, *args, **kwargs):
    user_id = _user_id()
    try:
        return fn(user_id, *args, **kwargs)
    except tools.ToolError as e:
        # Rejected input still reaches the client as an HTTP 200, so this log is the only trace.
        logger.warning("MCP tool %s rejected for user %s: %s", fn.__name__, user_id, e)
        raise MCPToolError(str(e)) from e
    except Exception:
        logger.exception("MCP tool %s failed for user %s", fn.__name__, user_id)
        raise


# ── Server ───────────────────────────────────────

_host = urlparse(BASE_URL).netloc

mcp = MCPServer(
    "Dietician",
    instructions=INSTRUCTIONS,
    auth_server_provider=mcp_auth.provider,
    auth=AuthSettings(
        issuer_url=mcp_auth.ISSUER,
        resource_server_url=RESOURCE_URL,
        required_scopes=[mcp_auth.SCOPE],
        validate_token_resource=True,
        client_registration_options=ClientRegistrationOptions(enabled=False, valid_scopes=[mcp_auth.SCOPE]),
        revocation_options=RevocationOptions(enabled=True),
    ),
)

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

DateArg = str | None


class FoodItem(BaseModel):
    description: str = Field(description="What was eaten, e.g. 'masala chai' or 'dal with rice'.")
    portion: str = Field("", description="Free-text portion, e.g. '1 cup', '2 rotis'. Optional.")
    calories: float = Field(ge=0, le=tools.MAX_ITEM_CALORIES, description="Estimated kcal for this portion.")
    protein: float = Field(0, ge=0, le=tools.MAX_ITEM_PROTEIN, description="Grams of protein.")
    fiber: float = Field(0, ge=0, le=tools.MAX_ITEM_FIBER, description="Grams of fiber.")


class FridgeItem(BaseModel):
    name: str = Field(description="Item name, e.g. 'paneer'.")
    quantity: str = Field("", description="Free text, e.g. '200g', '1 bunch'.")
    category: str = Field("other", description="e.g. dairy, produce, protein, grains, condiments, other.")


class RecipeIngredient(BaseModel):
    name: str = Field(description="Ingredient, e.g. 'rolled oats'.")
    amount: str = Field("", description="As written in the recipe, e.g. '1/2 cup'.")
    grams: float = Field(ge=0, le=10000, description="Weight used, in grams (convert cups/spoons/pieces).")
    aisle: str = Field("other", description="produce, protein, dairy, grains, bakery, pantry, spices, frozen or other.")
    calories: float = Field(ge=0, le=10000, description="kcal for this amount (standard nutrition data).")
    protein: float = Field(0, ge=0, le=500, description="Grams of protein for this amount.")
    fiber: float = Field(0, ge=0, le=200, description="Grams of fiber for this amount.")


class RecipeInput(BaseModel):
    title: str
    source: str = Field("", description="Creator or site, plus link if known.")
    servings: float = Field(4, ge=1, le=50)
    ingredients: list[RecipeIngredient]
    steps: list[str] = []
    tags: list[str] = Field([], description="From: " + ", ".join(recipes.TAGS))
    notes: str = ""
    cook_minutes: int = Field(0, ge=0, le=600, description="Total time to make, oven time included.")


# Reading data

@mcp.tool(annotations=READ)
def get_today(date: DateArg = None) -> dict:
    """Get the user's food diary for a day: totals, targets, what's REMAINING, each entry
    with its id, the workout, day type (normal/rest/vacation), weight, and the week.
    The goal is a 3,500 kcal deficit per week (1 lb), counted Monday to Sunday, so the
    calorie target is that day's budget: estimated burn (rest + Apple Health activity,
    discounted for watch overestimation) minus a share of the deficit still needed. A big
    day lowers the budgets of the days after it; a lighter day raises them. `week` shows
    the deficit banked so far and still needed. Call before suggesting food, before
    answering "how am I doing today", and to find entry ids for corrections."""
    return _call(tools.get_today, date)


@mcp.tool(annotations=READ)
def get_progress(days: Literal[7, 14, 30] = 7) -> dict:
    """Get multi-day progress: per-day calories, protein, fiber, deficit vs that day's burn
    (negative = deficit),
    and drinks, plus a summary (averages, total deficit, estimated weight change at
    3500 kcal/lb) and weight trend vs goal. Vacation days are excluded from the summary.
    Use when the user asks how they're doing over time or about weight loss."""
    return _call(tools.get_progress, days)


@mcp.tool(annotations=READ)
def get_fridge() -> dict:
    """List what's in the household fridge (shared with household members). Call before
    suggesting meals or recipes."""
    return _call(tools.get_fridge)


@mcp.tool(annotations=READ)
def search_food_history(query: str) -> dict:
    """Find foods logged before and the calories/protein/fiber used then. Call before
    logging a usual or repeated item ("my usual chai", "same breakfast as always") and
    reuse those numbers for consistency."""
    return _call(tools.search_food_history, query)


# Logging food

@mcp.tool(annotations=WRITE)
def log_food(items: list[FoodItem], date: DateArg = None, source: Literal["text", "photo"] = "text",
             meal: Literal["breakfast", "lunch", "snack", "dinner"] | None = None) -> dict:
    """Log food or drink the user actually had. Use whenever they mention eating or
    drinking something, even casually ("had a coffee"). Do NOT use for foods they are only
    considering. One call per meal: pass every item on the plate. For photos, show your
    estimate and get confirmation first, then log with source="photo". Pass meal when the
    user says it was (or replaced) a meal ("chai for breakfast", "a wrap instead of lunch"):
    the app's day plan then marks that meal done and re-sizes the rest. Returns the
    updated day with remaining macros."""
    return _call(tools.log_food, [i.model_dump() for i in items], date, source, meal)


@mcp.tool(annotations=WRITE)
def update_food(entry_id: int, description: str | None = None, calories: float | None = None,
                protein: float | None = None, fiber: float | None = None) -> dict:
    """Correct a logged entry ("the rice was only half", "that was 2 rotis not 3"). Get
    entry_id from get_today. Pass only the fields that change; for a portion change, pass
    the new scaled calories/protein/fiber. Returns the updated day."""
    return _call(tools.update_food, entry_id, description=description, calories=calories,
                 protein=protein, fiber=fiber)


@mcp.tool(annotations=DESTRUCTIVE)
def delete_food(entry_id: int) -> dict:
    """Remove a logged entry the user didn't eat or logged by mistake. Get entry_id from
    get_today. Returns the updated day."""
    return _call(tools.delete_food, entry_id)


# Body and workouts

@mcp.tool(annotations=WRITE)
def log_workout(label: str, duration_min: int, calories_burned: int, date: DateArg = None) -> dict:
    """Record a workout the user tells you about. Activity normally syncs from Apple
    Health (Active Energy and steps), so use this only for a workout done without a
    watch. Replaces that day's workout. It counts at 70% toward the day's burn, and isn't
    added on top of synced Active Energy, which already includes it."""
    return _call(tools.log_workout, label, duration_min, calories_burned, date)


@mcp.tool(annotations=WRITE)
def log_weight(weight: float, date: DateArg = None) -> dict:
    """Record the user's body weight (in their usual unit, normally lbs) when they mention
    it. Replaces any weight already logged for that day."""
    return _call(tools.log_weight, weight, date)


@mcp.tool(annotations=WRITE)
def set_day_type(type: Literal["normal", "rest", "vacation"], date: DateArg = None) -> dict:
    """Mark a day as a rest day (no workout), vacation (excluded from progress metrics),
    or back to normal. Use when the user says "rest day today", "I'm on vacation", or
    undoes one of those."""
    return _call(tools.set_day_type, date, type)


# Recipes

@mcp.tool(annotations=READ)
def list_recipes(query: str | None = None, tag: str | None = None) -> dict:
    """List the household's saved recipes (shared with household members), with
    per-serving macros. Filter by text (title or ingredient) or a tag such as
    breakfast, dinner, bake, high-protein, light. Call before suggesting meals: prefer
    recipes they already like."""
    return _call(recipes.list_recipes, query, tag)


@mcp.tool(annotations=READ)
def get_recipe(recipe_id: int, meal: Literal["breakfast", "lunch", "dinner", "snack"] | None = None) -> dict:
    """Get a recipe with ingredients, steps, and each household member's portion for a
    meal (calories, servings, and grams if the finished dish was weighed), sized from
    their own calorie budget."""
    return _call(recipes.get_recipe, recipe_id, meal)


@mcp.tool(annotations=WRITE)
def save_recipe(recipe: RecipeInput) -> dict:
    """Save a recipe to the household library, e.g. from a screenshot, caption or video
    description the user shares. Give every ingredient its grams and its own calories,
    protein and fiber; the server totals them. Confirm the title and servings with the
    user if unclear."""
    return _call(recipes.save_recipe, recipe.model_dump())


@mcp.tool(annotations=WRITE)
def set_cooked_weight(recipe_id: int, grams: float, batches: float = 1) -> dict:
    """Record the weight of the whole finished dish (after baking/cooking, without the
    pan). If they made more than one batch (e.g. 2x the recipe), pass batches. Portions
    then come in grams for the kitchen scale."""
    return _call(recipes.set_cooked_weight, recipe_id, grams, batches)


@mcp.tool(annotations=WRITE)
def log_recipe_portion(recipe_id: int, grams: float | None = None, servings: float | None = None,
                       date: DateArg = None) -> dict:
    """Log a portion of a saved recipe: by grams (needs the cooked weight) or by
    servings. Prefer this over log_food when they ate a saved recipe: the macros come
    from its ingredients."""
    return _call(recipes.log_recipe_portion, recipe_id, grams, servings, date)


# Planning the week

@mcp.tool(annotations=READ)
def get_meal_plan(week: DateArg = None) -> dict:
    """Get the household's meal plan for the week containing `week` (default this week):
    each day's breakfast/lunch/dinner with this user's portion (sized to their budget;
    grams if the dish was weighed) and whether it's logged, the batch recipes with how
    much to make, the grocery list and the prep-day schedule. Plans are made in the app."""
    return _call(planner.get_plan, week)


@mcp.tool(annotations=WRITE)
def log_planned_meal(date: str, meal: Literal["breakfast", "lunch", "dinner"]) -> dict:
    """Log this user's planned portion of a meal from the meal plan ("had the planned
    lunch"). Uses grams if the dish was weighed, else servings."""
    return _call(planner.log_planned_meal, date, meal)


@mcp.tool(annotations=WRITE)
def plan_event(label: str, calories: int, date: DateArg = None) -> dict:
    """Set aside extra calories for a day ahead: drinks, dinner out, a party. `calories`
    is the EXTRA above a normal day, e.g. ~450 for 2-3 drinks, ~800 for a night out,
    ~1000 for a restaurant dinner with drinks. The other days left this week get a bit
    less so the weekly deficit still holds. Use when the user mentions plans ("drinks
    Friday", "we're going out Saturday"). Replaces that day's event."""
    return _call(tools.plan_event, label, calories, date)


@mcp.tool(annotations=WRITE)
def cancel_event(date: DateArg = None) -> dict:
    """Cancel the planned event on a day, including the user's usual weekly one (e.g.
    "no drinks this Friday"), which frees those calories for the rest of the week."""
    return _call(tools.cancel_event, date)


# Fridge

@mcp.tool(annotations=WRITE)
def add_fridge_items(items: list[FridgeItem]) -> dict:
    """Add groceries to the shared fridge, e.g. after the user shares a fridge photo,
    a receipt, or says what they bought. Existing items get their quantity updated. Matching items
    on this and next week's grocery list are ticked (returned as grocery_ticked): tell the user."""
    return _call(tools.add_fridge_items, [i.model_dump() for i in items])


@mcp.tool(annotations=DESTRUCTIVE)
def remove_fridge_items(names: list[str]) -> dict:
    """Remove items the household has used up ("we finished the paneer"). Names match
    case-insensitively; unmatched names are reported back."""
    return _call(tools.remove_fridge_items, names)


# ── ASGI app ─────────────────────────────────────

def build_app():
    """Starlette app: /mcp, OAuth endpoints, and both well-known metadata documents."""
    app = mcp.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[_host, "127.0.0.1:*", "localhost:*"],
            allowed_origins=[f"https://{_host}", "https://claude.ai", "http://127.0.0.1:*", "http://localhost:*"],
        ),
    )
    return mcp_auth.token_auth_method_shim(app)
