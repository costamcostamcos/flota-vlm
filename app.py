"""
Flota VLM — pozycje statków Van Laar Maritime (tabela + mapa, w porcie / w morzu).

Źródła danych:
- pozycje: Wingo Marine API (https://wingo-marine.com/docs/api), klucz w sekretach Streamlit
- pogoda i fala: Open-Meteo (bez klucza)
- farmy wiatrowe: EMODnet Human Activities (warstwa WMS) + własne pliki GPX z folderu mapy/
Bez klucza Wingo aplikacja działa w trybie DEMO z przykładowymi pozycjami.
"""

import glob
import io
import json
import math
import os
import random
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import folium
import pandas as pd
import requests
import streamlit as st
from streamlit_folium import st_folium

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SHIPS_CSV = os.path.join(APP_DIR, "ships.csv")
PORTS_CSV = os.path.join(APP_DIR, "ports.csv")
MAPS_DIR = os.path.join(APP_DIR, "mapy")
CACHE_FILE = os.path.join(APP_DIR, "positions_cache.json")
API_BASE = "https://wingo-marine.com/api/public/v1"

NAV_STATUS = {
    0: "W drodze (silnik)", 1: "Na kotwicy", 2: "Bez dowodzenia (NUC)",
    3: "Ograniczona zdolność manewrowa (RAM)", 4: "Ograniczony zanurzeniem", 5: "Zacumowany",
    6: "Na mieliźnie", 7: "Połów", 8: "W drodze (żagle)", 11: "Holowanie (rufą)",
    12: "Pchanie / holowanie burtą", 14: "AIS-SART", 15: "Nieokreślony",
}
KATEGORIE = ["W morzu", "W porcie", "Na kotwicy", "Brak danych"]
KOLORY = {"W morzu": "#1565c0", "W porcie": "#2e7d32", "Na kotwicy": "#ef6c00", "Brak danych": "#757575"}


# ---------------------------------------------------------------- ustawienia
def secret(name, default=None):
    try:
        v = st.secrets.get(name)
        if v not in (None, ""):
            return v
    except Exception:
        pass
    return os.environ.get(name, default)


API_KEY = secret("WINGO_API_KEY")
FLEET_ID = str(secret("WINGO_FLEET_ID", "") or "").strip()
APP_PASSWORD = secret("APP_PASSWORD")
REFRESH_MIN = float(secret("REFRESH_MINUTES", 10 if FLEET_ID else 60))
SILENT_H = float(secret("SILENT_HOURS", 6))  # po ilu godzinach statek uznajemy za „bez sygnału”
DEMO = not API_KEY

st.set_page_config(page_title="Flota VLM", page_icon="⚓", layout="wide")
st.markdown("<style>.block-container{padding-top:1.2rem;padding-bottom:2rem}</style>",
            unsafe_allow_html=True)

# ---------------------------------------------------------------- hasło
if APP_PASSWORD and not st.session_state.get("auth"):
    st.title("⚓ Flota VLM")
    pw = st.text_input("Hasło", type="password")
    if pw:
        if pw == str(APP_PASSWORD):
            st.session_state.auth = True
            st.rerun()
        else:
            st.error("Nieprawidłowe hasło.")
    st.stop()


# ---------------------------------------------------------------- dane wejściowe
def mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0


@st.cache_data
def load_ships(_mtime):
    df = pd.read_csv(SHIPS_CSV, dtype=str, comment="#").fillna("")
    df = df.apply(lambda c: c.str.strip())
    return df[df["nazwa"] != ""].to_dict("records")


@st.cache_data
def load_ports(_mtime):
    try:
        return pd.read_csv(PORTS_CSV, comment="#").to_dict("records")
    except Exception:
        return []


@st.cache_data
def load_gpx(_key):
    """Wczytuje wszystkie pliki .gpx z folderu mapy/: punkty, trasy i ślady."""
    out = []
    for path in sorted(glob.glob(os.path.join(MAPS_DIR, "*.gpx"))):
        try:
            root = ET.parse(path).getroot()
        except Exception:
            continue
        ns = {"g": root.tag.split("}")[0].strip("{")} if root.tag.startswith("{") else {}
        q = (lambda t: f"g:{t}") if ns else (lambda t: t)

        def pt(e):
            return [float(e.get("lat")), float(e.get("lon"))]

        def name(e):
            n = e.find(q("name"), ns)
            return n.text if n is not None and n.text else ""

        item = {"plik": os.path.splitext(os.path.basename(path))[0], "punkty": [], "linie": []}
        for w in root.findall(q("wpt"), ns):
            item["punkty"].append((pt(w), name(w)))
        for r in root.findall(q("rte"), ns):
            item["linie"].append(([pt(p) for p in r.findall(q("rtept"), ns)], name(r)))
        for t in root.findall(q("trk"), ns):
            for seg in t.findall(q("trkseg"), ns):
                item["linie"].append(([pt(p) for p in seg.findall(q("trkpt"), ns)], name(t)))
        out.append(item)
    return out


# ---------------------------------------------------------------- pomocnicze
def first(*vals):
    for v in vals:
        if v is not None and v != "":
            return v
    return None


def num(v):
    try:
        f = float(v)
        return None if math.isnan(f) else f
    except (TypeError, ValueError):
        return None


def parse_ts(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return v / 1000 if v > 1e11 else float(v)
    s = str(v).strip()
    if s.replace(".", "", 1).isdigit():
        return parse_ts(float(s))
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def nav_code(v):
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        s = str(v).lower()
        if "moor" in s:
            return 5
        if "anchor" in s:
            return 1
        if "sail" in s:
            return 8
        if "engine" in s or "under way" in s or "underway" in s:
            return 0
        return 15


def nm_dist(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 3440.065 * math.asin(math.sqrt(a))


def bearing(lat1, lon1, lat2, lon2):
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def fmt_pos(lat, lon):
    def dm(v, pos, neg, w):
        h = pos if v >= 0 else neg
        v = abs(v)
        d = int(v)
        return f"{d:0{w}d}°{(v - d) * 60:06.3f}'{h}"
    return f"{dm(lat, 'N', 'S', 2)} {dm(lon, 'E', 'W', 3)}"


def parse_pos(text):
    """'54.604 18.8', '54 36.2N 018 48.0E', '54°36.2'N 18°48'E', '54 36 12 N 18 48 0 E'."""
    s = text.upper().replace(",", ".")
    nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", s)]
    hemi = re.findall(r"[NSEW]", s)
    if len(nums) == 2:
        lat, lon = nums
    elif len(nums) == 4:
        lat, lon = abs(nums[0]) + nums[1] / 60, abs(nums[2]) + nums[3] / 60
    elif len(nums) == 6:
        lat = abs(nums[0]) + nums[1] / 60 + nums[2] / 3600
        lon = abs(nums[3]) + nums[4] / 60 + nums[5] / 3600
    else:
        return None
    if "S" in hemi:
        lat = -abs(lat)
    if "W" in hemi:
        lon = -abs(lon)
    if abs(lat) > 90 or abs(lon) > 180:
        return None
    return lat, lon


def fmt_age(sec):
    if sec is None:
        return "—"
    m = int(sec // 60)
    if m < 1:
        return "<1 min"
    if m < 60:
        return f"{m} min"
    h = m // 60
    if h < 48:
        return f"{h} h {m % 60} min"
    return f"{h // 24} dni"


def fmt_hours(h):
    if h is None:
        return "—"
    if h >= 48:
        return f"{h / 24:.1f} doby"
    return f"{int(h)} h {int(round((h % 1) * 60)):02d} min"


def compass(deg):
    if deg is None:
        return "—"
    pts = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return pts[int((deg % 360) / 22.5 + 0.5) % 16]


def beaufort(kn):
    if kn is None:
        return None
    for b, lim in enumerate([1, 4, 7, 11, 17, 22, 28, 34, 41, 48, 56, 64]):
        if kn < lim:
            return b
    return 12


def esc(t):
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def norm_record(item):
    if not isinstance(item, dict):
        return None
    pos = item.get("position") if isinstance(item.get("position"), dict) else {}
    ves = item.get("vessel") if isinstance(item.get("vessel"), dict) else {}

    def g(*keys):
        return first(*[src.get(k) for k in keys for src in (item, pos, ves)])

    lat, lon = num(g("lat", "latitude")), num(g("lon", "lng", "longitude"))
    if lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180:
        lat = lon = None
    sog, cog, hdg = num(g("sog", "speed")), num(g("cog", "course")), num(g("heading"))
    if sog is not None and sog >= 102.2:
        sog = None
    if cog is not None and cog >= 360:
        cog = None
    if hdg is not None and hdg >= 360:
        hdg = None
    return {
        "mmsi": str(g("mmsi") or "").split(".")[0],
        "imo": str(g("imo") or "").split(".")[0],
        "ais_name": g("name", "shipName"),
        "lat": lat, "lon": lon, "sog": sog, "cog": cog, "hdg": hdg,
        "nav": nav_code(g("navStatus", "navigationalStatus", "status")),
        "dest": g("destination"),
        "eta": g("eta"),
        "ts": parse_ts(g("positionTs", "timestamp", "lastPositionTs")),
        "silent_h": num(g("silentHours")),
    }


def extract_list(js):
    if isinstance(js, list):
        return js
    if isinstance(js, dict):
        for k in ("positions", "vessels", "items", "data", "results", "fleet"):
            v = js.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                inner = extract_list(v)
                if inner:
                    return inner
    return []


# ---------------------------------------------------------------- Wingo
def api_get(path):
    r = requests.get(API_BASE + path, headers={"X-API-Key": API_KEY}, timeout=20)
    return r, r.headers.get("X-Credits-Remaining")


def fetch_positions(ships):
    errors, records, remaining = [], [], None
    if FLEET_ID:
        r, remaining = api_get(f"/fleets/{FLEET_ID}/positions")
        if r.status_code == 200:
            records = [x for x in (norm_record(i) for i in extract_list(r.json())) if x]
        else:
            errors.append(f"Flota: HTTP {r.status_code} {r.text[:200]}")
        return records, remaining, errors

    missing = []
    for s in ships:
        vid = s.get("imo") or s.get("mmsi")
        if not vid:
            continue
        r, rem = api_get(f"/vessels/{vid}")
        remaining = rem or remaining
        if r.status_code == 200:
            rec = norm_record(r.json())
            if rec:
                rec["_query"] = vid
                records.append(rec)
        elif r.status_code == 402:
            errors.append("Skończyły się kredyty Wingo (HTTP 402) — część statków bez aktualizacji.")
            break
        elif r.status_code == 401:
            errors.append("Nieprawidłowy klucz WINGO_API_KEY (HTTP 401).")
            break
        elif r.status_code == 429:
            time.sleep(float(r.headers.get("Retry-After", 2)))
        elif r.status_code == 404:
            missing.append(s["nazwa"])
        else:
            errors.append(f"{s['nazwa']}: HTTP {r.status_code}")
        time.sleep(0.15)
    if missing:
        errors.insert(0, f"Wingo nie zna {len(missing)} statków: {', '.join(missing)}")
    return records, remaining, errors


def demo_positions(ships):
    rnd = random.Random(42)
    spots = [(52.46, 4.60, 5), (54.40, 18.66, 5), (53.91, 14.27, 5), (55.47, 8.44, 1),
             (54.95, 18.10, 0), (54.75, 14.90, 0), (53.95, 3.10, 0), (54.40, 6.30, 0),
             (52.70, 2.40, 0), (55.30, 16.20, 1), (54.02, 13.95, 0), (51.95, 4.10, 5)]
    out, now = [], time.time()
    for i, s in enumerate(ships):
        if i % 11 == 10:
            continue
        lat, lon, nav = spots[i % len(spots)]
        moving = nav == 0
        out.append({
            "mmsi": s.get("mmsi", ""), "imo": s.get("imo", ""), "ais_name": s["nazwa"].upper(),
            "lat": lat + rnd.uniform(-0.25, 0.25) * (1 if moving else 0.02),
            "lon": lon + rnd.uniform(-0.4, 0.4) * (1 if moving else 0.02),
            "sog": round(rnd.uniform(4, 10), 1) if moving else round(rnd.uniform(0, 0.3), 1),
            "cog": rnd.uniform(0, 359), "hdg": None, "nav": nav,
            "dest": rnd.choice(["OFFSHORE", "BALTIC POWER", "IJMUIDEN", "GDANSK", ""]),
            "eta": None, "ts": now - rnd.choice([rnd.uniform(60, 5400)] * 5 + [9 * 3600]), "silent_h": None,
        })
    return out


@st.cache_resource
def shared():
    st_ = {"lock": threading.Lock(), "records": [], "fetched_at": 0.0, "remaining": None, "errors": []}
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            st_.update(json.load(f))
    except Exception:
        pass
    return st_


def get_data(ships, force=False):
    s = shared()
    if DEMO:
        return demo_positions(ships), time.time(), None, []
    with s["lock"]:
        age = time.time() - s["fetched_at"]
        if age > REFRESH_MIN * 60 or (force and age > 60):
            try:
                recs, rem, errs = fetch_positions(ships)
                if recs or not s["records"]:
                    s["records"] = recs
                    s["fetched_at"] = time.time()
                s["remaining"] = rem if rem is not None else s["remaining"]
                s["errors"] = errs
            except Exception as e:
                s["errors"] = [f"Błąd pobierania: {type(e).__name__}: {e}"]
            try:
                with open(CACHE_FILE, "w", encoding="utf-8") as f:
                    json.dump({k: s[k] for k in ("records", "fetched_at", "remaining")}, f)
            except Exception:
                pass
        return s["records"], s["fetched_at"], s["remaining"], s["errors"]


# ---------------------------------------------------------------- pogoda (Open-Meteo)
@st.cache_data(ttl=1800, show_spinner=False)
def weather(lat, lon):
    """Prognoza 48 h: wiatr (kn) + fala. Współrzędne zaokrąglone, żeby cache działał."""
    common = {"latitude": lat, "longitude": lon, "timezone": "UTC", "forecast_days": 3}
    w = requests.get("https://api.open-meteo.com/v1/forecast", timeout=15, params={
        **common, "hourly": "wind_speed_10m,wind_direction_10m,wind_gusts_10m,visibility",
        "wind_speed_unit": "kn"}).json()
    try:
        m = requests.get("https://marine-api.open-meteo.com/v1/marine", timeout=15, params={
            **common, "hourly": "wave_height,wave_direction,wave_period,swell_wave_height"}).json()
    except Exception:
        m = {}
    df = pd.DataFrame({"czas": pd.to_datetime(w["hourly"]["time"], utc=True)})
    for k in ("wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "visibility"):
        df[k] = w["hourly"].get(k)
    mh = (m or {}).get("hourly") or {}
    if mh.get("time"):
        md = pd.DataFrame({"czas": pd.to_datetime(mh["time"], utc=True)})
        for k in ("wave_height", "wave_direction", "wave_period", "swell_wave_height"):
            md[k] = mh.get(k)
        df = df.merge(md, on="czas", how="left")
    now = pd.Timestamp.now(tz="UTC").floor("h")
    return df[(df["czas"] >= now) & (df["czas"] < now + pd.Timedelta(hours=48))].reset_index(drop=True)


# ---------------------------------------------------------------- klasyfikacja
def classify(rec, ports):
    lat, lon = rec.get("lat"), rec.get("lon")
    if lat is None:
        return "Brak danych", ""
    for p in ports:
        if nm_dist(lat, lon, p["lat"], p["lon"]) <= p["promien_nm"]:
            return "W porcie", p["nazwa"]
    nav, sog = rec.get("nav"), rec.get("sog")
    if nav in (1, 5) and sog is not None and sog > 2:
        return "W morzu", "status AIS nieaktualny?"
    if nav == 5:
        return "W porcie", ""
    if nav == 1:
        return "Na kotwicy", ""
    return "W morzu", ""


def build_rows(ships, records, ports):
    by_imo = {r["imo"]: r for r in records if r.get("imo")}
    by_mmsi = {r["mmsi"]: r for r in records if r.get("mmsi")}
    by_q = {r.get("_query"): r for r in records if r.get("_query")}
    now, rows = time.time(), []
    for s in ships:
        rec = (by_q.get(s.get("imo")) or by_imo.get(s.get("imo"))
               or by_q.get(s.get("mmsi")) or by_mmsi.get(s.get("mmsi")) or {})
        kat, uwaga = classify(rec, ports)
        ts = rec.get("ts")
        age = (now - ts) if ts else (rec["silent_h"] * 3600 if rec.get("silent_h") is not None else None)
        nav = rec.get("nav")
        silent = age is not None and age > SILENT_H * 3600
        rows.append({
            "Statek": s["nazwa"],
            "Kategoria": kat,
            "Port / uwagi": uwaga,
            "SOG [kn]": rec.get("sog"),
            "Wiek odczytu": fmt_age(age) + (" ⚠" if silent else ""),
            "Status AIS": NAV_STATUS.get(nav, "—") if nav is not None else "—",
            "Cel podróży": rec.get("dest") or "",
            "COG [°]": round(rec["cog"]) if rec.get("cog") is not None else None,
            "Pozycja": fmt_pos(rec["lat"], rec["lon"]) if rec.get("lat") is not None else "—",
            "Odczyt (UTC)": datetime.fromtimestamp(ts, timezone.utc).strftime("%d.%m %H:%M") if ts else "—",
            "Typ": s.get("typ", ""),
            "_age": age, "_silent": silent,
            "_lat": rec.get("lat"), "_lon": rec.get("lon"),
            "_dir": first(rec.get("hdg"), rec.get("cog")),
            "_ship": s, "_rec": rec,
        })
    return rows


def mt_link(s):
    if s.get("imo"):
        return f"https://www.marinetraffic.com/en/ais/details/ships/imo:{s['imo']}"
    return f"https://www.marinetraffic.com/en/ais/details/ships/mmsi:{s.get('mmsi', '')}"


# ---------------------------------------------------------------- mapa
def ship_icon(color, direction, moving, stale):
    op = "0.45" if stale else "1"
    if moving and direction is not None:
        svg = (f'<svg width="26" height="26" viewBox="0 0 26 26" style="transform:rotate({direction:.0f}deg);opacity:{op}">'
               f'<path d="M13 2 L20 23 L13 18 L6 23 Z" fill="{color}" stroke="#fff" stroke-width="1.6"/></svg>')
        size = 26
    else:
        svg = (f'<svg width="18" height="18" viewBox="0 0 18 18" style="opacity:{op}">'
               f'<circle cx="9" cy="9" r="6.5" fill="{color}" stroke="#fff" stroke-width="2"/></svg>')
        size = 18
    return folium.DivIcon(html=svg, icon_size=(size, size), icon_anchor=(size // 2, size // 2))


def make_map(rows, show_labels, gpx):
    pts = [r for r in rows if r["_lat"] is not None]
    m = folium.Map(location=[54.5, 10.0], zoom_start=5, tiles=None, control_scale=True)
    folium.TileLayer("OpenStreetMap", name="Mapa").add_to(m)
    folium.TileLayer(tiles="https://tiles.openseamap.org/seamark/{z}/{x}/{y}.png",
                     attr="© OpenSeaMap", name="Znaki nawigacyjne", overlay=True, show=True).add_to(m)
    folium.raster_layers.WmsTileLayer(
        url="https://ows.emodnet-humanactivities.eu/wms", layers="windfarmspoly", fmt="image/png",
        transparent=True, name="Farmy wiatrowe (EMODnet)", overlay=True, show=True,
        attr="Farmy wiatrowe: EMODnet Human Activities").add_to(m)

    for g in gpx:
        grp = folium.FeatureGroup(name=f"GPX: {g['plik']}", show=True)
        for line, nm in g["linie"]:
            if len(line) > 1:
                folium.PolyLine(line, color="#c2185b", weight=2, tooltip=nm or g["plik"]).add_to(grp)
        for p, nm in g["punkty"]:
            folium.CircleMarker(p, radius=3, color="#c2185b", fill=True, fill_opacity=1,
                                tooltip=nm or None).add_to(grp)
        grp.add_to(m)

    for r in pts:
        color = KOLORY[r["Kategoria"]]
        moving = (r["SOG [kn]"] or 0) >= 0.5
        popup = (f"<b>{esc(r['Statek'])}</b><br>{esc(r['Kategoria'])}"
                 f"{' — ' + esc(r['Port / uwagi']) if r['Port / uwagi'] else ''}<br>"
                 f"{esc(r['Status AIS'])}<br>SOG {r['SOG [kn]'] if r['SOG [kn]'] is not None else '—'} kn, "
                 f"COG {r['COG [°]'] if r['COG [°]'] is not None else '—'}°<br>{esc(r['Pozycja'])}<br>"
                 f"Cel: {esc(r['Cel podróży'] or '—')}<br>Odczyt: {esc(r['Odczyt (UTC)'])} UTC ({esc(r['Wiek odczytu'])})<br>"
                 f'<a href="{mt_link(r["_ship"])}" target="_blank">MarineTraffic ↗</a>')
        folium.Marker(
            [r["_lat"], r["_lon"]],
            icon=ship_icon(color, r["_dir"], moving, r["_silent"]),
            tooltip=folium.Tooltip(esc(r["Statek"]), permanent=show_labels, direction="right",
                                   offset=(8, 0), class_name="lbl"),
            popup=folium.Popup(popup, max_width=260),
        ).add_to(m)
    if pts:
        lats, lons = [p["_lat"] for p in pts], [p["_lon"] for p in pts]
        if len(pts) == 1:
            m.location, m.options["zoom"] = [lats[0], lons[0]], 10
        else:
            m.fit_bounds([[min(lats), min(lons)], [max(lats), max(lons)]], padding=(30, 30))
    folium.LayerControl(collapsed=True).add_to(m)
    m.get_root().header.add_child(folium.Element(
        "<style>.lbl{font-size:11px;padding:1px 4px;background:rgba(255,255,255,.85)}</style>"))
    return m


def to_excel(df, extra):
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        df.to_excel(xw, index=False, sheet_name="Pozycje")
        ws = xw.sheets["Pozycje"]
        for col in ws.columns:
            width = max(len(str(c.value or "")) for c in col)
            ws.column_dimensions[col[0].column_letter].width = min(max(10, width + 2), 45)
        ws.freeze_panes = "B2"
        pd.DataFrame({"Informacja": extra}).to_excel(xw, index=False, sheet_name="Info")
    return buf.getvalue()


# ================================================================= interfejs
ships = load_ships(mtime(SHIPS_CSV))
ports = load_ports(mtime(PORTS_CSV))
gpx = load_gpx(tuple((p, mtime(p)) for p in sorted(glob.glob(os.path.join(MAPS_DIR, "*.gpx")))))

top_l, top_r = st.columns([3, 1], vertical_alignment="bottom")
top_l.title("⚓ Flota VLM")
force = top_r.button("Odśwież", width="stretch")

with st.spinner("Pobieram pozycje…"):
    records, fetched_at, remaining, errors = get_data(ships, force=force)

rows = build_rows(ships, records, ports)
counts = {k: sum(r["Kategoria"] == k for r in rows) for k in KATEGORIE}

info = (f"Dane z {datetime.fromtimestamp(fetched_at).strftime('%H:%M')} · " if fetched_at else "") + \
       f"{len(rows) - counts['Brak danych']}/{len(rows)} statków z pozycją"
if remaining is not None:
    info += f" · kredyty Wingo: {remaining}"
if DEMO:
    st.warning("Tryb DEMO — przykładowe pozycje. Dodaj WINGO_API_KEY w sekretach, aby pokazać prawdziwe dane.")
st.caption(info)
for e in errors:
    st.error(e)

chips = "".join(
    f"<div style='flex:1;min-width:0;border-radius:10px;padding:8px 10px;background:{KOLORY[k]}1a;"
    f"border-left:5px solid {KOLORY[k]}'><div style='font-size:1.7rem;font-weight:700;line-height:1'>"
    f"{counts[k]}</div><div style='font-size:.85rem'>{k}</div></div>"
    for k in ("W morzu", "W porcie", "Na kotwicy"))
st.markdown(f"<div style='display:flex;gap:8px;margin:4px 0 10px'>{chips}</div>", unsafe_allow_html=True)

milczace = sorted([r for r in rows if r["_silent"]], key=lambda r: -r["_age"])
if milczace:
    st.warning(f"Bez sygnału ponad {SILENT_H:.0f} h: " +
               ", ".join(f"{r['Statek']} ({fmt_age(r['_age'])})" for r in milczace))

opcje = ["Wszystkie"] + [k for k in KATEGORIE if counts[k] or k != "Brak danych"]
wybor = st.radio("Pokaż", opcje, horizontal=True,
                 format_func=lambda k: f"{k} ({len(rows) if k == 'Wszystkie' else counts[k]})",
                 label_visibility="collapsed")
szukaj = st.text_input("Szukaj statku", placeholder="Szukaj statku, np. Ary", label_visibility="collapsed")
widoczne = [r for r in rows
            if (wybor == "Wszystkie" or r["Kategoria"] == wybor)
            and (not szukaj or szukaj.lower() in r["Statek"].lower())]

tab_mapa, tab_tabela, tab_statek, tab_odl = st.tabs(["🗺️ Mapa", "📋 Tabela", "🚢 Statek", "📏 Odległości"])

# ---------------------------------------------------------------- Mapa
with tab_mapa:
    etykiety = st.toggle("Nazwy statków na mapie", value=False)
    st_folium(make_map(widoczne, etykiety, gpx), height=520, use_container_width=True,
              returned_objects=[], key=f"map-{wybor}-{szukaj}-{etykiety}")
    st.caption("🔵 w morzu · 🟢 w porcie · 🟠 na kotwicy · strzałka = w ruchu, kółko = postój, "
               f"blady znacznik = bez sygnału > {SILENT_H:.0f} h. Warstwy (farmy wiatrowe, GPX) "
               "włączasz ikoną w prawym górnym rogu mapy.")

# ---------------------------------------------------------------- Tabela
with tab_tabela:
    kolejnosc = {k: i for i, k in enumerate(KATEGORIE)}
    df = pd.DataFrame(sorted(widoczne, key=lambda r: (kolejnosc[r["Kategoria"]], r["Statek"])))
    if df.empty:
        st.info("Brak statków dla wybranego filtra.")
    else:
        pokaz = df[[c for c in df.columns if not c.startswith("_")]]
        st.dataframe(
            pokaz, hide_index=True, width="stretch", height=min(38 * (len(df) + 1), 900),
            column_config={
                "Statek": st.column_config.TextColumn(pinned=True),
                "SOG [kn]": st.column_config.NumberColumn(format="%.1f"),
                "COG [°]": st.column_config.NumberColumn(format="%d"),
            },
        )
        st.caption("Stuknij nagłówek kolumny, żeby posortować. ⚠ = bez sygnału.")
        eksport = pokaz.copy()
        eksport.insert(1, "IMO", [r["_ship"].get("imo", "") for r in df.to_dict("records")])
        eksport.insert(2, "MMSI", [r["_ship"].get("mmsi") or r["_rec"].get("mmsi", "") for r in df.to_dict("records")])
        eksport.insert(3, "Szer. geogr.", df["_lat"].round(5))
        eksport.insert(4, "Dł. geogr.", df["_lon"].round(5))
        eksport["Wiek odczytu"] = eksport["Wiek odczytu"].str.replace(" ⚠", "", regex=False)
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
        st.download_button(
            "⬇️ Pobierz tabelę (Excel)",
            data=to_excel(eksport, [
                f"Wygenerowano: {datetime.now(timezone.utc).strftime('%d.%m.%Y %H:%M')} UTC",
                f"Dane pozycji z: {datetime.fromtimestamp(fetched_at, timezone.utc).strftime('%d.%m.%Y %H:%M')} UTC" if fetched_at else "",
                f"Filtr: {wybor}" + (f", szukaj: {szukaj}" if szukaj else ""),
                "Źródło pozycji: Wingo Marine (AIS)" + (" — TRYB DEMO" if DEMO else ""),
            ]),
            file_name=f"Flota_VLM_{stamp}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
        )

# ---------------------------------------------------------------- Statek (karta + pogoda)
with tab_statek:
    nazwy = [r["Statek"] for r in rows]
    domyslny = next((i for i, r in enumerate(rows) if r["_lat"] is not None), 0)
    nazwa = st.selectbox("Wybierz statek", nazwy, index=domyslny)
    r = next(x for x in rows if x["Statek"] == nazwa)
    s, rec = r["_ship"], r["_rec"]

    st.subheader(f"M/V {s['nazwa'].upper()}")
    st.markdown(
        f"<span style='background:{KOLORY[r['Kategoria']]};color:#fff;border-radius:6px;padding:2px 8px'>"
        f"{r['Kategoria']}</span> {esc(r['Port / uwagi'])}", unsafe_allow_html=True)
    dane = [
        ("Typ", s.get("typ")), ("Bandera", s.get("bandera")), ("Znak wywoławczy", s.get("znak")),
        ("IMO", s.get("imo")), ("MMSI", s.get("mmsi") or rec.get("mmsi")),
        ("Rok budowy", s.get("rok")), ("Długość", f"{s['dl_m']} m" if s.get("dl_m") else ""),
        ("GT", s.get("gt")),
        ("Pozycja", r["Pozycja"]), ("Status AIS", r["Status AIS"]),
        ("SOG / COG", f"{r['SOG [kn]'] if r['SOG [kn]'] is not None else '—'} kn / "
                      f"{r['COG [°]'] if r['COG [°]'] is not None else '—'}°"),
        ("Cel podróży", r["Cel podróży"] or "—"),
        ("Ostatni odczyt", f"{r['Odczyt (UTC)']} UTC ({r['Wiek odczytu']})"),
    ]
    st.markdown("<table style='width:100%;font-size:.95rem'>" + "".join(
        f"<tr><td style='color:#888;padding:3px 10px 3px 0;white-space:nowrap'>{k}</td>"
        f"<td style='padding:3px 0'>{esc(v or '—')}</td></tr>" for k, v in dane) + "</table>",
        unsafe_allow_html=True)
    linki = [f"[MarineTraffic ↗]({mt_link(s)})"]
    if s.get("karta_pdf"):
        linki.insert(0, f"[Karta techniczna (PDF) ↗]({s['karta_pdf']})")
    st.markdown(" · ".join(linki))

    st.markdown("#### Pogoda na pozycji statku")
    if r["_lat"] is None:
        st.info("Brak pozycji — nie można pobrać pogody.")
    else:
        try:
            with st.spinner("Pobieram prognozę…"):
                wx = weather(round(r["_lat"], 2), round(r["_lon"], 2))
        except Exception as e:
            wx = None
            st.error(f"Nie udało się pobrać prognozy ({type(e).__name__}).")
        if wx is not None and not wx.empty:
            t0 = wx.iloc[0]
            ws, gust = num(t0.get("wind_speed_10m")), num(t0.get("wind_gusts_10m"))
            wave, per = num(t0.get("wave_height")), num(t0.get("wave_period"))
            c1, c2, c3 = st.columns(3)
            c1.metric("Wiatr", f"{ws:.0f} kn" if ws is not None else "—",
                      f"{beaufort(ws)}°B z {compass(num(t0.get('wind_direction_10m')))}" if ws is not None else None,
                      delta_color="off")
            c2.metric("Porywy", f"{gust:.0f} kn" if gust is not None else "—")
            c3.metric("Fala", f"{wave:.1f} m" if wave is not None else "—",
                      f"{per:.0f} s z {compass(num(t0.get('wave_direction')))}" if per is not None else None,
                      delta_color="off")
            mx = wx.loc[wx["wind_gusts_10m"].idxmax()] if wx["wind_gusts_10m"].notna().any() else None
            if mx is not None:
                st.caption(f"Najsilniejsze porywy w 48 h: {mx['wind_gusts_10m']:.0f} kn "
                           f"({mx['czas'].strftime('%d.%m %H:%M')} UTC)"
                           + (f" · najwyższa fala: {wx['wave_height'].max():.1f} m"
                              if "wave_height" in wx and wx["wave_height"].notna().any() else ""))
            wykres = wx.set_index("czas")
            st.markdown("**Wiatr i porywy [kn], 48 h (UTC)**")
            st.line_chart(wykres[["wind_speed_10m", "wind_gusts_10m"]].rename(
                columns={"wind_speed_10m": "Wiatr", "wind_gusts_10m": "Porywy"}), height=200)
            if "wave_height" in wykres and wykres["wave_height"].notna().any():
                st.markdown("**Wysokość fali [m], 48 h (UTC)**")
                cols = {"wave_height": "Fala znacząca"}
                if "swell_wave_height" in wykres and wykres["swell_wave_height"].notna().any():
                    cols["swell_wave_height"] = "Martwa fala"
                st.line_chart(wykres[list(cols)].rename(columns=cols), height=200)
            st.caption("Prognoza modelowa Open-Meteo dla pozycji statku, tylko orientacyjnie.")

# ---------------------------------------------------------------- Odległości
with tab_odl:
    st.markdown("Dystans po ortodromie i czas dojścia statków floty do wybranego punktu.")
    rodzaj = st.radio("Punkt docelowy", ["Statek", "Port", "Współrzędne"], horizontal=True)
    cel = None
    if rodzaj == "Statek":
        z_poz = [x["Statek"] for x in rows if x["_lat"] is not None]
        if z_poz:
            n = st.selectbox("Statek", z_poz, key="cel_statek")
            x = next(x for x in rows if x["Statek"] == n)
            cel = (x["_lat"], x["_lon"], n)
    elif rodzaj == "Port":
        if ports:
            n = st.selectbox("Port", sorted(p["nazwa"] for p in ports), key="cel_port")
            p = next(p for p in ports if p["nazwa"] == n)
            cel = (p["lat"], p["lon"], n)
    else:
        txt = st.text_input("Pozycja", placeholder="np. 54 36.2N 018 48.0E albo 54.603 18.8")
        if txt:
            pp = parse_pos(txt)
            if pp:
                cel = (pp[0], pp[1], fmt_pos(*pp))
                st.caption(f"Rozpoznano: {fmt_pos(*pp)}")
            else:
                st.error("Nie rozpoznano pozycji.")
    v_zal = st.number_input("Prędkość zakładana [kn]", min_value=1.0, max_value=30.0, value=8.0, step=0.5)

    if cel:
        tab = []
        for x in rows:
            if x["_lat"] is None or (rodzaj == "Statek" and x["Statek"] == cel[2]):
                continue
            d = nm_dist(x["_lat"], x["_lon"], cel[0], cel[1])
            sog = x["SOG [kn]"]
            tab.append({
                "Statek": x["Statek"],
                "Dystans [Mm]": round(d, 1),
                "Kurs do celu [°]": round(bearing(x["_lat"], x["_lon"], cel[0], cel[1])),
                f"Czas przy {v_zal:g} kn": fmt_hours(d / v_zal),
                "Czas przy aktualnej SOG": fmt_hours(d / sog) if sog and sog >= 1 else "postój",
                "Kategoria": x["Kategoria"],
                "Wiek odczytu": x["Wiek odczytu"],
            })
        tab.sort(key=lambda t: t["Dystans [Mm]"])
        if tab:
            st.success(f"Najbliżej {cel[2]}: **{tab[0]['Statek']}**, {tab[0]['Dystans [Mm]']} Mm "
                       f"(≈ {tab[0][f'Czas przy {v_zal:g} kn']} przy {v_zal:g} kn)")
            st.dataframe(pd.DataFrame(tab), hide_index=True, width="stretch",
                         column_config={"Statek": st.column_config.TextColumn(pinned=True),
                                        "Dystans [Mm]": st.column_config.NumberColumn(format="%.1f")})
            st.caption("Dystans w linii prostej (ortodroma), bez omijania lądu i stref. Czas orientacyjny.")

# ---------------------------------------------------------------- Ustawienia
with st.expander("Ustawienia i informacje"):
    tryb = "flota (2 kredyty na odświeżenie)" if FLEET_ID else f"pojedyncze statki ({len(ships)} kredytów na odświeżenie)"
    st.write(f"Tryb pobierania: **{tryb}**. Dane pobierane najwyżej co **{REFRESH_MIN:.0f} min** — "
             "częstsze otwieranie aplikacji nie zużywa kredytów.")
    st.write("„W porcie” = pozycja w strefie portu z pliku ports.csv albo status AIS „zacumowany”. "
             "„Na kotwicy” = status AIS. Pozostałe = „W morzu”. "
             "Statek z prędkością > 2 kn i statusem „zacumowany/na kotwicy” trafia do „W morzu”.")
    st.write(f"Warstwy GPX z folderu mapy/: {', '.join(g['plik'] for g in gpx) if gpx else 'brak'}.")
    st.caption("Źródła: pozycje AIS — Wingo Marine; pogoda — Open-Meteo.com; "
               "farmy wiatrowe — EMODnet Human Activities; mapa — © OpenStreetMap, © OpenSeaMap.")
    if FLEET_ID and not DEMO:
        st.write(f"Flota Wingo nr {FLEET_ID}.")
        if st.button("Dodaj wszystkie statki z listy do floty Wingo (2 kredyty)"):
            ids = [s.get("imo") or s.get("mmsi") for s in ships if s.get("imo") or s.get("mmsi")]
            resp = requests.post(f"{API_BASE}/fleets/{FLEET_ID}/vessels/bulk",
                                 headers={"X-API-Key": API_KEY, "Content-Type": "application/json"},
                                 json={"ids": ids}, timeout=30)
            if resp.ok:
                st.success("Wysłano listę do floty. Odpowiedź serwera:")
                st.json(resp.json())
            else:
                st.error(f"HTTP {resp.status_code}: {resp.text[:300]}")
