#!/usr/bin/env python3
"""
Groq tool-calling probe for Voxera Phase 1B (standalone: imports nothing from backend/).

Reads GROQ_API_KEY from backend/.env (falls back to the environment), lists the models your key can use,
keeps the fast NON-reasoning chat models, and runs 3 Hinglish tool-calling tests on each:

  1. "2 mutton biryani aur 1 thanda add kar do"  -> expects update_draft(add_items: mutton x2, thanda x1)
  2. "haan order confirm kar do"                 -> expects commit_order(user_explicitly_confirmed=true)
  3. "menu mein kya hai"                         -> expects a plain spoken answer, NO tool call

Run:   python backend/scripts/probe_groq_tools.py
       python backend/scripts/probe_groq_tools.py --models llama-3.3-70b-versatile --include-reasoning
Use the PASS table to order `VOICE_TOOL_CHAIN` in backend/services/llm_router.py.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from openai import AsyncOpenAI
except ImportError:  # pragma: no cover
    sys.exit("pip install openai")

GROQ_BASE_URL = "https://api.groq.com/openai/v1"
PREFERRED = [
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
    "llama-3.1-8b-instant",
    "llama-3.3-70b-versatile",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "moonshotai/kimi-k2-instruct-0905",
]
REASONING_MARKERS = ("deepseek-r1", "-r1")
EXCLUDE_MARKERS = ("whisper", "tts", "guard", "playai", "orpheus", "compound", "safeguard", "embed", "prompt-guard")

UPDATE_DRAFT = {"type": "function", "function": {
    "name": "update_draft", "description": "Add or remove items in the caller's order. Never include prices.",
    "parameters": {"type": "object", "properties": {
        "add_items": {"type": "array", "items": {"type": "object", "properties": {
            "raw_name": {"type": "string"}, "variant_hint": {"type": "string"}, "qty": {"type": "integer"}},
            "required": ["raw_name"]}},
        "remove_items": {"type": "array", "items": {"type": "string"}},
        "done_adding": {"type": "boolean"}}, "required": []}}}
COMMIT_ORDER = {"type": "function", "function": {
    "name": "commit_order", "description": "Place the order ONLY after the caller clearly said yes.",
    "parameters": {"type": "object", "properties": {"user_explicitly_confirmed": {"type": "boolean"}},
                   "required": ["user_explicitly_confirmed"]}}}

BASE_SYSTEM = ("You are Aanya, a phone assistant for a restaurant. Reply in 1-2 short Romanized Hinglish sentences. "
               "Use tools for every order change; never state prices that are not in MENU.\n\n"
               "[MENU]\n- Mutton Biryani ₹440\n- Paneer Tikka ₹265\n- Coca-Cola (thanda) ₹40\n- Rasmalai ₹110\n")

TESTS: List[Dict[str, Any]] = [
    {"name": "add_items", "tools": [UPDATE_DRAFT], "expect": "tool",
     "messages": [{"role": "system", "content": BASE_SYSTEM + "\n[STATE] COLLECTING_ITEMS"},
                  {"role": "user", "content": "2 mutton biryani aur 1 thanda add kar do"}]},
    {"name": "confirm_order", "tools": [COMMIT_ORDER, UPDATE_DRAFT], "expect": "tool",
     "messages": [{"role": "system", "content": BASE_SYSTEM + "\n[STATE] AWAITING_CONFIRM; the total was already read back."},
                  {"role": "assistant", "content": "2 Mutton Biryani aur 1 Thanda, total ₹920. Kya main confirm kar dun?"},
                  {"role": "user", "content": "haan order confirm kar do"}]},
    {"name": "menu_question", "tools": [UPDATE_DRAFT], "expect": "text",
     "messages": [{"role": "system", "content": BASE_SYSTEM + "\n[STATE] BROWSING"},
                  {"role": "user", "content": "menu mein kya hai"}]},
]


def load_env(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip().strip("'\"")
    return out


def check(test: str, content: str, calls: List[Any]) -> (bool, str):
    names = [c.function.name for c in calls]
    if test == "menu_question":
        if calls:
            return False, f"called tool {names} instead of answering"
        if not content.strip():
            return False, "empty reply"
        return ("<think>" not in content.lower()), "ok" if "<think>" not in content.lower() else "think leak"
    if not calls:
        return False, "no tool call"
    try:
        args = json.loads(calls[0].function.arguments or "{}")
    except json.JSONDecodeError:
        return False, "malformed JSON args"
    if test == "add_items":
        if calls[0].function.name != "update_draft":
            return False, f"wrong tool {names[0]}"
        items = args.get("add_items") or []
        mutton = any("mutton" in str(i.get("raw_name", "")).lower() and int(i.get("qty", 1) or 1) == 2 for i in items)
        thanda = any(any(w in str(i.get("raw_name", "")).lower() for w in ("thanda", "cold", "coke", "cola"))
                     and int(i.get("qty", 1) or 1) == 1 for i in items)
        return (mutton and thanda), "ok" if mutton and thanda else f"bad args {args}"
    if test == "confirm_order":
        ok = calls[0].function.name == "commit_order" and args.get("user_explicitly_confirmed") in (True, "true")
        return ok, "ok" if ok else f"bad call {names[0]} {args}"
    return False, "unknown test"


async def run_model(client: AsyncOpenAI, model: str) -> List[Dict[str, Any]]:
    results = []
    for t in TESTS:
        started = time.perf_counter()
        row = {"test": t["name"], "pass": False, "ms": 0, "note": ""}
        try:
            resp = await asyncio.wait_for(client.chat.completions.create(
                model=model, messages=t["messages"], tools=t["tools"], tool_choice="auto",
                temperature=0, max_tokens=300), timeout=20)
            msg = resp.choices[0].message
            ok, note = check(t["name"], msg.content or "", list(msg.tool_calls or []))
            row.update({"pass": ok, "note": note})
            if getattr(msg, "reasoning", None):
                row["note"] += " [model returned `reasoning`; router ignores it]"
        except Exception as exc:  # noqa: BLE001
            body = f"{getattr(exc, 'body', '')} {exc}".lower()
            row["note"] = ("tool_use_failed (malformed call)" if "tool_use_failed" in body
                           else f"{type(exc).__name__}: {str(exc)[:90]}")
        row["ms"] = int((time.perf_counter() - started) * 1000)
        results.append(row)
    return results


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default=str(Path(__file__).resolve().parents[1] / ".env"))
    ap.add_argument("--models", nargs="*", help="explicit model ids to test")
    ap.add_argument("--include-reasoning", action="store_true")
    ap.add_argument("--all-available", action="store_true", help="test every non-excluded chat model")
    args = ap.parse_args()

    key = load_env(Path(args.env)).get("GROQ_API_KEY") or os.environ.get("GROQ_API_KEY", "")
    if not key or key.lower().startswith(("your_", "your-", "changeme")):
        print(f"GROQ_API_KEY not found in {args.env} or environment.")
        return 2
    client = AsyncOpenAI(api_key=key, base_url=GROQ_BASE_URL, max_retries=0, timeout=30.0)

    available = sorted(m.id for m in (await client.models.list()).data)
    print(f"{len(available)} models visible to this key.")
    usable = [m for m in available if not any(x in m.lower() for x in EXCLUDE_MARKERS)]
    if args.models:
        models = args.models
    elif args.all_available:
        models = usable
    else:
        models = [m for m in PREFERRED if m in available]
    if not args.include_reasoning:
        models = [m for m in models if not any(x in m.lower() for x in REASONING_MARKERS)]
    if not models:
        print("No candidate models found. Use --models <id> to force one.")
        return 2

    summary = []
    for model in models:
        print(f"\n== {model}")
        rows = await run_model(client, model)
        for r in rows:
            print(f"  {'PASS' if r['pass'] else 'FAIL'}  {r['test']:<14} {r['ms']:>5} ms  {r['note']}")
        summary.append((model, all(r["pass"] for r in rows), sum(r["ms"] for r in rows) // len(rows)))

    print("\n== SUMMARY (put PASS models first in VOICE_TOOL_CHAIN, fastest first)")
    for model, ok, avg in sorted(summary, key=lambda s: (not s[1], s[2])):
        print(f"  {'PASS' if ok else 'FAIL'}  {model:<55} avg {avg} ms")
    return 0 if any(ok for _, ok, _ in summary) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
