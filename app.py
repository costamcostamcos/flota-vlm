"""
Flota VLM — pozycje statków Van Laar Maritime (tabela + mapa, w porcie / w morzu).

Źródło danych: Wingo Marine API (https://wingo-marine.com/docs/api).
Klucz API trzymany w sekretach Streamlit (nigdy w przeglądarce).
Bez klucza aplikacja działa w trybie DEMO z przykładowymi pozycjami.
"""

import json
import math
import os
import random
import threading
import time
from datetime import datetime, timezone

import folium
import pandas as pd
import requests
import streamlit as st
from streamlit_folium import st_folium

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SHIPS_CSV = os.path.join(APP_DIR, "ships.csv")
PORTS_CSV = os.path.join(APP_DIR, "ports.csv")
CACHE_FILE = os.path.join(APP_DIR, "positions_cache.json")
API_BASE = "https://wingo-marine.com/api/public/v1"

NAV_STATUS = {
    0: "W drodze (silnik)",
    1: "Na kotwicy",
    2: "Bez dowodzenia (NUC)",
    3: "Ograniczona zdolność manewrowa (RAM)",
    4: "Ograniczony zanurzeniem",
    5: "Zacumowany",
    6: "Na mieliźnie",
    7: "Połów",
    8: "W drodze (żagle)",
    11: "Holowanie (rufą)",
    12: "Pchanie / holowanie burtą",
    14: "AIS-SART",
    15: "Nieokreślony",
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
# W trybie floty 1 odświeżenie = 2 kredyty; bez floty = 1 kredyt na statek.
REFRESH_MIN = float(secret("REFRESH_MINUTES", 10 if FLEET_ID else 60))
DEMO = not API_KEY

st.set_page_config(page_title="Flota VLM", page_icon="⚓", layout="wide")
st.markdown(
    "<style>.block-container{padding-top:1.2rem;padding-bottom:2rem}"
    "div[data-testid='stMetricValue']{font-size:1.6rem}</style>",
    unsafe_allow_html=True,
)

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
@st.cache_data
def load_ships():
    df = pd.read_csv(SHIPS_CSV, dtype=str, comment="#").fillna("")
    df = df.apply(lambda c: c.str.strip())
    df = df[df["nazwa"] != ""]
    return df.to_dict("records")


@st.cache_data
def load_ports():
    try:
        df = pd.read_csv(PORTS_CSV, comment="#")
        return df.to_dict("records")
    except Exception:
        return []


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
    """Zwraca znacznik czasu w sekundach (UTC) z ISO / epoch s / epoch ms."""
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
    r = 3440.065
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def fmt_pos(lat, lon):
    def dm(v, pos, neg, w):
        h = pos if v >= 0 else neg
        v = abs(v)
        d = int(v)
        m = (v - d) * 60
        return f"{d:0{w}d}°{m:06.3f}'{h}"
    return f"{dm(lat, 'N', 'S', 2)} {dm(lon, 'E', 'W', 3)}"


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


def norm_record(item):
    """Ujednolica rekord z API (pola mogą być płaskie albo zagnieżdżone)."""
    if not isinstance(item, dict):
        return None
    pos = item.get("position") if isinstance(item.get("position"), dict) else {}
    ves = item.get("vessel") if isinstance(item.get("vessel"), dict) else {}

    def g(*keys):
        return first(*[src.get(k) for k in keys for src in (item, pos, ves)])

    lat, lon = num(g("lat", "latitude")), num(g("lon", "lng", "longitude"))
    if lat is not None and (abs(lat) > 90 or abs(lon or 0) > 180 or lon is None):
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
        "lat": lat,
        "lon": lon,
        "sog": sog,
        "cog": cog,
        "hdg": hdg,
        "nav": nav_code(g("navStatus", "navigationalStatus", "status")),
        "dest": g("destination"),
        "eta": g("eta"),
        "ts": parse_ts(g("positionTs", "timestamp", "lastPositionTs")),
        "silent_h": num(g("silentHours")),
        "estimated": g("positionAccuracyM") is not None,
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


# ---------------------------------------------------------------- pobieranie z API
def api_get(path):
    r = requests.get(API_BASE + path, headers={"X-API-Key": API_KEY}, timeout=20)
    remaining = r.headers.get("X-Credits-Remaining")
    return r, remaining


def fetch_positions(ships):
    """Zwraca (lista rekordów, pozostałe kredyty, lista błędów)."""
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
        elif r.status_code == 429:
            time.sleep(float(r.headers.get("Retry-After", 2)))
        elif r.status_code == 404:
            missing.append(s["nazwa"])
        elif r.status_code == 401:
            errors.append("Nieprawidłowy klucz WINGO_API_KEY (HTTP 401).")
            break
        else:
            errors.append(f"{s['nazwa']}: HTTP {r.status_code}")
        time.sleep(0.15)  # limit 10 zapytań/s
    if missing:
        errors.insert(0, f"Wingo nie zna {len(missing)} statków: {', '.join(missing)}")
    return records, remaining, errors


def demo_positions(ships):
    """Przykładowe pozycje do podglądu wyglądu (bez klucza API)."""
    rnd = random.Random(42)
    spots = [(52.46, 4.60, 5), (54.40, 18.66, 5), (53.91, 14.27, 5), (55.47, 8.44, 1),
             (54.95, 18.10, 0), (54.75, 14.90, 0), (53.95, 3.10, 0), (54.40, 6.30, 0),
             (52.70, 2.40, 0), (55.30, 16.20, 1), (54.02, 13.95, 0), (51.95, 4.10, 5)]
    out, now = [], time.time()
    for i, s in enumerate(ships):
        if i % 11 == 10:
            continue  # kilka statków bez danych
        lat, lon, nav = spots[i % len(spots)]
        moving = nav == 0
        out.append({
            "mmsi": s.get("mmsi", ""), "imo": s.get("imo", ""), "ais_name": s["nazwa"].upper(),
            "lat": lat + rnd.uniform(-0.25, 0.25) * (1 if moving else 0.02),
            "lon": lon + rnd.uniform(-0.4, 0.4) * (1 if moving else 0.02),
            "sog": round(rnd.uniform(4, 10), 1) if moving else round(rnd.uniform(0, 0.3), 1),
            "cog": rnd.uniform(0, 359), "hdg": None, "nav": nav,
            "dest": rnd.choice(["OFFSHORE", "BALTIC POWER", "IJMUIDEN", "GDANSK", ""]),
            "eta": None, "ts": now - rnd.uniform(60, 5400), "silent_h": None, "estimated": False,
        })
    return out


# ---------------------------------------------------------------- wspólny bufor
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
            except Exception as e:  # sieć, JSON itp.
                s["errors"] = [f"Błąd pobierania: {type(e).__name__}: {e}"]
            try:
                with open(CACHE_FILE, "w", encoding="utf-8") as f:
                    json.dump({k: s[k] for k in ("records", "fetched_at", "remaining")}, f)
            except Exception:
                pass
        return s["records"], s["fetched_at"], s["remaining"], s["errors"]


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
        rows.append({
            "Statek": s["nazwa"],
            "Kategoria": kat,
            "Port / uwagi": uwaga,
            "SOG [kn]": rec.get("sog"),
            "Wiek odczytu": fmt_age(age),
            "Status AIS": NAV_STATUS.get(nav, "—") if nav is not None else "—",
            "Cel podróży": rec.get("dest") or "",
            "COG [°]": round(rec["cog"]) if rec.get("cog") is not None else None,
            "Pozycja": fmt_pos(rec["lat"], rec["lon"]) if rec.get("lat") is not None else "—",
            "Odczyt (UTC)": datetime.fromtimestamp(ts, timezone.utc).strftime("%d.%m %H:%M") if ts else "—",
            "Typ": s.get("typ", ""),
            "_age": age,
            "_lat": rec.get("lat"), "_lon": rec.get("lon"),
            "_dir": first(rec.get("hdg"), rec.get("cog")),
            "_imo": s.get("imo"), "_mmsi": s.get("mmsi") or rec.get("mmsi"),
        })
    return rows


# ---------------------------------------------------------------- mapa
def ship_icon(color, direction, moving, stale):
    op = "0.45" if stale else "1"
    if moving and direction is not None:
        svg = (f'<svg width="26" height="26" viewBox="0 0 26 26" style="transform:rotate({direction:.0f}deg);opacity:{op}">'
               f'<path d="M13 2 L20 23 L13 18 L6 23 Z" fill="{color}" stroke="#fff" stroke-width="1.6"/></svg>')
    else:
        svg = (f'<svg width="18" height="18" viewBox="0 0 18 18" style="opacity:{op}">'
               f'<circle cx="9" cy="9" r="6.5" fill="{color}" stroke="#fff" stroke-width="2"/></svg>')
    size = 26 if moving else 18
    return folium.DivIcon(html=svg, icon_size=(size, size), icon_anchor=(size // 2, size // 2))


def esc(t):
    return (str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def make_map(rows, show_labels):
    pts = [r for r in rows if r["_lat"] is not None]
    m = folium.Map(location=[54.5, 10.0], zoom_start=5, tiles=None, control_scale=True)
    folium.TileLayer("OpenStreetMap", name="Mapa").add_to(m)
    folium.TileLayer(
        tiles="https://tiles.openseamap.org/seamark/{z}/{x}/{y}.png",
        attr="© OpenSeaMap", name="Znaki nawigacyjne", overlay=True, show=True,
    ).add_to(m)
    for r in pts:
        color = KOLORY[r["Kategoria"]]
        moving = (r["SOG [kn]"] or 0) >= 0.5
        stale = r["_age"] is not None and r["_age"] > 6 * 3600
        link = (f"https://www.marinetraffic.com/en/ais/details/ships/imo:{r['_imo']}" if r["_imo"]
                else f"https://www.marinetraffic.com/en/ais/details/ships/mmsi:{r['_mmsi']}")
        popup = (f"<b>{esc(r['Statek'])}</b><br>{esc(r['Kategoria'])}"
                 f"{' — ' + esc(r['Port / uwagi']) if r['Port / uwagi'] else ''}<br>"
                 f"{esc(r['Status AIS'])}<br>SOG {r['SOG [kn]'] if r['SOG [kn]'] is not None else '—'} kn, "
                 f"COG {r['COG [°]'] if r['COG [°]'] is not None else '—'}°<br>{esc(r['Pozycja'])}<br>"
                 f"Cel: {esc(r['Cel podróży'] or '—')}<br>Odczyt: {esc(r['Odczyt (UTC)'])} UTC ({esc(r['Wiek odczytu'])})<br>"
                 f'<a href="{link}" target="_blank">MarineTraffic ↗</a>')
        folium.Marker(
            [r["_lat"], r["_lon"]],
            icon=ship_icon(color, r["_dir"], moving, stale),
            tooltip=folium.Tooltip(esc(r["Statek"]), permanent=show_labels, direction="right",
                                   offset=(8, 0), class_name="lbl"),
            popup=folium.Popup(popup, max_width=260),
        ).add_to(m)
    if pts:
        lats = [p["_lat"] for p in pts]
        lons = [p["_lon"] for p in pts]
        if len(pts) == 1:
            m.location, m.options["zoom"] = [lats[0], lons[0]], 10
        else:
            m.fit_bounds([[min(lats), min(lons)], [max(lats), max(lons)]], padding=(30, 30))
    folium.LayerControl(collapsed=True).add_to(m)
    m.get_root().header.add_child(folium.Element(
        "<style>.lbl{font-size:11px;padding:1px 4px;background:rgba(255,255,255,.85)}</style>"))
    return m


# ---------------------------------------------------------------- interfejs
ships = load_ships()
ports = load_ports()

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

opcje = ["Wszystkie"] + [k for k in KATEGORIE if counts[k] or k != "Brak danych"]
wybor = st.radio("Pokaż", opcje, horizontal=True,
                 format_func=lambda k: f"{k} ({len(rows) if k == 'Wszystkie' else counts[k]})",
                 label_visibility="collapsed")
szukaj = st.text_input("Szukaj statku", placeholder="np. Ary", label_visibility="collapsed")

widoczne = [r for r in rows
            if (wybor == "Wszystkie" or r["Kategoria"] == wybor)
            and (not szukaj or szukaj.lower() in r["Statek"].lower())]

tab_mapa, tab_tabela = st.tabs(["🗺️ Mapa", "📋 Tabela"])

with tab_mapa:
    etykiety = st.toggle("Nazwy statków na mapie", value=False)
    st_folium(make_map(widoczne, etykiety), height=520, use_container_width=True,
              returned_objects=[], key=f"map-{wybor}-{szukaj}-{etykiety}")
    st.caption("🔵 w morzu · 🟢 w porcie · 🟠 na kotwicy · strzałka = w ruchu, kółko = postój, "
               "blady znacznik = odczyt starszy niż 6 h")

with tab_tabela:
    kolejnosc = {k: i for i, k in enumerate(KATEGORIE)}
    df = pd.DataFrame(sorted(widoczne, key=lambda r: (kolejnosc[r["Kategoria"]], r["Statek"])))
    if df.empty:
        st.info("Brak statków dla wybranego filtra.")
    else:
        st.dataframe(
            df[[c for c in df.columns if not c.startswith("_")]],
            hide_index=True, width="stretch", height=min(38 * (len(df) + 1), 900),
            column_config={
                "Statek": st.column_config.TextColumn(pinned=True),
                "SOG [kn]": st.column_config.NumberColumn(format="%.1f"),
                "COG [°]": st.column_config.NumberColumn(format="%d"),
            },
        )
        st.caption("Stuknij nagłówek kolumny, żeby posortować.")

with st.expander("Ustawienia i informacje"):
    tryb = "flota (2 kredyty na odświeżenie)" if FLEET_ID else f"pojedyncze statki ({len(ships)} kredytów na odświeżenie)"
    st.write(f"Tryb pobierania: **{tryb}**. Dane pobierane najwyżej co **{REFRESH_MIN:.0f} min** — "
             "częstsze otwieranie aplikacji nie zużywa kredytów.")
    st.write("„W porcie” = pozycja w strefie portu z pliku ports.csv albo status AIS „zacumowany”. "
             "„Na kotwicy” = status AIS. Pozostałe = „W morzu”. "
             "Statek z prędkością > 2 kn i statusem „zacumowany/na kotwicy” trafia do „W morzu”.")
    if FLEET_ID and not DEMO:
        st.write(f"Flota Wingo nr {FLEET_ID}.")
        if st.button("Dodaj wszystkie statki z listy do floty Wingo (2 kredyty)"):
            ids = [s.get("imo") or s.get("mmsi") for s in ships if s.get("imo") or s.get("mmsi")]
            r = requests.post(f"{API_BASE}/fleets/{FLEET_ID}/vessels/bulk",
                              headers={"X-API-Key": API_KEY, "Content-Type": "application/json"},
                              json={"ids": ids}, timeout=30)
            if r.ok:
                st.success("Wysłano listę do floty. Odpowiedź serwera:")
                st.json(r.json())
            else:
                st.error(f"HTTP {r.status_code}: {r.text[:300]}")
