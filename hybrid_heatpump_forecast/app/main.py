"""
Hybrid Heatpump Energy Forecast - Home Assistant app

Hour-by-hour forecast (48 h) of heat demand, heat pump electricity and gas use
for a hybrid heating system (air/water heat pump + gas boiler), published as
Home Assistant sensors (with an hourly cumulative series usable by Predbat).

Model per hour:
  heat demand = heat_loss * (setpoint - T_out) - internal gains - solar gain
  (with a simple thermal-mass simulation of the indoor temperature)
  T_out >= bivalence  -> heat pump up to hp_max_thermal_kw, boiler tops up
  T_out <  bivalence  -> boiler only, and it stays on the boiler until T_out
                         reaches the return temperature (hysteresis)
  heat pump electricity = heat / COP(T_out), COP linear between -7 and +7 °C
  gas = boiler heat / boiler efficiency

The bivalence temperature can be learned from real switches recorded by the
"Hybrid gas switch logger" blueprint (input_text history), see README.
"""
import json
import math
import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

VERSION = "2.4.0"
print(f"Hybrid Heatpump Energy Forecast v{VERSION} starting..", flush=True)

OPTIONS_PATH = "/data/options.json"
FORECAST_LOG = "/config/forecast_log.json" if os.path.isdir("/config") else "/data/forecast_log.json"

with open(OPTIONS_PATH, "r") as f:
    cfg = json.load(f)


def opt(key, default=None):
    v = cfg.get(key)
    return default if v in (None, "") else v


# ---------------- connection ----------------
# Inside Home Assistant OS the app talks to Core through the Supervisor proxy
# (homeassistant_api: true) - no long-lived token needed. ha_url/ha_token are
# only for running the script outside Home Assistant.
if opt("ha_url") and opt("ha_token"):
    HA_URL = opt("ha_url").rstrip("/")
    TOKEN = opt("ha_token")
    WS_URL = HA_URL.replace("http", "ws", 1) + "/api/websocket"
else:
    HA_URL = "http://supervisor/core"
    TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
    WS_URL = "ws://supervisor/core/websocket"

HEADERS = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}

BOILER_EFF = float(opt("boiler_efficiency", 0.92))
SENSOR_PREFIX = opt("sensor_prefix", "hybrid")
INDOOR_ENTITY = opt("indoor_temp_entity")
HP_TODAY_ENTITY = opt("hp_energy_today_entity")          # daily HP electricity, resets at midnight
GAS_TODAY_ENTITY = opt("gas_energy_today_entity")        # daily gas kWh, resets at midnight
RATIO_ENTITY = opt("energy_cost_ratio_entity")           # e.g. number.thermostat_energy_cost_ratio
SWITCH_HISTORY_ENTITY = opt("switch_history_entity", "input_text.hybrid_gas_switch_history")
RETURN_TEMP_ENTITY = opt("return_temp_entity", "input_number.hybrid_hp_return_temp")  # logger: last back-to-HP temp
ON_GAS_ENTITY = opt("on_gas_entity", "input_boolean.hybrid_on_gas")                 # logger: boiler running now
CREATE_HELPERS = bool(cfg.get("create_helpers", True))
WEATHER_MODEL = opt("weather_model")                     # Open-Meteo model, empty = best_match
OUTDOOR_ENTITY = opt("outdoor_temp_entity")              # measured outdoor temp, for the model comparison
FALLBACK_WEATHER = opt("fallback_weather_entity")        # HA weather entity used when Open-Meteo is down, empty = auto
COMPARE_MODELS = ["best_match", "knmi_seamless", "meteofrance_seamless", "icon_seamless",
                  "ecmwf_ifs025", "ukmo_seamless", "gfs_seamless"]
_compare_done_for = None

# Model parameters: (key, helper entity, legacy helper entity, default, min, max, step, unit)
# Defaults were fitted on one Belgian house (Oct 2025 - Oct 2026) - calibrate for yours.
PARAMS = [
    ("setpoint",   "input_number.hybrid_indoor_setpoint",    "input_number.indoor_setpoint",              20.4, 10, 26, 0.1, "°C"),
    ("heat_loss",  "input_number.hybrid_heat_loss",          "input_number.heat_loss",                    0.38, 0.05, 2, 0.01, "kW/K"),
    ("bivalence",  "input_number.hybrid_bivalence_temp",     "input_number.bivalence_temp",               6.2, -20, 20, 0.1, "°C"),
    ("hp_max",     "input_number.hybrid_hp_max_thermal_kw",  "input_number.hp_max_thermal_kw",            5.0, 1, 30, 0.1, "kW"),
    ("cop_p7",     "input_number.hybrid_hp_cop_plus7",       "input_number.hp_cop_plus7",                 3.55, 1, 7, 0.01, None),
    ("cop_m7",     "input_number.hybrid_hp_cop_minus7",      "input_number.hp_cop_minus7",                3.0, 1, 6, 0.01, None),
    ("capacity",   "input_number.hybrid_thermal_capacity",   "input_number.thermal_capacity_kwh_per_k",   20.0, 1, 100, 0.5, "kWh/K"),
    ("recovery",   "input_number.hybrid_recovery_hours",     "input_number.recovery_hours",               4.0, 1, 24, 0.5, "h"),
    ("gains",      "input_number.hybrid_internal_gains_kw",  "input_number.internal_gains_kw",            0.5, 0, 5, 0.05, "kW"),
    ("solar_m2",   "input_number.hybrid_solar_gain_m2",      "input_number.solar_gain_m2",                3.0, 0, 30, 0.1, "m²"),
    ("boiler_max", "input_number.hybrid_boiler_max_kw",      "input_number.boiler_max_kw",                24.0, 0, 60, 0.5, "kW"),
]

# Helpers used by the gas switch logger blueprint (created when missing).
LOGGER_HELPERS = [
    ("input_text", {"name": "hybrid_gas_switch_history", "min": 0, "max": 255, "mode": "text",
                    "icon": "mdi:history"}, None),
    ("input_boolean", {"name": "hybrid_on_gas", "icon": "mdi:fire"}, None),
    ("input_datetime", {"name": "hybrid_last_gas_step", "has_date": True, "has_time": True,
                        "icon": "mdi:clock-outline"}, None),
    ("input_number", {"name": "hybrid_gas_switch_temp", "min": -20, "max": 30, "step": 0.1,
                      "unit_of_measurement": "°C", "mode": "box",
                      "icon": "mdi:thermometer-chevron-down"}, None),
    ("input_number", {"name": "hybrid_hp_return_temp", "min": -20, "max": 30, "step": 0.1,
                      "unit_of_measurement": "°C", "mode": "box",
                      "icon": "mdi:thermometer-chevron-up"}, None),
]


def log(msg: str = ""):
    print(msg, flush=True)


# ---------------- Home Assistant API ----------------
def ha_get(path: str, **kw):
    r = requests.get(f"{HA_URL}/api/{path}", headers=HEADERS, timeout=kw.pop("timeout", 10), **kw)
    r.raise_for_status()
    return r.json()


def all_states() -> dict:
    """One call for every entity: {entity_id: state_object}."""
    return {s["entity_id"]: s for s in ha_get("states", timeout=20)}


def num(states: dict, entity_id, default=None):
    s = states.get(entity_id) if entity_id else None
    try:
        return float(s["state"])
    except (TypeError, KeyError, ValueError):
        return default


def set_sensor(entity_id: str, state, attrs: dict):
    try:
        requests.post(f"{HA_URL}/api/states/{entity_id}", headers=HEADERS,
                      json={"state": state, "attributes": attrs}, timeout=10).raise_for_status()
    except Exception as e:
        log(f"  ! sensor error {entity_id}: {e}")


def call_service(domain: str, service: str, data: dict):
    try:
        requests.post(f"{HA_URL}/api/services/{domain}/{service}", headers=HEADERS,
                      json=data, timeout=10).raise_for_status()
    except Exception as e:
        log(f"  ! service {domain}.{service} failed: {e}")


def day_total_from_history(entity_id: str, day_start: datetime):
    """Final value of a daily counter (resetting at midnight) for one local day:
    the last numeric state before the next midnight (HA history API).
    Not the maximum: the history starts with the previous day's carried-over
    value and the reset steps down through intermediate values around 00:00."""
    try:
        end = day_start + timedelta(days=1)
        data = ha_get(f"history/period/{day_start.isoformat()}", timeout=20,
                      params={"end_time": end.isoformat(), "filter_entity_id": entity_id,
                              "minimal_response": "", "no_attributes": ""})
        last = None
        for series in data:
            for s in series:
                try:
                    t = datetime.fromisoformat(s.get("last_changed") or s["last_updated"])
                    v = float(s["state"])
                except (KeyError, ValueError, TypeError):
                    continue
                if t >= end:
                    continue
                if t <= day_start + timedelta(seconds=1) and s is series[0]:
                    continue        # value carried over from the previous day
                last = v
        return last if last is not None else 0.0
    except Exception as e:
        log(f"  ! history for {entity_id} not readable ({e})")
        return None


# ---------------- helper creation (websocket) ----------------
def create_missing_helpers(states: dict):
    """Create the model / logger helpers that do not exist yet (neither the
    hybrid_* name nor the legacy name), then set their default value."""
    todo = []
    for key, eid, legacy, default, lo, hi, step, unit in PARAMS:
        if eid in states or legacy in states:
            continue
        payload = {"name": eid.split(".", 1)[1], "min": lo, "max": hi, "step": step, "mode": "box",
                   "icon": "mdi:tune-variant"}
        if unit:
            payload["unit_of_measurement"] = unit
        todo.append(("input_number", payload, default))
    for domain, payload, default in LOGGER_HELPERS:
        if f"{domain}.{payload['name']}" not in states:
            todo.append((domain, dict(payload), default))
    if not todo:
        return
    try:
        import websocket   # websocket-client
        ws = websocket.create_connection(WS_URL, timeout=15)
        json.loads(ws.recv())                                       # auth_required
        ws.send(json.dumps({"type": "auth", "access_token": TOKEN}))
        if json.loads(ws.recv()).get("type") != "auth_ok":
            log("  ! helper creation: websocket authentication failed")
            ws.close()
            return
        for n, (domain, payload, default) in enumerate(todo, start=1):
            ws.send(json.dumps({"id": n, "type": f"{domain}/create", **payload}))
            while True:                                              # skip unrelated messages
                resp = json.loads(ws.recv())
                if resp.get("id") == n:
                    break
            if resp.get("success"):
                eid = f"{domain}.{payload['name']}"
                log(f"Helper     : created {eid}" + (f" = {default}" if default is not None else ""))
                if default is not None and domain == "input_number":
                    time.sleep(0.5)
                    call_service("input_number", "set_value", {"entity_id": eid, "value": default})
            else:
                log(f"  ! could not create {domain}.{payload['name']}: {resp.get('error')}")
        ws.close()
    except Exception as e:
        log(f"  ! helper creation failed ({e}); create the helpers by hand, see README")


# ---------------- weather ----------------
def fetch_weather(lat, lon, tz_name, now: datetime, attempts: int = 2):
    """48 hourly (start, temperature, radiation W/m2) from the current hour,
    aligned on Open-Meteo's own timestamps."""
    params = {"latitude": lat, "longitude": lon,
              "hourly": "temperature_2m,shortwave_radiation",
              "forecast_days": 3, "timezone": tz_name,
              **({"models": WEATHER_MODEL} if WEATHER_MODEL else {})}
    for attempt in range(attempts):                # Open-Meteo returns 503 now and then
        try:
            r = requests.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=15)
            r.raise_for_status()
            break
        except requests.RequestException as e:
            if attempt == attempts - 1:
                raise
            log(f"  ! Open-Meteo attempt {attempt + 1} failed ({e}), retrying in {30 * (attempt + 1)} s")
            time.sleep(30 * (attempt + 1))
    hourly = r.json()["hourly"]
    tz = ZoneInfo(tz_name)
    this_hour = now.replace(minute=0, second=0, microsecond=0)
    out = []
    for t, temp, rad in zip(hourly["time"], hourly["temperature_2m"], hourly["shortwave_radiation"]):
        start = datetime.fromisoformat(t).replace(tzinfo=tz)
        if start < this_hour or temp is None:
            continue
        out.append((start, float(temp), float(rad or 0.0)))
        if len(out) == 48:
            break
    return out


# Cloud cover (%) assumed for a forecast hour that only gives a condition.
CLOUD_BY_CONDITION = {"sunny": 5, "clear-night": 5, "windy": 40, "partlycloudy": 50,
                      "windy-variant": 60, "cloudy": 90, "rainy": 95, "snowy": 95,
                      "lightning": 95, "fog": 100, "pouring": 100, "snowy-rainy": 100,
                      "hail": 100, "lightning-rainy": 100, "exceptional": 90}


def clear_sky_ghi(t: datetime, lat: float, lon: float) -> float:
    """Clear-sky global horizontal irradiance (W/m2) at time t: NOAA sun
    position with the Haurwitz clear-sky model."""
    u = t.astimezone(ZoneInfo("UTC"))
    hour = u.hour + u.minute / 60
    g = 2 * math.pi / 365 * (u.timetuple().tm_yday - 1 + (hour - 12) / 24)
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    hour_angle = math.radians((hour * 60 + eqt + 4 * lon) / 4 - 180)
    la = math.radians(lat)
    cosz = math.sin(la) * math.sin(decl) + math.cos(la) * math.cos(decl) * math.cos(hour_angle)
    return 1098 * cosz * math.exp(-0.057 / cosz) if cosz > 0.01 else 0.0


def ha_weather_candidates(states: dict) -> list:
    """Weather entities to try when Open-Meteo is down: the configured one, or
    every available entity with an hourly forecast that is not Open-Meteo itself,
    the ones that report cloud cover (met.no, OpenWeatherMap) first."""
    if FALLBACK_WEATHER:
        return [FALLBACK_WEATHER]
    pref = ["met.no", "openweathermap", "tomorrow.io", "meteo.be", "buienradar"]
    found = []
    for eid, s in states.items():
        a = s.get("attributes", {})
        attribution = str(a.get("attribution", "")).lower()
        if (not eid.startswith("weather.") or s.get("state") in ("unavailable", "unknown")
                or "open-meteo" in attribution or not int(a.get("supported_features") or 0) & 2):
            continue                               # bit 2 = hourly forecast
        rank = next((i for i, p in enumerate(pref) if p in attribution), len(pref))
        found.append((rank, eid))
    return [eid for _, eid in sorted(found)]


def fetch_weather_ha(entity: str, lat, lon, tz_name, now: datetime):
    """Same shape as fetch_weather, from a Home Assistant weather entity's hourly
    forecast (weather.get_forecasts). The radiation is not in HA forecasts: it is
    estimated from the clear-sky irradiance and the cloud cover (Kasten-Czeplak),
    as the mean of the hour ending at the timestamp, like Open-Meteo."""
    r = requests.post(f"{HA_URL}/api/services/weather/get_forecasts?return_response", headers=HEADERS,
                      json={"entity_id": entity, "type": "hourly"}, timeout=20)
    r.raise_for_status()
    forecast = r.json()["service_response"][entity]["forecast"]
    tz = ZoneInfo(tz_name)
    this_hour = now.replace(minute=0, second=0, microsecond=0)
    out = []
    for f in forecast:
        temp = f.get("temperature")
        try:
            start = datetime.fromisoformat(f["datetime"]).astimezone(tz)
        except (KeyError, ValueError, TypeError):
            continue
        if start < this_hour or temp is None:
            continue
        if out and start != out[-1][0] + timedelta(hours=1):
            break                                  # stop at the first gap (3/6-hourly tail)
        cloud = f.get("cloud_coverage")
        if cloud is None:
            cloud = CLOUD_BY_CONDITION.get(f.get("condition"), 70)
        clear = sum(clear_sky_ghi(start - timedelta(minutes=m), lat, lon) for m in (52, 37, 22, 7)) / 4
        rad = clear * (1 - 0.75 * (max(0.0, min(100.0, float(cloud))) / 100) ** 3.4)
        out.append((start, float(temp), round(rad, 1)))
        if len(out) == 48:
            break
    return out


def get_weather(lat, lon, tz_name, now: datetime, states: dict):
    """Weather from Open-Meteo, or from a Home Assistant weather entity when
    Open-Meteo is down. Returns (hours, source description)."""
    try:
        w = fetch_weather(lat, lon, tz_name, now)
        if w:
            return w, f"Open-Meteo {WEATHER_MODEL or 'best_match'}"
        log("  ! Open-Meteo returned no usable hours")
    except Exception as e:
        log(f"  ! Open-Meteo unavailable ({e}), falling back to a Home Assistant weather entity")
    for eid in ha_weather_candidates(states):
        try:
            w = fetch_weather_ha(eid, lat, lon, tz_name, now)
        except Exception as e:
            log(f"  ! fallback {eid} failed ({e})")
            continue
        if len(w) >= 24:
            return w, f"{eid} (fallback, sun estimated from cloud cover)"
        log(f"  ! fallback {eid}: only {len(w)} consecutive hourly values, skipped")
    raise RuntimeError("no weather forecast: Open-Meteo is down and no Home Assistant weather "
                       "entity gave 24+ hourly values (option fallback_weather_entity)")


def hourly_means_from_history(entity_id: str, start: datetime, end: datetime, tz) -> dict:
    """{local hour start: mean of the recorded values in that hour}."""
    data = ha_get(f"history/period/{start.isoformat()}", timeout=30,
                  params={"end_time": end.isoformat(), "filter_entity_id": entity_id,
                          "minimal_response": "", "no_attributes": ""})
    buckets = {}
    for series in data:
        for s in series:
            try:
                v = float(s["state"])
                t = datetime.fromisoformat(s.get("last_changed") or s["last_updated"]).astimezone(tz)
            except (KeyError, ValueError, TypeError):
                continue
            buckets.setdefault(t.replace(minute=0, second=0, microsecond=0), []).append(v)
    return {h: sum(v) / len(v) for h, v in buckets.items()}


def compare_models(lat, lon, tz_name, now: datetime):
    """Log how well several Open-Meteo models matched the measured outdoor
    temperature over the last 3 days (all hours and nights 20-08 h)."""
    tz = ZoneInfo(tz_name)
    r = requests.get("https://api.open-meteo.com/v1/forecast",
                     params={"latitude": lat, "longitude": lon, "hourly": "temperature_2m",
                             "models": ",".join(COMPARE_MODELS), "past_days": 3,
                             "forecast_days": 1, "timezone": tz_name}, timeout=20)
    r.raise_for_status()
    hourly = r.json()["hourly"]
    times = [datetime.fromisoformat(t).replace(tzinfo=tz) for t in hourly["time"]]
    ref = hourly_means_from_history(OUTDOOR_ENTITY, times[0], now, tz)
    rows = []
    for m in COMPARE_MODELS:
        vals = hourly.get(f"temperature_2m_{m}") or (hourly.get("temperature_2m") if m == "best_match" else None)
        if not vals:
            continue
        d_all, d_night = [], []
        for t, v in zip(times, vals):
            if v is None or t >= now.replace(minute=0, second=0, microsecond=0) or t not in ref:
                continue
            d = v - ref[t]
            d_all.append(d)
            if t.hour >= 20 or t.hour < 8:
                d_night.append(d)
        if len(d_night) >= 6:
            rows.append((sum(abs(x) for x in d_night) / len(d_night), sum(d_night) / len(d_night),
                         sum(abs(x) for x in d_all) / len(d_all), sum(d_all) / len(d_all), len(d_all), m))
    if not rows:
        log(f"Models     : no comparison possible (no overlapping hours with {OUTDOOR_ENTITY})")
        return
    rows.sort()
    log(f"Models     : last 3 days vs {OUTDOOR_ENTITY} (error = model - measured; best night MAE first)"
        f"{', in use: ' + WEATHER_MODEL if WEATHER_MODEL else ', in use: best_match'}")
    for mae_n, bias_n, mae_a, bias_a, n, m in rows:
        log(f"             {m:<22} nights MAE {mae_n:4.1f} bias {bias_n:+4.1f} °C | "
            f"all hours MAE {mae_a:4.1f} bias {bias_a:+4.1f} °C ({n} h)")


# ---------------- learned bivalence ----------------
def parse_switch_history(history: str, ratio):
    """Split the logger history (newest first, '5.9@1.5,8.1@1.5p,...', p = gas only
    assisting the running heat pump) into real switches and assists at this ratio."""
    switches, assists, other_ratio = [], [], 0
    for item in (history or "").split(","):
        item = item.strip()
        if "@" not in item:
            continue
        t_txt, r_txt = item.split("@", 1)
        assist = r_txt.endswith("p")
        try:
            t, r = float(t_txt), float(r_txt.rstrip("p"))
        except ValueError:
            continue
        if ratio is not None and abs(r - ratio) > 0.05:
            other_ratio += 1
            continue
        (assists if assist else switches).append(t)
    return switches, assists, other_ratio


def learned_bivalence(history: str, ratio):
    """Median switch-to-gas temperature of the last 5 real switches at this ratio."""
    temps, assists, other_ratio = parse_switch_history(history, ratio)
    temps = temps[:5]
    if len(temps) < 3:
        return None, temps, other_ratio, len(assists)
    srt = sorted(temps)
    mid = len(srt) // 2
    med = srt[mid] if len(srt) % 2 else (srt[mid - 1] + srt[mid]) / 2
    return med, temps, other_ratio, len(assists)


def assist_ceiling(history: str, ratio, margin: float = 0.5):
    """Highest bivalence the recorded assists allow. An assist at T means the
    heat pump was still running at T, so the controller had not switched to gas
    there: the bivalence must be below the coldest recent assist (last 5 at this
    ratio). None when fewer than 2 assists are recorded."""
    _, assists, _ = parse_switch_history(history, ratio)
    assists = assists[:5]
    if len(assists) < 2:
        return None, assists
    return min(assists) - margin, assists


# ---------------- forecast memory (forecast vs actual) ----------------
def load_forecast_log() -> dict:
    try:
        with open(FORECAST_LOG, "r") as f:
            return json.load(f)
    except Exception:
        return {}


def save_forecast_log(data: dict):
    try:
        keep = sorted(data)[-30:]
        with open(FORECAST_LOG, "w") as f:
            json.dump({k: data[k] for k in keep}, f, indent=1)
    except Exception as e:
        log(f"  ! could not save {FORECAST_LOG}: {e}")


def fmt_day(d: dict) -> str:
    if not d["hours"]:
        return "no hours"
    temps = d["temps"]
    cop = (d["hp_heat"] / d["elec"]) if d["elec"] > 0 else 0.0
    return (f"{d['hours']:>2} h | outdoor {min(temps):5.1f} .. {max(temps):5.1f} °C, "
            f"mean {sum(temps) / len(temps):5.1f} °C, sun {d['rad'] / 1000:4.1f} kWh/m² | "
            f"heat {d['heat']:6.1f} kWh = HP {d['hp_heat']:5.1f} + boiler {d['gas_heat']:5.1f} | "
            f"elec {d['elec']:5.2f} kWh (COP {cop:3.1f}, {d['hp_hours']} h on) | "
            f"gas {d['gas']:6.1f} kWh ({d['gas_hours']} h on)")


# ---------------- the forecast ----------------
def resolve_params(states: dict):
    """Value and source of every model parameter."""
    p, src = {}, {}
    for key, eid, legacy, default, *_ in PARAMS:
        for cand in (eid, legacy):
            v = num(states, cand)
            if v is not None:
                p[key], src[key] = v, cand
                break
        else:
            p[key], src[key] = default, "default"
    return p, src


def run_forecast(ha_config: dict):
    t_start = time.monotonic()
    states = all_states()
    tz_name = opt("timezone") or ha_config.get("time_zone") or "Europe/Brussels"
    now = datetime.now(ZoneInfo(tz_name))
    log("")
    log(f"=== Hybrid forecast run {now:%Y-%m-%d %H:%M} (v{VERSION}) ===")

    p, src = resolve_params(states)
    lat = num(states, "input_number.latitude", ha_config.get("latitude"))
    lon = num(states, "input_number.longitude", ha_config.get("longitude"))

    ratio = num(states, RATIO_ENTITY)
    history = (states.get(SWITCH_HISTORY_ENTITY) or {}).get("state", "")
    learned, sw_temps, sw_other, sw_assist = learned_bivalence(history, ratio)
    bivalence = learned if learned is not None else p["bivalence"]
    if learned is not None:
        biv_src = (f"learned {learned:.1f} °C = median of last {len(sw_temps)} switches to gas"
                   + (f" at ratio {ratio:.1f}" if ratio is not None else "")
                   + f": {', '.join(f'{t:.1f}' for t in sw_temps)}")
    else:
        biv_src = (f"{p['bivalence']:.1f} °C from {src['bivalence']} (only {len(sw_temps)} recorded "
                   f"switch(es){f' at ratio {ratio:.1f}' if ratio is not None else ''}; 3 needed to learn)")
    if sw_other or sw_assist:
        biv_src += f" | ignored: {sw_other} at other ratio, {sw_assist} gas-assist"
    ceiling, assist_temps = assist_ceiling(history, ratio)
    # Only corrects the helper guess; learned switches at this ratio are real evidence.
    if learned is None and ceiling is not None and bivalence > ceiling:
        biv_src += (f" | lowered to {ceiling:.1f} °C: heat pump still ran (gas assist) at "
                    f"{', '.join(f'{t:.1f}' for t in assist_temps)} °C")
        bivalence = ceiling

    # Hysteresis: after a full switch the controller stays on gas until it is
    # clearly warmer (reference house: switch ~1.8 °C, back to the heat pump at
    # 5-7 °C). Use the logger's last return temperature, never below bivalence.
    ret_raw = num(states, RETURN_TEMP_ENTITY) if RETURN_TEMP_ENTITY else None
    return_temp = max(bivalence, ret_raw) if ret_raw is not None else bivalence
    on_gas_now = (states.get(ON_GAS_ENTITY) or {}).get("state") == "on" if ON_GAS_ENTITY else False
    ret_src = (f"{return_temp:.1f} °C from {RETURN_TEMP_ENTITY}" if ret_raw is not None
               else "none (= bivalence, no hysteresis)")
    biv_src += f" | back to heat pump at {ret_src} | on gas now: {'yes' if on_gas_now else 'no'}"

    hp_act = num(states, HP_TODAY_ENTITY, 0.0)
    gas_act = num(states, GAS_TODAY_ENTITY)
    indoor = num(states, INDOOR_ENTITY, p["setpoint"])

    H, setpoint, gains, solar_m2 = p["heat_loss"], p["setpoint"], p["gains"], p["solar_m2"]
    cop_m7, cop_p7, hp_max, boiler_max = p["cop_m7"], p["cop_p7"], p["hp_max"], p["boiler_max"]
    capacity, recovery = p["capacity"], p["recovery"]

    def cop(t):
        return max(1.5, cop_m7 + (t + 7) * (cop_p7 - cop_m7) / 14)

    defaults = [k for k, s in src.items() if s == "default"]
    balance = setpoint - gains / H if H > 0 else setpoint
    log(f"Parameters : heat loss {H:.2f} kW/K | setpoint {setpoint:.1f} °C | gains {gains:.2f} kW + sun "
        f"{solar_m2:.1f} m² | balance temp {balance:.1f} °C (no heating above, without sun)")
    log(f"             HP max {hp_max:.1f} kW, COP {cop_m7:.2f} @-7 °C .. {cop_p7:.2f} @+7 °C "
        f"(at 10 °C: {cop(10):.2f}) | boiler max {boiler_max:.0f} kW, efficiency {BOILER_EFF:.2f} | "
        f"thermal mass {capacity:.0f} kWh/K, recovery {recovery:.1f} h")
    if defaults:
        log(f"             built-in defaults used for: {', '.join(defaults)}")
    log(f"Bivalence  : {biv_src}")
    gas_txt = f"{gas_act:.1f} kWh" if gas_act is not None else "n/a"
    above = f", above setpoint: simulation starts at {setpoint:.1f}" if indoor > setpoint else ""
    log(f"Now        : indoor {indoor:.2f} °C ({INDOOR_ENTITY or 'no sensor, using setpoint'}{above}) | "
        f"today so far: HP {hp_act:.2f} kWh elec, gas {gas_txt}")

    weather, weather_src = get_weather(lat, lon, tz_name, now, states)
    log(f"Weather    : {weather_src} {lat:.2f},{lon:.2f}, "
        f"{len(weather)} h from {weather[0][0]:%a %H:%M} | "
        f"now {weather[0][1]:.1f} °C, {weather[0][2]:.0f} W/m²")

    def empty_day():
        return {"hours": 0, "temps": [], "rad": 0.0, "heat": 0.0, "hp_heat": 0.0, "gas_heat": 0.0,
                "elec": 0.0, "gas": 0.0, "hp_hours": 0, "gas_hours": 0}
    day_today, day_tom = empty_day(), empty_day()
    tomorrow = now.date() + timedelta(days=1)
    peak = (0.0, None)
    temp_hourly, elec_48h, gas_48h = [], [{"last_updated": now.isoformat(), "energy": hp_act}], \
        [{"last_updated": now.isoformat(), "energy": 0.0}]
    elec_cum, gas_cum = hp_act, 0.0
    # One room above the setpoint (sun, cooking, morning boost) does not mean the
    # whole house coasts: the controller keeps heating on its heating curve.
    # Only a shortfall below the setpoint is simulated (extra recovery heat).
    T_in = min(indoor, setpoint)
    gas_mode = on_gas_now

    for h, (start, T_out, rad) in enumerate(weather):
        ts = start + timedelta(hours=1)
        frac = max(0.0, min(1.0, (ts - now).total_seconds() / 3600)) if h == 0 else 1.0
        free_kw = gains + solar_m2 * rad / 1000.0
        heat_loss = H * max(0.0, T_in - T_out)
        hp_heat = gas_heat = elec = gas = 0.0
        # heat to hold the setpoint plus a proportional recovery term
        # (T_in converges to the setpoint; no on/off toggling between hours)
        need = max(0.0, H * (setpoint - T_out) - free_kw
                   + (setpoint - T_in) * capacity / max(1.0, recovery))
        if T_out < bivalence:
            gas_mode = True
        elif T_out >= return_temp:
            gas_mode = False
        if need > 0:
            if gas_mode:
                gas_heat = min(boiler_max, need)
            else:
                hp_heat = min(hp_max, need)
                gas_heat = min(boiler_max, need - hp_heat)
            elec = hp_heat / cop(T_out)
            gas = gas_heat / BOILER_EFF if BOILER_EFF else gas_heat
        T_in += (hp_heat + gas_heat + free_kw - heat_loss) / capacity * frac
        elec *= frac
        gas *= frac

        d = day_today if start.date() == now.date() else day_tom if start.date() == tomorrow else None
        if d is not None:
            d["hours"] += 1
            d["temps"].append(T_out)
            d["rad"] += rad * frac
            d["heat"] += (hp_heat + gas_heat) * frac
            d["hp_heat"] += hp_heat * frac
            d["gas_heat"] += gas_heat * frac
            d["elec"] += elec
            d["gas"] += gas
            d["hp_hours"] += hp_heat > 0.05
            d["gas_hours"] += gas_heat > 0.05
        if frac > 0 and elec / frac > peak[0]:
            peak = (elec / frac, start)
        elec_cum += elec
        gas_cum += gas
        elec_48h.append({"last_updated": ts.isoformat(), "energy": round(elec_cum, 2)})
        gas_48h.append({"last_updated": ts.isoformat(), "energy": round(gas_cum, 2)})
        temp_hourly.append({"last_updated": start.isoformat(), "temperature": round(T_out, 2),
                            "radiation": round(rad)})

    global _compare_done_for
    if OUTDOOR_ENTITY and (_compare_done_for is None or (_compare_done_for != now.date() and now.hour >= 7)):
        _compare_done_for = now.date()
        try:
            compare_models(lat, lon, tz_name, now)
        except Exception as e:
            log(f"Models     : comparison failed ({e})")
    log(f"Today rest : {fmt_day(day_today)}")
    total_gas = f"{(gas_act or 0) + day_today['gas']:.1f}" if gas_act is not None else "n/a"
    log(f"Today total: HP elec {hp_act + day_today['elec']:.2f} kWh (so far {hp_act:.2f} + rest "
        f"{day_today['elec']:.2f}) | gas {total_gas} kWh")
    log(f"Tomorrow   : {fmt_day(day_tom)}")
    if peak[1] is not None:
        log(f"Peak hour  : {peak[1]:%a %H:%M} with {peak[0]:.2f} kWh electricity")
    log(f"48 h total : HP elec {elec_cum - hp_act:.2f} kWh, gas {gas_cum:.1f} kWh | "
        f"simulated indoor at end {T_in:.2f} °C")

    # forecast vs actual
    flog = load_forecast_log()
    flog[tomorrow.isoformat()] = {
        "elec": round(day_tom["elec"], 2), "gas": round(day_tom["gas"], 1), "heat": round(day_tom["heat"], 1),
        "mean_temp": round(sum(day_tom["temps"]) / len(day_tom["temps"]), 1) if day_tom["temps"] else None,
        "bivalence": round(bivalence, 1), "return_temp": round(return_temp, 1),
        "made": now.isoformat(timespec="minutes"),
    }
    yday = now.date() - timedelta(days=1)
    entry = flog.get(yday.isoformat())
    if entry is not None and (HP_TODAY_ENTITY or GAS_TODAY_ENTITY):
        if "actual_elec" not in entry:
            yday_start = datetime.combine(yday, datetime.min.time(), tzinfo=ZoneInfo(tz_name))
            entry["actual_elec"] = day_total_from_history(HP_TODAY_ENTITY, yday_start) if HP_TODAY_ENTITY else None
            entry["actual_gas"] = day_total_from_history(GAS_TODAY_ENTITY, yday_start) if GAS_TODAY_ENTITY else None
        ae, ag = entry.get("actual_elec"), entry.get("actual_gas")
        txt_e = (f"elec forecast {entry['elec']:.1f} / actual {ae:.1f} kWh ({entry['elec'] - ae:+.1f})"
                 if ae is not None else f"elec forecast {entry['elec']:.1f} / actual n/a")
        txt_g = (f"gas forecast {entry['gas']:.0f} / actual {ag:.0f} kWh ({entry['gas'] - ag:+.0f})"
                 if ag is not None else f"gas forecast {entry['gas']:.0f} / actual n/a")
        log(f"Yesterday  : {txt_e} | {txt_g} (forecast made {entry.get('made', '?')})")
        errs = [v["elec"] - v["actual_elec"] for v in flog.values() if v.get("actual_elec") is not None]
        if len(errs) >= 3:
            log(f"Accuracy   : last {len(errs)} days elec bias {sum(errs) / len(errs):+.2f} kWh/day, "
                f"MAE {sum(abs(e) for e in errs) / len(errs):.2f} kWh/day")
    save_forecast_log(flog)

    model = {"heat_loss_kw_per_c": H, "setpoint": setpoint, "bivalence": round(bivalence, 1),
             "bivalence_source": ("assist ceiling" if learned is None and ceiling is not None and bivalence == ceiling
                                  else "learned" if learned is not None else src["bivalence"]),
             "return_temp": round(return_temp, 1), "on_gas_now": on_gas_now,
             "cop_plus7": cop_p7, "cop_minus7": cop_m7, "hp_max_kw": hp_max,
             "internal_gains_kw": gains, "solar_gain_m2": solar_m2, "boiler_max_kw": boiler_max,
             "boiler_efficiency": BOILER_EFF, "balance_temp": round(balance, 1),
             "energy_cost_ratio": ratio, "weather_source": weather_src, "version": VERSION}

    sp = SENSOR_PREFIX
    kwh = {"unit_of_measurement": "kWh", "device_class": "energy"}
    set_sensor(f"sensor.{sp}_electricity_today", round(day_today["elec"], 2),
               {**kwh, "friendly_name": "Hybrid heat pump electricity today (remaining)"})
    set_sensor(f"sensor.{sp}_electricity_tomorrow", round(day_tom["elec"], 2),
               {**kwh, "friendly_name": "Hybrid heat pump electricity tomorrow"})
    set_sensor(f"sensor.{sp}_gas_today", round(day_today["gas"], 2),
               {**kwh, "friendly_name": "Hybrid gas today (remaining)"})
    set_sensor(f"sensor.{sp}_gas_tomorrow", round(day_tom["gas"], 2),
               {**kwh, "friendly_name": "Hybrid gas tomorrow"})
    set_sensor(f"sensor.{sp}_heat_demand_today", round(day_today["heat"], 2),
               {**kwh, "friendly_name": "Hybrid heat demand today (remaining, thermal)"})
    set_sensor(f"sensor.{sp}_heat_demand_tomorrow", round(day_tom["heat"], 2),
               {**kwh, "friendly_name": "Hybrid heat demand tomorrow (thermal)"})
    set_sensor(f"sensor.{sp}_electricity_48h", round(elec_cum, 2),
               {**kwh, "friendly_name": "Hybrid heat pump electricity 48 h (cumulative)",
                "hourly": elec_48h, "model": model})
    set_sensor(f"sensor.{sp}_gas_48h", round(gas_cum, 2),
               {**kwh, "friendly_name": "Hybrid gas 48 h (cumulative)", "hourly": gas_48h})
    set_sensor(f"sensor.{sp}_simulated_indoor_temperature", round(T_in, 2),
               {"unit_of_measurement": "°C", "device_class": "temperature",
                "friendly_name": "Hybrid simulated indoor temperature"})
    set_sensor(f"sensor.{sp}_forecast_temperature_48h", temp_hourly[0]["temperature"],
               {"unit_of_measurement": "°C", "device_class": "temperature",
                "friendly_name": "Hybrid forecast outdoor temperature", "hourly": temp_hourly,
                "weather_source": weather_src})
    log(f"Published  : 10 sensors in {time.monotonic() - t_start:.1f} s")


def seconds_until_next_hour(tz_name: str) -> float:
    now = datetime.now(ZoneInfo(tz_name))
    nxt = (now + timedelta(hours=1)).replace(minute=0, second=5, microsecond=0)
    return max(1.0, (nxt - now).total_seconds())


def main():
    ha_config = {}
    for attempt in range(30):                      # Core may still be starting
        try:
            ha_config = ha_get("config")
            break
        except Exception as e:
            log(f"  ! Home Assistant not reachable yet ({e}), retrying in 20 s")
            time.sleep(20)
    tz_name = opt("timezone") or ha_config.get("time_zone") or "Europe/Brussels"
    log(f"Options    : HA {HA_URL}, timezone {tz_name}, boiler efficiency {BOILER_EFF}, "
        f"indoor {INDOOR_ENTITY or '-'}, HP today {HP_TODAY_ENTITY or '-'}, gas today {GAS_TODAY_ENTITY or '-'}, "
        f"cost ratio {RATIO_ENTITY or '-'}, switch history {SWITCH_HISTORY_ENTITY}, "
        f"return temp {RETURN_TEMP_ENTITY or '-'}, on gas {ON_GAS_ENTITY or '-'}, "
        f"weather fallback {FALLBACK_WEATHER or 'auto'}")
    log(f"Forecast log: {FORECAST_LOG}")
    for value, name, effect in (
            (INDOOR_ENTITY, "indoor_temp_entity", "simulation starts at the setpoint"),
            (HP_TODAY_ENTITY, "hp_energy_today_entity",
             "today's total and the 48 h cumulative series start at 0, no forecast-vs-actual for electricity"),
            (GAS_TODAY_ENTITY, "gas_energy_today_entity", "no forecast-vs-actual for gas"),
            (RATIO_ENTITY, "energy_cost_ratio_entity",
             "switch temperatures are used regardless of the energy cost ratio they were recorded at")):
        if not value:
            log(f"  ! option {name} not set: {effect}")
    if CREATE_HELPERS:
        try:
            create_missing_helpers(all_states())
        except Exception as e:
            log(f"  ! helper check failed: {e}")
    while True:
        try:
            run_forecast(ha_config)
        except Exception as e:
            log(f"Forecast error: {e}")
        wait = seconds_until_next_hour(tz_name)
        log(f"Next run in {int(wait) // 60} min {int(wait) % 60} s")
        time.sleep(wait)


if __name__ == "__main__":
    main()
