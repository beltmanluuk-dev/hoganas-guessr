import json
import math
import os
import random
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import folium
import requests
import streamlit as st
import streamlit.components.v1 as components
from streamlit_folium import st_folium

# --- INSTÄLLNINGAR ---
ROUNDS_PER_GAME = 10
LEADERBOARD_FILE = "leaderboard.json"
GRID_SIZE = 5                 # Delar upp området i 5x5 = 25 delområden för äkta slump
IMAGES_PER_CELL = 35          # Antal bilder som hämtas per småruta

# Alla områden med anpassad storlek, zoom och poängskala
# bbox-format: "min_lon,min_lat,max_lon,max_lat"
AREAS = {
    "Höganäs & Lerberget": {
        "description": "Hela Lerberget och Höganäs — från hamnarna till centrum och Tornlyckan",
        "bbox": "12.540,56.168,12.590,56.220",
        "center": [56.1940, 12.5620],
        "zoom": 13,
        "perfect_radius_m": 30,
        "decay_meters": 700,
        "min_distance_m": 350,
    },
    "Bara Höganäs": {
        "description": "Kvickbadet, hamnen, centrum, Magasin 36, Östra Höganäs & Tornlyckan",
        "bbox": "12.540,56.190,12.590,56.218",
        "center": [56.2030, 12.5620],
        "zoom": 14,
        "perfect_radius_m": 25,
        "decay_meters": 500,
        "min_distance_m": 250,
    },
    "Bara Lerberget": {
        "description": "Lerbergets hamn, stranden, byn, IP och upp mot Långaröd",
        "bbox": "12.545,56.168,12.582,56.191",
        "center": [56.1795, 12.5620],
        "zoom": 14,
        "perfect_radius_m": 20,
        "decay_meters": 400,
        "min_distance_m": 180,
    },
    "Kusten (Viken – Nyhamnsläge)": {
        "description": "Viken, Lerberget, Höganäs, Strandbaden och Nyhamnsläge",
        "bbox": "12.530,56.140,12.600,56.255",
        "center": [56.1975, 12.5650],
        "zoom": 12,
        "perfect_radius_m": 50,
        "decay_meters": 1500,
        "min_distance_m": 700,
    },
}


def get_saved_token() -> str:
    """Läser Mapillary-nyckeln säkert från Streamlit Secrets eller miljövariabler."""
    try:
        if "MAPILLARY_TOKEN" in st.secrets:
            return str(st.secrets["MAPILLARY_TOKEN"]).strip()
    except Exception:
        pass
    return os.environ.get("MAPILLARY_TOKEN", "").strip()


def parse_bbox_bounds(bbox_str: str) -> list[list[float]]:
    """Omvandlar bbox-sträng till [[min_lat, min_lon], [max_lat, max_lon]] för Folium."""
    min_lon, min_lat, max_lon, max_lat = [float(x) for x in bbox_str.split(",")]
    return [[min_lat, min_lon], [max_lat, max_lon]]


# --- AVSTÅND & POÄNG ---
def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Räknar ut fågelvägen i meter mellan två GPS-koordinater."""
    r = 6_371_000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def calculate_score(distance_m: float, perfect_radius_m: int, decay_meters: int) -> int:
    if distance_m <= perfect_radius_m:
        return 5000
    raw_score = 5000 * math.exp(-(distance_m - perfect_radius_m) / decay_meters)
    return max(0, min(5000, round(raw_score)))


def format_distance(distance_m: float) -> str:
    if distance_m < 1000:
        return f"{round(distance_m)} m"
    return f"{distance_m / 1000:.2f} km"


# --- MAPILLARY API (RUTNÄT FÖR MAXIMAL SPRIDNING) ---
def _fetch_single_cell(token: str, cell_bbox: str, cell_id: tuple[int, int]) -> list[dict]:
    """Hämtar ett mindre urval bilder från en enskild ruta i rutnätet."""
    url = "https://graph.mapillary.com/images"
    params = {
        "bbox": cell_bbox,
        "fields": "id,geometry,computed_geometry,thumb_1024_url,thumb_2048_url,sequence",
        "limit": IMAGES_PER_CELL,
    }
    headers = {"Authorization": f"OAuth {token.strip()}"}

    resp = requests.get(url, params=params, headers=headers, timeout=15)
    if resp.status_code in (401, 403):
        try:
            err_msg = resp.json().get("error", {}).get("message", resp.text)
        except Exception:
            err_msg = resp.text
        raise RuntimeError(f"Mapillary API-fel ({resp.status_code}): {err_msg}")
    if resp.status_code != 200:
        return []

    raw_items = resp.json().get("data", [])
    images = []
    for item in raw_items:
        geom = item.get("computed_geometry") or item.get("geometry")
        if not geom or "coordinates" not in geom:
            continue
        lon, lat = geom["coordinates"][0], geom["coordinates"][1]
        images.append(
            {
                "id": str(item["id"]),
                "lat": float(lat),
                "lon": float(lon),
                "thumb_url": item.get("thumb_1024_url") or item.get("thumb_2048_url"),
                "sequence": str(item.get("sequence", "")),
                "cell": cell_id,
            }
        )
    return images


@st.cache_data(ttl=1800, show_spinner="Hämtar utspridda gatubilder från Höganäs kommun...")
def fetch_area_pool(token: str, bbox: str) -> list[dict]:
    """Delar upp området i 5x5 rutor och hämtar bilder parallellt från varje delområde."""
    min_lon, min_lat, max_lon, max_lat = [float(x) for x in bbox.split(",")]
    lon_step = (max_lon - min_lon) / GRID_SIZE
    lat_step = (max_lat - min_lat) / GRID_SIZE

    cells = []
    for row in range(GRID_SIZE):
        for col in range(GRID_SIZE):
            c_min_lon = min_lon + col * lon_step
            c_max_lon = min_lon + (col + 1) * lon_step
            c_min_lat = min_lat + row * lat_step
            c_max_lat = min_lat + (row + 1) * lat_step
            cell_bbox = f"{c_min_lon:.6f},{c_min_lat:.6f},{c_max_lon:.6f},{c_max_lat:.6f}"
            cells.append(((row, col), cell_bbox))

    all_images = []
    seen_ids = set()
    auth_error = None

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = {
            executor.submit(_fetch_single_cell, token, c_bbox, c_id): c_id
            for c_id, c_bbox in cells
        }
        for future in as_completed(futures):
            try:
                cell_imgs = future.result()
                for img in cell_imgs:
                    if img["id"] not in seen_ids:
                        seen_ids.add(img["id"])
                        all_images.append(img)
            except RuntimeError as err:
                auth_error = err
            except Exception:
                continue

    if not all_images and auth_error:
        raise auth_error

    return all_images


def pick_spread_rounds(pool: list[dict], count: int, min_distance_m: int) -> list[dict]:
    """Slumpar fram 10 bilder från olika rutor, olika sekvenser och med bra avstånd."""
    by_cell: dict[tuple[int, int], list[dict]] = {}
    for img in pool:
        by_cell.setdefault(img["cell"], []).append(img)

    cell_keys = list(by_cell.keys())
    random.shuffle(cell_keys)
    for k in cell_keys:
        random.shuffle(by_cell[k])

    chosen: list[dict] = []
    used_ids: set[str] = set()
    used_seqs: set[str] = set()

    def is_far_enough(candidate: dict, dist_req: float) -> bool:
        return all(
            haversine_meters(candidate["lat"], candidate["lon"], c["lat"], c["lon"]) >= dist_req
            for c in chosen
        )

    # Steg 1: Max 1 bild per småruta, ny kamerasekvens och fullt minsta avstånd
    for k in cell_keys:
        if len(chosen) >= count:
            break
        for img in by_cell[k]:
            seq = img.get("sequence", "")
            if seq and seq in used_seqs:
                continue
            if is_far_enough(img, min_distance_m):
                chosen.append(img)
                used_ids.add(img["id"])
                if seq:
                    used_seqs.add(seq)
                break

    # Steg 2: Fyll på från hela poolen (om vissa smårutor t.ex. ligger i havet)
    all_shuffled = pool.copy()
    random.shuffle(all_shuffled)
    for dist_req in (min_distance_m, min_distance_m * 0.5, 0):
        if len(chosen) >= count:
            break
        for img in all_shuffled:
            if len(chosen) >= count:
                break
            if img["id"] in used_ids:
                continue
            if is_far_enough(img, dist_req):
                chosen.append(img)
                used_ids.add(img["id"])

    random.shuffle(chosen)
    return chosen


# --- LEDARTAVLA ---
def load_leaderboard(area_name: str | None = None) -> list[dict]:
    if not os.path.exists(LEADERBOARD_FILE):
        return []
    try:
        with open(LEADERBOARD_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return []

    if area_name:
        data = [entry for entry in data if entry.get("area", "Höganäs & Lerberget") == area_name]

    return sorted(data, key=lambda x: x["score"], reverse=True)


def save_to_leaderboard(name: str, score: int, area_name: str) -> None:
    board = load_leaderboard(area_name=None)
    board.append(
        {
            "name": name.strip() or "Anonym",
            "score": score,
            "area": area_name,
            "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
    )
    board.sort(key=lambda x: x["score"], reverse=True)
    with open(LEADERBOARD_FILE, "w", encoding="utf-8") as f:
        json.dump(board[:200], f, ensure_ascii=False, indent=2)


def start_new_game(pool: list[dict], area_name: str) -> None:
    cfg = AREAS[area_name]
    count = min(ROUNDS_PER_GAME, len(pool))
    st.session_state.game_id = st.session_state.get("game_id", 0) + 1
    st.session_state.active_area = area_name
    st.session_state.rounds = pick_spread_rounds(pool, count, cfg["min_distance_m"])
    st.session_state.current_round = 0
    st.session_state.total_score = 0
    st.session_state.guess_coords = None
    st.session_state.round_submitted = False
    st.session_state.history = []
    st.session_state.score_saved = False


# --- SIDKONFIGURATION ---
st.set_page_config(page_title="HöganäsGuessr", page_icon="📍", layout="wide")

saved_token = get_saved_token()
if "token" not in st.session_state:
    st.session_state.token = saved_token

area_names = list(AREAS.keys())
if "selected_area" not in st.session_state:
    st.session_state.selected_area = area_names[0]  # "Höganäs & Lerberget"

# --- SIDOPANEL ---
with st.sidebar:
    st.header("🗺️ Välj område")
    chosen_area = st.selectbox(
        "Spelområde",
        options=area_names,
        index=area_names.index(st.session_state.selected_area),
        label_visibility="collapsed",
    )

    if chosen_area != st.session_state.selected_area:
        st.session_state.selected_area = chosen_area
        st.session_state.pop("rounds", None)
        st.rerun()

    area_cfg = AREAS[st.session_state.selected_area]
    st.caption(area_cfg["description"])
    st.caption(
        f"**Poängregler:** {ROUNDS_PER_GAME} bilder. "
        f"Inom **{area_cfg['perfect_radius_m']} m** ger 5 000 p "
        f"(max {ROUNDS_PER_GAME * 5000:,} p)."
    )

    st.divider()
    st.header(f"🏆 Topplista ({st.session_state.selected_area})")
    leaderboard = load_leaderboard(area_name=st.session_state.selected_area)
    if leaderboard:
        for i, entry in enumerate(leaderboard[:15], start=1):
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"{i}.")
            st.markdown(f"**{medal} {entry['name']}** — `{entry['score']:,} p`")
    else:
        st.caption("Inga resultat i detta område ännu. Bli den första!")

    if not saved_token:
        st.divider()
        st.subheader("🔑 Mapillary-nyckel")
        token_input = st.text_input(
            "Client Token (MLY|...)",
            value=st.session_state.token,
            type="password",
            placeholder="Klistra in MLY|...",
        )
        if token_input != st.session_state.token:
            st.session_state.token = token_input.strip()
            st.session_state.pop("rounds", None)
            st.rerun()

# --- HUVUDVY ---
st.title(f"📍 HöganäsGuessr — {st.session_state.selected_area}")

if not st.session_state.token:
    st.info("Lägg in din Mapillary-nyckel i Streamlit Secrets (eller i sidopanelen) för att starta spelet.")
    st.stop()

try:
    image_pool = fetch_area_pool(st.session_state.token, area_cfg["bbox"])
except Exception as e:
    st.error(f"Kunde inte hämta bilder från Mapillary.\n\n`{e}`")
    st.stop()

if not image_pool:
    st.warning("Hittade inga gatubilder i det valda området.")
    st.stop()

with st.sidebar:
    st.divider()
    if st.button("🔄 Ny omgång (10 nya platser)", use_container_width=True):
        start_new_game(image_pool, st.session_state.selected_area)
        st.rerun()

if "rounds" not in st.session_state or st.session_state.get("active_area") != st.session_state.selected_area:
    start_new_game(image_pool, st.session_state.selected_area)

total_rounds = len(st.session_state.rounds)

# ==========================================
# LÄGE 1: SLUTRESULTAT (EFTER 10 RUNDOR)
# ==========================================
if st.session_state.current_round >= total_rounds:
    max_possible = total_rounds * 5000
    st.subheader(f"🎉 Omgången klar! Slutpoäng: {st.session_state.total_score:,} / {max_possible:,}")

    if not st.session_state.score_saved:
        with st.form("save_score_form"):
            player_name = st.text_input("Ditt namn till ledartavlan", max_chars=25)
            if st.form_submit_button("💾 Spara resultat", type="primary"):
                save_to_leaderboard(
                    player_name,
                    st.session_state.total_score,
                    st.session_state.selected_area,
                )
                st.session_state.score_saved = True
                st.rerun()
    else:
        st.success(f"Ditt resultat är sparat på topplistan för {st.session_state.selected_area}!")

    st.markdown("### Dina gissningar")
    st.table(
        [
            {
                "Runda": idx,
                "Avstånd": format_distance(item["distance_m"]),
                "Poäng": item["score"],
            }
            for idx, item in enumerate(st.session_state.history, start=1)
        ]
    )

    if st.button("🎮 Spela en ny omgång", type="primary"):
        start_new_game(image_pool, st.session_state.selected_area)
        st.rerun()

# ==========================================
# LÄGE 2: PÅGÅENDE RUNDA (1–10)
# ==========================================
else:
    r_idx = st.session_state.current_round
    loc = st.session_state.rounds[r_idx]

    m1, m2 = st.columns(2)
    m1.metric("Runda", f"{r_idx + 1} / {total_rounds}")
    m2.metric("Totalpoäng", f"{st.session_state.total_score:,} p")
    st.progress((r_idx + (1 if st.session_state.round_submitted else 0)) / total_rounds)

    col_img, col_map = st.columns([1.15, 1.15], gap="large")

    # Vänster: Gatubild från Mapillary
    with col_img:
        st.subheader("Var i Höganäs / Lerberget är detta?")
        if loc.get("thumb_url"):
            st.image(loc["thumb_url"], use_container_width=True)
        else:
            embed_url = f"https://www.mapillary.com/embed?image_key={loc['id']}&style=photo"
            components.iframe(embed_url, height=460)

        if st.session_state.round_submitted:
            last = st.session_state.history[-1]
            st.success(
                f"**Avstånd:** {format_distance(last['distance_m'])}  |  "
                f"**Poäng:** +{last['score']:,} / 5 000"
            )
            btn_label = "Se slutresultat 🏆" if r_idx + 1 == total_rounds else "Nästa bild ➡️"
            if st.button(btn_label, type="primary", use_container_width=True):
                st.session_state.current_round += 1
                st.session_state.guess_coords = None
                st.session_state.round_submitted = False
                st.rerun()

    # Höger: Karta
    with col_map:
        if not st.session_state.round_submitted:
            st.subheader("Klicka på kartan för att gissa")
            base_map = folium.Map(
                location=area_cfg["center"],
                zoom_start=area_cfg["zoom"],
            )
            folium.Rectangle(
                bounds=parse_bbox_bounds(area_cfg["bbox"]),
                color="#3388ff",
                weight=2,
                fill=False,
                dash_array="6",
            ).add_to(base_map)

            fg = folium.FeatureGroup(name="Gissning")
            if st.session_state.guess_coords:
                fg.add_child(
                    folium.Marker(
                        location=st.session_state.guess_coords,
                        tooltip="Din gissning",
                        icon=folium.Icon(color="blue", icon="map-pin", prefix="fa"),
                    )
                )

            map_data = st_folium(
                base_map,
                feature_group_to_add=fg,
                height=460,
                use_container_width=True,
                returned_objects=["last_clicked"],
                key=f"guess_map_{st.session_state.game_id}_{r_idx}",
            )

            if map_data and map_data.get("last_clicked"):
                clicked = (
                    round(map_data["last_clicked"]["lat"], 6),
                    round(map_data["last_clicked"]["lng"], 6),
                )
                if clicked != st.session_state.guess_coords:
                    st.session_state.guess_coords = clicked
                    st.rerun()

            if st.button(
                "📍 Lås in gissning",
                type="primary",
                use_container_width=True,
                disabled=st.session_state.guess_coords is None,
            ):
                g_lat, g_lon = st.session_state.guess_coords
                dist = haversine_meters(g_lat, g_lon, loc["lat"], loc["lon"])
                pts = calculate_score(
                    dist,
                    area_cfg["perfect_radius_m"],
                    area_cfg["decay_meters"],
                )

                st.session_state.total_score += pts
                st.session_state.history.append(
                    {
                        "id": loc["id"],
                        "guess": (g_lat, g_lon),
                        "actual": (loc["lat"], loc["lon"]),
                        "distance_m": dist,
                        "score": pts,
                    }
                )
                st.session_state.round_submitted = True
                st.rerun()

        else:
            st.subheader("Resultat på kartan")
            last = st.session_state.history[-1]
            guess, actual = last["guess"], last["actual"]

            res_map = folium.Map(location=actual, zoom_start=15)
            folium.Marker(
                location=guess,
                tooltip="Din gissning",
                icon=folium.Icon(color="blue", icon="user", prefix="fa"),
            ).add_to(res_map)
            folium.Marker(
                location=actual,
                tooltip="Rätt plats",
                icon=folium.Icon(color="green", icon="flag", prefix="fa"),
            ).add_to(res_map)
            folium.PolyLine(
                locations=[guess, actual],
                color="red",
                weight=3,
                dash_array="6",
            ).add_to(res_map)

            if last["distance_m"] > 30:
                res_map.fit_bounds([guess, actual], padding=(50, 50))

            st_folium(
                res_map,
                height=460,
                use_container_width=True,
                returned_objects=[],
                key=f"res_map_{st.session_state.game_id}_{r_idx}",
            )
