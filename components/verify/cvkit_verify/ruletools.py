"""Watch rules as tools: write a rule in plain English, or let an AI assistant manage rules over MCP.

One set of tool definitions serves two callers:

* **Plain English in the console** (``POST /api/rules/draft``). The text goes to a language model (OpenRouter)
  together with these tools; the model calls them against a *copy* of the rules, and the console shows the
  result as unsaved edits. Nothing changes until the owner presses Save rules, the same as a hand edit.
* **MCP** (``POST /api/mcp``, JSON-RPC 2.0: ``initialize``, ``tools/list``, ``tools/call``). An assistant such
  as Claude calls the same tools, and ``add_rule`` / ``update_rule`` / ``remove_rule`` save straight away (an
  optimistic update of KV ``cvkit_verify.rules``), so "alert me when a possum is on the back deck after dark"
  in a chat sets up the real rule. Owner only, like every other settings write.

Every change goes through ``alerts.Rule.from_dict``, so a tool call can't save a rule the console couldn't.
"""

from __future__ import annotations

import copy
import json
import logging
import time

import requests

from .alerts import FAMILIES, Rule

log = logging.getLogger("cvkit_verify.ruletools")
API = "https://openrouter.ai/api/v1/chat/completions"
PROTOCOL = "2025-06-18"

_RULE_PROPS = {
    "name": {"type": "string", "description": "Short unique name, e.g. 'possum on the deck at night'"},
    "labels": {"type": "array", "items": {"type": "string", "enum": list(FAMILIES)},
               "description": "Detection families the rule covers. Birds, dogs, cats, possums etc. are 'animal'."},
    "cameras": {"type": "array", "items": {"type": "string"},
                "description": "Camera ids (see list_cameras) or fnmatch patterns; ['*'] for every camera"},
    "hours": {"type": "string", "description": "Local time window HH:MM-HH:MM (may wrap midnight); '' for all day"},
    "min_confidence": {"type": "number", "minimum": 0, "maximum": 1,
                       "description": "Minimum vision-model confidence, usually 0.5-0.7"},
    "cooldown_s": {"type": "number", "minimum": 0, "description": "Seconds before the rule alerts again for the same camera group"},
    "watch_for": {"type": "string", "description": "Optional plain-words description the vision model must see, for "
                  "anything finer than the family: 'a forest raven', 'a possum', 'a delivery van, courier, or someone "
                  "dropping off a parcel'. One short phrase; 'or' for alternatives. It is added to every check on the "
                  "rule's cameras, so keep it short."},
    "rearm_s": {"type": "number", "minimum": 0, "description": "With watch_for: the rule alerts when the thing arrives, "
                "and again only after the camera hasn't seen it for this many seconds (default 1800, so a parked van "
                "alerts once)"},
    "subjects": {"type": "array", "items": {"type": "string"},
                 "description": "Optional: alert only when it is one of these known subjects (see list_subjects)"},
    "unknown_only": {"type": "boolean", "description": "Optional: alert only when it is NOT a known subject "
                     "(a stranger, someone else's dog). Not together with subjects."},
    "unverified": {"type": "boolean", "description": "Also alert when the model couldn't check (default true; "
                   "ignored for rules with watch_for/subjects/unknown_only)"},
    "enabled": {"type": "boolean"},
}

TOOLS = [
    {"name": "list_rules", "description": "The watch rules in force, in order (the first matching rule alerts).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_cameras", "description": "Camera ids with their friendly names and sites.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_subjects", "description": "Known subjects (named people, pets, vehicles) the model can recognise.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "add_rule", "description": "Add a watch rule (appended last unless position is given).",
     "inputSchema": {"type": "object", "required": ["name", "labels"],
                     "properties": {**_RULE_PROPS, "position": {"type": "integer", "minimum": 0}}}},
    {"name": "update_rule", "description": "Change some fields of the rule called name.",
     "inputSchema": {"type": "object", "required": ["name", "changes"],
                     "properties": {"name": {"type": "string"},
                                    "changes": {"type": "object", "properties": _RULE_PROPS}}}},
    {"name": "remove_rule", "description": "Delete the rule called name.",
     "inputSchema": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}},
]
WRITES = {"add_rule", "update_rule", "remove_rule"}


class ToolError(ValueError):
    pass


def _find(rules: list[dict], name: str) -> int:
    for i, r in enumerate(rules):
        if r["name"].lower() == str(name).strip().lower():
            return i
    raise ToolError(f"no rule called {name!r}")


def _valid(d: dict, rules: list[dict], skip: int | None = None) -> dict:
    try:
        r = Rule.from_dict(d).to_dict()
    except (ValueError, TypeError) as ex:
        raise ToolError(str(ex)) from None
    if any(i != skip and x["name"].lower() == r["name"].lower() for i, x in enumerate(rules)):
        raise ToolError(f"a rule called {r['name']!r} already exists")
    return r


def apply(rules: list[dict], name: str, args: dict, ctx: dict | None = None) -> tuple[list[dict], str]:
    """Run one tool on a copy of ``rules``; returns (new rules, a one-line result for the caller)."""
    ctx = ctx or {}
    rules = copy.deepcopy(rules)
    args = args or {}
    if name == "list_rules":
        return rules, json.dumps(rules)
    if name == "list_cameras":
        return rules, json.dumps(ctx.get("cameras", []))
    if name == "list_subjects":
        return rules, json.dumps(ctx.get("subjects", []))
    if name == "add_rule":
        d = {k: v for k, v in args.items() if k != "position"}
        r = _valid(d, rules)
        pos = args.get("position")
        rules.insert(len(rules) if pos is None else max(0, min(int(pos), len(rules))), r)
        return rules, f"added rule {r['name']!r}"
    if name == "update_rule":
        i = _find(rules, args.get("name", ""))
        r = _valid({**rules[i], **(args.get("changes") or {})}, rules, skip=i)
        rules[i] = r
        return rules, f"updated rule {r['name']!r}"
    if name == "remove_rule":
        i = _find(rules, args.get("name", ""))
        gone = rules.pop(i)
        return rules, f"removed rule {gone['name']!r}"
    raise ToolError(f"unknown tool {name!r}")


SYSTEM = """You set up alert rules for a security camera system (cvkit). The user describes what they want alerts for, in
their own words. Change the rules with the tools so they do exactly that, then reply in one or two plain sentences
saying what you changed. Call list_rules first; call list_cameras when the user names a place, and list_subjects
when they name a person or pet.

- Families: person, vehicle, bicycle, animal. Anything finer (a forest raven, a possum, a delivery van, someone in
  hi-vis) goes in watch_for, in plain words, with the family in labels.
- "Tell me when a delivery arrives": labels ["vehicle", "person"], watch_for "a delivery van, courier, or someone
  dropping off a parcel", on the cameras that see the drive or door (all if unsure). Arrival rules keep rearm_s 1800
  unless the user says how long.
- Named people or pets: subjects (exact names from list_subjects). "Strangers", "anyone who isn't staff", "dogs that
  aren't ours": unknown_only = true.
- Times are local; "at night" means about 19:00-06:30 unless the user says otherwise.
- Keep existing rules unless the user asks to change them. Rule order matters: the first rule that matches alerts.
- Regulars that should never alert (my car, the neighbour's car, staff) are known subjects with "don't alert" set,
  done from an event in the console, not a rule: say so if asked.
- If the request is unclear or impossible, change nothing and say what you need to know."""


def draft(key: str, model: str, text: str, rules: list[dict], ctx: dict, max_rounds: int = 6,
          timeout: float = 60, session: requests.Session | None = None) -> dict:
    """Plain English -> proposed rules. Runs the model's tool calls on a copy; never saves anything."""
    tools = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                               "parameters": t["inputSchema"]}} for t in TOOLS]
    msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": text[:2000]}]
    work, changes, cost, t0 = copy.deepcopy(rules), [], 0.0, time.monotonic()
    http = session or requests
    for _ in range(max_rounds):
        r = http.post(API, timeout=timeout, json={"model": model, "messages": msgs, "tools": tools, "temperature": 0,
                                                  "max_tokens": 2000, "usage": {"include": True}},
                      headers={"Authorization": f"Bearer {key}", "X-Title": "cvkit-console rules",
                               "HTTP-Referer": "https://github.com/cvkitio/edge"})
        if r.status_code != 200:
            raise ToolError(f"the model didn't answer (HTTP {r.status_code})")
        j = r.json()
        cost += float((j.get("usage") or {}).get("cost") or 0)
        msg = j["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        if not calls:
            return {"rules": work, "changes": changes, "reply": (msg.get("content") or "").strip(),
                    "cost": round(cost, 6), "seconds": round(time.monotonic() - t0, 1)}
        msgs.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
        for c in calls:
            fn = c.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
                work, out = apply(work, fn.get("name", ""), args, ctx)
                if fn.get("name") in WRITES:
                    changes.append(out)
            except (ToolError, ValueError, TypeError) as ex:
                out = f"error: {ex}"
            msgs.append({"role": "tool", "tool_call_id": c.get("id", ""), "content": out[:8000]})
    raise ToolError("the model kept calling tools without finishing; try a simpler request")


# -- MCP (JSON-RPC 2.0 over HTTP POST) -----------------------------------------------------------------------
def _ok(i, result):
    return {"jsonrpc": "2.0", "id": i, "result": result}


def _err(i, code, msg):
    return {"jsonrpc": "2.0", "id": i, "error": {"code": code, "message": msg}}


async def mcp(body: dict, load, save, ctx: dict) -> dict | None:
    """One MCP request. ``load()`` -> (rules, revision); ``save(rules, revision)`` -> new revision (raises on a
    conflict). Returns the JSON-RPC response, or None for a notification."""
    i, method, params = body.get("id"), body.get("method", ""), body.get("params") or {}
    if method.startswith("notifications/"):
        return None
    if method == "initialize":
        return _ok(i, {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                       "capabilities": {"tools": {"listChanged": False}},
                       "serverInfo": {"name": "cvkit-rules", "version": "1"},
                       "instructions": SYSTEM})
    if method == "ping":
        return _ok(i, {})
    if method == "tools/list":
        return _ok(i, {"tools": TOOLS})
    if method == "tools/call":
        name, args = params.get("name", ""), params.get("arguments") or {}
        for attempt in range(3):   # someone else may save in between: reload and retry
            rules, rev = await load()
            try:
                new, out = apply(rules, name, args, ctx)
            except ToolError as ex:
                return _ok(i, {"content": [{"type": "text", "text": f"error: {ex}"}], "isError": True})
            if name not in WRITES:
                return _ok(i, {"content": [{"type": "text", "text": out}]})
            try:
                await save(new, rev)
            except LookupError:
                continue
            log.info("mcp %s: %s", name, out)
            return _ok(i, {"content": [{"type": "text", "text": out + " (saved; cvkit-verify applies it within a minute)"}]})
        return _ok(i, {"content": [{"type": "text", "text": "error: the rules kept changing; try again"}], "isError": True})
    return _err(i, -32601, f"unknown method {method!r}")
