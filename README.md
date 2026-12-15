# Lebanon road closures map

A public map of roads closed by protests in Lebanon over the last 12 hours. Red is closed (solid when confirmed by the traffic room, the army, NNA or LBCI; dashed when it is an early Telegram alert), green is reopened.

- `docs/` is the site (GitHub Pages, branch `main`, folder `/docs`). The page re-reads `docs/data.json` every 2 minutes.
- `scanner/scan.py` runs every few minutes from GitHub Actions. It reads the Telegram previews of Bint Jbeil News and Nabatieh Online plus LBCI's RSS, keeps posts that mention roads, and asks Claude to turn them into map entries. Road lines are approximate; known spots live in `scanner/gazetteer.json`.
- Needs one repository secret: `ANTHROPIC_API_KEY`.

This is not live traffic. Confirm locally before driving.
