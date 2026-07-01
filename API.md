# Patagonia Fires API Documentation

**Base URL:** `https://www.patagoniafires.org/api`

## Endpoints

---

### GET `/api/fires`

Obtiene focos de incendio activos detectados por satélites NASA FIRMS.

#### Parameters

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `days` | int | 2 | Período de datos (1-5 días) |
| `min_confidence` | string | "nominal" | Nivel mínimo de confianza: `low`, `nominal`, `high` |
| `date_from` | string | - | Fecha inicio YYYY-MM-DD. Si hay DB, consulta histórico en vez de NASA live |
| `date_to` | string | - | Fecha fin YYYY-MM-DD. Máximo 31 días de rango |
| `min_lat` | float | - | Latitud mínima del bbox |
| `max_lat` | float | - | Latitud máxima del bbox |
| `min_lng` | float | - | Longitud mínima del bbox |
| `max_lng` | float | - | Longitud máxima del bbox |

#### BBox and Safety Limits

Si se manda bbox, deben venir los 4 parámetros. El backend valida rangos (`lat -90..90`, `lng -180..180`), orden correcto, valores finitos y tamaño máximo.

Límites actuales:

| Limit | Value |
|-------|-------|
| Date range | 31 días |
| BBox lat span | 55 grados |
| BBox lng span | 90 grados |
| BBox area | 3000 grados² |

El frontend usa este endpoint con bbox visible + margen, recortado a Argentina/Chile. Por eso `stats` representa el área cargada/visible, no necesariamente todo el país/región.

#### Response

```json
{
  "fires": [
    {
      "lat": -42.7654,
      "lng": -71.2345,
      "brightness": 312.5,
      "frp": 45.2,
      "confidence": "high",
      "confidence_pct": 90,
      "acq_date": "2024-01-15",
      "acq_time": 1430,
      "satellite": "N20",
      "daynight": "D",
      "source": "viirs_noaa20",
      "hours_ago": 3.5,
      "is_night": false,
      "severity_score": 72,
      "severity": "critical"
    }
  ],
  "stats": {
    "total": 156,
    "critical": 12,
    "high": 34,
    "moderate": 67,
    "low": 43,
    "night_detections": 28,
    "avg_frp": 23.4,
    "max_frp": 156.7
  },
  "updated_at": "2024-01-15T14:35:22.123456+00:00"
}
```

#### Severity Levels

| Level | Score | Description |
|-------|-------|-------------|
| `critical` | 70-100 | Alta intensidad, alta confianza, muy reciente |
| `high` | 50-69 | Intensidad significativa o alta confianza |
| `moderate` | 30-49 | Intensidad/confianza moderada |
| `low` | 0-29 | Baja intensidad, antiguo o baja confianza |

#### Example

```bash
# Focos de las últimas 48 horas con confianza alta
curl "https://www.patagoniafires.org/api/fires?days=2&min_confidence=high"

# Focos en una zona específica, con filtro SQL parametrizado si hay DB
curl "https://www.patagoniafires.org/api/fires?date_from=2026-06-17&date_to=2026-06-18&min_confidence=nominal&min_lat=-45&max_lat=-40&min_lng=-72&max_lng=-68"
```

---

### GET `/api/analyze-roads`

Analiza la proximidad de focos de incendio a caminos y sus finales (dead ends). Útil para detectar patrones de incendios intencionales.

#### Parameters

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `lat` | float | - | Latitud del centro del área a analizar |
| `lng` | float | - | Longitud del centro del área a analizar |
| `radius_km` | float | 50 | Radio del área en kilómetros (frontend usa 10-25km según zoom) |
| `days` | int | 2 | Período de datos (1-5 días, fallback si no hay date range) |
| `severities` | string | all | Severidades a incluir, comma-separated: `critical,high,moderate,low` |
| `night_only` | bool | false | Solo analizar detecciones nocturnas |
| `date_from` | string | - | Fecha inicio YYYY-MM-DD (usa DB en vez de NASA) |
| `date_to` | string | - | Fecha fin YYYY-MM-DD (usa DB en vez de NASA) |

#### Response

```json
{
  "fires_analyzed": 45,
  "roads_found": 1234,
  "endpoints_found": 89,
  "fires_near_roads": 38,
  "fires_near_roads_pct": 84.4,
  "fires_near_endpoints": 23,
  "fires_near_endpoints_pct": 51.1,
  "fires_very_near_endpoints": 12,
  "fires_very_near_endpoints_pct": 26.7,
  "thresholds": {
    "near_road_m": 350,
    "near_endpoint_m": 500,
    "very_near_endpoint_m": 350
  },
  "interpretation": "PROBLEMATICO: alto % cerca de accesos, mismo horario detectado",
  "suspicion_level": "high",
  "bbox_analyzed": [-43.2, -72.1, -42.3, -71.0],
  "patterns": {
    "simultaneous_groups": [
      { "time": "2024-01-15_1430", "count": 3, "fires": [...] }
    ],
    "pattern_alert": true
  },
  "suspicious_fires": [
    {
      "lat": -42.7654,
      "lng": -71.2345,
      "severity": "critical",
      "is_night": true,
      "road_distance_m": 123,
      "endpoint_distance_m": 187,
      "nearest_endpoint": [-42.7680, -71.2312],
      "nearest_road_point": [-42.7660, -71.2330],
      "is_near_road": true,
      "is_near_endpoint": true,
      "is_very_near_endpoint": true,
      "fire_elevation_m": 845.2,
      "road_elevation_m": 812.0,
      "elevation_diff_m": 33.2,
      "slope_pct": 27.0,
      "access_difficulty": "cuesta arriba",
      "river_barrier": true,
      "nearest_waterway_distance_m": 85
    }
  ],
  "slope_stats": {
    "easy_access_count": 8,
    "uphill_count": 3,
    "total_with_elevation": 11
  },
  "barrier_stats": {
    "fires_with_barrier": 3,
    "fires_without_barrier": 8,
    "total_checked": 11
  },
  "road_segments": [[[lat1, lng1], [lat2, lng2]], ...],
  "waterway_segments": [[[lat1, lng1], [lat2, lng2]], ...],
  "all_endpoints": [{"lat": -42.76, "lng": -71.23}, ...]
}
```

#### Road Types Analyzed

Solo caminos rurales/acceso (para detectar rutas de ignición):
- `track`, `path`, `service`, `unclassified`, `residential`

Excluidos: `motorway`, `trunk`, `primary`, `secondary`, `tertiary`

#### Suspicion Levels

| Level | Condition | Interpretation |
|-------|-----------|----------------|
| `high` | >20% muy cerca de accesos (<350m) | PROBLEMATICO |
| `high` | Patrones detectados (simultáneos) sin alta proximidad | SOSPECHOSO |
| `medium` | >30% cerca de accesos (<500m) | SOSPECHOSO |
| `medium` | >60% cerca de caminos (<350m) | NOTABLE |
| `low` | Sin coincidencias | Distribución normal |

#### Pattern Detection

| Pattern | Description |
|---------|-------------|
| `simultaneous_groups` | Focos con mismo horario exacto (acq_date + acq_time) |
| `pattern_alert` | `true` si se detectó algún patrón sospechoso |

#### Elevation / Slope Analysis

Each suspicious fire includes elevation data from Open-Meteo (SRTM 90m). Compares elevation at the fire vs the nearest road point to assess terrain accessibility.

| Field | Description |
|-------|-------------|
| `fire_elevation_m` | Elevation at the fire location (meters) |
| `road_elevation_m` | Elevation at the nearest road point (meters) |
| `elevation_diff_m` | Difference (fire - road). Positive = fire is above road |
| `slope_pct` | Grade percentage between road and fire |
| `access_difficulty` | `"acceso fácil"` (flat/downhill) or `"cuesta arriba"` (>8% uphill) |

`slope_stats` in the response summarizes how many fires have easy vs uphill access. If ≥50% have easy access, `"acceso fácil desde caminos"` is added to the interpretation.

Elevation data is fetched via [Open-Meteo Elevation API](https://open-meteo.com/en/docs/elevation-api) (free, no API key). If the API is unavailable, analysis proceeds without slope data (graceful degradation).

#### River / Waterway Barrier Detection

Detects when a river, stream, or canal runs between a fire and its nearest road. If a waterway crosses the fire→road line, that road is likely NOT the access route (reducing false positives).

| Field | Description |
|-------|-------------|
| `river_barrier` | `true` if a waterway intersects the fire→road line |
| `nearest_waterway_distance_m` | Distance to nearest waterway segment (meters) |

`barrier_stats` summarizes how many fires have river barriers. If ≥40% of fires have barriers, `"ríos entre focos y caminos"` is added to the interpretation and suspicion may be downgraded (unless strong patterns exist).

`waterway_segments` contains the waterway geometry for map visualization (capped at 500 segments). Drawn as dashed blue lines on the map.

Waterways are fetched in the same Overpass query as roads (no extra HTTP call). Only physical barriers are included: `river`, `stream`, `canal`.

#### Example

```bash
# Analizar zona de Biobío, Chile - solo focos críticos nocturnos
curl "https://www.patagoniafires.org/api/analyze-roads?lat=-37.5&lng=-72.5&radius_km=10&severities=critical&night_only=true"
```

---

### GET `/api/fires/history`

Consulta focos históricos almacenados en la base de datos PostgreSQL.

**Requiere**: Base de datos conectada (retorna 503 si no hay DB).

#### Parameters

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `date_from` | string | - | Fecha inicio (YYYY-MM-DD) |
| `date_to` | string | - | Fecha fin (YYYY-MM-DD) |
| `min_lat` | float | - | Latitud mínima (bounding box) |
| `max_lat` | float | - | Latitud máxima (bounding box) |
| `min_lng` | float | - | Longitud mínima (bounding box) |
| `max_lng` | float | - | Longitud máxima (bounding box) |
| `severity` | string | - | Filtrar por severidad: `critical`, `high`, `moderate`, `low` |
| `night_only` | bool | false | Solo detecciones nocturnas |
| `limit` | int | 500 | Máximo de resultados (max 5000) |
| `offset` | int | 0 | Offset para paginación |

#### Response

```json
{
  "fires": [
    {
      "lat": -42.7654,
      "lng": -71.2345,
      "brightness": 312.5,
      "frp": 45.2,
      "confidence": "high",
      "confidence_pct": 90,
      "acq_date": "2025-12-15",
      "acq_time": 1430,
      "satellite": "N20",
      "daynight": "D",
      "source": "viirs_noaa20",
      "severity_score": 72,
      "severity": "critical",
      "is_night": false,
      "fetched_at": "2026-01-15T14:35:22+00:00"
    }
  ],
  "total": 15234,
  "limit": 500,
  "offset": 0,
  "has_more": true
}
```

#### Example

```bash
# Focos en Biobío desde diciembre 2025
curl "https://www.patagoniafires.org/api/fires/history?date_from=2025-12-01&min_lat=-38&max_lat=-36&min_lng=-73&max_lng=-71&severity=critical"
```

---

### POST `/api/admin/import-fires` 🔒

Importación masiva de focos desde JSON. Ignora duplicados (UNIQUE constraint en lat+lng+date+time).

**Requiere autenticación admin** (ver [Autenticación](#autenticación)).
**Requiere**: Base de datos conectada (retorna 503 si no hay DB).

#### Request Body

```json
{
  "fires": [
    {
      "lat": -42.7654,
      "lng": -71.2345,
      "brightness": 312.5,
      "frp": 45.2,
      "confidence": "high",
      "confidence_pct": 90,
      "acq_date": "2025-12-15",
      "acq_time": 1430,
      "satellite": "N20",
      "daynight": "D",
      "source": "viirs_noaa20",
      "severity_score": 72,
      "severity": "critical"
    }
  ]
}
```

#### Response

```json
{
  "imported": 150,
  "message": "Imported 150 fires (duplicates ignored)"
}
```

#### Example

```bash
curl -X POST "https://www.patagoniafires.org/api/admin/import-fires" \
  -H "X-Admin-Key: tu-api-key-secreta" \
  -H "Content-Type: application/json" \
  -d '{"fires": [...]}'
```

---

### GET `/api/cache-stats` 🔒

Estadísticas del cache de datos de caminos (OpenStreetMap).

**Requiere autenticación admin** (ver [Autenticación](#autenticación)).

#### Response

```json
{
  "total_cached_regions": 5,
  "max_cached_regions": 10,
  "cache_ttl_hours": 24,
  "entries": [
    {
      "key": "a1b2c3d4e5f6",
      "age_hours": 3.5,
      "elements": 15234,
      "expires_in_hours": 20.5
    }
  ]
}
```

---

### DELETE `/api/cache` 🔒

Limpia el cache de datos de caminos. Útil para forzar recarga desde Overpass API.

**Requiere autenticación admin** (ver [Autenticación](#autenticación)).

#### Response

```json
{
  "cleared": 5,
  "message": "Cleared 5 cached regions"
}
```

---

### GET `/health`

Healthcheck de servicio y dependencias.

#### Response

```json
{
  "status": "ok",
  "nasa_key": true,
  "sentry": true,
  "db": "connected"
}
```

`sentry` indica si `SENTRY_DSN` está configurado. `db` puede ser `connected`, `error` o `unavailable`.

---

### GET `/api/config`

Config pública consumida por el frontend. El DSN de Sentry es un identificador público por diseño; no es un secreto.

#### Response

```json
{
  "sentry_dsn": "https://...@...ingest.sentry.io/...",
  "sentry_environment": "production",
  "sentry_release": null
}
```

Si Sentry no está configurado, `sentry_dsn` es `null` y el frontend no inicializa Sentry.

---

### GET `/robots.txt`

Archivo para crawlers de buscadores.

```
User-agent: *
Allow: /

Sitemap: https://www.patagoniafires.org/sitemap.xml
```

---

### GET `/sitemap.xml`

Mapa del sitio para indexación en buscadores.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
    <url>
        <loc>https://www.patagoniafires.org/</loc>
        <changefreq>hourly</changefreq>
        <priority>1.0</priority>
    </url>
</urlset>
```

---

## URL Parameters (Frontend)

La aplicación web soporta URLs compartibles con el estado del mapa.
Usa hash fragments (`#`) para sobrevivir redirecciones de Twitter/redes sociales.
Compatible con query params (`?`) para URLs antiguas:

```
https://www.patagoniafires.org#lat=-42.7&lng=-71.6&zoom=10&from=2026-06-16&to=2026-06-18&severities=critical,high&night=true
```

| Param | Type | Description |
|-------|------|-------------|
| `lat` | float | Latitud del centro del mapa |
| `lng` | float | Longitud del centro del mapa |
| `zoom` | int | Nivel de zoom (4-18) |
| `from` | string | Fecha inicio YYYY-MM-DD |
| `to` | string | Fecha fin YYYY-MM-DD |
| `days` | int | Parámetro legacy, todavía soportado si no hay `from`/`to` |
| `severities` | string | Filtros activos, comma-separated |
| `night` | bool | Filtro solo nocturnos |

---

## Data Sources

### NASA FIRMS (Fire Data)
- **VIIRS SNPP** - 375m resolution
- **VIIRS NOAA-20** - 375m resolution
- **MODIS** - 1km resolution
- Update frequency: ~3 hours
- Coverage: Argentina & Chile

### Map Tiles
- **Satélite**: Esri World Imagery + Esri Transportation + Esri Boundaries/Places (capa default)
- **Táctico**: CARTO `dark_all`
- **Terreno**: OpenTopoMap
- El mapa base satelital carga global; los datos de focos están acotados a Argentina/Chile.

### OpenStreetMap Overpass (Roads)
- Rural/access road network only
- Cached for 24 hours (roads don't change often)
- Fallback endpoints for reliability

---

## Autenticación

Los endpoints marcados con 🔒 requieren autenticación mediante header `X-Admin-Key`.

### Header requerido

```
X-Admin-Key: <ADMIN_API_KEY>
```

### Ejemplo

```bash
# Con autenticación
curl https://www.patagoniafires.org/api/cache-stats \
  -H "X-Admin-Key: tu-api-key-secreta"

# Limpiar cache
curl -X DELETE https://www.patagoniafires.org/api/cache \
  -H "X-Admin-Key: tu-api-key-secreta"
```

### Errores de autenticación

| Status | Mensaje | Causa |
|--------|---------|-------|
| `401 Unauthorized` | "Unauthorized" | Key faltante o inválida |
| `403 Forbidden` | "Admin endpoints disabled" | `ADMIN_API_KEY` no configurada en servidor |

---

## Rate Limits

| Endpoint | Limit | Window |
|----------|-------|--------|
| `/api/fires` | 60 requests | 1 minuto |
| `/api/analyze-roads` | 20 requests | 1 minuto |
| General | 120 requests | 1 minuto |

Cuando se excede el límite:
```json
{
  "detail": "Límite de requests excedido. Tranquilo, los incendios no se van a ir a ningún lado."
}
```
HTTP Status: `429 Too Many Requests`

---

## Error Responses

```json
{
  "error": "No fires found",
  "stats": null
}
```

```json
{
  "error": "Area too large. Please specify lat/lng and radius_km to analyze a specific region.",
  "suggestion": "Try: /api/analyze-roads?lat=-42.7&lng=-71.6&radius_km=10",
  "fires_found": 156
}
```
