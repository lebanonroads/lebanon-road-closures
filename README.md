# Lebanon road closures map

A public map of roads closed by protests in Lebanon over the last 12 hours. Red is closed (solid when confirmed by the traffic room, the army, NNA or LBCI; dashed when it is an early Telegram alert), green is reopened, dark red is heavy traffic reported in the last 2 hours. The page has English and Arabic (button at the top, or add `#ar` to the link).

- `docs/` is the site (GitHub Pages, branch `main`, folder `/docs`). The page re-reads `docs/data.json` every 2 minutes.
- `scanner/scan.py` runs every few minutes from GitHub Actions. It reads the Telegram previews of Bint Jbeil News, Nabatieh Online, Lebanon Debate and MTV Lebanon plus LBCI's RSS and matches closure/reopening words against known spots in `scanner/gazetteer.json` (Arabic and English aliases, approximate road lines). Free, no API key.
- When a post names a place that isn't a known protest spot, the scanner falls back to `scanner/places.json`: every named town, neighbourhood, road, bridge, tunnel and roundabout in Lebanon from OpenStreetMap (Arabic and English names), rebuilt weekly by `build-places.yml`.
- Road posts it still can't place are saved in `state/unmatched.json`. An hourly Claude review reads them, adds new spots and aliases to the gazetteer, and fixes mistakes in `docs/data.json`.

This is not live traffic. Confirm locally before driving.
