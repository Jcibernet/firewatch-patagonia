"""ponytail: one runnable check for the extracted evaluate_suspicion().

Guards the shared suspicion state-machine that main.py (endpoint) and alerts.py
both rely on. Asserts the threshold branches, night gating, and barrier/slope
downgrades behave as the old inline logic did. Run: uv run python test_evaluate_suspicion.py
"""
from main import evaluate_suspicion

NIGHT = {"is_night": True, "acq_date": "2026-02-10", "acq_time": 300}
DAY = {"is_night": False, "acq_date": "2026-02-10", "acq_time": 1400}


def analysis(near_road=0, near_endpoint=0, very_near=0):
    return {
        "fires_near_roads_pct": near_road,
        "fires_near_endpoints_pct": near_endpoint,
        "fires_very_near_endpoints_pct": very_near,
    }


no_patterns = {}
with_patterns = {"simultaneous_groups": [{"time": "x", "count": 2}]}

# 1. very_near > 20 → high
v = evaluate_suspicion(analysis(very_near=25), [DAY, DAY], no_patterns, night_only=True)
assert v["suspicion_level"] == "high", v
assert "Alto porcentaje cerca de accesos" in v["coincidences"]

# 2. near_endpoint > 30 → medium
v = evaluate_suspicion(analysis(near_endpoint=35), [DAY, DAY], no_patterns, night_only=True)
assert v["suspicion_level"] == "medium", v

# 3. near_road > 60 → medium
v = evaluate_suspicion(analysis(near_road=70), [DAY, DAY], no_patterns, night_only=True)
assert v["suspicion_level"] == "medium", v

# 4. nothing → low + default interpretation
v = evaluate_suspicion(analysis(), [DAY, DAY], no_patterns, night_only=True)
assert v["suspicion_level"] == "low" and v["interpretation"] == "Distribución normal.", v

# 5. patterns alone escalate low → high
v = evaluate_suspicion(analysis(), [DAY, DAY], with_patterns, night_only=True)
assert v["suspicion_level"] == "high", v
assert "Mismo horario detectado" in v["coincidences"]

# 6. night gating: same fires, night_only flips whether night coincidences appear
day_args = (analysis(), [NIGHT, NIGHT], no_patterns)
v_gated = evaluate_suspicion(*day_args, night_only=True)
v_open = evaluate_suspicion(*day_args, night_only=False)
assert "Primera ignición nocturna" not in v_gated["coincidences"], v_gated
assert "Primera ignición nocturna" in v_open["coincidences"], v_open
assert v_open["suspicion_level"] == "medium", v_open  # low upgraded by night

# 7. barrier downgrade: medium + barriers (no patterns) → low
barriers = {"total_checked": 5, "fires_with_barrier": 3, "fires_without_barrier": 2}
v = evaluate_suspicion(analysis(near_endpoint=35), [DAY, DAY], no_patterns,
                       barrier_stats=barriers, night_only=True)
assert v["suspicion_level"] == "low", v
assert "Ríos entre focos y caminos" in v["coincidences"]

# 8. barriers do NOT downgrade when patterns present
v = evaluate_suspicion(analysis(near_endpoint=35), [DAY, DAY], with_patterns,
                       barrier_stats=barriers, night_only=True)
assert v["suspicion_level"] != "low", v

# 9. slope easy-access adds coincidence
slope = {"total_with_elevation": 4, "easy_access_count": 3, "uphill_count": 1}
v = evaluate_suspicion(analysis(very_near=25), [DAY, DAY], no_patterns,
                       slope_stats=slope, night_only=True)
assert "Acceso fácil desde caminos" in v["coincidences"], v

# 10. night_stats shape preserved
v = evaluate_suspicion(analysis(), [NIGHT, DAY], no_patterns, night_only=False)
ns = v["night_stats"]
assert ns["night_fires"] == 1 and ns["total_fires"] == 2, ns
assert ns["first_ignition_night"] is True, ns  # NIGHT sorts first (03:00 < 14:00)

print("evaluate_suspicion self-check: all 10 cases passed")
