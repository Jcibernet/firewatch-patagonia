# Firewatch Patagonia

Interactive real-time wildfire map for Argentina and Chile, built on NASA FIRMS satellite data.

## Features

- Active fire visualization with severity classification (Critical, High, Moderate, Low)
- Timeline with playback to watch fire evolution over time
- Night-time detection (fires more likely to be intentional)
- Road-proximity analysis to surface suspicious patterns of intentional fires
- Filters by severity and detection type
- Multiple map layers (Tactical, Satellite with roads/labels, Terrain)
- Global Esri satellite base layer by default; fires scoped to Argentina/Chile
- One-click button to open the map center in Google Maps
- Viewport-bbox fire loading for smoother rendering and smaller payloads
- Initial onboarding with a guide to layers, intensities/night fires and analysis
- Optional observability with Sentry on backend and frontend

## Tech stack

- **Backend**: FastAPI + Python
- **Frontend**: Leaflet.js + Vanilla JS
- **Data**: NASA FIRMS (VIIRS SNPP, VIIRS NOAA20, MODIS)
- **Persistence**: PostgreSQL (optional — history, cache, logs)
- **Road analysis**: OpenStreetMap Overpass API
- **Observability**: Sentry (optional, `SENTRY_DSN`)
- **Deploy**: Railway

## Local setup

```bash
# Clone the repository
git clone https://github.com/Jcibernet/firewatch-patagonia.git
cd firewatch-patagonia

# Install dependencies (using uv)
uv sync

# Set the required API key (free, personal — get one at
# https://firms.modaps.eosdis.nasa.gov/api/)
export NASA_FIRMS_KEY=your_key_here

# Run
uv run uvicorn main:app --reload
```

Open http://localhost:8000

## Environment variables

All configuration is read via environment variables (`get_osenv` in `main.py`).
Nothing is hardcoded.

- `NASA_FIRMS_KEY`: NASA FIRMS API key (**required** — fire endpoints fail without it)
- `PORT`: Server port (default: 8000)
- `DATABASE_URL`: Optional PostgreSQL for history/cache/logs (graceful degradation if unset)
- `ADMIN_API_KEY`: Protects admin endpoints (cache-stats, clear cache)
- `SENTRY_DSN`: Optional Sentry DSN (backend + frontend)
- `SENTRY_ENVIRONMENT`: Sentry environment (`production`, `development`, etc.)
- `SENTRY_RELEASE`: Optional version/release tag for Sentry

## API endpoints

- `GET /api/fires?days=2&min_confidence=nominal` — active fires
- `GET /api/fires?date_from=2026-06-17&date_to=2026-06-18&min_lat=-45&max_lat=-40&min_lng=-72&max_lng=-68` — fires by date range and bbox
- `GET /api/analyze-roads?lat=-42.7&lng=-71.6&radius_km=20` — road-proximity analysis
- `GET /health` — healthcheck with DB/NASA/Sentry status
- `GET /api/config` — public frontend config (includes public Sentry DSN if configured)

## Performance & security notes

- The frontend requests fires by visible bbox + margin, clipped to Argentina/Chile.
- The satellite base map is global, but fire data covers Argentina/Chile only.
- Default period: 7 days on desktop, 48h on mobile.
- On mobile the initial minimum bbox is wider to avoid empty screens on small viewports.
- Road-proximity analysis should be centered on the area of interest; the UI caps it at 20 km.
- The backend validates bbox and date ranges and applies parameterized SQL filters.
- Maximum date range for `/api/fires` with DB is 31 days.
- Sentry activates only if `SENTRY_DSN` is set; no secrets are hardcoded, and query/hash are scrubbed from URLs before reporting events.

## License

MIT
