"""Scan public sources for protest road closures in Lebanon and update docs/data.json.

Runs every few minutes from GitHub Actions, free. Reads the public Telegram web previews of
four Telegram news channels and LBCI's RSS feed, and matches closure/reopening words and known
place names (scanner/gazetteer.json). Road posts it can't place go to state/unmatched.json,
which an hourly Claude review reads to add new spots and fix mistakes.
"""
from __future__ import annotations

import html
import json
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import subprocess

import requests

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "docs" / "data.json"
PHOTOS = ROOT / "docs" / "photos"  # copies of Telegram photos (Telegram's own image links expire)
GAZ = ROOT / "scanner" / "gazetteer.json"
PLACES = ROOT / "scanner" / "places.json"  # built from OpenStreetMap by build_places.py
SEEN = ROOT / "state" / "seen.json"
UNMATCHED = ROOT / "state" / "unmatched.json"  # road posts with no known spot, for the hourly Claude review

WINDOW = timedelta(hours=12)
HEARTBEAT = timedelta(minutes=25)  # rewrite generated_at at most this often when nothing changed

TELEGRAM = {
    "bintjbeilnews": "Bint Jbeil News (Telegram)",
    "nabatiehchannel": "Nabatieh Online (Telegram)",
    # fast national outlets; their road posts usually credit "التحكم المروري" (TMC) or their own reporter
    "lebanondebate": "Lebanon Debate (Telegram)",
    "MTVLebanonNews": "MTV Lebanon (Telegram)",
}
RSS = [
    ("https://www.lbcgroup.tv/Rss/latest-news/ar", "LBCI"),  # Arabic feed is the live one; TMC alerts start "التحكم المروري"
    ("https://www.lbcgroup.tv/Rss/latest-news/en", "LBCI"),
    # TMC alerts as republished by any Lebanese outlet, in case LBCI's feed turns GitHub away
    ("https://news.google.com/rss/search?q=%22%D8%A7%D9%84%D8%AA%D8%AD%D9%83%D9%85+%D8%A7%D9%84%D9%85%D8%B1%D9%88%D8%B1%D9%8A%22"
     "+when:1d&hl=ar&gl=LB&ceid=LB:ar", "Google News"),
]
NNA_API = "https://nna-leb.gov.lb/api/proxy/v2/ar/news/latest?page={page}"  # state news agency, JSON behind its site

ROAD_WORDS = re.compile(
    r"طريق|طرقات|اوتوستراد|أوتوستراد|مقطوع|قطع|إقفال|اقفال|فتح|التحكم المروري|جسر|نفق|مستديرة|"
    r"\broad|\bhighway|blocked|reopen|tmc\b|bridge|tunnel|roundabout|زحم|ازدحام|كثيف|traffic|congestion",
    re.I,
)

# A rally at a square closes the roads into it even when no post says "road closed".
RALLY_RE = re.compile(
    r"تجمع|تجمّع|حشد|حشود|الحاشد|احتشاد|توافد|يتوافد|تتوافد|الحراك|المشهد الآن|المحتشدين|اعتصام|تظاهر|مظاهرة|المتظاهرين|مسيرة|الوافدين|المحتجين|"
    r"\brally|sit-in|demonstrat|protesters|crowds?\b", re.I)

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
# first photo of a post, or the still frame of its video
PHOTO_RE = re.compile(r'class="tgme_widget_message_(?:photo_wrap|video_thumb)[^"]*"[^>]*?'
                      r"background-image:url\('(https://[^']+)'\)")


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
            # drop the channel's footer ("—— قناة موقع ... على واتساب https://...")
            "text": re.split(r"\s*——|\s*https?://", strip_tags(txt.group(1)))[0][:1500],
            "photo_url": (PHOTO_RE.search(body) or [None, None])[1],
            "photo_name": f"{ch}-{pid}.jpg",
        })
    seen[channel] = newest
    return posts


def fetch_nna(seen: dict) -> list[dict]:
    last = int(seen.get("nna", 0))
    out, newest = [], last
    for page in (1, 2):
        r = requests.get(NNA_API.format(page=page), headers={**UA, "Accept": "application/json"}, timeout=30)
        r.raise_for_status()
        items = (r.json().get("data") or {}).get("news") or []
        for it in items:
            nid = int(it.get("id") or 0)
            newest = max(newest, nid)
            if nid <= last or not it.get("publish_date"):
                continue
            out.append({
                "source": "NNA",
                "url": it.get("url") or f"https://nna-leb.gov.lb/ar/news/short/{nid}",
                "time": iso(datetime.fromtimestamp(int(it["publish_date"]), timezone.utc)),
                "text": (it.get("title") or "")[:1500],
            })
        if items and min(int(i.get("id") or 0) for i in items) <= last:
            break
    seen["nna"] = newest
    return out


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
    del seen_ids[:-1000]
    return out


# ---------- rule-based reading ----------

CLOSE_RE = re.compile(
    r"قطع|يقطع|يقطعون|مقطوع|مقطوعة|إقفال|اقفال|أقفل|اقفل|يقفل|يقفلون|مقفل|أغلق|اغلق|يغلق|إغلاق|اغلاق|مغلق|"
    r"\bblock|\bclosed\b|cut off|shut", re.I)
OPEN_RE = re.compile(
    r"إعادة فتح|اعادة فتح|أعيد فتح|اعيد فتح|أعاد فتح|اعاد فتح|فتح الطريق|فتح طريق|سالكة|"
    r"\breopen|\bopened\b", re.I)
IGNORE_RE = re.compile(
    r"ثلوج|الثلج|الثلوج|تراكم|عاصفة|جليد|الجليد|صقيع|جنازير|رباعية الدفع|رباعي الدفع|غارة|استهداف|"
    r"snow|storm|\bice\b|icy|air ?strike", re.I)
# heavy traffic (any cause); shown in dark red for 2 hours
JAM_RE = re.compile(
    r"زحمة|زحمه|ازدحام|اكتظاظ|حركة (?:ال)?(?:مرور|سير) كثيفة|كثافة (?:في )?(?:ال)?سير|(?:ال)?سير بطيء|"
    r"heavy traffic|congestion|traffic jam|gridlock", re.I)
TRAFFIC_WINDOW = timedelta(hours=2)
REOPEN_WINDOW = timedelta(hours=1)  # a reopened road shows green for an hour, then leaves the map


def fresh(e: dict) -> bool:
    if e.get("status") == "likely_open":  # shown for an hour after the switch, like a reopening
        return now() - parse_iso(e.get("since") or e["t"]) < REOPEN_WINDOW
    age = now() - parse_iso(e["t"])
    return age < {"traffic": TRAFFIC_WINDOW, "reopened": REOPEN_WINDOW}.get(e.get("status"), WINDOW)


# A closure with no new report for 3 hours is checked against live traffic (Google Routes API, if a
# key is set): heavy traffic keeps it on the map as a problem area and it is checked again every hour;
# otherwise it becomes "open, unconfirmed" (status likely_open).
STALE_AFTER = timedelta(hours=3)
CHECK_EVERY = timedelta(hours=1)
ROUTES_KEY = os.environ.get("GOOGLE_ROUTES_KEY", "")
ROUTES_DAILY_CAP = 150  # x 30 days stays under the 5,000 free traffic-aware routes a month
HEAVY_RATIO = 1.5       # trip takes 50%+ longer than with no traffic...
HEAVY_EXTRA_S = 90      # ...and at least 90 s longer


def last_report(e: dict) -> datetime:
    return parse_iso(e.get("last") or e["t"])


def probe_route(path: list, flip: bool) -> tuple[list, list]:
    """A ~2.5 km drive straight through the spot, along the road's direction."""
    (la0, lo0), (la1, lo1) = path[0], path[-1]
    clat, clng = (la0 + la1) / 2, (lo0 + lo1) / 2
    kx = 111.32 * math.cos(math.radians(clat))  # km per degree of longitude here
    dx, dy = (lo1 - lo0) * kx, (la1 - la0) * 111.32
    n = math.hypot(dx, dy) or 1.0
    ux, uy = (dx / n, dy / n) if math.hypot(dx, dy) > 0.05 else (1.0, 0.0)
    a = [clat - 1.25 * uy / 111.32, clng - 1.25 * ux / kx]
    b = [clat + 1.25 * uy / 111.32, clng + 1.25 * ux / kx]
    return (b, a) if flip else (a, b)


def traffic_heavy(e: dict, seen: dict) -> bool | None:
    """True/False from Google's live traffic, or None when no key or today's allowance is used up."""
    if not ROUTES_KEY or not e.get("path"):
        return None
    budget = seen.setdefault("routes", {})
    today = now().date().isoformat()
    if budget.get("day") != today:
        budget.clear()
        budget.update(day=today, n=0)
    if budget["n"] >= ROUTES_DAILY_CAP:
        return None
    flip = bool(e.get("checks", 0) % 2)  # alternate directions between checks
    a, b = probe_route(e["path"], flip)
    budget["n"] += 1
    ll = lambda p: {"location": {"latLng": {"latitude": p[0], "longitude": p[1]}}}
    r = requests.post(
        "https://routes.googleapis.com/directions/v2:computeRoutes",
        headers={"X-Goog-Api-Key": ROUTES_KEY, "X-Goog-FieldMask": "routes.duration,routes.staticDuration"},
        json={"origin": ll(a), "destination": ll(b), "travelMode": "DRIVE", "routingPreference": "TRAFFIC_AWARE"},
        timeout=30)
    r.raise_for_status()
    route = (r.json().get("routes") or [{}])[0]
    dur, base = (float(str(route.get(k, "0s")).rstrip("s")) for k in ("duration", "staticDuration"))
    if not base:
        return None
    return dur >= HEAVY_RATIO * base and dur - base >= HEAVY_EXTRA_S


def check_quiet_closures(entries: list, seen: dict, errors: dict) -> bool:
    changed = False
    for e in entries:
        if e.get("status") != "closed" or now() - last_report(e) < STALE_AFTER:
            continue
        if e.get("checked") and now() - parse_iso(e["checked"]) < CHECK_EVERY:
            continue
        try:
            heavy = traffic_heavy(e, seen)
        except (requests.RequestException, ValueError, KeyError) as exc:
            print(f"routes {e['spot']}: {exc}", file=sys.stderr)
            errors["Google Routes"] = str(exc)[:200]
            heavy = None
        e["checked"] = iso(now())
        e["checks"] = e.get("checks", 0) + 1
        if heavy:
            e["traffic_check"] = "heavy"  # still a problem area; look again in an hour
        else:
            e["status"] = "likely_open"
            e["since"] = iso(now())
            e["traffic_check"] = "clear" if heavy is False else "none"
        changed = True
    return changed
# "President Aoun: ... closing roads on our people ..." is a statement, not a closure report.
# Posts that open with "<speaker>:" are skipped unless the speaker is a traffic/security/news desk.
SPEAKER_RE = re.compile(r"^\W*([^\n:]{2,40}):")
REPORTER_RE = re.compile(
    r"التحكم|المرور|السير|الجيش|امن|أمن|مراسل|مندوب|عاجل|خاص|مصادر|\bTMC\b|army|traffic|urgent|breaking|police", re.I)
CONFIRM_RE = re.compile(
    r"التحكم المروري|غرفة التحكم|(?:ال|لل|بال)جيش|الوكالة الوطنية|\bTMC\b|\barmy\b|\bNNA\b|traffic management", re.I)


ROAD_CTX_RE = re.compile(
    r"طريق|طرق|اوتوستراد|اتوستراد|اوتستراد|جسر|نفق|مستديره|مفرق|ساحه|مدخل|دوار|تقاطع|اتجاه|خط|"
    r"\broad|\bhighway|bridge|tunnel|roundabout|junction|square|entrance|intersection")
# Common words that are also village names somewhere in Lebanon; never match them on their own.
STOP = {
    "الطريق", "طريق", "الجسر", "النفق", "المدخل", "الساحه", "الجيش", "الدوله", "الحكومه", "الشارع", "شارع",
    "الوسط", "المنطقه", "البلده", "الضيعه", "القريه", "المدينه", "العين", "عين", "الحي", "النهر", "نهر", "الجبل",
    "البحر", "السوق", "الكنيسه", "الجامع", "المسجد", "المدرسه", "الجامعه", "المستشفي", "السراي", "البلديه",
    "الاتجاهين", "الاتجاه", "باتجاه", "محتجون", "محتجين", "المحتجين", "مناصرون", "حزب الله", "الامن", "قوي الامن",
    "road", "street", "highway", "bridge", "tunnel", "square", "center", "centre", "main road", "old road",
    "new road", "army", "beirut road", "the road",
    # everyday words that are also Lebanese village names
    "قطع", "فتح", "سير", "حركه", "عام", "العام", "الجسر", "السد", "العين", "الوقف", "القصر", "المرج", "دوار",
    "كفر", "ميل", "حدث", "جناح", "صباح", "جمهور", "سجد", "شمع", "شمعه", "عبا", "بلا", "بان", "جوار", "حوش",
    "روضه", "قلعه", "قريه", "خربه", "خريبه", "بستان", "زيتون", "ريحان", "مينا", "عقبه", "غابه", "غابات",
    "حبوب", "دبل", "جوز", "عين", "عيون", "كنيسه", "قناه", "قنطره", "منتزه", "مزرعه", "المزرعه", "الحرف",
    "القرن", "الفرض", "الخضر", "القبه", "الرام", "البص", "القاع", "حزن", "حام", "تول", "دوق", "هد", "روم",
    "شان", "لالا", "بكا", "عزه", "غزه", "خضر", "صغار", "عميق", "مشرف", "بياض", "ساري", "حلوه", "منصف",
    "الدوليه", "الساحلي", "البحريه", "القديمه", "الجديده", "الشماليه", "الجنوبيه", "الشرقيه", "الغربيه",
    "المطار", "الجامعه اللبنانيه", "اعتصام", "تظاهره", "مسيره", "الجامعه", "المدينه الرياضيه",
}
# a town name only counts when a word like "road", "in", "at" or "entrance" comes just before it
TOWN_CTX_RE = re.compile(
    r"(طريق|طرق|اوتوستراد|اتوستراد|جسر|نفق|مستديره|مفرق|ساحه|مدخل|دوار|تقاطع|عام|بلده|منطقه|مدينه|"
    r"في|عند|قرب|باتجاه|اتجاه|الي|من|بين|حتي|\s[-–]|road|highway|in|at|near|to|from|between|entrance|\s-)\s*\S*\s*$")
SPECIFIC = {"road", "bridge", "tunnel", "junction", "building"}


def norm(s: str) -> str:
    s = s.lower()
    s = re.sub(r"[ً-ْـ]", "", s)  # diacritics, tatweel
    s = s.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي", "ؤ": "و", "ئ": "ي",
                                   "–": " ", "—": " ", "-": " ", "’": "'", "`": "'"}))
    return re.sub(r"\s+", " ", s).strip()


def dist(p, q) -> float:
    return ((p[0] - q[0]) ** 2 + ((p[1] - q[1]) * 0.83) ** 2) ** 0.5  # degrees, ~111 km each


def center(r: dict) -> list:
    if "pt" in r:
        return r["pt"]
    pts = r.get("line") or r.get("path")
    return [sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)]


def extent(r: dict) -> float:
    pts = r.get("line") or r.get("path") or [r["pt"]]
    return max(dist(p, q) for p in pts for q in pts) if len(pts) > 1 else 0.0


def tiny(pt: list) -> list:
    return [[round(pt[0] + 0.0012, 5), round(pt[1] - 0.0012, 5)], [round(pt[0] - 0.0012, 5), round(pt[1] + 0.0012, 5)]]


class Matcher:
    """Finds known places in a line of text: first the hand-made protest spots, then OpenStreetMap places."""

    def __init__(self, gaz: dict, places: list):
        self.recs, index = [], {}
        for key, v in gaz.items():
            if key.startswith("_"):
                continue
            self.recs.append({"key": key, "name": key, "area": v.get("area", ""), "kind": "spot",
                              "path": v["path"], "name_ar": next((a for a in v.get("aliases", []) if re.search(r"[؀-ۿ]", a)), ""),
                              "aliases": v.get("aliases", []), "rally": bool(v.get("rally"))})
        for p in places:
            p = dict(p, key=f"{p['name']}|{p['kind']}", area="")
            self.recs.append(p)
        for i, r in enumerate(self.recs):
            for a in r["aliases"]:
                n = norm(a)
                if len(n.replace(" ", "")) < 3 or n in STOP:
                    continue
                index.setdefault(n, []).append(i)
        self.index = index
        self.town_index = {a: [i for i in ids if self.recs[i]["kind"] == "place"] for a, ids in index.items()}
        self.town_index = {a: ids for a, ids in self.town_index.items() if ids}
        self.rx, self.town_rx = self._regex(index), self._regex(self.town_index)

    @staticmethod
    def _regex(index: dict):
        alts = "|".join(re.escape(a) for a in sorted(index, key=len, reverse=True))
        # optional Arabic prefixes (و ب ل ف ك) glued to the name; no letters right before or after
        return re.compile(r"(?<!\w)(?:[وبلفك]{1,2})?(" + alts + r")(?!\w)") if alts else None

    def find(self, line: str) -> list[dict]:
        """Return placements: dicts with key, name, name_ar, area, path, precision."""
        if not self.rx:
            return []
        hits = [self.index[m.group(1)] for m in self.rx.finditer(norm(line))]
        recs = [[self.recs[i] for i in ids] for ids in hits]
        spots = [r for group in recs for r in group if r["kind"] == "spot"]
        if spots:
            out, seen = [], set()
            for r in spots:
                if r["key"] not in seen:
                    seen.add(r["key"])
                    out.append({"key": r["key"], "name": r["name"], "name_ar": r["name_ar"], "area": r["area"],
                                "path": r["path"], "precision": "spot", "rally": r.get("rally", False)})
            return out
        # towns are looked up on their own too, so "Jounieh highway" still yields Jounieh as an anchor
        nl = norm(line)
        towns = [[self.recs[i] for i in self.town_index[m.group(1)]] for m in self.town_rx.finditer(nl)
                 if TOWN_CTX_RE.search(nl[max(0, m.start() - 30): m.start()])] if self.town_rx else []
        feats = [g for g in recs if g and any(r["kind"] in SPECIFIC for r in g)]
        anchors = self._resolve(towns)
        out = []
        for g in feats:
            cands = [r for r in g if r["kind"] in SPECIFIC]
            if anchors:
                best, bp, bd = None, None, 9e9
                for r in cands:
                    pts = r.get("line") or [r.get("pt")]
                    for i, p in enumerate(pts):
                        d = min(dist(p, a["c"]) for a in anchors)
                        if d < bd:
                            best, bp, bd = r, i, d
                if best and bd < 0.08:  # within ~9 km of the named town
                    pts = best.get("line") or [best["pt"]]
                    seg = pts[max(0, bp - 2): bp + 3]
                    path = seg if len(seg) > 1 else tiny(seg[0])
                    out.append(self._place(best, path, "road", anchors[0]))
                    continue
            small = [r for r in cands if extent(r) < 0.04]
            if len(small) == 1 or (small and max(dist(center(x), center(small[0])) for x in small) < 0.02):
                r = small[0]
                pts = r.get("line") or [r["pt"]]
                out.append(self._place(r, pts if len(pts) > 1 else tiny(pts[0]), "road", None))
        if out:
            return out
        if not anchors or not ROAD_CTX_RE.search(norm(line)):
            return []
        if len(anchors) >= 2 and dist(anchors[0]["c"], anchors[1]["c"]) < 0.35:
            a, b = anchors[0], anchors[1]  # "the X - Y road": draw between the two towns
            name = f"{a['r']['name']} - {b['r']['name']} road"
            return [{"key": name, "name": name, "name_ar": f"{a['r'].get('name_ar', '')} - {b['r'].get('name_ar', '')}".strip(" -"),
                     "area": "", "path": [a["c"], b["c"]], "precision": "between towns"}]
        return [self._place(a["r"], tiny(a["c"]), "town", None) for a in anchors[:3]]

    @staticmethod
    def _resolve(groups: list) -> list[dict]:
        """Pick one location per town name; same-named villages are resolved by closeness to the other names."""
        sure = [g[0] for g in groups if len({tuple(center(r)) for r in g}) == 1 or
                max(dist(center(r), center(g[0])) for r in g) < 0.03]
        out = []
        for g in groups:
            if g[0] in sure:
                r = g[0]
            elif sure:
                r = min(g, key=lambda x: min(dist(center(x), center(s)) for s in sure))
                if min(dist(center(r), center(s)) for s in sure) > 0.15:
                    continue
            else:
                continue
            if all(o["r"] is not r for o in out):
                out.append({"r": r, "c": [round(v, 5) for v in center(r)]})
        return out

    @staticmethod
    def _place(r: dict, path: list, precision: str, anchor) -> dict:
        name = r["name"]
        if anchor is not None and anchor["r"]["name"] not in name:
            name = f"{name}, {anchor['r']['name']}"
        return {"key": f"{r['key']}@{round(path[0][0], 3)},{round(path[0][1], 3)}", "name": name,
                "name_ar": r.get("name_ar", ""), "area": "", "path": path, "precision": precision}


def status_of(text: str) -> str | None:
    o, c = OPEN_RE.search(text), CLOSE_RE.search(text)
    if o and c:
        # "فتح" phrases often also contain a closure word ("re-opened after being blocked"); take the reopening
        return "reopened" if o.start() <= c.start() or "بعد" in text or "after" in text.lower() else None
    return "reopened" if o else "closed" if c else None


def read_post(post: dict, matcher: Matcher) -> tuple[list[dict], bool]:
    """Return (findings, unmatched) for one post."""
    text = post["text"]
    if IGNORE_RE.search(text):
        return [], False
    speaker = SPEAKER_RE.match(text)
    if speaker and not REPORTER_RE.search(speaker.group(1)):
        return [], False
    post_status = status_of(text)
    # outlets often write "التحكّم المروريّ" with diacritics; match without them
    confirmed = post["source"] in ("LBCI", "NNA") or bool(CONFIRM_RE.search(re.sub(r"[ً-ْـ]", "", text)))
    findings = []
    for line in re.split(r"[\n.،؛;]+|\s[-–]{2,}\s", text):
        jam = JAM_RE.search(line)
        # "army closes X ... and heavy traffic from Y to Z": names after the traffic word are traffic, not closures
        parts = [(line[:jam.start()], None), (line[jam.start():], "traffic")] if jam else [(line, None)]
        for part, forced in parts:
            status = forced or status_of(part) or (post_status if not jam else None)
            if not status:
                continue
            for place in matcher.find(part):
                findings.append({**place, "status": status, "confirmed": confirmed})
    # a rally at a known rally square: the square and the roads into it are closed
    if RALLY_RE.search(text) and post_status != "reopened":
        for place in matcher.find(text):
            if place.get("rally") and not any(f["key"] == place["key"] and f["status"] != "traffic" for f in findings):
                findings.append({**place, "status": "closed", "confirmed": confirmed, "cause": "Rally"})
    unmatched = not findings and post_status is not None
    return findings, unmatched


def save_photo(post: dict) -> str | None:
    """Copy a post's photo into docs/photos once; return its path relative to docs/."""
    if not post.get("photo_url"):
        return None
    dest = PHOTOS / post["photo_name"]
    if not dest.exists():
        try:
            r = requests.get(post["photo_url"], headers=UA, timeout=30)
            r.raise_for_status()
            if not r.headers.get("content-type", "").startswith("image/") or len(r.content) > 3_000_000:
                return None
            PHOTOS.mkdir(exist_ok=True)
            dest.write_bytes(r.content)
        except requests.RequestException as exc:
            print(f"photo {post['url']}: {exc}", file=sys.stderr)
            return None
    return f"photos/{dest.name}"


def prune_photos(entries: list) -> None:
    keep = {e["photo"]["src"].split("/")[-1] for e in entries if e.get("photo")}
    for f in PHOTOS.glob("*") if PHOTOS.exists() else []:
        if f.name not in keep:
            f.unlink()
    if os.environ.get("GITHUB_ACTIONS"):
        # the workflow only stages named files; stage new and removed photos here
        subprocess.run(["git", "add", "-A", "docs/photos"], cwd=ROOT, check=False)


def apply_findings(entries: list, post: dict, findings: list) -> bool:
    changed = False
    photo = save_photo(post) if findings else None
    for f in findings:
        if f["status"] == "traffic":
            f = {**f, "key": f["key"] + "#traffic"}  # traffic and closures on the same spot are separate entries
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
            if post["time"] > cur.get("last", cur["t"]):
                cur["last"] = post["time"]  # still being reported: restart the 3-hour quiet clock
                for k in ("checked", "checks", "traffic_check"):
                    cur.pop(k, None)
                changed = True
            if photo and not cur.get("photo"):
                cur["photo"] = {"src": photo, "url": post["url"]}
                changed = True
            continue
        if cur:
            entries.remove(cur)
        note = post["text"][:280]
        if f.get("cause") == "Rally":
            note = "Rally here; roads into the square are likely closed. " + note
        if f["precision"] == "town":
            note = "Placed at the town centre; the exact road is not known. " + note
        entries.append({
            "id": f"{re.sub(r'[^a-z0-9]+', '-', f['key'].lower()).strip('-')[:50]}-{post['time'][:16].replace(':', '')}",
            "spot": f["key"],
            "name": f["name"],
            "name_ar": f["name_ar"],
            "area": f["area"],
            "status": f["status"],
            "confirmed": f["confirmed"],
            "cause": "Traffic" if f["status"] == "traffic" else f.get("cause", "Protest"),
            "precision": f["precision"],
            "t": post["time"],
            "note": note,
            "note_ar": post["text"][:280] if re.search(r"[\u0600-\u06FF]", post["text"]) else "",
            "sources": [src],
            "path": f["path"],
            **({"photo": {"src": photo, "url": post["url"]}} if photo else {}),
        })
        changed = True
    return changed


def main() -> int:
    data = load(DATA, {"entries": []})
    gaz = load(GAZ, {})
    seen = load(SEEN, {"telegram": {}, "rss": []})

    posts, errors = [], {}
    for ch, label in TELEGRAM.items():
        try:
            posts += fetch_telegram(ch, label, seen["telegram"])
        except Exception as exc:  # one bad source should not stop the others
            print(f"telegram {ch}: {exc}", file=sys.stderr)
            errors[ch] = str(exc)[:200]
    for url, label in RSS:
        try:
            posts += fetch_rss(url, label, seen["rss"])
        except Exception as exc:
            print(f"rss {url}: {exc}", file=sys.stderr)
            errors[f"{label} {url.split('/')[-1][:12]}" if label == "LBCI" else label] = str(exc)[:200]
    # NNA's site turns away GitHub's servers (403), so the hourly Claude review reads NNA instead.
    # kept in seen.json so a failing source is visible without opening the Actions log
    seen["errors"] = errors
    by_src = {}
    for p_ in posts:
        by_src[p_["source"]] = by_src.get(p_["source"], 0) + 1
    print("new posts by source:", by_src)

    cutoff = now() - WINDOW
    posts = [p for p in posts if parse_iso(p["time"]) >= cutoff
             and (ROAD_WORDS.search(p["text"]) or RALLY_RE.search(p["text"]))]
    entries = [e for e in data.get("entries", []) if fresh(e)]
    changed = len(entries) != len(data.get("entries", []))
    print(f"{len(posts)} new road-related posts")

    matcher = Matcher(gaz, load(PLACES, []))
    unmatched = load(UNMATCHED, [])
    for post in sorted(posts, key=lambda p: p["time"]):
        findings, miss = read_post(post, matcher)
        changed |= apply_findings(entries, post, findings)
        if miss:
            unmatched.append(post)
    changed |= check_quiet_closures(entries, seen, errors)
    kept = [e for e in entries if fresh(e)]  # e.g. a reopening reported more than an hour late
    changed |= len(kept) != len(entries)
    entries = kept
    unmatched = [p for p in unmatched if parse_iso(p["time"]) >= cutoff][-200:]
    save(UNMATCHED, unmatched)
    prune_photos(entries)

    last = data.get("generated_at")
    stale = not last or now() - parse_iso(last) >= HEARTBEAT
    if changed or stale:
        entries.sort(key=lambda e: e["t"], reverse=True)
        save(DATA, {"generated_at": iso(now()), "window_hours": 12, "entries": entries})
    save(SEEN, seen)
    return 0


if __name__ == "__main__":
    sys.exit(main())
