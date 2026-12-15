"""Scan public sources for protest road closures in Lebanon and update docs/data.json.

Runs every few minutes from GitHub Actions. Reads the public Telegram web previews of
two local news channels and LBCI's RSS feed, keeps posts that mention roads, and asks
Claude to turn them into map entries (closed / reopened, confirmed or not).
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import anthropic
import requests

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "docs" / "data.json"
GAZ = ROOT / "scanner" / "gazetteer.json"
SEEN = ROOT / "state" / "seen.json"

WINDOW = timedelta(hours=12)
HEARTBEAT = timedelta(minutes=25)  # rewrite generated_at at most this often when nothing changed
MODEL = "claude-opus-5-5"

TELEGRAM = {
    "bintjbeilnews": "Bint Jbeil News (Telegram)",
    "nabatiehchannel": "Nabatieh Online (Telegram)",
}
RSS = ("https://www.lbcgroup.tv/Rss/latest-news/en", "LBCI")

ROAD_WORDS = re.compile(
    r"طريق|طرقات|اوتوستراد|أوتوستراد|مقطوع|قطع|إقفال|اقفال|فتح|التحكم المروري|جسر|نفق|مستديرة|"
    r"\broad|\bhighway|blocked|reopen|tmc\b|bridge|tunnel|roundabout",
    re.I,
)

UA = {"User-Agent": "road-closures-map/1.0 (+github actions)"}


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---------- sources ----------

MSG_RE = re.compile(r'data-post="([^"/]+)/(\d+)"(.*?)(?=data-post="|\Z)', re.S)
TIME_RE = re.compile(r'<time[^>]*datetime="([^"]+)"')
TEXT_RE = re.compile(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S)


def strip_tags(s: str) -> str:
    s = re.sub(r"<br\s*/?>", "\n", s)
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def fetch_telegram(channel: str, label: str, seen: dict) -> list[dict]:
    r = requests.get(f"https://t.me/s/{channel}", headers=UA, timeout=30)
    r.raise_for_status()
    last = int(seen.get(channel, 0))
    posts, newest = [], last
    for ch, pid, body in MSG_RE.findall(r.text):
        pid = int(pid)
        newest = max(newest, pid)
        if pid <= last:
            continue
        t, txt = TIME_RE.search(body), TEXT_RE.search(body)
        if not (t and txt):
            continue
        posts.append({
            "source": label,
            "url": f"https://t.me/{ch}/{pid}",
            "time": iso(datetime.fromisoformat(t.group(1))),
            "text": strip_tags(txt.group(1))[:1500],
        })
    seen[channel] = newest
    return posts


def fetch_rss(url: str, label: str, seen_ids: list) -> list[dict]:
    r = requests.get(url, headers=UA, timeout=30)
    r.raise_for_status()
    out = []
    for item in ET.fromstring(r.content).iter("item"):
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link).strip()
        if not guid or guid in seen_ids:
            continue
        seen_ids.append(guid)
        try:
            t = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (TypeError, ValueError):
            continue
        text = f"{item.findtext('title') or ''}. {strip_tags(item.findtext('description') or '')}"
        out.append({"source": label, "url": link, "time": iso(t), "text": text[:1500]})
    del seen_ids[:-500]
    return out


# ---------- Claude ----------

SYSTEM = """You maintain a live map of road closures in Lebanon caused by protests.
You get the current map entries, a gazetteer of known spots with approximate road lines, and new posts from news sources (mostly Arabic).

Only protest-related closures count: roads blocked by protesters, and roads closed by the army or police because of a protest or rally. Ignore traffic jams, snow or weather, accidents, road works, Israeli strikes, and anything that is not a specific road or place.

Return operations:
- "add": a new closed or reopened road not already on the map.
- "update": an existing entry (give its id) that is confirmed by a new source, reopened, or closed again. Give the full new values.
Rules:
- confirmed=true only if a post credits the traffic room (غرفة التحكم المروري / التحكم المروري / TMC), the army, NNA (الوكالة الوطنية), or the post comes from LBCI. Telegram posts without such credit are confirmed=false.
- time is the UTC time of the post that established the current status.
- path: use the gazetteer line if the place is in it (set gazetteer_key to that key). Otherwise estimate a short 2-point line [[lat,lng],[lat,lng]] along the right road from your knowledge of Lebanon, and set gazetteer_key to a short new English name for the spot.
- name and note are short English; name_ar is the Arabic place name from the post.
- If nothing in the posts is relevant, return an empty list."""

OP_SCHEMA = {
    "type": "object",
    "properties": {
        "ops": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["add", "update"]},
                    "id": {"type": "string", "description": "existing entry id for update; empty for add"},
                    "name": {"type": "string"},
                    "name_ar": {"type": "string"},
                    "area": {"type": "string"},
                    "status": {"type": "string", "enum": ["closed", "reopened"]},
                    "confirmed": {"type": "boolean"},
                    "cause": {"type": "string"},
                    "time": {"type": "string", "description": "UTC ISO 8601"},
                    "note": {"type": "string"},
                    "source_urls": {"type": "array", "items": {"type": "string"}},
                    "gazetteer_key": {"type": "string"},
                    "path": {
                        "type": "array",
                        "items": {"type": "array", "items": {"type": "number"}},
                    },
                },
                "required": ["action", "id", "name", "name_ar", "area", "status", "confirmed",
                             "cause", "time", "note", "source_urls", "gazetteer_key", "path"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["ops"],
    "additionalProperties": False,
}


def ask_claude(entries: list, gaz: dict, posts: list) -> list[dict]:
    client = anthropic.Anthropic()
    prompt = json.dumps({
        "now_utc": iso(now()),
        "current_entries": entries,
        "gazetteer": {k: v for k, v in gaz.items() if not k.startswith("_")},
        "new_posts": posts,
    }, ensure_ascii=False)
    resp = client.beta.messages.create(
        model=MODEL,
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=SYSTEM,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": OP_SCHEMA}},
        messages=[{"role": "user", "content": prompt}],
    )
    if resp.stop_reason == "refusal":
        print("Claude declined this batch; skipping", file=sys.stderr)
        return []
    text = next((b.text for b in resp.content if b.type == "text"), "")
    return json.loads(text).get("ops", [])


def valid_path(p) -> bool:
    return (isinstance(p, list) and len(p) >= 2 and all(
        isinstance(pt, list) and len(pt) == 2 and 32.9 < pt[0] < 34.8 and 35.0 < pt[1] < 36.8 for pt in p))


def apply_ops(entries: list, gaz: dict, ops: list, posts: list) -> bool:
    by_id = {e["id"]: e for e in entries}
    src_name = {p["url"]: p["source"] for p in posts}
    changed = False
    for op in ops:
        key = op["gazetteer_key"].strip()
        path = gaz.get(key) if key in gaz else op["path"]
        if not valid_path(path):
            print(f"skip op without usable path: {op['name']}", file=sys.stderr)
            continue
        if key and key not in gaz:
            gaz[key] = path
        try:
            t = iso(parse_iso(op["time"]))
        except ValueError:
            continue
        new_sources = [{"name": src_name.get(u, u), "url": u} for u in op["source_urls"]]
        fields = {
            "name": op["name"], "name_ar": op["name_ar"], "area": op["area"],
            "status": op["status"], "confirmed": op["confirmed"], "cause": op["cause"],
            "t": t, "note": op["note"], "path": path,
        }
        e = by_id.get(op["id"]) if op["action"] == "update" else None
        if e:
            known = {s["url"] for s in e.get("sources", [])}
            e.update(fields)
            e["sources"] = e.get("sources", []) + [s for s in new_sources if s["url"] not in known]
        else:
            slug = re.sub(r"[^a-z0-9]+", "-", (key or op["name"]).lower()).strip("-")[:40]
            eid = f"{slug}-{t[:16].replace(':', '')}"
            e = {"id": eid, **fields, "sources": new_sources}
            entries.append(e)
            by_id[eid] = e
        changed = True
    return changed


def main() -> int:
    data = load(DATA, {"entries": []})
    gaz = load(GAZ, {})
    seen = load(SEEN, {"telegram": {}, "rss": []})

    posts = []
    for ch, label in TELEGRAM.items():
        try:
            posts += fetch_telegram(ch, label, seen["telegram"])
        except Exception as exc:  # one bad source should not stop the others
            print(f"telegram {ch}: {exc}", file=sys.stderr)
    try:
        posts += fetch_rss(*RSS, seen["rss"])
    except Exception as exc:
        print(f"rss: {exc}", file=sys.stderr)

    cutoff = now() - WINDOW
    posts = [p for p in posts if parse_iso(p["time"]) >= cutoff and ROAD_WORDS.search(p["text"])]
    entries = [e for e in data.get("entries", []) if parse_iso(e["t"]) >= cutoff]
    changed = len(entries) != len(data.get("entries", []))
    print(f"{len(posts)} new road-related posts")

    if posts:
        try:
            ops = ask_claude(entries, gaz, posts)
        except anthropic.APIError as exc:
            print(f"Claude API error: {exc}", file=sys.stderr)
            return 1  # don't save seen ids, so these posts are retried next run
        changed |= apply_ops(entries, gaz, ops, posts)
        save(GAZ, gaz)

    last = data.get("generated_at")
    stale = not last or now() - parse_iso(last) >= HEARTBEAT
    if changed or stale:
        entries.sort(key=lambda e: e["t"], reverse=True)
        save(DATA, {"generated_at": iso(now()), "window_hours": 12, "entries": entries})
    save(SEEN, seen)
    return 0


if __name__ == "__main__":
    sys.exit(main())
