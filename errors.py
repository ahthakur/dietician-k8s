"""Plain-language error messages for the person using the app.

friendly(e, doing) logs the failure (with a traceback for our own bugs) and returns an HTTP
status and a sentence that says what went wrong, whether anything was saved, and what to do.
Our own bugs carry a short reference that also appears in the server log, so a report like
"it said ref 3f9a1c" can be found with `journalctl -u dietician | grep 3f9a1c`."""

import json
import logging
import secrets

import httpx

logger = logging.getLogger("dietician")


def friendly(e, doing="that", saved=False):
    """(status, message) for an exception raised while `doing` something, e.g. "logging that"."""
    tail = "" if saved else " Nothing was saved."
    if isinstance(e, httpx.TimeoutException):
        logger.warning(f"Claude timed out while {doing}: {e!r}")
        return 504, f"Claude took too long to reply while {doing}.{tail} Try again."
    if isinstance(e, httpx.HTTPStatusError):
        code, body = e.response.status_code, (e.response.text or "")[:300]
        logger.warning(f"Claude API {code} while {doing}: {body}")
        if code == 429:
            return 503, f"Too many requests to Claude just now.{tail} Wait a minute and try again."
        if code in (500, 502, 503, 529):
            return 503, f"Claude is overloaded right now.{tail} Try again in a minute."
        if code == 400 and "credit" in body.lower():
            return 503, f"The app's Claude account is out of credits.{tail} Top it up in the Claude Console."
        if code in (401, 403):
            return 503, f"The app's Claude API key isn't working.{tail} Check the key on the server."
        ref = secrets.token_hex(3)
        logger.error(f"[ref {ref}] Claude rejected the request ({code}) while {doing}: {body}")
        return 502, f"Claude rejected the request while {doing} (a bug on our side, ref {ref}).{tail}"
    if isinstance(e, httpx.RequestError):
        logger.warning(f"Couldn't reach Claude while {doing}: {e!r}")
        return 503, f"Couldn't reach Claude while {doing}.{tail} Try again in a moment."
    if isinstance(e, json.JSONDecodeError):
        logger.warning(f"Unreadable Claude reply while {doing}: {e}")
        return 502, f"Claude's reply couldn't be read while {doing}.{tail} Try again, or say it a little differently."
    ref = secrets.token_hex(3)
    logger.exception(f"[ref {ref}] Failed while {doing}: {e!r}")
    return 500, f"Something broke on our side while {doing} ({type(e).__name__}, ref {ref}).{tail}"
