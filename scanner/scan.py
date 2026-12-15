"""Scan public sources for protest road closures in Lebanon and update docs/data.json.

Runs every few minutes from GitHub Actions, free. Reads the public Telegram web previews of
two local news channels and LBCI's RSS feed, and matches closure/reopening words and known
place names (scanner/gazetteer.json). Road posts it can't place go to state/unmatched.json,
which an hourly Claude review reads to add new spots and fix mistakes.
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

import requests

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "docs" / "data.json"
GAZ = ROOT / "scanner" / "gazetteer.json"
SEEN = ROOT / "state" / "seen.json"
UNMATCHED = ROOT / "state" / "unmatched.json"  # road posts with no known spot, for the hourly Claude review

WINDOW = timedelta(hours=12)
HEARTBEAT = timedelta(minutes=25)  # rewrite generated_at at most this often when nothing changed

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


# ---------- rule-based reading ----------

CLOSE_RE = re.compile(
    r"قطع|يقطع|يقطعون|مقطوع|مقطوعة|إقفال|اقفال|أقفل|اقفل|يقفل|يقفلون|مقفل|أغلق|اغلق|يغلق|إغلاق|اغلاق|مغلق|"
    r"\bblock|\bclosed\b|cut off|shut", re.I)
OPEN_RE = re.compile(
    r"إعادة فتح|اعادة فتح|أعيد فتح|اعيد فتح|أعاد فتح|اعاد فتح|فتح الطريق|فتح طريق|سالكة|"
    r"\breopen|\bopened\b", re.I)
IGNORE_RE = re.compile(
    r"ثلوج|الثلج|الثلوج|تراكم|عاصفة|حادث|حادثة|اصطدام|انقلاب|أشغال|اشغال|زحمة|ازدحام|غارة|استهداف|"
    r"snow|storm|accident|collision|road ?works|congestion|traffic jam|air ?strike", re.I)
CONFIRM_RE = re.compile(
    r"التحكم المروري|غرفة التحكم|الجيش|الوكالة الوطنية|\bTMC\b|\barmy\b|\bNNA\b|traffic management", re.I)


def build_aliases(gaz: dict) -> list[tuple[str, str]]:
    pairs = [(a.lower(), key) for key, v in gaz.items() if not key.startswith("_")
             for a in v.get("aliases", [])]
    return sorted(pairs, key=lambda p: -len(p[0]))  # longest first, so "old airport road" beats "airport road"


def spots_in(line: str, aliases: list) -> list[str]:
    low, found, taken = line.lower(), [], []
    for alias, key in aliases:
        i = low.find(alias)
        while i != -1:
            span = (i, i + len(alias))
            if not any(s < span[1] and span[0] < e for s, e in taken):
                taken.append(span)
                if key not in found:
                    found.append(key)
            i = low.find(alias, i + 1)
    return found


def status_of(text: str) -> str | None:
    o, c = OPEN_RE.search(text), CLOSE_RE.search(text)
    if o and c:
        # "فتح" phrases often also contain a closure word ("re-opened after being blocked"); take the reopening
        return "reopened" if o.start() <= c.start() or "بعد" in text or "after" in text.lower() else None
    return "reopened" if o else "closed" if c else None


def read_post(post: dict, aliases: list) -> tuple[list[dict], bool]:
    """Return (findings, unmatched) for one post."""
    text = post["text"]
    if IGNORE_RE.search(text):
        return [], False
    post_status = status_of(text)
    confirmed = post["source"] == "LBCI" or bool(CONFIRM_RE.search(text))
    findings = []
    for line in re.split(r"[\n.،؛;]+", text):
        status = status_of(line) or post_status
        if not status:
            continue
        for key in spots_in(line, aliases):
            findings.append({"key": key, "status": status, "confirmed": confirmed})
    unmatched = not findings and post_status is not None
    return findings, unmatched


def apply_findings(entries: list, gaz: dict, post: dict, findings: list) -> bool:
    changed = False
    for f in findings:
        spot = gaz[f["key"]]
        cur = next((e for e in entries if e.get("spot") == f["key"]), None)
        src = {"name": post["source"], "url": post["url"]}
        if cur and cur["t"] > post["time"]:
            continue  # we already have something newer for this spot
        if cur and cur["status"] == f["status"]:
            if f["confirmed"] and not cur["confirmed"]:
                cur["confirmed"] = True
                changed = True
            if src["url"] not in {s["url"] for s in cur["sources"]}:
                cur["sources"].append(src)
                changed = True
            continue
        if cur:
            entries.remove(cur)
        entries.append({
            "id": f"{re.sub(r'[^a-z0-9]+', '-', f['key'].lower()).strip('-')}-{post['time'][:16].replace(':', '')}",
            "spot": f["key"],
            "name": f["key"],
            "name_ar": next((a for a in spot.get("aliases", []) if re.search(r"[؀-ۿ]", a)), ""),
            "area": spot.get("area", ""),
            "status": f["status"],
            "confirmed": f["confirmed"],
            "cause": "Protest",
            "t": post["time"],
            "note": post["text"][:280],
            "sources": [src],
            "path": spot["path"],
        })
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

    aliases = build_aliases(gaz)
    unmatched = load(UNMATCHED, [])
    for post in sorted(posts, key=lambda p: p["time"]):
        findings, miss = read_post(post, aliases)
        changed |= apply_findings(entries, gaz, post, findings)
        if miss:
            unmatched.append(post)
    unmatched = [p for p in unmatched if parse_iso(p["time"]) >= cutoff][-200:]
    save(UNMATCHED, unmatched)

    last = data.get("generated_at")
    stale = not last or now() - parse_iso(last) >= HEARTBEAT
    if changed or stale:
        entries.sort(key=lambda e: e["t"], reverse=True)
        save(DATA, {"generated_at": iso(now()), "window_hours": 12, "entries": entries})
    save(SEEN, seen)
    return 0


if __name__ == "__main__":
    sys.exit(main())
