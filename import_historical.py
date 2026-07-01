#!/usr/bin/env python3
"""
Import historical fire data from NASA FIRMS into PostgreSQL.

Usage:
    DATABASE_URL=postgresql://... NASA_FIRMS_KEY=... python import_historical.py [--from 2025-12-01] [--to 2026-02-15]

Covers 3 sources (VIIRS_SNPP, VIIRS_NOAA20, MODIS) in 5-day windows.
NASA FIRMS API limit: 5000 transactions per 10 min (we use ~48 total).
"""

import asyncio
import argparse
import csv
import io
import os
import sys
from datetime import date, datetime, timedelta, timezone

import asyncpg
import httpx

DATABASE_URL = os.environ.get("DATABASE_URL")
NASA_KEY = os.environ.get("NASA_FIRMS_KEY")
BBOX = "-73.5,-55.5,-53.5,-21.5"  # Argentina + Chile

SOURCES = {
    "viirs_snpp": "VIIRS_SNPP_NRT",
    "viirs_noaa20": "VIIRS_NOAA20_NRT",
    "modis": "MODIS_NRT",
}


def parse_confidence(conf: str) -> tuple[str, int]:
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


def calc_severity_score(frp: float, confidence_num: int, is_night: bool) -> int:
    """Simplified severity for historical data (no recency component)."""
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

    # Historical data: fixed recency score of 15 (middle value)
    recency_score = 15

    night_bonus = 3 if is_night else 0
    total = frp_score + conf_score + recency_score + night_bonus
    return min(100, max(0, int(total)))


def get_severity_level(score: int) -> str:
    if score >= 70:
        return "critical"
    elif score >= 50:
        return "high"
    elif score >= 30:
        return "moderate"
    else:
        return "low"


def parse_csv_text(text: str, source_key: str) -> list[tuple]:
    """Parse FIRMS CSV into tuples ready for DB insert."""
    reader = csv.DictReader(io.StringIO(text))
    rows = []
    for row in reader:
        try:
            lat = float(row["latitude"])
            lng = float(row["longitude"])
            brightness = float(row.get("bright_ti4") or row.get("brightness") or 0)
            frp = float(row.get("frp") or 0)
            conf_level, conf_num = parse_confidence(row.get("confidence", "n"))
            acq_date = datetime.strptime(row["acq_date"], "%Y-%m-%d").date()
            acq_time = int(row["acq_time"])
            satellite = row.get("satellite", "")
            daynight = row.get("daynight", "D")
            is_night = daynight == "N"

            severity_score = calc_severity_score(frp, conf_num, is_night)
            severity = get_severity_level(severity_score)

            rows.append((
                lat, lng, brightness, frp, conf_level, conf_num,
                acq_date, acq_time, satellite, daynight, source_key,
                severity_score, severity
            ))
        except (ValueError, KeyError):
            continue
    return rows


def generate_windows(start: date, end: date, window_days: int = 5) -> list[date]:
    """Generate start dates for 5-day fetch windows."""
    dates = []
    current = start
    while current < end:
        dates.append(current)
        current += timedelta(days=window_days)
    return dates


async def fetch_window(client: httpx.AsyncClient, source_key: str, source_name: str,
                       window_date: date) -> list[tuple]:
    """Fetch one 5-day window for one source."""
    url = (
        f"https://firms.modaps.eosdis.nasa.gov/api/area/csv/"
        f"{NASA_KEY}/{source_name}/{BBOX}/5/{window_date.isoformat()}"
    )
    try:
        r = await client.get(url, timeout=60.0)
        if r.status_code == 200 and not r.text.startswith("Invalid"):
            rows = parse_csv_text(r.text, source_key)
            return rows
        else:
            print(f"  WARNING: {source_name} {window_date} -> HTTP {r.status_code}: {r.text[:100]}")
    except Exception as e:
        print(f"  ERROR: {source_name} {window_date} -> {e}")
    return []


async def main():
    parser = argparse.ArgumentParser(description="Import historical fire data from NASA FIRMS")
    parser.add_argument("--from-date", default="2025-12-01", help="Start date (YYYY-MM-DD)")
    parser.add_argument("--to-date", default=date.today().isoformat(), help="End date (YYYY-MM-DD)")
    parser.add_argument("--dry-run", action="store_true", help="Fetch but don't insert into DB")
    args = parser.parse_args()

    if not NASA_KEY:
        print("ERROR: Set NASA_FIRMS_KEY environment variable")
        sys.exit(1)
    if not DATABASE_URL and not args.dry_run:
        print("ERROR: Set DATABASE_URL environment variable (or use --dry-run)")
        sys.exit(1)

    start = datetime.strptime(args.from_date, "%Y-%m-%d").date()
    end = datetime.strptime(args.to_date, "%Y-%m-%d").date()
    windows = generate_windows(start, end)

    print(f"Importing fires from {start} to {end}")
    print(f"  {len(windows)} windows x {len(SOURCES)} sources = {len(windows) * len(SOURCES)} API calls")
    print()

    # Connect to DB
    pool = None
    if not args.dry_run:
        pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
        # Ensure table exists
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
                )
            """)
        print("DB connected, table ready\n")

    total_fetched = 0
    total_inserted = 0

    async with httpx.AsyncClient() as client:
        for i, window_date in enumerate(windows):
            window_end = min(window_date + timedelta(days=4), end)
            print(f"[{i+1}/{len(windows)}] {window_date} -> {window_end}")

            # Fetch all 3 sources for this window concurrently
            tasks = [
                fetch_window(client, key, name, window_date)
                for key, name in SOURCES.items()
            ]
            results = await asyncio.gather(*tasks)

            window_rows = []
            for source_key, rows in zip(SOURCES.keys(), results):
                print(f"  {source_key}: {len(rows)} fires")
                window_rows.extend(rows)

            # Deduplicate within window
            seen = set()
            unique_rows = []
            for row in window_rows:
                key = (round(row[0], 4), round(row[1], 4), row[6], row[7])  # lat, lng, date, time
                if key not in seen:
                    seen.add(key)
                    unique_rows.append(row)

            # Keep only high + critical severity
            unique_rows = [r for r in unique_rows if r[12] in ("high", "critical")]

            total_fetched += len(unique_rows)
            print(f"  -> {len(unique_rows)} unique fires (high+critical only)")

            # Insert into DB
            if pool and unique_rows:
                async with pool.acquire() as conn:
                    inserted = await conn.executemany("""
                        INSERT INTO fires (lat, lng, brightness, frp, confidence, confidence_pct,
                                           acq_date, acq_time, satellite, daynight, source,
                                           severity_score, severity)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
                        ON CONFLICT (lat, lng, acq_date, acq_time) DO NOTHING
                    """, unique_rows)
                total_inserted += len(unique_rows)

            # Small delay to be nice to the API (not strictly needed, well under limits)
            await asyncio.sleep(1)

    print(f"\nDone!")
    print(f"  Total fetched: {total_fetched} unique fires")
    if pool:
        # Get actual row count
        async with pool.acquire() as conn:
            count = await conn.fetchval("SELECT COUNT(*) FROM fires")
        print(f"  Total in DB: {count} fires (dupes ignored)")
        await pool.close()
    else:
        print("  (dry run — nothing inserted)")


if __name__ == "__main__":
    asyncio.run(main())
