from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import PlainTextResponse, Response
import httpx
from datetime import date, datetime, timezone
import asyncio
import math
import os
import json
import hashlib
import hmac
import logging
from typing import Optional
from pathlib import Path
from collections import defaultdict
import heapq
import time
import random

# Load .env for local development. In Railway/prod the vars come from the
# environment, so a missing python-dotenv or .env file is a no-op.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("patagoniafires")


def get_osenv(name, default=None, required=False):
    """Read an env var. If required and unset, warn once (endpoints degrade)."""
    value = os.environ.get(name, default)
    if required and not value:
        logger.warning("%s not set - dependent endpoints will fail", name)
    return value


try:
    import asyncpg
except ImportError:
    asyncpg = None

try:
    import sentry_sdk
    from sentry_sdk.integrations.fastapi import FastApiIntegration
except ImportError:
    sentry_sdk = None
    FastApiIntegration = None

# Puerto configurable para Railway/deployment
PORT = int(get_osenv("PORT", 8000))

# Admin API key for protected endpoints (set in Railway environment)
ADMIN_API_KEY = get_osenv("ADMIN_API_KEY")

# PostgreSQL (optional - graceful degradation if not set)
DATABASE_URL = get_osenv("DATABASE_URL")
db_pool: Optional[object] = None  # asyncpg.Pool when connected
SENTRY_DSN = get_osenv("SENTRY_DSN")
SENTRY_ENVIRONMENT = get_osenv("SENTRY_ENVIRONMENT", get_osenv("ENVIRONMENT", "production"))
SENTRY_RELEASE = get_osenv("SENTRY_RELEASE")


def scrub_sentry_event(event, hint):
    request = event.get("request")
    if request:
        request.pop("query_string", None)
        url = request.get("url")
        if url:
            request["url"] = url.split("?", 1)[0].split("#", 1)[0]
    return event

if SENTRY_DSN and sentry_sdk:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        environment=SENTRY_ENVIRONMENT,
        release=SENTRY_RELEASE,
        integrations=[FastApiIntegration()],
        traces_sample_rate=0.0,
        send_default_pii=False,
        before_send=scrub_sentry_event,
    )


def check_admin_auth(request: Request):
    """Check if request has valid admin API key. Raises 401 if not."""
    if not ADMIN_API_KEY:
        # No key configured = admin endpoints disabled
        raise HTTPException(status_code=403, detail="Admin endpoints disabled")

    provided_key = request.headers.get("X-Admin-Key")
    if not provided_key or not hmac.compare_digest(provided_key, ADMIN_API_KEY):
        raise HTTPException(status_code=401, detail="Unauthorized")


# ============ RATE LIMITING ============
# Generous limits - only triggers on obvious abuse

RATE_LIMITS = {
    "/api/fires": {"requests": 60, "window": 60},        # 60/min - 1 per second avg
    "/api/analyze-roads": {"requests": 20, "window": 60}, # 20/min - heavy endpoint
    "default": {"requests": 120, "window": 60}            # 120/min general
}

# Track requests: { ip: { endpoint: [(timestamp, ...)] } }
request_tracker: dict = defaultdict(lambda: defaultdict(list))
last_tracker_cleanup: float = 0
TRACKER_CLEANUP_INTERVAL = 300  # Clean up stale IPs every 5 minutes

def get_client_ip(request: Request) -> str:
    """Get client IP, considering proxies."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"

def cleanup_stale_ips():
    """Remove IPs with no recent activity to prevent memory leaks."""
    global last_tracker_cleanup
    now = time.time()

    if now - last_tracker_cleanup < TRACKER_CLEANUP_INTERVAL:
        return

    last_tracker_cleanup = now
    max_window = max(l["window"] for l in RATE_LIMITS.values())
    stale_ips = []

    for ip, endpoints in list(request_tracker.items()):
        # Check if all endpoints for this IP are stale
        all_stale = True
        for endpoint, timestamps in list(endpoints.items()):
            fresh = [t for t in timestamps if now - t < max_window]
            if fresh:
                all_stale = False
            else:
                del endpoints[endpoint]  # Remove stale endpoint
        if all_stale or not endpoints:
            stale_ips.append(ip)

    for ip in stale_ips:
        del request_tracker[ip]

    if stale_ips:
        logger.debug(f"Rate limiter cleanup: removed {len(stale_ips)} stale IPs")


def check_rate_limit(request: Request, endpoint: str) -> bool:
    """Check if request should be rate limited. Returns True if blocked."""
    # Periodic cleanup of stale IPs
    cleanup_stale_ips()

    ip = get_client_ip(request)
    now = time.time()

    # Get limits for this endpoint
    limits = RATE_LIMITS.get(endpoint, RATE_LIMITS["default"])
    window = limits["window"]
    max_requests = limits["requests"]

    # Clean old entries and count recent requests
    tracker = request_tracker[ip][endpoint]
    request_tracker[ip][endpoint] = [t for t in tracker if now - t < window]

    if len(request_tracker[ip][endpoint]) >= max_requests:
        return True  # Blocked

    request_tracker[ip][endpoint].append(now)
    return False  # Allowed

def rate_limit_response():
    """Return 429 Too Many Requests."""
    raise HTTPException(
        status_code=429,
        detail="Límite de requests excedido. Tranquilo, los incendios no se van a ir a ningún lado."
    )

# ============ ROAD DATA CACHE ============
# In-memory cache with file backup for persistence across restarts

CACHE_DIR = Path("cache")
CACHE_DIR.mkdir(exist_ok=True)
ROADS_CACHE_FILE = CACHE_DIR / "roads_cache.json"
ROADS_CACHE_TTL_HOURS = 24  # Roads don't change often
MAX_CACHE_REGIONS = 10  # Limit cache size to prevent memory issues

# In-memory cache: { cache_key: { "data": {...}, "timestamp": float } }
roads_cache: dict = {}

def load_cache_from_disk():
    """Load road cache from disk on startup, respecting max size."""
    global roads_cache
    try:
        if ROADS_CACHE_FILE.exists():
            with open(ROADS_CACHE_FILE, 'r') as f:
                loaded = json.load(f)

            # Only keep most recent entries up to MAX_CACHE_REGIONS
            if len(loaded) > MAX_CACHE_REGIONS:
                sorted_keys = sorted(loaded.keys(), key=lambda k: loaded[k].get("timestamp", 0), reverse=True)
                roads_cache = {k: loaded[k] for k in sorted_keys[:MAX_CACHE_REGIONS]}
                logger.info(f"Loaded {len(roads_cache)} cached regions (trimmed from {len(loaded)})")
            else:
                roads_cache = loaded
                logger.info(f"Loaded {len(roads_cache)} cached road regions from disk")
    except Exception as e:
        logger.error(f"Could not load cache from disk: {e}")
        roads_cache = {}

def save_cache_to_disk():
    """Persist road cache to disk."""
    try:
        with open(ROADS_CACHE_FILE, 'w') as f:
            json.dump(roads_cache, f)
    except Exception as e:
        logger.error(f"Could not save cache to disk: {e}")

def get_cache_key(bbox: tuple) -> str:
    """Generate cache key from bbox, rounded for better cache hits."""
    # Round to 0.1 degree (~11km) for cache key to allow some reuse
    south, west, north, east = bbox
    rounded = (
        round(south, 1),
        round(west, 1),
        round(north, 1),
        round(east, 1)
    )
    return hashlib.md5(str(rounded).encode()).hexdigest()[:12]

def get_cached_roads(bbox: tuple) -> Optional[dict]:
    """Get roads from cache if available and not expired."""
    key = get_cache_key(bbox)
    if key in roads_cache:
        cached = roads_cache[key]
        age_hours = (datetime.now(timezone.utc).timestamp() - cached["timestamp"]) / 3600
        if age_hours < ROADS_CACHE_TTL_HOURS:
            logger.info(f"Cache HIT for {key} (age: {age_hours:.1f}h)")
            return cached["data"]
        else:
            logger.info(f"Cache EXPIRED for {key} (age: {age_hours:.1f}h)")
            del roads_cache[key]
    return None

def set_cached_roads(bbox: tuple, data: dict):
    """Store roads in L1 memory cache with LRU eviction, and L2 DB cache."""
    key = get_cache_key(bbox)

    # Evict oldest entries if cache is full (LRU)
    while len(roads_cache) >= MAX_CACHE_REGIONS:
        oldest_key = min(roads_cache.keys(), key=lambda k: roads_cache[k]["timestamp"])
        logger.info(f"Cache EVICT {oldest_key} (LRU)")
        del roads_cache[oldest_key]

    roads_cache[key] = {
        "data": data,
        "timestamp": datetime.now(timezone.utc).timestamp()
    }
    logger.info(f"Cache SET for {key} ({len(roads_cache)}/{MAX_CACHE_REGIONS} regions)")

    # Save to disk (fallback when no DB)
    if not db_pool:
        save_cache_to_disk()
    else:
        # Save to DB L2 cache (non-blocking)
        asyncio.create_task(db_set_cached_roads(key, data))

# Load cache on module import
load_cache_from_disk()


# ============ DATABASE ============

async def db_init(pool):
    """Create tables if they don't exist."""
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fires (
                id BIGSERIAL PRIMARY KEY,
                lat DOUBLE PRECISION NOT NULL,
                lng DOUBLE PRECISION NOT NULL,
                brightness DOUBLE PRECISION DEFAULT 0,
                frp DOUBLE PRECISION DEFAULT 0,
                confidence VARCHAR(10) NOT NULL,
                confidence_pct SMALLINT NOT NULL,
                acq_date DATE NOT NULL,
                acq_time SMALLINT NOT NULL,
                satellite VARCHAR(30),
                daynight CHAR(1) DEFAULT 'D',
                source VARCHAR(20),
                severity_score SMALLINT DEFAULT 0,
                severity VARCHAR(10),
                fetched_at TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE(lat, lng, acq_date, acq_time)
            );
            CREATE INDEX IF NOT EXISTS idx_fires_acq_date ON fires(acq_date DESC, acq_time DESC);
            CREATE INDEX IF NOT EXISTS idx_fires_severity ON fires(severity);
            CREATE INDEX IF NOT EXISTS idx_fires_location ON fires(lat, lng);
            CREATE INDEX IF NOT EXISTS idx_fires_daynight ON fires(daynight) WHERE daynight = 'N';

            CREATE TABLE IF NOT EXISTS roads_cache (
                cache_key VARCHAR(12) PRIMARY KEY,
                data JSONB NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS analysis_logs (
                id SERIAL PRIMARY KEY,
                lat DOUBLE PRECISION,
                lng DOUBLE PRECISION,
                radius_km DOUBLE PRECISION,
                fires_analyzed INT,
                fires_near_roads_pct REAL,
                fires_near_endpoints_pct REAL,
                suspicion_level VARCHAR(20),
                interpretation TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS tweet_alerts (
                id SERIAL PRIMARY KEY,
                cluster_id VARCHAR(64) UNIQUE NOT NULL,
                center_lat DOUBLE PRECISION,
                center_lng DOUBLE PRECISION,
                fire_count INT,
                night_count INT,
                suspicion_level VARCHAR(20),
                interpretation TEXT,
                tweet_text TEXT,
                tweet_id VARCHAR(30),
                tweet_url TEXT,
                shareable_url TEXT,
                status VARCHAR(20) DEFAULT 'pending',
                error_message TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                tweeted_at TIMESTAMPTZ
            );
        """)
    logger.info("Database tables initialized")


async def store_fires_to_db(fires: list):
    """Bulk insert high+critical fires into DB, ignoring duplicates."""
    if not db_pool or not fires:
        return
    # Only persist high and critical severity fires
    significant = [f for f in fires if f.get("severity") in ("high", "critical")]
    if not significant:
        logger.debug(f"No high/critical fires to store (filtered {len(fires)} total)")
        return
    try:
        async with db_pool.acquire() as conn:
            await conn.executemany("""
                INSERT INTO fires (lat, lng, brightness, frp, confidence, confidence_pct,
                                   acq_date, acq_time, satellite, daynight, source,
                                   severity_score, severity)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
                ON CONFLICT (lat, lng, acq_date, acq_time) DO NOTHING
            """, [
                (
                    f["lat"], f["lng"], f.get("brightness", 0), f.get("frp", 0),
                    f["confidence"], f["confidence_pct"],
                    datetime.strptime(f["acq_date"], "%Y-%m-%d").date(),
                    f["acq_time"],
                    f.get("satellite", ""), f.get("daynight", "D"), f.get("source", ""),
                    f.get("severity_score", 0), f.get("severity", "low"),
                )
                for f in significant
            ])
        logger.info(f"Stored {len(significant)} high/critical fires to DB (of {len(fires)} total, dupes ignored)")
    except Exception as e:
        logger.error(f"Error storing fires to DB: {e}")


async def log_analysis_to_db(lat, lng, radius_km, fires_analyzed,
                              fires_near_roads_pct, fires_near_endpoints_pct,
                              suspicion_level, interpretation):
    """Log an analysis result to DB."""
    if not db_pool:
        return
    try:
        async with db_pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO analysis_logs (lat, lng, radius_km, fires_analyzed,
                    fires_near_roads_pct, fires_near_endpoints_pct,
                    suspicion_level, interpretation)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """, lat, lng, radius_km, fires_analyzed,
                fires_near_roads_pct, fires_near_endpoints_pct,
                suspicion_level, interpretation)
    except Exception as e:
        logger.error(f"Error logging analysis to DB: {e}")


async def db_get_cached_roads(cache_key: str) -> Optional[dict]:
    """Get roads from DB cache (L2)."""
    if not db_pool:
        return None
    try:
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT data, created_at FROM roads_cache
                WHERE cache_key = $1
                AND created_at > NOW() - INTERVAL '24 hours'
            """, cache_key)
            if row:
                return json.loads(row["data"]) if isinstance(row["data"], str) else row["data"]
    except Exception as e:
        logger.error(f"Error reading roads cache from DB: {e}")
    return None


async def db_set_cached_roads(cache_key: str, data: dict):
    """Store roads in DB cache (L2)."""
    if not db_pool:
        return
    try:
        async with db_pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO roads_cache (cache_key, data, created_at)
                VALUES ($1, $2::jsonb, NOW())
                ON CONFLICT (cache_key)
                DO UPDATE SET data = $2::jsonb, created_at = NOW()
            """, cache_key, json.dumps(data))
            # Purge expired rows: reads already ignore them (TTL filter), so they'd
            # accumulate forever otherwise. Mirrors L1's eviction on the DB level.
            await conn.execute(
                f"DELETE FROM roads_cache WHERE created_at < NOW() - INTERVAL '{ROADS_CACHE_TTL_HOURS} hours'"
            )
    except Exception as e:
        logger.error(f"Error writing roads cache to DB: {e}")


FETCH_INTERVAL_SECONDS = 30 * 60  # 30 minutes
_fetch_task: Optional[asyncio.Task] = None

PREWARM_MAX_ZONES = 8        # Top-N busiest clusters to pre-warm per day
PREWARM_RADIUS_KM = 30       # Matches the radius used by cluster road analysis
_last_prewarm_date: Optional[str] = None


async def prewarm_roads_cache(fires: list):
    """Once per day, warm the roads cache (L2/Neon) for the busiest fire zones.

    Roads change rarely (TTL 24h) so warming once a day is enough. This moves the
    slow first Overpass fetch off the user's request: when someone analyzes an
    active zone, roads are already cached instead of paying a 90-127s cold fetch
    that would hit Cloudflare's ~100s 524 limit.

    ponytail: heuristic — warms cluster-center bboxes, not every possible user
    bbox. The 0.1° cache key (~11km) gives nearby reuse; zones far from any
    cluster still pay a (now short-timeout) cold fetch. Upgrade path: warm the
    exact bboxes of recent /api/analyze-roads requests from analysis_logs.
    """
    global _last_prewarm_date
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _last_prewarm_date == today:
        return

    try:
        from alerts import cluster_fires
        clusters = cluster_fires([f for f in fires if f.get("severity") in ("critical", "high", "moderate")])
    except Exception as e:
        logger.error(f"Prewarm: clustering failed: {e}")
        return

    if not clusters:
        _last_prewarm_date = today  # nothing to warm today; don't retry every cycle
        return

    zones = clusters[:PREWARM_MAX_ZONES]
    logger.info(f"Prewarm: warming roads for {len(zones)} zone(s)")
    warmed = 0
    async with httpx.AsyncClient() as client:
        for c in zones:
            lat, lng = c["center_lat"], c["center_lng"]
            delta_lat = PREWARM_RADIUS_KM / 111 * 1.2
            delta_lng = (PREWARM_RADIUS_KM / 111) / abs(math.cos(math.radians(lat))) * 1.2
            bbox = (lat - delta_lat, lng - delta_lng, lat + delta_lat, lng + delta_lng)
            try:
                # Long timeout here: background path has no Cloudflare in front.
                await fetch_roads_combined(bbox, client, overpass_timeout=90.0)
                warmed += 1
            except Exception as e:
                logger.warning(f"Prewarm: zone {lat:.2f},{lng:.2f} failed: {e}")

    _last_prewarm_date = today
    logger.info(f"Prewarm: done ({warmed}/{len(zones)} zones warmed)")


async def periodic_fire_fetch():
    """Background task: fetch fires from NASA every 30 min and store in DB."""
    while True:
        try:
            logger.info("Background fetch: fetching fires from NASA...")
            # Fetch with low confidence to capture everything, 2 days for overlap
            response = await get_fires(days=2, min_confidence="low")
            fires = response.get("fires", [])
            if fires:
                await store_fires_to_db(fires)
                logger.info(f"Background fetch: stored {len(fires)} fires")
                # Warm roads cache for busy zones (once/day, no-op rest of the day)
                try:
                    await prewarm_roads_cache(fires)
                except Exception as e:
                    logger.error(f"Prewarm failed (non-fatal): {e}")
                # Check for suspicious clusters and send Twitter alerts
                try:
                    from alerts import check_and_send_alerts
                    await check_and_send_alerts(fires, db_pool)
                except Exception as e:
                    logger.error(f"Alert check failed (non-fatal): {e}")
            else:
                logger.warning("Background fetch: no fires returned")
        except Exception as e:
            logger.error(f"Background fetch error: {e}")

        await asyncio.sleep(FETCH_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app):
    """Startup/shutdown: manage DB pool and background tasks."""
    global db_pool, _fetch_task
    if DATABASE_URL and asyncpg:
        try:
            db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10)
            await db_init(db_pool)
            logger.info("Connected to PostgreSQL")
            # Start background fetch task
            _fetch_task = asyncio.create_task(periodic_fire_fetch())
            logger.info("Background fire fetch task started (every 30 min)")
        except Exception as e:
            logger.error(f"Could not connect to PostgreSQL: {e}")
            db_pool = None
    else:
        if not DATABASE_URL:
            logger.warning("DATABASE_URL not set - running without database")
        elif not asyncpg:
            logger.warning("asyncpg not installed - running without database")

    yield

    if _fetch_task:
        _fetch_task.cancel()
        try:
            await _fetch_task
        except asyncio.CancelledError:
            pass
        logger.info("Background fetch task stopped")
    if db_pool:
        await db_pool.close()
        logger.info("Database pool closed")


app = FastAPI(title="Argentina Fire API", lifespan=lifespan)

app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

MAP_KEY = get_osenv("NASA_FIRMS_KEY", required=True)
ARGENTINA_BBOX = "-73.5,-55.5,-53.5,-21.5"
MAX_FIRE_BBOX_AREA_DEG2 = 3000
MAX_FIRE_BBOX_LAT_SPAN = 55
MAX_FIRE_BBOX_LNG_SPAN = 90
MAX_FIRE_DATE_RANGE_DAYS = 31
# Hard cap on fires returned to the client; protects payload + browser render.
MAX_FIRES_RESPONSE = 4000


def validate_fire_bbox(
    min_lat: Optional[float],
    max_lat: Optional[float],
    min_lng: Optional[float],
    max_lng: Optional[float],
) -> Optional[tuple[float, float, float, float]]:
    values = (min_lat, max_lat, min_lng, max_lng)
    if all(v is None for v in values):
        return None
    if any(v is None for v in values):
        raise HTTPException(status_code=400, detail="Incomplete bbox")
    if not all(math.isfinite(v) for v in values):
        raise HTTPException(status_code=400, detail="Invalid bbox")
    if not (-90 <= min_lat <= 90 and -90 <= max_lat <= 90 and -180 <= min_lng <= 180 and -180 <= max_lng <= 180):
        raise HTTPException(status_code=400, detail="BBox out of range")
    if min_lat >= max_lat or min_lng >= max_lng:
        raise HTTPException(status_code=400, detail="Invalid bbox order")

    lat_span = max_lat - min_lat
    lng_span = max_lng - min_lng
    if lat_span > MAX_FIRE_BBOX_LAT_SPAN or lng_span > MAX_FIRE_BBOX_LNG_SPAN or lat_span * lng_span > MAX_FIRE_BBOX_AREA_DEG2:
        raise HTTPException(status_code=400, detail="BBox too large; zoom in")
    return min_lat, max_lat, min_lng, max_lng


def validate_fire_date_range(date_from: str, date_to: str) -> tuple[date, date]:
    try:
        from_date = datetime.strptime(date_from, "%Y-%m-%d").date()
        to_date = datetime.strptime(date_to, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format")
    if from_date > to_date:
        raise HTTPException(status_code=400, detail="Invalid date range")
    if (to_date - from_date).days > MAX_FIRE_DATE_RANGE_DAYS:
        raise HTTPException(status_code=400, detail=f"Date range too large; max {MAX_FIRE_DATE_RANGE_DAYS} days")
    return from_date, to_date


# Grid cell size (degrees) per zoom level for downsampling low/moderate fires.
# Smaller zoom (more zoomed out) -> larger cell -> more aggressive collapse.
# Zoom >= 10 keeps full detail (cell None).
def _downsample_cell_deg(zoom: float) -> Optional[float]:
    if zoom >= 10:
        return None
    if zoom >= 8:
        return 0.02
    if zoom >= 6:
        return 0.05
    if zoom >= 5:
        return 0.1
    return 0.2


def downsample_fires(fires: list[dict], zoom: Optional[float]) -> list[dict]:
    """Reduce fire count for zoomed-out views without losing what matters.

    Always keeps every critical/high fire. Collapses moderate/low fires to one
    representative per grid cell (the highest severity_score). Returns the full
    list unchanged when zoomed in (cell is None) or already under the cap.

    ponytail: grid-cell collapse, O(n). Ceiling: cell sizes are hand-tuned per
    zoom; if a single cell still holds thousands of low fires it returns 1 of
    them. Upgrade path = weighted sampling per cell if density complaints appear.
    """
    cell = _downsample_cell_deg(zoom) if zoom is not None else None
    if cell is None:
        return fires[:MAX_FIRES_RESPONSE] if len(fires) > MAX_FIRES_RESPONSE else fires

    kept = [f for f in fires if f["severity"] in ("critical", "high")]
    best_in_cell: dict[tuple[int, int], dict] = {}
    for f in fires:
        if f["severity"] in ("critical", "high"):
            continue
        key = (int(f["lat"] / cell), int(f["lng"] / cell))
        cur = best_in_cell.get(key)
        if cur is None or f["severity_score"] > cur["severity_score"]:
            best_in_cell[key] = f

    kept.extend(best_in_cell.values())
    if len(kept) > MAX_FIRES_RESPONSE:
        kept.sort(key=lambda f: f["severity_score"], reverse=True)
        kept = kept[:MAX_FIRES_RESPONSE]
    return kept


@app.get("/health")
async def health():
    """Health check endpoint for Railway and monitoring."""
    status = {"status": "ok", "nasa_key": bool(MAP_KEY), "sentry": bool(SENTRY_DSN)}
    if db_pool:
        try:
            async with db_pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
            status["db"] = "connected"
        except Exception:
            status["db"] = "error"
            status["status"] = "degraded"
    else:
        status["db"] = "unavailable"
    return status


@app.get("/api/config")
async def public_config():
    """Public browser config. Sentry DSNs are intentionally public identifiers."""
    return {
        "sentry_dsn": SENTRY_DSN,
        "sentry_environment": SENTRY_ENVIRONMENT,
        "sentry_release": SENTRY_RELEASE,
    }

SOURCES = {
    "viirs_snpp": "VIIRS_SNPP_NRT",
    "viirs_noaa20": "VIIRS_NOAA20_NRT",
    "modis": "MODIS_NRT",
}


def parse_confidence(conf: str) -> tuple[str, int]:
    """Parse confidence value and return normalized (level, numeric)."""
    conf = str(conf).strip().lower()
    if conf in ('h', 'high'):
        return ('high', 90)
    elif conf in ('n', 'nominal'):
        return ('nominal', 60)
    elif conf in ('l', 'low'):
        return ('low', 20)
    else:
        try:
            num = int(conf)
            if num >= 80:
                return ('high', num)
            elif num >= 30:
                return ('nominal', num)
            else:
                return ('low', num)
        except (ValueError, TypeError):
            return ('nominal', 50)


def calc_severity_score(frp: float, confidence_num: int, hours_ago: float, is_night: bool) -> int:
    """
    Calculate severity score (0-100) based on multiple factors.

    Components:
    - FRP score (0-40): Fire intensity
    - Confidence score (0-30): Detection reliability
    - Recency score (0-30): How recent the detection is

    Night detections get a small bonus due to higher reliability.
    """
    # FRP score (0-40)
    if frp >= 100:
        frp_score = 40
    elif frp >= 50:
        frp_score = 30 + (frp - 50) / 50 * 10
    elif frp >= 20:
        frp_score = 20 + (frp - 20) / 30 * 10
    elif frp >= 10:
        frp_score = 10 + (frp - 10) / 10 * 10
    else:
        frp_score = max(0, frp)

    # Confidence score (0-30)
    conf_score = (confidence_num / 100) * 30

    # Recency score (0-30)
    if hours_ago <= 3:
        recency_score = 30
    elif hours_ago <= 6:
        recency_score = 25 - (hours_ago - 3) / 3 * 5
    elif hours_ago <= 12:
        recency_score = 20 - (hours_ago - 6) / 6 * 5
    elif hours_ago <= 24:
        recency_score = 15 - (hours_ago - 12) / 12 * 5
    else:
        recency_score = max(0, 10 - (hours_ago - 24) / 24 * 10)

    # Night bonus (more reliable detection)
    night_bonus = 3 if is_night else 0

    total = frp_score + conf_score + recency_score + night_bonus
    return min(100, max(0, int(total)))


def get_severity_level(score: int) -> str:
    """Map score to severity level."""
    if score >= 70:
        return "critical"
    elif score >= 50:
        return "high"
    elif score >= 30:
        return "moderate"
    else:
        return "low"


def parse_csv(text: str, source: str) -> list[dict]:
    lines = text.strip().split("\n")
    if len(lines) < 2:
        return []

    headers = [h.strip().lower() for h in lines[0].split(",")]
    fires = []

    for line in lines[1:]:
        values = line.split(",")
        if len(values) != len(headers):
            continue
        row = dict(zip(headers, values))

        try:
            conf_level, conf_num = parse_confidence(row.get("confidence", "n"))

            fires.append({
                "lat": float(row["latitude"]),
                "lng": float(row["longitude"]),
                "brightness": float(row.get("bright_ti4") or row.get("brightness") or 0),
                "frp": float(row.get("frp") or 0),
                "confidence": conf_level,
                "confidence_pct": conf_num,
                "acq_date": row["acq_date"],
                "acq_time": int(row["acq_time"]),
                "satellite": row.get("satellite", ""),
                "daynight": row.get("daynight", "D"),
                "source": source,
            })
        except (ValueError, KeyError):
            continue

    return fires


def deduplicate(fires: list[dict]) -> list[dict]:
    seen = set()
    unique = []
    for f in fires:
        key = f"{f['lat']:.4f}_{f['lng']:.4f}_{f['acq_date']}_{f['acq_time']}"
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return unique


def calc_hours_ago(acq_date: str, acq_time: int) -> float:
    try:
        t = str(acq_time).zfill(4)
        dt = datetime.strptime(f"{acq_date} {t[:2]}:{t[2:]}", "%Y-%m-%d %H:%M")
        dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 3600
    except (ValueError, TypeError):
        return 999


async def fetch_source(client: httpx.AsyncClient, source_key: str, source_name: str, days: int) -> list[dict]:
    url = f"https://firms.modaps.eosdis.nasa.gov/api/area/csv/{MAP_KEY}/{source_name}/{ARGENTINA_BBOX}/{days}"
    try:
        r = await client.get(url, timeout=30.0)
        if r.status_code == 200:
            return parse_csv(r.text, source_key)
    except Exception as e:
        logger.error(f"Error fetching {source_name}: {e}")
    return []


async def fetch_fires_from_nasa(days: int, min_confidence: str) -> list[dict]:
    """Fetch fires from NASA FIRMS API (live data)."""
    conf_threshold = {"low": 0, "nominal": 30, "high": 80}.get(min_confidence, 30)

    async with httpx.AsyncClient() as client:
        tasks = [fetch_source(client, k, v, days) for k, v in SOURCES.items()]
        results = await asyncio.gather(*tasks)

    all_fires = []
    for r in results:
        all_fires.extend(r)

    fires = deduplicate(all_fires)
    fires = [f for f in fires if f["confidence_pct"] >= conf_threshold]
    return fires


async def fetch_fires_from_db(
    date_from: date,
    date_to: date,
    min_confidence: str,
    bbox: Optional[tuple[float, float, float, float]] = None,
) -> list[dict]:
    """Fetch fires from PostgreSQL database."""
    conf_threshold = {"low": 0, "nominal": 30, "high": 80}.get(min_confidence, 30)

    conditions = ["acq_date >= $1", "acq_date <= $2"]
    params = [date_from, date_to]

    if conf_threshold > 0:
        conditions.append(f"confidence_pct >= ${len(params) + 1}")
        params.append(conf_threshold)

    if bbox is not None:
        min_lat, max_lat, min_lng, max_lng = bbox
        conditions.append(f"lat >= ${len(params) + 1}")
        params.append(min_lat)
        conditions.append(f"lat <= ${len(params) + 1}")
        params.append(max_lat)
        conditions.append(f"lng >= ${len(params) + 1}")
        params.append(min_lng)
        conditions.append(f"lng <= ${len(params) + 1}")
        params.append(max_lng)

    where = " AND ".join(conditions)

    async with db_pool.acquire() as conn:
        rows = await conn.fetch(f"""
            SELECT lat, lng, brightness, frp, confidence, confidence_pct,
                   acq_date, acq_time, satellite, daynight, source,
                   severity_score, severity
            FROM fires
            WHERE {where}
            ORDER BY acq_date DESC, acq_time DESC
            LIMIT 10000
        """, *params)

    return [
        {
            "lat": r["lat"],
            "lng": r["lng"],
            "brightness": r["brightness"],
            "frp": r["frp"],
            "confidence": r["confidence"],
            "confidence_pct": r["confidence_pct"],
            "acq_date": r["acq_date"].isoformat(),
            "acq_time": r["acq_time"],
            "satellite": r["satellite"],
            "daynight": r["daynight"],
            "source": r["source"],
        }
        for r in rows
    ]


@app.get("/api/fires")
async def get_fires(
    request: Request = None,
    days: int = 1,
    min_confidence: str = "nominal",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    min_lat: Optional[float] = None,
    max_lat: Optional[float] = None,
    min_lng: Optional[float] = None,
    max_lng: Optional[float] = None,
    zoom: Optional[float] = None,
):
    """
    Get fires with severity scoring.

    When date_from/date_to are provided and DB is available, queries the database.
    Otherwise falls back to NASA FIRMS API with the days parameter.

    Args:
        days: Number of days to fetch from NASA (1-5, fallback)
        min_confidence: Minimum confidence level ('low', 'nominal', 'high')
        date_from: Start date YYYY-MM-DD (uses DB)
        date_to: End date YYYY-MM-DD (uses DB)
    """
    # Rate limit only external requests (when request is provided by FastAPI)
    if request and check_rate_limit(request, "/api/fires"):
        rate_limit_response()

    source = "nasa"
    bbox = validate_fire_bbox(min_lat, max_lat, min_lng, max_lng)

    date_range = None
    if date_from and date_to:
        date_range = validate_fire_date_range(date_from, date_to)

    # Try DB first when date range is provided
    if date_range and db_pool:
        try:
            fires = await fetch_fires_from_db(date_range[0], date_range[1], min_confidence, bbox=bbox)
            source = "db"
            logger.info(f"Fetched {len(fires)} fires from DB ({date_from} to {date_to})")
        except Exception as e:
            logger.error(f"DB fetch failed, falling back to NASA: {e}")
            fires = None
    else:
        fires = None

    # Fallback to NASA API
    if fires is None:
        days = max(1, min(5, days))
        fires = await fetch_fires_from_nasa(days, min_confidence)
        source = "nasa"

    # Calculate hours_ago and severity for each fire
    for f in fires:
        f["hours_ago"] = round(calc_hours_ago(f["acq_date"], f["acq_time"]), 1)
        f["is_night"] = f["daynight"] == "N"
        f["severity_score"] = calc_severity_score(
            f["frp"],
            f["confidence_pct"],
            f["hours_ago"],
            f["is_night"]
        )
        f["severity"] = get_severity_level(f["severity_score"])

    # Filter by bounding box if provided
    if bbox is not None:
        bbox_min_lat, bbox_max_lat, bbox_min_lng, bbox_max_lng = bbox
        fires = [f for f in fires if bbox_min_lat <= f["lat"] <= bbox_max_lat and bbox_min_lng <= f["lng"] <= bbox_max_lng]

    # Calculate stats on the FULL set (before downsampling) so counts stay honest
    stats = {
        "total": len(fires),
        "critical": len([f for f in fires if f["severity"] == "critical"]),
        "high": len([f for f in fires if f["severity"] == "high"]),
        "moderate": len([f for f in fires if f["severity"] == "moderate"]),
        "low": len([f for f in fires if f["severity"] == "low"]),
        "night_detections": len([f for f in fires if f["is_night"]]),
        "avg_frp": round(sum(f["frp"] for f in fires) / len(fires), 1) if fires else 0,
        "max_frp": max((f["frp"] for f in fires), default=0),
    }

    # Downsample payload for zoomed-out views (keeps all critical/high)
    returned_fires = downsample_fires(fires, zoom)
    stats["returned"] = len(returned_fires)
    stats["downsampled"] = len(returned_fires) < len(fires)

    return {
        "fires": returned_fires,
        "stats": stats,
        "source": source,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


# ============ ROAD PROXIMITY ANALYSIS ============

def _sample(items: list, max_n: int) -> list:
    """Return at most max_n items, randomly sampled when the list is larger."""
    return random.sample(items, max_n) if len(items) > max_n else items


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate distance in meters between two points."""
    R = 6371000  # Earth radius in meters
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = math.sin(delta_phi/2)**2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda/2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))

    return R * c


def point_to_segment_distance(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> tuple[float, float, float]:
    """Calculate minimum distance from point to line segment.

    Uses latitude-scaled projection to correctly find the nearest point
    on the segment before computing haversine distance.
    px, py = point (lon, lat); x1,y1,x2,y2 = segment endpoints (lon, lat).

    Returns: (distance_m, proj_lat, proj_lon) — distance and the projected point coordinates.
    """
    dx = x2 - x1
    dy = y2 - y1

    if dx == 0 and dy == 0:
        return haversine_distance(py, px, y1, x1), y1, x1

    # Scale longitude by cos(latitude) so projection accounts for
    # longitude degrees being shorter than latitude degrees
    avg_lat = math.radians((y1 + y2) / 2)
    cos_lat = math.cos(avg_lat)

    # Scaled deltas for projection calculation
    dx_scaled = dx * cos_lat
    dy_scaled = dy  # latitude scale is ~constant

    dpx_scaled = (px - x1) * cos_lat
    dpy_scaled = py - y1

    t = max(0, min(1, (dpx_scaled * dx_scaled + dpy_scaled * dy_scaled) / (dx_scaled * dx_scaled + dy_scaled * dy_scaled)))

    proj_x = x1 + t * dx
    proj_y = y1 + t * dy

    return haversine_distance(py, px, proj_y, proj_x), proj_y, proj_x


def segments_intersect(ax1: float, ay1: float, ax2: float, ay2: float,
                       bx1: float, by1: float, bx2: float, by2: float) -> bool:
    """Check if two line segments (a1→a2) and (b1→b2) intersect using cross-product test.

    Uses 2D planar geometry — accurate enough for local distances (<500m).
    Coordinates are (lon, lat) to match x/y convention.
    """
    def cross(ox, oy, px, py, qx, qy):
        return (px - ox) * (qy - oy) - (py - oy) * (qx - ox)

    d1 = cross(bx1, by1, bx2, by2, ax1, ay1)
    d2 = cross(bx1, by1, bx2, by2, ax2, ay2)
    d3 = cross(ax1, ay1, ax2, ay2, bx1, by1)
    d4 = cross(ax1, ay1, ax2, ay2, bx2, by2)

    if ((d1 > 0 and d2 < 0) or (d1 < 0 and d2 > 0)) and \
       ((d3 > 0 and d4 < 0) or (d3 < 0 and d4 > 0)):
        return True

    return False


def build_segment_grid(segments: list, cell_size: float = 0.01) -> dict:
    """Build a spatial grid index mapping grid cells (~1km) to segments that touch them.

    Each segment is added to all grid cells it overlaps, enabling fast spatial lookups.
    """
    grid = defaultdict(list)
    for seg in segments:
        (lat1, lon1), (lat2, lon2) = seg
        # Find all cells this segment touches
        min_row = int(min(lat1, lat2) / cell_size)
        max_row = int(max(lat1, lat2) / cell_size)
        min_col = int(min(lon1, lon2) / cell_size)
        max_col = int(max(lon1, lon2) / cell_size)
        for r in range(min_row, max_row + 1):
            for c in range(min_col, max_col + 1):
                grid[(r, c)].append(seg)
    return grid


def get_nearby_segments(grid: dict, lat: float, lon: float,
                        cell_size: float = 0.01, search_radius: int = 1,
                        all_segments: list = None) -> list:
    """Return segments in the neighborhood of (lat, lon) from a spatial grid.

    Searches a (2*search_radius+1) x (2*search_radius+1) cell neighborhood.
    Falls back to all_segments if grid returns empty (sparse areas).
    """
    row = int(lat / cell_size)
    col = int(lon / cell_size)
    nearby = []
    seen = set()
    for r in range(row - search_radius, row + search_radius + 1):
        for c in range(col - search_radius, col + search_radius + 1):
            for seg in grid.get((r, c), []):
                seg_id = id(seg)
                if seg_id not in seen:
                    seen.add(seg_id)
                    nearby.append(seg)
    # Fallback: if grid neighborhood is empty, use all segments
    if not nearby and all_segments:
        return all_segments
    return nearby


async def fetch_roads_chile_mop(bbox: tuple, client: httpx.AsyncClient) -> dict:
    """Fetch rural roads from Chile MOP ArcGIS REST API (Layer 3).

    Only queries when bbox overlaps Chile (lng < -68).
    Returns data in Overpass-compatible format for downstream reuse.
    """
    south, west, north, east = bbox

    # Only query if bbox overlaps Chile (west of Andes divide, roughly lng < -68)
    if west > -68:
        return {"elements": []}

    # ArcGIS REST API query - filter for rural/access roads
    url = "https://rest-sit.mop.gob.cl/arcgis/rest/services/VIALIDAD/Red_Vial_Chile/MapServer/3/query"
    params = {
        "where": "CLASIFICACION LIKE '%Acceso%' OR CLASIFICACION LIKE '%Comunal%' OR CARPETA='Ripio' OR CARPETA='Tierra'",
        "geometry": f"{west},{south},{east},{north}",
        "geometryType": "esriGeometryEnvelope",
        "inSR": "4326",
        "outSR": "4326",
        "outFields": "CLASIFICACION,CARPETA",
        "returnGeometry": "true",
        "f": "json",
        "resultRecordCount": 1000,
    }

    try:
        r = await client.get(url, params=params, timeout=30.0)
        if r.status_code != 200:
            logger.warning(f"Chile MOP API returned {r.status_code}")
            return {"elements": []}

        data = r.json()
        features = data.get("features", [])
        if not features:
            return {"elements": []}

        # Convert Esri JSON to Overpass-compatible format
        elements = []
        # Use large negative IDs to avoid collision with real OSM IDs
        node_id = -9_000_000_000
        way_id = -9_000_000_000

        for feature in features:
            geom = feature.get("geometry", {})
            paths = geom.get("paths", [])

            for path in paths:
                if len(path) < 2:
                    continue

                way_node_ids = []
                for coord in path:
                    lng, lat = coord[0], coord[1]
                    elements.append({
                        "type": "node",
                        "id": node_id,
                        "lat": lat,
                        "lon": lng,
                    })
                    way_node_ids.append(node_id)
                    node_id -= 1

                elements.append({
                    "type": "way",
                    "id": way_id,
                    "nodes": way_node_ids,
                    "tags": {"highway": "track", "source": "chile_mop"},
                })
                way_id -= 1

        logger.info(f"Chile MOP: {len(features)} features → {len([e for e in elements if e['type'] == 'way'])} ways")
        return {"elements": elements}

    except Exception as e:
        logger.error(f"Chile MOP API error: {e}")
        return {"elements": []}


async def fetch_roads_argentina_ign(bbox: tuple, client: httpx.AsyncClient) -> dict:
    """Fetch rural roads from Argentina IGN WFS (vial_terciaria layer).

    Only queries when bbox overlaps Argentina (lng > -73).
    Returns data in Overpass-compatible format for downstream reuse.
    """
    south, west, north, east = bbox

    # Only query if bbox overlaps Argentina (east of Pacific coast, roughly lng > -73)
    if east < -73:
        return {"elements": []}

    url = "https://wms.ign.gob.ar/geoserver/transporte/ows"
    params = {
        "service": "WFS",
        "version": "1.1.0",
        "request": "GetFeature",
        "typeName": "transporte:vial_terciaria",
        "outputFormat": "application/json",
        "srsName": "EPSG:4326",
        "bbox": f"{south},{west},{north},{east},EPSG:4326",
        "maxFeatures": 1000,
    }

    try:
        r = await client.get(url, params=params, timeout=30.0)
        if r.status_code != 200:
            logger.warning(f"Argentina IGN WFS returned {r.status_code}")
            return {"elements": []}

        data = r.json()
        features = data.get("features", [])
        if not features:
            return {"elements": []}

        # Convert GeoJSON to Overpass-compatible format
        elements = []
        # Use different ID range to avoid collision with Chile MOP IDs
        node_id = -8_000_000_000
        way_id = -8_000_000_000

        for feature in features:
            geom = feature.get("geometry", {})
            geom_type = geom.get("type", "")
            props = feature.get("properties", {})

            if geom_type == "LineString":
                coord_lists = [geom.get("coordinates", [])]
            elif geom_type == "MultiLineString":
                coord_lists = geom.get("coordinates", [])
            else:
                continue

            for coords in coord_lists:
                if len(coords) < 2:
                    continue

                way_node_ids = []
                for coord in coords:
                    lng, lat = coord[0], coord[1]
                    elements.append({
                        "type": "node",
                        "id": node_id,
                        "lat": lat,
                        "lon": lng,
                    })
                    way_node_ids.append(node_id)
                    node_id -= 1

                highway_tag = "track"
                surface = props.get("tipo_de_superficie_de_via", "")
                if surface in ("Tierra", "Ripio"):
                    highway_tag = "track"

                elements.append({
                    "type": "way",
                    "id": way_id,
                    "nodes": way_node_ids,
                    "tags": {"highway": highway_tag, "source": "argentina_ign", "surface": surface},
                })
                way_id -= 1

        logger.info(f"Argentina IGN: {len(features)} features → {len([e for e in elements if e['type'] == 'way'])} ways")
        return {"elements": elements}

    except Exception as e:
        logger.error(f"Argentina IGN WFS error: {e}")
        return {"elements": []}


def merge_road_sources(*sources: dict) -> dict:
    """Merge multiple Overpass-format road data dicts.

    Deduplicates nodes within ~50m proximity to avoid double-counting
    where OSM and government data overlap.
    """
    if len(sources) == 1:
        return sources[0]

    # Grid-based deduplication: ~50m cells
    # At lat -40, 1 degree lat ≈ 111km, 1 degree lng ≈ 85km
    # 50m ≈ 0.00045 degrees lat, ≈ 0.00059 degrees lng
    # Use 0.0005 degree grid (~55m) for simplicity
    GRID_SIZE = 0.0005

    # Collect all elements, tracking node positions for dedup
    merged_elements = []
    seen_node_cells = {}  # (grid_lat, grid_lng) → node_id in merged
    node_id_remap = {}    # old_node_id → new_node_id (when deduped)

    for source_data in sources:
        elements = source_data.get("elements", [])
        if not elements:
            continue

        # First pass: process nodes with deduplication
        for el in elements:
            if el["type"] != "node":
                continue

            lat, lon = el["lat"], el["lon"]
            grid_key = (round(lat / GRID_SIZE), round(lon / GRID_SIZE))

            if grid_key in seen_node_cells:
                # Node too close to existing one - remap to existing
                node_id_remap[el["id"]] = seen_node_cells[grid_key]
            else:
                seen_node_cells[grid_key] = el["id"]
                merged_elements.append(el)

        # Second pass: process ways, remapping deduped node IDs
        for el in elements:
            if el["type"] != "way":
                continue

            remapped_nodes = [node_id_remap.get(nid, nid) for nid in el.get("nodes", [])]
            # Remove consecutive duplicate node IDs after remapping
            deduped_nodes = [remapped_nodes[0]] if remapped_nodes else []
            for nid in remapped_nodes[1:]:
                if nid != deduped_nodes[-1]:
                    deduped_nodes.append(nid)

            if len(deduped_nodes) >= 2:
                merged_elements.append({
                    **el,
                    "nodes": deduped_nodes,
                })

    return {"elements": merged_elements}


async def fetch_roads_combined(bbox: tuple, client: httpx.AsyncClient,
                               overpass_timeout: float = 90.0) -> dict:
    """Fetch roads from all sources (Overpass + Chile MOP + Argentina IGN) in parallel.

    Merges results and caches the combined data.
    Falls back to Overpass-only if government APIs fail.

    overpass_timeout: HTTP timeout per Overpass endpoint. Use a short value (~25s)
    for interactive requests so the first (cold) call to a zone never hangs past
    Cloudflare's ~100s 524 limit; use the long default for background pre-warming
    (no Cloudflare in the path).
    """
    # Check cache first (cache stores merged results)
    cached = get_cached_roads(bbox)
    if cached is not None:
        return cached

    # Check L2 DB cache
    key = get_cache_key(bbox)
    db_cached = await db_get_cached_roads(key)
    if db_cached is not None:
        logger.info(f"Cache L2 HIT (DB) for {key}")
        roads_cache[key] = {
            "data": db_cached,
            "timestamp": datetime.now(timezone.utc).timestamp()
        }
        return db_cached

    # Fetch from all sources in parallel
    t0 = time.time()

    south, west, north, east = bbox
    # Overpass server-side timeout follows our HTTP timeout (leave 5s margin).
    overpass_server_timeout = max(15, int(overpass_timeout) - 5)
    overpass_query = f"""
    [out:json][timeout:{overpass_server_timeout}];
    (
      way["highway"~"track|path|service|unclassified|residential|living_street|road|tertiary|secondary"]({south},{west},{north},{east});
      way["waterway"~"river|stream|canal"]({south},{west},{north},{east});
    );
    out body;
    >;
    out skel qt;
    """

    async def _fetch_overpass() -> dict:
        endpoints = [
            "https://overpass.kumi.systems/api/interpreter",
            "https://overpass-api.de/api/interpreter",
            "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
        ]
        for endpoint in endpoints:
            try:
                r = await client.post(endpoint, data={"data": overpass_query}, timeout=overpass_timeout)
                if r.status_code == 200:
                    data = r.json()
                    if data.get("elements"):
                        return data
            except Exception as e:
                # ponytail: fallo por-endpoint es esperado (hay fallback) → warning,
                # no error, para no inflar Sentry. Solo es error si fallan los 3.
                logger.warning(f"Overpass endpoint failed ({endpoint}): {e}")
                continue
        logger.error("Overpass API: all endpoints failed")
        return {"elements": []}

    results = await asyncio.gather(
        _fetch_overpass(),
        fetch_roads_chile_mop(bbox, client),
        fetch_roads_argentina_ign(bbox, client),
        return_exceptions=True,
    )

    # Collect successful results, log failures
    source_names = ["Overpass", "Chile MOP", "Argentina IGN"]
    valid_sources = []
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            logger.error(f"{source_names[i]} failed: {result}")
        elif result.get("elements"):
            way_count = len([e for e in result["elements"] if e.get("type") == "way"])
            elapsed = time.time() - t0
            logger.info(f"{source_names[i]}: {way_count} ways ({elapsed:.1f}s)")
            valid_sources.append(result)

    if not valid_sources:
        return {"elements": []}

    # Merge all sources
    if len(valid_sources) == 1:
        merged = valid_sources[0]
    else:
        merged = merge_road_sources(*valid_sources)
        total_ways = len([e for e in merged["elements"] if e.get("type") == "way"])
        logger.info(f"Merged {len(valid_sources)} sources → {total_ways} ways total ({time.time() - t0:.1f}s)")

    # Cache the merged result
    set_cached_roads(bbox, merged)
    return merged


ELEVATION_BATCH_SIZE = 100   # Max coordinates per Open-Meteo request (keeps URL under ~4KB)
ELEVATION_MAX_COORDS = 200   # Hard cap on total coordinates to fetch (avoid abuse)
ELEVATION_MAX_CONCURRENT = 2 # Max parallel requests to Open-Meteo (be a good API citizen)


async def _fetch_elevation_batch(batch: list[tuple[float, float]], client: httpx.AsyncClient) -> dict[tuple[float, float], float]:
    """Fetch elevations for a single batch of coordinates."""
    lats = ",".join(str(c[0]) for c in batch)
    lngs = ",".join(str(c[1]) for c in batch)

    url = f"https://api.open-meteo.com/v1/elevation?latitude={lats}&longitude={lngs}"

    r = await client.get(url, timeout=30.0)
    if r.status_code != 200:
        logger.warning(f"Open-Meteo returned {r.status_code}")
        return {}

    data = r.json()
    elevations = data.get("elevation", [])
    if len(elevations) != len(batch):
        logger.warning(f"Open-Meteo returned {len(elevations)} elevations for {len(batch)} coords")
        return {}

    result = {}
    for coord, elev in zip(batch, elevations):
        if elev is not None:
            result[coord] = float(elev)
    return result


async def fetch_elevations(coords: list[tuple[float, float]], client: httpx.AsyncClient) -> dict[tuple[float, float], float]:
    """Batch-fetch elevations from Open-Meteo Elevation API.

    Splits large requests into batches of ELEVATION_BATCH_SIZE and runs up to
    ELEVATION_MAX_CONCURRENT in parallel. Total coordinates capped at ELEVATION_MAX_COORDS.

    Args:
        coords: List of (lat, lng) tuples
        client: httpx async client

    Returns:
        Dict mapping (lat, lng) → elevation in meters. Empty dict on failure.
    """
    if not coords:
        return {}

    # Deduplicate coordinates (round to 5 decimals ~ 1m precision)
    unique_coords = list({(round(lat, 5), round(lng, 5)) for lat, lng in coords})

    # Hard cap to prevent abuse
    if len(unique_coords) > ELEVATION_MAX_COORDS:
        logger.warning(f"Elevation request capped: {len(unique_coords)} → {ELEVATION_MAX_COORDS} coords")
        unique_coords = unique_coords[:ELEVATION_MAX_COORDS]

    # Split into batches
    batches = [unique_coords[i:i + ELEVATION_BATCH_SIZE] for i in range(0, len(unique_coords), ELEVATION_BATCH_SIZE)]

    try:
        result = {}
        # Process batches with concurrency limit using semaphore
        sem = asyncio.Semaphore(ELEVATION_MAX_CONCURRENT)

        async def _limited_fetch(batch):
            async with sem:
                return await _fetch_elevation_batch(batch, client)

        batch_results = await asyncio.gather(
            *[_limited_fetch(b) for b in batches],
            return_exceptions=True,
        )

        for br in batch_results:
            if isinstance(br, Exception):
                logger.error(f"Open-Meteo batch error: {br}")
                continue
            result.update(br)

        logger.info(f"Fetched {len(result)} elevations from Open-Meteo ({len(batches)} batch(es))")
        return result

    except Exception as e:
        logger.error(f"Open-Meteo elevation error: {e}")
        return {}


async def enrich_with_slope_analysis(suspicious_fires: list, client: httpx.AsyncClient) -> dict:
    """Enrich suspicious fires with elevation/slope data.

    For each fire near a road, calculates the slope between fire and nearest road point.
    This helps determine if the fire was accessible from that road.

    Returns:
        Dict with slope stats: easy_access_count, uphill_count, total_with_elevation
    """
    if not suspicious_fires:
        return {"easy_access_count": 0, "uphill_count": 0, "total_with_elevation": 0}

    # Collect all unique coordinates to fetch (fire points + nearest road points)
    coords_to_fetch = []
    for fire in suspicious_fires:
        coords_to_fetch.append((fire["lat"], fire["lng"]))
        if fire.get("nearest_road_point"):
            coords_to_fetch.append(tuple(fire["nearest_road_point"]))

    # Batch-fetch all elevations in one call
    elevations = await fetch_elevations(coords_to_fetch, client)

    if not elevations:
        return {"easy_access_count": 0, "uphill_count": 0, "total_with_elevation": 0}

    # Enrich each fire with slope data
    easy_access_count = 0
    uphill_count = 0
    total_with_elevation = 0

    for fire in suspicious_fires:
        fire_coord = (round(fire["lat"], 5), round(fire["lng"], 5))
        fire_elev = elevations.get(fire_coord)

        road_point = fire.get("nearest_road_point")
        if not road_point or fire_elev is None:
            continue

        road_coord = (round(road_point[0], 5), round(road_point[1], 5))
        road_elev = elevations.get(road_coord)

        if road_elev is None:
            continue

        total_with_elevation += 1

        # Calculate elevation difference and slope
        elev_diff = fire_elev - road_elev  # positive = fire is above road
        horiz_dist = fire.get("road_distance_m", 0)

        if horiz_dist and horiz_dist > 0:
            slope_pct = (elev_diff / horiz_dist) * 100
        else:
            slope_pct = 0.0

        # Classify access difficulty
        # >8% uphill = hard access from this road
        # <=8% (flat, gentle, or downhill) = easy access
        if slope_pct > 8:
            access_difficulty = "cuesta arriba"
            uphill_count += 1
        elif slope_pct < -3:
            access_difficulty = "acceso fácil"
            easy_access_count += 1
        else:
            access_difficulty = "acceso fácil"  # flat/gentle = still easy
            easy_access_count += 1

        # Add slope data to fire dict
        fire["fire_elevation_m"] = round(fire_elev, 1)
        fire["road_elevation_m"] = round(road_elev, 1)
        fire["elevation_diff_m"] = round(elev_diff, 1)
        fire["slope_pct"] = round(slope_pct, 1)
        fire["access_difficulty"] = access_difficulty

    return {
        "easy_access_count": easy_access_count,
        "uphill_count": uphill_count,
        "total_with_elevation": total_with_elevation,
    }


def check_river_barriers(suspicious_fires: list, waterway_segments: list) -> dict:
    """Check if a river/stream runs between each suspicious fire and its nearest road.

    For each fire with a nearest_road_point, draws a virtual line fire→road and checks
    if any waterway segment intersects it. If yes, tries alternative road candidates
    (from _road_candidates) that don't have a barrier before marking as barrier_found.

    Also finds the nearest waterway distance for each fire.

    Returns:
        Dict with barrier stats: fires_with_barrier, fires_without_barrier, total_checked
    """
    if not suspicious_fires or not waterway_segments:
        return {"fires_with_barrier": 0, "fires_without_barrier": 0, "total_checked": 0}

    # Build spatial grid for waterway lookups
    waterway_grid = build_segment_grid(waterway_segments)

    fires_with_barrier = 0
    fires_without_barrier = 0
    total_checked = 0

    for fire in suspicious_fires:
        road_point = fire.get("nearest_road_point")
        if not road_point:
            continue

        total_checked += 1
        fire_lon, fire_lat = fire["lng"], fire["lat"]
        road_lat, road_lon = road_point[0], road_point[1]

        # Get nearby waterway segments using spatial grid
        nearby_waterways = get_nearby_segments(
            waterway_grid, fire_lat, fire_lon, all_segments=waterway_segments
        )

        # Check if any waterway segment intersects the fire→road line
        barrier_found = False
        for (wlat1, wlon1), (wlat2, wlon2) in nearby_waterways:
            if segments_intersect(fire_lon, fire_lat, road_lon, road_lat,
                                  wlon1, wlat1, wlon2, wlat2):
                barrier_found = True
                break

        # If barrier found and we have alternative road candidates, try them
        if barrier_found and fire.get("_road_candidates"):
            original_road_dist = fire.get("road_distance_m")
            for candidate in fire["_road_candidates"]:
                cand_lat, cand_lon = candidate["point"]
                # Check if this alternative has a barrier too
                cand_barrier = False
                for (wlat1, wlon1), (wlat2, wlon2) in nearby_waterways:
                    if segments_intersect(fire_lon, fire_lat, cand_lon, cand_lat,
                                          wlon1, wlat1, wlon2, wlat2):
                        cand_barrier = True
                        break
                if not cand_barrier:
                    # Found an accessible road — switch to it
                    fire["nearest_road_point"] = (cand_lat, cand_lon)
                    fire["road_distance_m"] = candidate["distance_m"]
                    fire["original_road_distance_m"] = original_road_dist
                    barrier_found = False
                    break

        fire["river_barrier"] = barrier_found

        # Find nearest waterway distance using spatial grid
        min_water_dist = float('inf')
        for (wlat1, wlon1), (wlat2, wlon2) in nearby_waterways:
            dist, _, _ = point_to_segment_distance(fire_lon, fire_lat, wlon1, wlat1, wlon2, wlat2)
            if dist < min_water_dist:
                min_water_dist = dist

        if min_water_dist != float('inf'):
            fire["nearest_waterway_distance_m"] = round(min_water_dist)

        if barrier_found:
            fires_with_barrier += 1
        else:
            fires_without_barrier += 1

    return {
        "fires_with_barrier": fires_with_barrier,
        "fires_without_barrier": fires_without_barrier,
        "total_checked": total_checked,
    }


def extract_roads_and_endpoints(overpass_data: dict, bbox: tuple = None,
                                 edge_margin: float = 0.005) -> tuple[list, list, list, list]:
    """Extract road segments, endpoints, and waterway segments from Overpass response.

    Args:
        overpass_data: Raw Overpass API response
        bbox: (min_lat, min_lon, max_lat, max_lon) — if provided, dead ends within
              edge_margin of the bbox boundary are filtered out (likely false positives)
        edge_margin: Degrees from bbox edge to consider as boundary zone (~500m)

    Returns:
        (road_segments, all_endpoints, ways, waterway_segments, barrier_waterway_segments)
        waterway_segments: all waterways for map visualization (river/stream/canal)
        barrier_waterway_segments: only river/canal (real physical barriers, excludes streams)
    """
    nodes = {}
    ways = []
    waterway_ways = []
    road_segments = []
    waterway_segments = []       # All waterways (for map visualization)
    barrier_waterway_segments = []  # Only river/canal (real barriers, not streams)
    all_endpoints = []
    boundary_count = {}  # Count how many ways have each node as first/last

    # First pass: collect nodes
    for el in overpass_data.get("elements", []):
        if el["type"] == "node":
            nodes[el["id"]] = (el["lat"], el["lon"])

    # Second pass: collect ways, separating roads from waterways
    for el in overpass_data.get("elements", []):
        if el["type"] == "way" and "nodes" in el:
            tags = el.get("tags", {})
            way_nodes = el["nodes"]

            if "waterway" in tags:
                # This is a waterway, not a road
                waterway_ways.append({
                    "id": el["id"],
                    "nodes": way_nodes,
                    "tags": tags,
                })
            else:
                ways.append({
                    "id": el["id"],
                    "nodes": way_nodes,
                    "tags": tags,
                })
                # Only count first and last nodes of each way (for dead-end detection)
                if way_nodes:
                    first = way_nodes[0]
                    last = way_nodes[-1]
                    boundary_count[first] = boundary_count.get(first, 0) + 1
                    boundary_count[last] = boundary_count.get(last, 0) + 1

    # Third pass: extract road segments and find true endpoints (dead ends)
    for way in ways:
        way_nodes = way["nodes"]
        coords = [nodes.get(nid) for nid in way_nodes if nid in nodes]

        # Create segments
        for i in range(len(coords) - 1):
            if coords[i] and coords[i+1]:
                road_segments.append((coords[i], coords[i+1]))

        # Check for dead ends (boundary nodes used by only one way)
        if way_nodes:
            first_node = way_nodes[0]
            last_node = way_nodes[-1]

            # A true dead end: node is first/last in exactly 1 way
            # Skip nodes near bbox edges (likely roads that continue outside query area)
            if boundary_count.get(first_node, 0) == 1 and first_node in nodes:
                nlat, nlon = nodes[first_node]
                if not bbox or not (
                    nlat <= bbox[0] + edge_margin or nlat >= bbox[2] - edge_margin or
                    nlon <= bbox[1] + edge_margin or nlon >= bbox[3] - edge_margin
                ):
                    all_endpoints.append(nodes[first_node])
            if boundary_count.get(last_node, 0) == 1 and last_node in nodes:
                nlat, nlon = nodes[last_node]
                if not bbox or not (
                    nlat <= bbox[0] + edge_margin or nlat >= bbox[2] - edge_margin or
                    nlon <= bbox[1] + edge_margin or nlon >= bbox[3] - edge_margin
                ):
                    all_endpoints.append(nodes[last_node])

    # Fourth pass: extract waterway segments
    for way in waterway_ways:
        way_nodes = way["nodes"]
        coords = [nodes.get(nid) for nid in way_nodes if nid in nodes]
        waterway_type = way.get("tags", {}).get("waterway", "")
        is_barrier = waterway_type in ("river", "canal")  # Streams are too small to be real barriers
        for i in range(len(coords) - 1):
            if coords[i] and coords[i+1]:
                waterway_segments.append((coords[i], coords[i+1]))
                if is_barrier:
                    barrier_waterway_segments.append((coords[i], coords[i+1]))

    return road_segments, all_endpoints, ways, waterway_segments, barrier_waterway_segments


def detect_suspicious_patterns(fires: list) -> dict:
    """Detect suspicious patterns: simultaneous fires and linear arrangements."""
    if len(fires) < 2:
        return {"simultaneous_groups": [], "pattern_alert": None}

    # 1. Detect simultaneous fires (same acq_date and acq_time)
    time_groups = {}
    for fire in fires:
        time_key = f"{fire['acq_date']}_{fire['acq_time']}"
        if time_key not in time_groups:
            time_groups[time_key] = []
        time_groups[time_key].append(fire)

    simultaneous_groups = [
        {
            "time": key,
            "count": len(group),
            "fires": [{"lat": f["lat"], "lng": f["lng"]} for f in group]
        }
        for key, group in time_groups.items()
        if len(group) >= 2  # 2+ fires at exact same time
    ]

    return {
        "simultaneous_groups": simultaneous_groups,
        "pattern_alert": True if simultaneous_groups else None,
    }


def analyze_fire_road_proximity(fires: list, road_segments: list, endpoints: list) -> dict:
    """Analyze proximity of fires to roads and road endpoints."""
    results = []
    fires_near_roads = 0
    fires_near_endpoints = 0
    fires_very_near_endpoints = 0

    NEAR_ROAD_THRESHOLD = 350  # meters - close to road
    NEAR_ENDPOINT_THRESHOLD = 500  # meters - suspicious (near dead end)
    VERY_NEAR_ENDPOINT_THRESHOLD = 350  # meters - problematic (very close to dead end)
    TOP_N_CANDIDATES = 3  # Keep top N nearest road points for barrier fallback

    # Build spatial grids for O(1) neighborhood lookups
    road_grid = build_segment_grid(road_segments)
    endpoint_grid = build_segment_grid(
        [((elat, elon), (elat, elon)) for elat, elon in endpoints]
    )

    for fire in fires:
        flat, flng = fire["lat"], fire["lng"]

        # Find nearest road segments using spatial grid
        nearby_roads = get_nearby_segments(road_grid, flat, flng, all_segments=road_segments)

        # Collect top-N nearest road points for barrier fallback
        road_candidates = []
        for (lat1, lon1), (lat2, lon2) in nearby_roads:
            dist, proj_lat, proj_lon = point_to_segment_distance(flng, flat, lon1, lat1, lon2, lat2)
            if len(road_candidates) < TOP_N_CANDIDATES:
                heapq.heappush(road_candidates, (-dist, proj_lat, proj_lon))
            elif dist < -road_candidates[0][0]:
                heapq.heapreplace(road_candidates, (-dist, proj_lat, proj_lon))

        # Sort candidates by distance (closest first)
        road_candidates = sorted([(-d, plat, plon) for d, plat, plon in road_candidates])

        if road_candidates:
            min_road_dist = road_candidates[0][0]
            nearest_road_point = (road_candidates[0][1], road_candidates[0][2])
        else:
            min_road_dist = float('inf')
            nearest_road_point = None

        # Find minimum distance to any endpoint using spatial grid
        nearby_endpoints_segs = get_nearby_segments(
            endpoint_grid, flat, flng,
            all_segments=[((elat, elon), (elat, elon)) for elat, elon in endpoints]
        )
        min_endpoint_dist = float('inf')
        nearest_endpoint = None
        for (elat, elon), _ in nearby_endpoints_segs:
            dist = haversine_distance(flat, flng, elat, elon)
            if dist < min_endpoint_dist:
                min_endpoint_dist = dist
                nearest_endpoint = (elat, elon)

        is_near_road = min_road_dist < NEAR_ROAD_THRESHOLD
        is_near_endpoint = min_endpoint_dist < NEAR_ENDPOINT_THRESHOLD
        is_very_near_endpoint = min_endpoint_dist < VERY_NEAR_ENDPOINT_THRESHOLD

        if is_near_road:
            fires_near_roads += 1
        if is_near_endpoint:
            fires_near_endpoints += 1
        if is_very_near_endpoint:
            fires_very_near_endpoints += 1

        result_entry = {
            "lat": flat,
            "lng": flng,
            "severity": fire.get("severity", "unknown"),
            "is_night": fire.get("is_night", False),
            "acq_date": fire.get("acq_date"),
            "acq_time": fire.get("acq_time"),
            "road_distance_m": round(min_road_dist) if min_road_dist != float('inf') else None,
            "endpoint_distance_m": round(min_endpoint_dist) if min_endpoint_dist != float('inf') else None,
            "nearest_endpoint": nearest_endpoint,
            "nearest_road_point": nearest_road_point,
            "is_near_road": is_near_road,
            "is_near_endpoint": is_near_endpoint,
            "is_very_near_endpoint": is_very_near_endpoint,
        }

        # Store alternative road candidates for barrier fallback (internal, stripped before response)
        if len(road_candidates) > 1:
            result_entry["_road_candidates"] = [
                {"distance_m": round(d), "point": (plat, plon)}
                for d, plat, plon in road_candidates[1:]
            ]

        results.append(result_entry)

    total = len(fires)
    return {
        "fires_analyzed": total,
        "roads_found": len(road_segments),
        "endpoints_found": len(endpoints),
        "fires_near_roads": fires_near_roads,
        "fires_near_roads_pct": round(fires_near_roads / total * 100, 1) if total else 0,
        "fires_near_endpoints": fires_near_endpoints,
        "fires_near_endpoints_pct": round(fires_near_endpoints / total * 100, 1) if total else 0,
        "fires_very_near_endpoints": fires_very_near_endpoints,
        "fires_very_near_endpoints_pct": round(fires_very_near_endpoints / total * 100, 1) if total else 0,
        "thresholds": {
            "near_road_m": NEAR_ROAD_THRESHOLD,
            "near_endpoint_m": NEAR_ENDPOINT_THRESHOLD,
            "very_near_endpoint_m": VERY_NEAR_ENDPOINT_THRESHOLD,
        },
        "detailed_results": results,
    }


def evaluate_suspicion(analysis: dict, fires: list, patterns: dict,
                       barrier_stats: dict | None = None,
                       slope_stats: dict | None = None,
                       night_only: bool = False) -> dict:
    """Derive suspicion level + interpretation from all detected signals.

    Pure function (no I/O). Single source of truth for the thresholds, shared by
    the /api/analyze-roads endpoint and the Twitter alert pipeline so they can't drift.
    Pass barrier_stats/slope_stats once computed; omit to skip those signals.

    Returns: { suspicion_level, interpretation, coincidences, night_stats }.
    """
    near_endpoint_pct = analysis["fires_near_endpoints_pct"]
    very_near_pct = analysis["fires_very_near_endpoints_pct"]

    coincidences = []
    if very_near_pct > 20:
        suspicion_level = "high"
        coincidences.append("Alto porcentaje cerca de accesos")
    elif near_endpoint_pct > 30:
        suspicion_level = "medium"
        coincidences.append("Muchos focos cerca de accesos")
    elif analysis["fires_near_roads_pct"] > 60:
        suspicion_level = "medium"
        coincidences.append("Mayoría cerca de caminos")
    else:
        suspicion_level = "low"

    has_patterns = bool(patterns.get("simultaneous_groups"))
    if has_patterns:
        coincidences.append("Mismo horario detectado")

    # Night ignition pattern (skipped when night_only filter is active — would be 100% by definition)
    night_fires = [f for f in fires if f.get("is_night", False)]
    night_pct = len(night_fires) / len(fires) * 100 if fires else 0
    sorted_fires = sorted(
        fires,
        key=lambda f: f"{f.get('acq_date', '9999-99-99')}_{str(f.get('acq_time', '9999')).zfill(4)}"
    )
    first_fire = sorted_fires[0] if sorted_fires else None
    first_is_night = first_fire.get("is_night", False) if first_fire else False

    if not night_only:
        if first_is_night:
            coincidences.append("Primera ignición nocturna")
            if suspicion_level == "low":
                suspicion_level = "medium"
        if night_pct >= 40:
            coincidences.append("Mayoría de igniciones nocturnas")
            if suspicion_level == "low":
                suspicion_level = "medium"

    # Patterns with otherwise-normal proximity still escalate
    if has_patterns and suspicion_level == "low":
        suspicion_level = "high"

    # River barriers suggest the nearest road isn't the access route → can downgrade
    if barrier_stats and barrier_stats["total_checked"] > 0:
        barrier_pct = barrier_stats["fires_with_barrier"] / barrier_stats["total_checked"] * 100
        if barrier_pct >= 40:
            coincidences.append("Ríos entre focos y caminos")
            if suspicion_level in ("medium", "high") and not has_patterns:
                suspicion_level = "low"

    # Easy terrain access from the road adds a coincidence
    if slope_stats and slope_stats["total_with_elevation"] > 0:
        easy_pct = slope_stats["easy_access_count"] / slope_stats["total_with_elevation"] * 100
        if easy_pct >= 50:
            coincidences.append("Acceso fácil desde caminos")

    interpretation = f"{'. '.join(coincidences)}." if coincidences else "Distribución normal."

    night_stats = {
        "night_fires": len(night_fires),
        "total_fires": len(fires),
        "night_pct": round(night_pct, 1),
        "first_ignition_night": first_is_night,
        "first_ignition_date": first_fire.get("acq_date") if first_fire else None,
        "first_ignition_time": first_fire.get("acq_time") if first_fire else None,
        "first_ignition_lat": first_fire.get("lat") if first_fire else None,
        "first_ignition_lng": first_fire.get("lng") if first_fire else None,
    }

    return {
        "suspicion_level": suspicion_level,
        "interpretation": interpretation,
        "coincidences": coincidences,
        "night_stats": night_stats,
    }


@app.get("/api/analyze-roads")
async def analyze_roads(
    request: Request,
    days: int = 2,
    min_confidence: str = "nominal",
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    radius_km: float = 50,
    severities: Optional[str] = None,  # comma-separated: "critical,high"
    night_only: bool = False,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    """
    Analyze fire proximity to roads and road endpoints.

    If lat/lng provided, analyzes only fires within radius_km of that point.
    Severities filter: comma-separated list of severity levels to include.
    night_only: if true, only analyze night detections.
    date_from/date_to: use DB date range instead of NASA days param.
    """
    if check_rate_limit(request, "/api/analyze-roads"):
        rate_limit_response()

    # First get fires — use date range (DB) if provided, else NASA days
    fires_response = await get_fires(days=days, min_confidence=min_confidence,
                                     date_from=date_from, date_to=date_to)
    fires = fires_response["fires"]

    # Apply severity filter
    if severities:
        allowed_severities = set(s.strip().lower() for s in severities.split(","))
        fires = [f for f in fires if f["severity"] in allowed_severities]

    # Apply night-only filter
    if night_only:
        fires = [f for f in fires if f.get("is_night", False)]

    if not fires:
        return {"error": "No fires found", "stats": None}

    # If specific location provided, filter fires to that area
    if lat is not None and lng is not None:
        radius_m = radius_km * 1000
        fires = [f for f in fires if haversine_distance(lat, lng, f["lat"], f["lng"]) <= radius_m]

        if not fires:
            return {"error": "No fires in specified area", "stats": None}

        # Create bbox around the area
        # Approximate: 1 degree lat ≈ 111km, adjust lng for latitude
        delta_lat = radius_km / 111 * 1.2  # Add 20% buffer
        delta_lng = (radius_km / 111) / abs(math.cos(math.radians(lat))) * 1.2
        bbox = (lat - delta_lat, lng - delta_lng, lat + delta_lat, lng + delta_lng)
    else:
        # Use bbox of all fires with buffer
        lats = [f["lat"] for f in fires]
        lngs = [f["lng"] for f in fires]
        buffer = 0.1  # ~11km buffer
        bbox = (min(lats) - buffer, min(lngs) - buffer, max(lats) + buffer, max(lngs) + buffer)

        # Limit area to avoid timeout
        if (bbox[2] - bbox[0]) > 2 or (bbox[3] - bbox[1]) > 2:
            return {
                "error": "Area too large. Please specify lat/lng and radius_km to analyze a specific region.",
                "suggestion": "Try: /api/analyze-roads?lat=-42.7&lng=-71.6&radius_km=30",
                "fires_found": len(fires)
            }

    # Fetch roads from all sources (Overpass + Chile MOP + Argentina IGN)
    # Keep client open for elevation fetch too
    async with httpx.AsyncClient() as client:
        # Short Overpass timeout for interactive requests: a cold zone must respond
        # or fail fast, never hang past Cloudflare's ~100s 524 limit. Background
        # pre-warming (periodic_fire_fetch) keeps active zones warm in L2.
        overpass_data = await fetch_roads_combined(bbox, client, overpass_timeout=25.0)

        # Extract road segments, endpoints, and waterway segments
        road_segments, endpoints, ways, waterway_segments, barrier_waterway_segments = extract_roads_and_endpoints(overpass_data, bbox=bbox)

        if not road_segments:
            return {
                "error": "No roads found in area",
                "bbox": bbox,
                "fires_in_area": len(fires)
            }

        # Analyze proximity
        analysis = analyze_fire_road_proximity(fires, road_segments, endpoints)

        # Detect suspicious patterns (simultaneous)
        patterns = detect_suspicious_patterns(fires)
        analysis["patterns"] = patterns
        analysis["bbox_analyzed"] = bbox

        # Don't return all detailed results to keep response smaller.
        # Keep fires near roads or endpoints for user inspection, sorted chronologically.
        suspicious = [
            r for r in analysis["detailed_results"]
            if r["is_near_road"] or r["is_near_endpoint"]
        ]
        del analysis["detailed_results"]
        suspicious.sort(key=lambda f: f"{f.get('acq_date', '9999-99-99')}_{str(f.get('acq_time', '9999')).zfill(4)}")
        if suspicious:
            suspicious[0]["is_first_ignition"] = True
        analysis["suspicious_fires"] = suspicious

        # River barriers BEFORE slope (may switch to alternative road point)
        barrier_stats = check_river_barriers(suspicious, barrier_waterway_segments)
        analysis["barrier_stats"] = barrier_stats

        # Elevation/slope (AFTER barriers, uses corrected road points)
        slope_stats = await enrich_with_slope_analysis(suspicious, client)
        analysis["slope_stats"] = slope_stats

        # Strip internal _road_candidates from response
        for fire in suspicious:
            fire.pop("_road_candidates", None)

        # Single source of truth for suspicion level + interpretation
        verdict = evaluate_suspicion(analysis, fires, patterns,
                                     barrier_stats=barrier_stats, slope_stats=slope_stats,
                                     night_only=night_only)
        suspicion_level = verdict["suspicion_level"]
        interpretation = verdict["interpretation"]
        analysis["suspicion_level"] = suspicion_level
        analysis["interpretation"] = interpretation
        analysis["night_stats"] = verdict["night_stats"]

    # Include road + waterway segments for visualization (sample if too many to avoid huge response)
    sampled_segments = _sample(road_segments, 2000)
    analysis["road_segments"] = [
        [[lat1, lon1], [lat2, lon2]]
        for (lat1, lon1), (lat2, lon2) in sampled_segments
    ]

    # Include all endpoints for visualization
    analysis["all_endpoints"] = [
        {"lat": lat, "lng": lng}
        for lat, lng in endpoints
    ]

    sampled_waterways = _sample(waterway_segments, 500)
    analysis["waterway_segments"] = [
        [[lat1, lon1], [lat2, lon2]]
        for (lat1, lon1), (lat2, lon2) in sampled_waterways
    ]

    # Log analysis to DB (non-blocking)
    if db_pool:
        asyncio.create_task(log_analysis_to_db(
            lat, lng, radius_km, analysis["fires_analyzed"],
            analysis["fires_near_roads_pct"], analysis["fires_near_endpoints_pct"],
            suspicion_level, interpretation
        ))

    return analysis


# ============ HISTORY & ADMIN ENDPOINTS ============

@app.get("/api/fires/history")
async def fires_history(
    request: Request,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    min_lat: Optional[float] = None,
    max_lat: Optional[float] = None,
    min_lng: Optional[float] = None,
    max_lng: Optional[float] = None,
    severity: Optional[str] = None,
    night_only: bool = False,
    limit: int = 500,
    offset: int = 0,
):
    """
    Query historical fires from the database.

    Args:
        date_from/date_to: Date range (YYYY-MM-DD)
        min_lat/max_lat/min_lng/max_lng: Bounding box
        severity: Filter by severity level
        night_only: Only night detections
        limit: Max results (default 500, max 5000)
        offset: Pagination offset
    """
    if check_rate_limit(request, "/api/fires"):
        rate_limit_response()

    if not db_pool:
        raise HTTPException(status_code=503, detail="Database not available")

    limit = max(1, min(5000, limit))
    offset = max(0, offset)

    conditions = []
    params = []
    param_idx = 0

    if date_from:
        param_idx += 1
        conditions.append(f"acq_date >= ${param_idx}")
        params.append(datetime.strptime(date_from, "%Y-%m-%d").date())
    if date_to:
        param_idx += 1
        conditions.append(f"acq_date <= ${param_idx}")
        params.append(datetime.strptime(date_to, "%Y-%m-%d").date())
    if min_lat is not None:
        param_idx += 1
        conditions.append(f"lat >= ${param_idx}")
        params.append(min_lat)
    if max_lat is not None:
        param_idx += 1
        conditions.append(f"lat <= ${param_idx}")
        params.append(max_lat)
    if min_lng is not None:
        param_idx += 1
        conditions.append(f"lng >= ${param_idx}")
        params.append(min_lng)
    if max_lng is not None:
        param_idx += 1
        conditions.append(f"lng <= ${param_idx}")
        params.append(max_lng)
    if severity:
        param_idx += 1
        conditions.append(f"severity = ${param_idx}")
        params.append(severity)
    if night_only:
        conditions.append("daynight = 'N'")

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    # Build LIMIT/OFFSET params separately to keep count query clean
    data_params = list(params)
    param_idx += 1
    limit_param = f"${param_idx}"
    param_idx += 1
    offset_param = f"${param_idx}"
    data_params.extend([limit, offset])

    async with db_pool.acquire() as conn:
        # Get total count (uses only filter params)
        count_row = await conn.fetchrow(f"SELECT COUNT(*) as cnt FROM fires {where}", *params)
        total = count_row["cnt"]

        # Get results (uses filter params + limit/offset)
        rows = await conn.fetch(f"""
            SELECT lat, lng, brightness, frp, confidence, confidence_pct,
                   acq_date, acq_time, satellite, daynight, source,
                   severity_score, severity, fetched_at
            FROM fires {where}
            ORDER BY acq_date DESC, acq_time DESC
            LIMIT {limit_param} OFFSET {offset_param}
        """, *data_params)

    fires = [
        {
            "lat": r["lat"],
            "lng": r["lng"],
            "brightness": r["brightness"],
            "frp": r["frp"],
            "confidence": r["confidence"],
            "confidence_pct": r["confidence_pct"],
            "acq_date": r["acq_date"].isoformat(),
            "acq_time": r["acq_time"],
            "satellite": r["satellite"],
            "daynight": r["daynight"],
            "source": r["source"],
            "severity_score": r["severity_score"],
            "severity": r["severity"],
            "is_night": r["daynight"] == "N",
            "fetched_at": r["fetched_at"].isoformat() if r["fetched_at"] else None,
        }
        for r in rows
    ]

    return {
        "fires": fires,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + limit < total,
    }


@app.post("/api/admin/import-fires")
async def import_fires(request: Request):
    """
    Bulk import fires from JSON. Requires admin API key.

    Body: { "fires": [ { lat, lng, brightness, frp, confidence, confidence_pct,
                          acq_date, acq_time, satellite, daynight, source,
                          severity_score, severity }, ... ] }
    """
    check_admin_auth(request)

    if not db_pool:
        raise HTTPException(status_code=503, detail="Database not available")

    body = await request.json()
    fires = body.get("fires", [])
    if not fires:
        raise HTTPException(status_code=400, detail="No fires provided")

    await store_fires_to_db(fires)
    significant = [f for f in fires if f.get("severity") in ("high", "critical")]

    return {"imported": len(significant), "filtered_out": len(fires) - len(significant),
            "message": f"Imported {len(significant)} high/critical fires ({len(fires) - len(significant)} low/moderate filtered out)"}


@app.get("/api/cache-stats")
async def cache_stats(request: Request):
    """Get road cache statistics. Requires admin API key."""
    check_admin_auth(request)

    now = datetime.now(timezone.utc).timestamp()
    entries = []
    for key, cached in roads_cache.items():
        age_hours = (now - cached["timestamp"]) / 3600
        elements_count = len(cached["data"].get("elements", []))
        entries.append({
            "key": key,
            "age_hours": round(age_hours, 1),
            "elements": elements_count,
            "expires_in_hours": round(ROADS_CACHE_TTL_HOURS - age_hours, 1)
        })

    return {
        "total_cached_regions": len(roads_cache),
        "max_cached_regions": MAX_CACHE_REGIONS,
        "cache_ttl_hours": ROADS_CACHE_TTL_HOURS,
        "entries": entries
    }


@app.delete("/api/cache")
async def clear_cache(request: Request):
    """Clear road cache. Requires admin API key."""
    check_admin_auth(request)

    global roads_cache
    count = len(roads_cache)
    roads_cache = {}
    save_cache_to_disk()
    return {"cleared": count, "message": f"Cleared {count} cached regions"}


# ============ SEO ENDPOINTS ============

@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt():
    """Serve robots.txt for search engine crawlers."""
    return """User-agent: *
Allow: /

Sitemap: https://www.patagoniafires.org/sitemap.xml
"""


@app.get("/sitemap.xml")
async def sitemap_xml():
    """Serve sitemap.xml for search engine indexing."""
    sitemap = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
    <url>
        <loc>https://www.patagoniafires.org/</loc>
        <changefreq>hourly</changefreq>
        <priority>1.0</priority>
    </url>
</urlset>"""
    return Response(content=sitemap, media_type="application/xml")


@app.get("/google164c53a8e323718d.html", response_class=PlainTextResponse)
async def google_verification():
    """Google Search Console verification."""
    return "google-site-verification: google164c53a8e323718d.html"


# Serve frontend
app.mount("/", StaticFiles(directory="static", html=True), name="static")
