"""Build scanner/places.json from OpenStreetMap: every named town, neighbourhood, road,
bridge, tunnel, roundabout and square in Lebanon, with Arabic and English names.

Runs from GitHub Actions (build-places.yml), weekly and on demand. Free: uses the public
Overpass API. The scanner falls back to these places when a post names a spot that is not
in the hand-made gazetteer.json.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import requests

OUT = Path(__file__).resolve().parent / "places.json"
ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]

QUERY = """
[out:json][timeout:300];
area["ISO3166-1"="LB"][admin_level=2]->.lb;
(
  node["place"~"^(city|town|village|suburb|quarter|neighbourhood|hamlet|square)$"]["name"](area.lb);
  way["highway"~"^(motorway|trunk|primary|secondary|tertiary|motorway_link|trunk_link|primary_link)$"]["name"](area.lb);
  way["bridge"]["name"](area.lb);
  way["tunnel"]["name"](area.lb);
  way["junction"="roundabout"]["name"](area.lb);
  node["junction"]["name"](area.lb);
  node["highway"~"^(motorway_junction|traffic_signals)$"]["name"](area.lb);
  way["place"="square"]["name"](area.lb);
  node["amenity"~"^(townhall|courthouse)$"]["name"](area.lb);
  way["amenity"~"^(townhall|courthouse)$"]["name"](area.lb);
);
out tags geom;
"""

NAME_TAGS = ("name", "name:ar", "name:en", "alt_name", "alt_name:ar", "alt_name:en", "old_name", "short_name", "name:fr")


def fetch() -> dict:
    last = None
    for url in ENDPOINTS:
        for attempt in range(2):
            try:
                r = requests.post(url, data={"data": QUERY}, timeout=360,
                                  headers={"User-Agent": "road-closures-map/1.0"})
                r.raise_for_status()
                return r.json()
            except Exception as exc:  # try next mirror
                last = exc
                print(f"{url}: {exc}", file=sys.stderr)
                time.sleep(10)
    raise SystemExit(f"all Overpass endpoints failed: {last}")


def kind_of(tags: dict) -> str:
    if "place" in tags:
        return "place"
    if tags.get("junction") or tags.get("highway") in ("motorway_junction", "traffic_signals"):
        return "junction"
    if "bridge" in tags:
        return "bridge"
    if "tunnel" in tags:
        return "tunnel"
    if "amenity" in tags:
        return "building"
    return "road"


def thin(pts: list, step: float = 0.003, cap: int = 60) -> list:
    """Keep roughly one point every ~300 m, at most `cap` points, rounded to ~1 m."""
    kept = []
    for lat, lng in pts:
        if not kept or abs(lat - kept[-1][0]) + abs(lng - kept[-1][1]) >= step:
            kept.append([round(lat, 5), round(lng, 5)])
    if len(kept) > cap:
        kept = kept[:: len(kept) // cap + 1]
    return kept


def main() -> None:
    data = fetch()
    places: dict[str, dict] = {}
    for el in data.get("elements", []):
        tags = el.get("tags", {})
        if el["type"] == "node":
            pts = [[el["lat"], el["lon"]]]
        else:
            pts = [[p["lat"], p["lon"]] for p in el.get("geometry", [])]
        if not pts:
            continue
        names = set()
        for t in NAME_TAGS:
            for n in str(tags.get(t, "")).split(";"):
                n = n.strip()
                if len(n) >= 3:
                    names.add(n)
        if not names:
            continue
        en = tags.get("name:en") or tags.get("name")
        k = kind_of(tags)
        # places are single nodes and villages share names, so keep each one; merge road pieces by name
        key = f"{el['type']}{el['id']}" if k in ("place", "junction", "building") else f"{en}|{k}"
        p = places.setdefault(key, {"name": en, "name_ar": tags.get("name:ar", ""), "kind": kind_of(tags),
                                    "aliases": set(), "pts": []})
        p["aliases"] |= names
        p["pts"] += pts
    out = []
    for p in places.values():
        pts = thin(p["pts"])
        rec = {"name": p["name"], "name_ar": p["name_ar"], "kind": p["kind"], "aliases": sorted(p["aliases"])}
        if len(pts) == 1:
            rec["pt"] = pts[0]
        else:
            rec["line"] = pts
        out.append(rec)
    out.sort(key=lambda x: (x["kind"], x["name"]))
    OUT.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")).replace("},{", "},\n{"), encoding="utf-8")
    print(f"wrote {len(out)} places")


if __name__ == "__main__":
    main()
