"""
Twitter alerts for suspicious nighttime fire clusters.

Detects clusters of critical/high fires, runs road proximity analysis,
and tweets when suspicious patterns are found (medium/high suspicion).
"""

import asyncio
import hashlib
import logging
import math
import os
from datetime import datetime, timezone, timedelta

import httpx

logger = logging.getLogger("patagoniafires")

# Twitter API credentials (all optional — skip silently if not set)
TWITTER_API_KEY = os.environ.get("TWITTER_API_KEY")
TWITTER_API_SECRET = os.environ.get("TWITTER_API_SECRET")
TWITTER_ACCESS_TOKEN = os.environ.get("TWITTER_ACCESS_TOKEN")
TWITTER_ACCESS_SECRET = os.environ.get("TWITTER_ACCESS_SECRET")
TWITTER_USERNAME = os.environ.get("TWITTER_USERNAME", "fuegospatagonia")

# Safety limits
COOLDOWN_HOURS = 2
MAX_TWEETS_PER_DAY = 10
MIN_FIRES_PER_CLUSTER = 3
CLUSTER_GRID_SIZE = 0.5  # degrees (~55km)

# Production URL for shareable links and screenshots
SITE_URL = "https://www.patagoniafires.org"


def has_twitter_credentials() -> bool:
    return all([TWITTER_API_KEY, TWITTER_API_SECRET,
                TWITTER_ACCESS_TOKEN, TWITTER_ACCESS_SECRET])


# ---------------------------------------------------------------------------
# Clustering
# ---------------------------------------------------------------------------

def cluster_fires(fires: list) -> list:
    """Cluster fires into geographic groups using a grid approach.

    Groups fires into 0.5-degree grid cells, then merges adjacent cells.
    Returns clusters with >= MIN_FIRES_PER_CLUSTER fires.
    """
    # Assign fires to grid cells
    grid = {}
    for fire in fires:
        cell = (
            round(fire["lat"] / CLUSTER_GRID_SIZE) * CLUSTER_GRID_SIZE,
            round(fire["lng"] / CLUSTER_GRID_SIZE) * CLUSTER_GRID_SIZE,
        )
        grid.setdefault(cell, []).append(fire)

    # Merge adjacent cells using union-find
    cells = list(grid.keys())
    parent = {c: c for c in cells}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for i, c1 in enumerate(cells):
        for c2 in cells[i + 1:]:
            if (abs(c1[0] - c2[0]) <= CLUSTER_GRID_SIZE and
                    abs(c1[1] - c2[1]) <= CLUSTER_GRID_SIZE):
                union(c1, c2)

    # Group cells by root
    merged = {}
    for cell in cells:
        root = find(cell)
        merged.setdefault(root, []).extend(grid[cell])

    # Build cluster info
    clusters = []
    for fires_in_cluster in merged.values():
        if len(fires_in_cluster) < MIN_FIRES_PER_CLUSTER:
            continue
        lats = [f["lat"] for f in fires_in_cluster]
        lngs = [f["lng"] for f in fires_in_cluster]
        clusters.append({
            "fires": fires_in_cluster,
            "count": len(fires_in_cluster),
            "center_lat": sum(lats) / len(lats),
            "center_lng": sum(lngs) / len(lngs),
            "night_count": sum(1 for f in fires_in_cluster if f.get("is_night")),
        })

    # Sort by fire count descending
    clusters.sort(key=lambda c: c["count"], reverse=True)
    return clusters


def compute_cluster_id(cluster: dict) -> str:
    """Generate a unique ID for a cluster based on location + date."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    raw = f"{cluster['center_lat']:.1f}_{cluster['center_lng']:.1f}_{today}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Road analysis (reuses main.py functions)
# ---------------------------------------------------------------------------

async def run_road_analysis(cluster: dict) -> dict | None:
    """Run road proximity analysis on a fire cluster.

    Returns the analysis dict or None on failure.
    """
    from main import (
        fetch_roads_combined, extract_roads_and_endpoints,
        analyze_fire_road_proximity, detect_suspicious_patterns,
        check_river_barriers, enrich_with_slope_analysis,
        evaluate_suspicion, haversine_distance,
    )

    fires = cluster["fires"]
    center_lat = cluster["center_lat"]
    center_lng = cluster["center_lng"]

    # Build bbox around cluster center
    radius_km = 30
    delta_lat = radius_km / 111 * 1.2
    delta_lng = (radius_km / 111) / abs(math.cos(math.radians(center_lat))) * 1.2
    bbox = (center_lat - delta_lat, center_lng - delta_lng,
            center_lat + delta_lat, center_lng + delta_lng)

    # Filter fires within radius
    radius_m = radius_km * 1000
    local_fires = [f for f in fires
                   if haversine_distance(center_lat, center_lng, f["lat"], f["lng"]) <= radius_m]

    if len(local_fires) < MIN_FIRES_PER_CLUSTER:
        return None

    async with httpx.AsyncClient() as client:
        overpass_data = await fetch_roads_combined(bbox, client)
        road_segments, endpoints, ways, waterway_segments, barrier_waterway_segments = (
            extract_roads_and_endpoints(overpass_data, bbox=bbox)
        )

        if not road_segments:
            return None

        analysis = analyze_fire_road_proximity(local_fires, road_segments, endpoints)
        patterns = detect_suspicious_patterns(local_fires)
        analysis["patterns"] = patterns

        # Suspicious fires for barrier/slope analysis
        suspicious = [r for r in analysis["detailed_results"]
                      if r["is_near_road"] or r["is_near_endpoint"]]
        del analysis["detailed_results"]
        analysis["suspicious_fires"] = suspicious

        barrier_stats = check_river_barriers(suspicious, barrier_waterway_segments)
        slope_stats = await enrich_with_slope_analysis(suspicious, client)

        # Shared suspicion logic (same source of truth as analyze-roads endpoint)
        verdict = evaluate_suspicion(analysis, local_fires, patterns,
                                     barrier_stats=barrier_stats, slope_stats=slope_stats)
        analysis["interpretation"] = verdict["interpretation"]
        analysis["suspicion_level"] = verdict["suspicion_level"]

    return analysis


# ---------------------------------------------------------------------------
# Screenshot capture
# ---------------------------------------------------------------------------

async def capture_screenshot(url: str) -> bytes | None:
    """Capture a screenshot of the map using Playwright.

    Returns PNG bytes or None if Playwright is unavailable.
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        logger.warning("Playwright not installed — skipping screenshot")
        return None

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page(viewport={"width": 1280, "height": 720})
            await page.goto(url, wait_until="networkidle", timeout=30000)
            # Wait for map tiles to load
            await page.wait_for_timeout(3000)
            screenshot = await page.screenshot(type="png")
            await browser.close()
            return screenshot
    except Exception as e:
        logger.error(f"Screenshot capture failed: {e}")
        return None


# ---------------------------------------------------------------------------
# Tweet composition
# ---------------------------------------------------------------------------

def build_shareable_url(cluster: dict, date_from: str, date_to: str) -> str:
    """Build a shareable patagoniafires.org URL for the cluster."""
    lat = round(cluster["center_lat"], 2)
    lng = round(cluster["center_lng"], 2)
    return (f"{SITE_URL}#lat={lat}&lng={lng}&zoom=10"
            f"&from={date_from}&to={date_to}&severities=critical,high")


def compose_tweet(cluster: dict, analysis: dict, url: str) -> str:
    """Compose a tweet in Spanish about the suspicious cluster (~280 chars max)."""
    count = cluster["count"]
    night = cluster["night_count"]
    suspicion = analysis["suspicion_level"]
    interpretation = analysis.get("interpretation", "")

    # Pick first key coincidence for the tweet
    key_pattern = ""
    if "Mismo horario" in interpretation:
        key_pattern = "con mismo horario de detección"
    elif "cerca de accesos" in interpretation.lower():
        key_pattern = "cerca de accesos de caminos"
    elif "ignición nocturna" in interpretation.lower():
        key_pattern = "con igniciones nocturnas"
    elif "cerca de caminos" in interpretation.lower():
        key_pattern = "cerca de caminos rurales"

    level_emoji = "🔴" if suspicion == "high" else "🟠"

    # Build tweet
    parts = [
        f"{level_emoji} Alerta: {count} focos de incendio detectados",
    ]
    if night > 0:
        parts[0] += f" ({night} nocturnos)"

    if key_pattern:
        parts.append(key_pattern)

    parts.append(f"\n\n🔍 Ver análisis: {url}")
    parts.append(f"\n#IncendiosForestales #Patagonia")

    tweet = " ".join(parts[:2]) + parts[2] + parts[3]

    # Trim if over 280 (shouldn't happen with these templates)
    if len(tweet) > 280:
        tweet = tweet[:277] + "..."

    return tweet


# ---------------------------------------------------------------------------
# Twitter API
# ---------------------------------------------------------------------------

async def post_tweet(text: str, image_data: bytes | None = None) -> dict | None:
    """Post a tweet via Twitter API v2 (with optional image via v1.1 media upload).

    Returns {"tweet_id": str, "tweet_url": str} or None on failure.
    """
    if not has_twitter_credentials():
        logger.warning("Twitter credentials not set — skipping tweet")
        return None

    try:
        import tweepy
    except ImportError:
        logger.warning("tweepy not installed — skipping tweet")
        return None

    try:
        # v1.1 auth (needed for media upload)
        auth = tweepy.OAuth1UserHandler(
            TWITTER_API_KEY, TWITTER_API_SECRET,
            TWITTER_ACCESS_TOKEN, TWITTER_ACCESS_SECRET,
        )
        api_v1 = tweepy.API(auth)

        # v2 client (for creating tweets)
        client = tweepy.Client(
            consumer_key=TWITTER_API_KEY,
            consumer_secret=TWITTER_API_SECRET,
            access_token=TWITTER_ACCESS_TOKEN,
            access_token_secret=TWITTER_ACCESS_SECRET,
        )

        media_id = None
        if image_data:
            import tempfile
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
                f.write(image_data)
                tmp_path = f.name
            try:
                media = api_v1.media_upload(filename=tmp_path)
                media_id = media.media_id_string
            finally:
                import os as _os
                _os.unlink(tmp_path)

        # Create tweet
        kwargs = {"text": text}
        if media_id:
            kwargs["media_ids"] = [media_id]

        response = client.create_tweet(**kwargs)
        tweet_id = str(response.data["id"])
        tweet_url = f"https://twitter.com/{TWITTER_USERNAME}/status/{tweet_id}"

        logger.info(f"Tweet posted: {tweet_url}")
        return {"tweet_id": tweet_id, "tweet_url": tweet_url}

    except Exception as e:
        logger.error(f"Failed to post tweet: {e}")
        return None


# ---------------------------------------------------------------------------
# DB operations for alert tracking
# ---------------------------------------------------------------------------

async def check_cooldown(db_pool) -> bool:
    """Return True if we're within cooldown period (should NOT tweet)."""
    if not db_pool:
        return False
    try:
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT tweeted_at FROM tweet_alerts WHERE status = 'tweeted' "
                "ORDER BY tweeted_at DESC LIMIT 1"
            )
            if row and row["tweeted_at"]:
                elapsed = datetime.now(timezone.utc) - row["tweeted_at"]
                return elapsed < timedelta(hours=COOLDOWN_HOURS)
    except Exception as e:
        logger.error(f"Cooldown check failed: {e}")
    return False


async def count_tweets_today(db_pool) -> int:
    """Count tweets sent today."""
    if not db_pool:
        return 0
    try:
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT COUNT(*) as cnt FROM tweet_alerts "
                "WHERE status = 'tweeted' AND tweeted_at::date = CURRENT_DATE"
            )
            return row["cnt"] if row else 0
    except Exception as e:
        logger.error(f"Tweet count check failed: {e}")
        return 0


async def is_cluster_already_alerted(db_pool, cluster_id: str) -> bool:
    """Check if this cluster was already alerted (dedup)."""
    if not db_pool:
        return False
    try:
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id FROM tweet_alerts WHERE cluster_id = $1", cluster_id
            )
            return row is not None
    except Exception as e:
        logger.error(f"Dedup check failed: {e}")
        return False


async def record_alert(db_pool, cluster_id: str, cluster: dict,
                       analysis: dict, tweet_text: str, shareable_url: str,
                       result: dict | None, error: str | None = None):
    """Record alert attempt in DB."""
    if not db_pool:
        return
    try:
        status = "tweeted" if result else "failed"
        tweet_id = result.get("tweet_id") if result else None
        tweet_url = result.get("tweet_url") if result else None
        tweeted_at = datetime.now(timezone.utc) if result else None

        async with db_pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO tweet_alerts
                    (cluster_id, center_lat, center_lng, fire_count, night_count,
                     suspicion_level, interpretation, tweet_text, tweet_id, tweet_url,
                     shareable_url, status, error_message, tweeted_at)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)
                ON CONFLICT (cluster_id) DO NOTHING
            """, cluster_id, cluster["center_lat"], cluster["center_lng"],
                cluster["count"], cluster["night_count"],
                analysis["suspicion_level"], analysis["interpretation"],
                tweet_text, tweet_id, tweet_url, shareable_url,
                status, error, tweeted_at)
    except Exception as e:
        logger.error(f"Failed to record alert: {e}")


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

async def check_and_send_alerts(fires: list, db_pool):
    """Main alert pipeline — called from periodic_fire_fetch().

    1. Filter critical/high fires
    2. Cluster geographically
    3. For best cluster: dedup, analyze roads, compose tweet, post
    """
    if not fires:
        return

    # Filter to critical/high severity
    alert_fires = [f for f in fires if f.get("severity") in ("critical", "high")]
    if len(alert_fires) < MIN_FIRES_PER_CLUSTER:
        logger.info(f"Alerts: only {len(alert_fires)} critical/high fires — skipping")
        return

    # Safety: check cooldown and daily limit
    if await check_cooldown(db_pool):
        logger.info("Alerts: within cooldown period — skipping")
        return

    if await count_tweets_today(db_pool) >= MAX_TWEETS_PER_DAY:
        logger.info("Alerts: daily tweet limit reached — skipping")
        return

    # Cluster fires
    clusters = cluster_fires(alert_fires)
    if not clusters:
        logger.info("Alerts: no clusters with enough fires — skipping")
        return

    # Process only the largest cluster (1 tweet per cycle max)
    cluster = clusters[0]
    cluster_id = compute_cluster_id(cluster)

    # Dedup check
    if await is_cluster_already_alerted(db_pool, cluster_id):
        logger.info(f"Alerts: cluster {cluster_id} already alerted — skipping")
        return

    # Run road analysis
    logger.info(f"Alerts: analyzing cluster ({cluster['count']} fires, "
                f"center={cluster['center_lat']:.2f},{cluster['center_lng']:.2f})")
    try:
        analysis = await run_road_analysis(cluster)
    except Exception as e:
        logger.error(f"Alerts: road analysis failed: {e}")
        return

    if not analysis:
        logger.info("Alerts: road analysis returned no results — skipping")
        return

    # Only tweet for medium/high suspicion
    if analysis["suspicion_level"] == "low":
        logger.info(f"Alerts: suspicion level is low — skipping tweet")
        return

    # Build shareable URL
    today = datetime.now(timezone.utc)
    date_to = today.strftime("%Y-%m-%d")
    date_from = (today - timedelta(days=2)).strftime("%Y-%m-%d")
    shareable_url = build_shareable_url(cluster, date_from, date_to)

    # Screenshot solo se usa para el tweet; con posteo desactivado no hace falta.
    screenshot = None

    # Compose tweet
    tweet_text = compose_tweet(cluster, analysis, shareable_url)
    logger.info(f"Alerts: composed tweet ({len(tweet_text)} chars): {tweet_text[:100]}...")

    # Post tweet — DESACTIVADO: la integración Twitter/X no está implementada
    # (el token es inválido y genera 401 en cada ciclo). Registramos la alerta en
    # DB pero no posteamos. Reactivar el bloque de abajo cuando haya credenciales válidas.
    # ponytail: posteo deshabilitado a propósito; reactivar = descomentar.
    result = None
    error = "Twitter posting disabled (not implemented)"
    logger.info("Alerts: Twitter posting disabled — recording alert without posting")
    # if has_twitter_credentials():
    #     result = await post_tweet(tweet_text, screenshot)
    #     if not result:
    #         error = "Tweet API call failed"
    # else:
    #     error = "No Twitter credentials configured"
    #     logger.info("Alerts: no Twitter credentials — recording alert without posting")

    # Record in DB
    await record_alert(db_pool, cluster_id, cluster, analysis,
                       tweet_text, shareable_url, result, error)

    if result:
        logger.info(f"Alerts: tweet sent! {result['tweet_url']}")
    else:
        logger.info(f"Alerts: alert recorded (not tweeted: {error})")
