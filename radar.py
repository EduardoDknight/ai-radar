#!/usr/bin/env python3
"""
ai-radar — a zero-dependency, self-hosted daily AI/tech radar.

Fetches from public sources (Hacker News, Reddit, GitHub), curates the raw feed
with an LLM against YOUR config (topic + interests), and emails a categorized
brief. Resilient by design: a provider chain (Anthropic -> Gemini) with automatic
fallback, truncated-JSON repair, dedup across days, and per-source health so a
dead source degrades visibly instead of silently skewing the brief.

Standard library only — no pip install. The only thing you bring is an API key.

Usage:
    python radar.py                 # gather + curate + email
    python radar.py --no-email      # write brief.md only
    python radar.py --preview       # print, don't write/send
    python radar.py --dry-run       # fetch sources only (no LLM, no email)

Config: config.json (see config.example.json).  Secrets/SMTP: env (see .env.example).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import smtplib
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
SEEN_FILE = HERE / "seen.json"
SEEN_TTL_DAYS = 14
UA = "ai-radar/1.0 (+https://github.com/EduardoDknight/ai-radar)"

# Per-source row counts for the health footer: >0 ok, 0 no data, <0 error.
SOURCE_STATS: dict[str, int] = {}


# ── config ──────────────────────────────────────────────────────────────────
def load_config() -> dict:
    path = Path(os.environ.get("RADAR_CONFIG", HERE / "config.json"))
    if not path.exists():
        path = HERE / "config.example.json"
    return json.loads(path.read_text(encoding="utf-8"))


# ── HTTP helper ──────────────────────────────────────────────────────────────
def _get(url: str, timeout: int = 20) -> bytes | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except Exception as e:
        print(f"[radar] fetch fail {url[:60]}: {type(e).__name__}")
        return None


def _record(name: str, n: int) -> None:
    SOURCE_STATS[name] = n


# ── sources (public, no auth) ────────────────────────────────────────────────
def get_hackernews(limit: int = 15) -> list[dict]:
    raw = _get("https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=" + str(limit))
    if not raw:
        _record("HackerNews", -1)
        return []
    items = []
    for h in json.loads(raw).get("hits", []):
        url = h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID')}"
        items.append({
            "kind": "news", "source": "HackerNews", "title": h.get("title", ""),
            "url": url, "summary": "", "score": h.get("points", 0),
            "url_extra": f"https://news.ycombinator.com/item?id={h.get('objectID')}",
        })
    _record("HackerNews", len(items))
    return items


def get_reddit(subreddits: list[str], per: int = 5) -> list[dict]:
    items = []
    for sub in subreddits:
        raw = _get(f"https://www.reddit.com/r/{sub}/top.json?t=day&limit={per}")
        if not raw:
            continue
        try:
            for c in json.loads(raw).get("data", {}).get("children", []):
                d = c.get("data", {})
                if d.get("stickied"):
                    continue
                items.append({
                    "kind": "news", "source": f"Reddit r/{sub}",
                    "title": d.get("title", ""),
                    "url": d.get("url") or f"https://reddit.com{d.get('permalink','')}",
                    "summary": (d.get("selftext") or "")[:400], "score": d.get("score", 0),
                    "url_extra": f"https://reddit.com{d.get('permalink','')}",
                })
        except Exception:
            continue
    _record("Reddit", len(items))
    return items


def get_github(query: str, limit: int = 10) -> list[dict]:
    # Recently-created, most-starred repos matching the query (no auth needed).
    from datetime import timedelta
    since = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
    q = urllib.parse.quote(f"{query} created:>{since}")
    raw = _get(f"https://api.github.com/search/repositories?q={q}&sort=stars&order=desc&per_page={limit}")
    if not raw:
        _record("GitHub", -1)
        return []
    items = []
    for r in json.loads(raw).get("items", []):
        items.append({
            "kind": "tool", "source": "GitHub", "title": r.get("full_name", ""),
            "url": r.get("html_url", ""), "summary": (r.get("description") or "")[:400],
            "score": r.get("stargazers_count", 0),
        })
    _record("GitHub", len(items))
    return items


import urllib.parse  # noqa: E402  (after functions, used by get_github)


def gather(cfg: dict) -> list[dict]:
    src = cfg.get("sources", {})
    items: list[dict] = []
    if src.get("hackernews", True):
        items += get_hackernews(src.get("hackernews_limit", 15))
    subs = src.get("reddit_subreddits", [])
    if subs:
        items += get_reddit(subs, src.get("reddit_per", 5))
    gq = src.get("github_query")
    if gq:
        items += get_github(gq, src.get("github_limit", 10))
    return items


# ── dedup + balance ──────────────────────────────────────────────────────────
def load_seen() -> dict:
    if SEEN_FILE.exists():
        try:
            return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_seen(seen: dict) -> None:
    # prune entries older than TTL so the file doesn't grow forever
    cutoff = datetime.now(timezone.utc).timestamp() - SEEN_TTL_DAYS * 86400
    seen = {u: ts for u, ts in seen.items()
            if _ts_float(ts) >= cutoff}
    SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False), encoding="utf-8")


def _ts_float(ts: str) -> float:
    try:
        return datetime.fromisoformat(ts).timestamp()
    except Exception:
        return 0.0


def dedup(items: list[dict], seen: dict) -> tuple[list[dict], int]:
    fresh, dup = [], 0
    for it in items:
        if it.get("url") in seen:
            dup += 1
        else:
            fresh.append(it)
    return fresh, dup


def balance_by_source(items: list[dict], cap: int) -> list[dict]:
    from collections import defaultdict
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for it in items:
        groups[(it.get("kind"), it.get("source"))].append(it)
    out: list[dict] = []
    for lst in groups.values():
        lst.sort(key=lambda x: x.get("score") or 0, reverse=True)
        out += lst[:cap]
    return out


# ── LLM curation (provider chain, stdlib only) ───────────────────────────────
def build_system_prompt(cfg: dict) -> str:
    interests = "\n".join(f"- {i}" for i in cfg.get("interests", []))
    return f"""You are the curator of "{cfg.get('name','AI Radar')}", a daily radar for: {cfg.get('audience','a builder')}.
Topic focus: {cfg.get('topic','AI and software')}.

From the raw feed, keep ONLY items genuinely relevant to these interests:
{interests}

Rules:
- Relevance = stake x novelty x actionability. Drop filler. Better 4 strong items than 12 weak.
- Anchor every item to a concrete entity (repo, tool, company, CVE, date). No anchor -> drop.
- Group into a few categories. Max 5 items per category. Omit empty categories.
- Write in {cfg.get('output_language','English')}. Keep titles in their original language.

Return ONE strict JSON object, no prose, no code fences:
{{"lead": "1-2 sentence orientation",
  "categories": [{{"name": "string",
    "items": [{{"title": "string", "url": "string", "anchor": "string",
      "summary": "1-3 sentences about the CONTENT", "why_it_matters": "1 line",
      "priority": 1, "urgent": false, "source": "string"}}]}}]}}"""


def _parse_json(raw: str) -> dict | None:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:].lstrip()
        if raw.endswith("```"):
            raw = raw[:-3].rstrip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return _repair_truncated(raw)


def _repair_truncated(raw: str) -> dict | None:
    """Close a JSON object truncated by maxOutputTokens. Walks the string tracking
    an open-bracket STACK (and whether we're inside a string), then closes in the
    correct nesting order — naive 'all ] then all }' breaks on nested truncation."""
    s = raw.strip()
    if not s.startswith("{"):
        return None
    stack: list[str] = []
    in_str = esc = False
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]" and stack:
            stack.pop()
    if in_str:           # close a dangling string
        s += '"'
    s = s.rstrip()
    while s and s[-1] in ",:":   # drop trailing comma / fill dangling key
        if s[-1] == ":":
            s += " null"
            break
        s = s[:-1].rstrip()
    for ch in reversed(stack):
        s += "}" if ch == "{" else "]"
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return None


def _post_json(url: str, payload: dict, headers: dict, timeout: int = 180) -> dict | None:
    body = json.dumps(payload).encode("utf-8")
    for attempt in (1, 2):
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            code = e.code
            print(f"[radar] {url.split('//')[1][:25]} attempt {attempt}: HTTP {code}")
            if code in (401, 403):
                return None  # auth: retry is useless
            if code not in (429, 500, 502, 503, 504, 529) or attempt == 2:
                return None
        except Exception as e:
            print(f"[radar] attempt {attempt}: {type(e).__name__}")
            if attempt == 2:
                return None
    return None


def call_anthropic(items: list[dict], cfg: dict) -> dict | None:
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        return None
    model = os.environ.get("RADAR_ANTHROPIC_MODEL", "claude-haiku-4-5-20251001")
    resp = _post_json(
        "https://api.anthropic.com/v1/messages",
        {"model": model, "max_tokens": 8192,
         "system": [{"type": "text", "text": build_system_prompt(cfg),
                     "cache_control": {"type": "ephemeral"}}],
         "messages": [{"role": "user", "content":
                       "Raw feed:\n\n```json\n" + json.dumps(items, ensure_ascii=False) +
                       "\n```\n\nApply the filter and return ONLY the JSON."}]},
        {"Content-Type": "application/json", "x-api-key": key,
         "anthropic-version": "2023-06-01", "User-Agent": UA})
    if not resp:
        return None
    text = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
    return _parse_json(text)


def call_gemini(items: list[dict], cfg: dict) -> dict | None:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return None
    for model in ("gemini-2.5-flash", "gemini-2.0-flash"):
        resp = _post_json(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}",
            {"systemInstruction": {"parts": [{"text": build_system_prompt(cfg)}]},
             "contents": [{"role": "user", "parts": [{"text":
                          "Raw feed:\n```json\n" + json.dumps(items, ensure_ascii=False) +
                          "\n```\nApply the filter and return the JSON."}]}],
             "generationConfig": {"responseMimeType": "application/json",
                                  "maxOutputTokens": 8192, "temperature": 0.3}},
            {"Content-Type": "application/json"})
        if not resp:
            continue
        cands = resp.get("candidates") or []
        if not cands:
            continue
        text = "".join(p.get("text", "") for p in cands[0].get("content", {}).get("parts", []))
        data = _parse_json(text)
        if data:
            return data
    return None


PROVIDERS = {"anthropic": call_anthropic, "gemini": call_gemini}


def curate(items: list[dict], cfg: dict) -> dict | None:
    """Try each provider in RADAR_CHAIN order; first non-None wins."""
    chain = [c.strip() for c in os.environ.get("RADAR_CHAIN", "anthropic,gemini").split(",") if c.strip()]
    for i, name in enumerate(chain):
        fn = PROVIDERS.get(name)
        if not fn:
            continue
        result = fn(items, cfg)
        if result is not None:
            if i > 0:
                print(f"[radar] curated via fallback: {name}")
            return result
        print(f"[radar] {name} unavailable, trying next")
    return None


# ── render ───────────────────────────────────────────────────────────────────
def render(curated: dict, cfg: dict, dup: int) -> str:
    for cat in curated.get("categories", []):
        if isinstance(cat.get("items"), list):
            cat["items"] = cat["items"][:5]
    total = sum(len(c.get("items", [])) for c in curated.get("categories", []))
    urgent = sum(1 for c in curated.get("categories", []) for it in c.get("items", []) if it.get("urgent"))
    today = datetime.now().strftime("%A %d %b %Y, %H:%M")
    L = [f"# {cfg.get('name','AI Radar')} — {today}", ""]
    if curated.get("lead"):
        L += [f"_{curated['lead']}_", ""]
    line = f"**{total}** items in **{len(curated.get('categories', []))}** categories"
    if urgent:
        line += f" · 🔴 **{urgent} urgent**"
    if dup:
        line += f" · {dup} seen before"
    L += [line, "", "---", ""]
    for cat in curated.get("categories", []):
        if not cat.get("items"):
            continue
        L += [f"## {cat.get('name','')}", ""]
        for it in cat["items"]:
            mark = "🔴 " if it.get("urgent") else ""
            L.append(f"### {mark}[{it.get('title','(untitled)')}]({it.get('url','#')})")
            meta = []
            if it.get("anchor"):
                meta.append(f"**{it['anchor']}**")
            if it.get("source"):
                meta.append(f"_{it['source']}_")
            meta.append(f"priority {it.get('priority',3)}/5")
            L.append(" · ".join(meta))
            if it.get("summary"):
                L += ["", f"> {it['summary']}"]
            if it.get("why_it_matters"):
                L.append(f"**Why it matters:** {it['why_it_matters']}")
            L.append("")
    if SOURCE_STATS:
        live = sum(1 for v in SOURCE_STATS.values() if v > 0)
        dead = [k for k, v in SOURCE_STATS.items() if v <= 0]
        s = f"**Sources:** {live}/{len(SOURCE_STATS)} with data."
        if dead:
            s += f" No data/error: {', '.join(dead)}."
        L += ["---", "", f"_{s}_", ""]
    return "\n".join(L)


def send_email(md: str, cfg: dict) -> None:
    host = os.environ.get("SMTP_HOST")
    to = os.environ.get("RADAR_EMAIL_TO")
    if not host or not to:
        print("[radar] SMTP not configured, skipping email")
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"{cfg.get('name','AI Radar')} — {datetime.now().strftime('%d %b %Y')}"
    msg["From"] = os.environ.get("SMTP_FROM", os.environ.get("SMTP_USER", ""))
    msg["To"] = to
    msg.attach(MIMEText(md, "plain", "utf-8"))
    try:
        with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", "587")), timeout=30) as s:
            s.starttls()
            if os.environ.get("SMTP_USER"):
                s.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
            s.send_message(msg)
        print(f"[radar] emailed -> {to}")
    except Exception as e:
        print(f"[radar] email failed: {type(e).__name__}: {e}")


# ── main ─────────────────────────────────────────────────────────────────────
def main() -> int:
    ap = argparse.ArgumentParser(description="zero-dependency self-hosted AI/tech radar")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--preview", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="fetch sources only, no LLM/email")
    args = ap.parse_args()
    cfg = load_config()

    print(f"{cfg.get('name','AI Radar')} — {datetime.now().isoformat()}")
    items = gather(cfg)
    print(f"gathered {len(items)} ({', '.join(f'{k}:{v}' for k, v in SOURCE_STATS.items())})")
    if args.dry_run:
        print(json.dumps(items[:10], ensure_ascii=False, indent=2))
        return 0

    seen = load_seen()
    fresh, dup = dedup(items, seen)
    balanced = balance_by_source(fresh, int(os.environ.get("RADAR_MAX_PER_SOURCE", "4")))
    print(f"fresh {len(fresh)} (skip {dup} seen) -> {len(balanced)} to curator")

    curated = curate(balanced, cfg) if balanced else None
    if not curated or not any(c.get("items") for c in curated.get("categories", [])):
        print("[radar] no curated items (provider down or nothing relevant); not sending")
        return 0

    md = render(curated, cfg, dup)
    now = datetime.now(timezone.utc).isoformat()
    for c in curated.get("categories", []):
        for it in c.get("items", []):
            if it.get("url"):
                seen[it["url"]] = now
    save_seen(seen)

    if args.preview:
        print("\n" + md)
        return 0
    out = Path(os.environ.get("RADAR_OUTPUT", HERE / "brief.md"))
    out.write_text(md, encoding="utf-8")
    print(f"wrote {out} ({len(md)} chars)")
    if not args.no_email:
        send_email(md, cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
