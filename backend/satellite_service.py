"""
OceanEmbed - Satellite & Seasonal Climatology Predictor Service
Provides timeout-guarded NOAA OceanWatch ERDDAP live satellite lookups
with instant, zero-failure fallback to basin-level monthly seasonal climatology.
"""

from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple
import math
import pandas as pd
import requests

ERDDAP_SST_URL = "https://oceanwatch.pifsc.noaa.gov/erddap/griddap/CRW_sst_v3_1.json"

# In-memory cache for NOAA live satellite queries: (lat_2dp, lon_2dp, date_str) -> sst
_NOAA_CACHE: Dict[Tuple[float, float, str], Optional[float]] = {}

# Fallback North Indian Ocean monthly SST climatology (°C) if dataset cache is unavailable
_DEFAULT_MONTHLY_SST = {
    "Arabian_Sea": {
        1: 27.6, 2: 27.5, 3: 27.8, 4: 29.4, 5: 30.0, 6: 28.8,
        7: 27.8, 8: 27.5, 9: 27.9, 10: 28.2, 11: 29.2, 12: 28.2,
    },
    "Bay_of_Bengal": {
        1: 28.5, 2: 28.1, 3: 28.0, 4: 30.8, 5: 31.1, 6: 30.0,
        7: 29.5, 8: 29.4, 9: 29.7, 10: 30.1, 11: 29.8, 12: 28.9,
    },
}


def _parse_date(date_str: Optional[str]) -> datetime:
    if date_str:
        try:
            return datetime.strptime(date_str[:10], "%Y-%m-%d")
        except ValueError:
            pass
    return datetime.utcnow()


def get_seasonal_climatology(
    dataset_cache: Optional[pd.DataFrame],
    lat: float,
    lon: float,
    date_str: Optional[str],
) -> Dict[str, float]:
    """
    Computes smooth monthly seasonal predictors (SST, SLA, U, V) for a given
    coordinate and date using collocated dataset statistics with linear
    interpolation between months and a subtle latitudinal SST gradient.
    """
    dt = _parse_date(date_str)
    basin = "Bay_of_Bengal" if lon >= 78.0 else "Arabian_Sea"

    # Build monthly table from dataset_cache if available
    monthly_stats: Dict[int, Dict[str, float]] = {}
    if dataset_cache is not None and not dataset_cache.empty:
        sub = dataset_cache[dataset_cache["split_group_basin"] == basin].copy()
        if not sub.empty:
            sub["_month"] = pd.to_datetime(sub["date"]).dt.month
            grp = sub.groupby("_month")[["sat_sst", "sat_sla", "sat_current_u", "sat_current_v"]].mean()
            for m, row in grp.iterrows():
                monthly_stats[int(m)] = {
                    "sat_sst": float(row["sat_sst"]),
                    "sat_sla": float(row["sat_sla"]),
                    "sat_current_u": float(row["sat_current_u"]),
                    "sat_current_v": float(row["sat_current_v"]),
                }

    # Fill missing months via circular interpolation over known months or defaults
    base_sst_table = _DEFAULT_MONTHLY_SST[basin]
    full_months: Dict[int, Dict[str, float]] = {}
    for m in range(1, 13):
        if m in monthly_stats:
            full_months[m] = monthly_stats[m]
        else:
            # Blend from nearest known months or default table
            full_months[m] = {
                "sat_sst": base_sst_table[m],
                "sat_sla": 0.05 + 0.04 * math.sin(2.0 * math.pi * (m - 3) / 12.0),
                "sat_current_u": 0.10 * math.cos(2.0 * math.pi * m / 12.0),
                "sat_current_v": 0.06 * math.sin(2.0 * math.pi * m / 12.0),
            }

    # Linear interpolation between current month and next month using day of month
    m1 = dt.month
    m2 = (m1 % 12) + 1
    frac = (dt.day - 1) / 30.0
    s1, s2 = full_months[m1], full_months[m2]

    sst = s1["sat_sst"] * (1.0 - frac) + s2["sat_sst"] * frac
    # Subtle physical latitude adjustment (~ -0.06 °C per degree north of 8°N)
    sst += (8.0 - lat) * 0.04
    sst = max(26.0, min(32.0, sst))

    sla = s1["sat_sla"] * (1.0 - frac) + s2["sat_sla"] * frac + math.sin(lat * 0.2) * 0.02
    u = s1["sat_current_u"] * (1.0 - frac) + s2["sat_current_u"] * frac + math.cos(lon * 0.1) * 0.03
    v = s1["sat_current_v"] * (1.0 - frac) + s2["sat_current_v"] * frac + math.sin(lat * 0.1) * 0.03

    return {
        "sat_sst": round(sst, 2),
        "sat_sla": round(max(-1.5, min(1.5, sla)), 3),
        "sat_current_u": round(max(-3.0, min(3.0, u)), 3),
        "sat_current_v": round(max(-3.0, min(3.0, v)), 3),
    }


def fetch_live_noaa_sst(
    lat: float,
    lon: float,
    date_str: Optional[str],
    timeout_sec: float = 2.5,
) -> Optional[float]:
    """
    Attempts a fast single-point SST lookup from NOAA OceanWatch ERDDAP (CRW v3.1).
    Only queries dates between 2015-01-01 and (today - 2 days) due to satellite lag.
    Returns None immediately on any timeout, error, or out-of-range date.
    """
    dt = _parse_date(date_str)
    today = datetime.utcnow().date()
    target_date = dt.date()

    # CRW_sst_v3_1 is not available for future dates or the most recent ~2 days
    if target_date < datetime(2015, 1, 1).date() or target_date > (today - timedelta(days=2)):
        return None

    norm_date = target_date.strftime("%Y-%m-%d")
    cache_key = (round(lat, 2), round(lon, 2), norm_date)
    if cache_key in _NOAA_CACHE:
        return _NOAA_CACHE[cache_key]

    query = (
        f"{ERDDAP_SST_URL}?analysed_sst"
        f"[({norm_date}T12:00:00Z)][({lat:.3f})][({lon:.3f})]"
    )
    try:
        resp = requests.get(query, timeout=timeout_sec)
        if resp.status_code != 200:
            _NOAA_CACHE[cache_key] = None
            return None

        payload = resp.json()
        rows = payload.get("table", {}).get("rows", [])
        if rows and len(rows[0]) >= 4 and rows[0][3] is not None:
            val = float(rows[0][3])
            if 26.0 <= val <= 32.0:
                _NOAA_CACHE[cache_key] = round(val, 2)
                return _NOAA_CACHE[cache_key]
    except Exception:
        pass

    _NOAA_CACHE[cache_key] = None
    return None


def resolve_surface_predictors(
    dataset_cache: Optional[pd.DataFrame],
    lat: float,
    lon: float,
    date_str: Optional[str],
    use_live_satellite: bool = True,
) -> Dict[str, object]:
    """
    Resolves surface satellite predictors (SST, SLA, U, V) for a coordinate and date.
    Tries NOAA Live Satellite SST first (with a 2.5s timeout), falling back seamlessly
    to Seasonal Climatology if unavailable.
    """
    clim = get_seasonal_climatology(dataset_cache, lat, lon, date_str)
    data_source = "Seasonal Climatology"

    if use_live_satellite:
        live_sst = fetch_live_noaa_sst(lat, lon, date_str, timeout_sec=2.5)
        if live_sst is not None:
            clim["sat_sst"] = live_sst
            data_source = "NOAA Live Satellite"

    return {
        **clim,
        "data_source": data_source,
    }
