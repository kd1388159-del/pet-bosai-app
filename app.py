import base64
import datetime
import json

import math
import os
import sqlite3
import libsql_client
import time
import urllib.parse
import re
import hashlib

import folium
import pandas as pd
import requests
import streamlit as st

import streamlit.components.v1 as components
from google import genai
from streamlit_folium import st_folium
from streamlit_js_eval import get_geolocation

try:
    from streamlit_js_eval import get_geolocation
except ImportError:
    get_geolocation = None

try:
    from ddgs import DDGS
except ImportError:
    try:
        from duckduckgo_search import DDGS
    except ImportError:
        DDGS = None

DB_PATH = "shelters.db"
DATA_FILE = "pet_data.json"
DEFAULT_GEMINI_API_KEY = st.secrets.get("GEMINI_API_KEY", os.environ.get("GEMINI_API_KEY", ""))

st.set_page_config(
    page_title="ペット防災アプリ",
    page_icon="🐾",
    layout="wide",
    initial_sidebar_state="collapsed",
)

def apply_responsive_css():
    st.markdown(
        """
        <style>
        /* =========================================
           スマホ縦画面（画面幅 768px以下）専用レイアウト
           ========================================= */
        @media (max-width: 768px) {
            /* 1. 画面全体の余白を詰めて表示領域を広くする */
            .block-container {
                padding-top: 1.2rem !important;
                padding-bottom: 2rem !important;
                padding-left: 0.8rem !important;
                padding-right: 0.8rem !important;
            }

            /* 2. タイトルの文字サイズをスマホ向けに調整 */
            h1 {
                font-size: 1.5rem !important;
            }
            h2, h3 {
                font-size: 1.15rem !important;
            }

            /* 3. タブをスマホの横幅に収まりやすくする */
            .stTabs [data-baseweb="tab-list"] {
                gap: 4px !important;
            }
            .stTabs [data-baseweb="tab"] {
                padding: 6px 8px !important;
                font-size: 0.78rem !important;
            }

            /* 4. 地図の高さを抑えて下のリストへスクロールしやすくする */
            iframe[title="streamlit_folium.st_folium"] {
                height: 320px !important;
            }

            /* 5. ポイ活の4指標（st.metric）を縦4段ではなく「2×2」に並べる */
            div[data-testid="stVerticalBlockBorderWrapper"] div[data-testid="stHorizontalBlock"]:has(div[data-testid="stMetric"]) {
                display: grid !important;
                grid-template-columns: repeat(2, 1fr) !important;
                gap: 0.5rem !important;
            }

            /* 6. スマホで指で押しやすいボタンサイズにする */
            .stButton > button {
                min-height: 2.6rem !important;
                font-size: 0.9rem !important;
            }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

# st.set_page_config(...) のすぐ下で呼び出す
apply_responsive_css()

def clean_note_text(note):
    """過去に保存された【自動判定:...】やページタイトル抜粋をきれいな表示に整形する"""
    if not note:
        return "なし"
    # 【自動判定:〇〇】や【AI自動判定】のプレフィックスを除去
    cleaned = re.sub(r"^【(自動判定|AI自動判定)[^】]*】\s*", "", note)
    # 「 / ページタイトル...」以降のスクレイピング生テキストを除去
    if " / " in cleaned:
        cleaned = cleaned.split(" / ")[0].strip()
    return cleaned or "なし"
# ---------------------------------------------------------
# 距離・ジオコーディング・DBユーティリティ（init_db.py 準拠）
# ---------------------------------------------------------
def calculate_distance_m(lat1, lon1, lat2, lon2):
    """2つの緯度・経度から距離（メートル）を算出する """
    r = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return r * c


def geocode_address(address_str):
    """国土地理院 ジオコーディングAPIを利用して住所文字列から緯度・経度と正式名称を取得"""
    try:
        url = "https://msearch.gsi.go.jp/address-search/AddressSearch"
        res = requests.get(
            url,
            params={"q": address_str},
            headers={"User-Agent": "PetDisasterWebApp/1.0"},
            timeout=5,
        ).json()
        if res and len(res) > 0:
            lon, lat = res[0]["geometry"]["coordinates"]
            title = res[0].get("properties", {}).get("title", address_str)
            return float(lat), float(lon), title
    except Exception as e:
        st.warning(f"住所検索通信エラー: {e}")
    return None

class TursoCursorWrapper:
    def __init__(self, client):
        self.client = client
        self._rows = []
        self.lastrowid = None
        self.description = None

    def execute(self, sql, params=()):
        res = self.client.execute(sql, list(params))
        self._rows = [tuple(row) for row in res.rows]
        self.lastrowid = getattr(res, "last_insert_rowid", None)
        cols = getattr(res, "columns", None)
        if cols:
            self.description = [(col, None, None, None, None, None, None) for col in cols]
        else:
            self.description = None
        return self

    def executemany(self, sql, seq_of_params):
        for params in seq_of_params:
            self.client.execute(sql, list(params))
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchmany(self, size=None):
        if size is None:
            return self.fetchall()
        res = self._rows[:size]
        self._rows = self._rows[size:]
        return res

    def fetchall(self):
        res = self._rows
        self._rows = []
        return res

    def close(self):
        pass


class TursoConnWrapper:
    def __init__(self, client):
        self.client = client

    def cursor(self):
        return TursoCursorWrapper(self.client)

    def execute(self, sql, params=()):
        return self.cursor().execute(sql, params)

    def commit(self):
        pass

    def close(self):
        self.client.close()


def get_db_connection():
    """Turso（クラウドDB）へHTTP接続する。Secrets未設定時はローカルSQLiteを使用"""
    url = st.secrets.get("TURSO_DATABASE_URL")
    token = st.secrets.get("TURSO_AUTH_TOKEN")
    if url and token:
        http_url = url.replace("libsql://", "https://")
        client = libsql_client.create_client_sync(url=http_url, auth_token=token)
        return TursoConnWrapper(client)  # ← ここでラッパーに包んで返すのがポイント
    return sqlite3.connect(DB_PATH, check_same_thread=False)

@st.cache_resource
def ensure_database_ready():
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS shelters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            common_id TEXT,
            municipality TEXT,
            name TEXT,
            address TEXT,
            lat REAL,
            lon REAL,
            shelter_type TEXT,
            disasters TEXT,
            pet_ok TEXT DEFAULT 'unknown',
            indoor_companion TEXT DEFAULT 'unknown',
            note TEXT,
            checked_at TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            app_data_json TEXT NOT NULL,
            created_at TEXT
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_lat_lon ON shelters (lat, lon)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_municipality ON shelters (municipality)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_pet_ok ON shelters (pet_ok)")
    conn.commit()
    if hasattr(conn, "sync"):
        conn.sync()

    # shelters テーブルが空で、CSVファイルがある場合は初回データを投入
    cur.execute("SELECT COUNT(*) FROM shelters")
    count = cur.fetchone()[0]
    conn.close()

    if count == 0 and (os.path.exists("mergeFromCity_1.csv") or os.path.exists("mergeFromCity_2.csv")):
        try:
            import init_db
            init_db.build_database(fresh=False)
        except Exception as e:
            print(f"⚠️ 自動DB構築エラー: {e}")

    return True


def get_db_stats():
    """shelters.db の総件数と調査済み件数を取得"""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*), SUM(CASE WHEN pet_ok != 'unknown' THEN 1 ELSE 0 END) FROM shelters")
        total, known = cur.fetchone()
        conn.close()
        return int(total or 0), int(known or 0)
    except Exception:
        return 0, 0


def search_nearby_shelters_db(lat, lon, radius_km=1.5, filter_mode="すべて表示", type_filter="すべて"):
    """shelters.db から指定座標の半径内にある避難所を検索して DataFrame で返す"""
    lat_delta = radius_km / 111.0
    cos_lat = max(abs(math.cos(math.radians(lat))), 0.01)
    lon_delta = radius_km / (111.0 * cos_lat)

    conn = get_db_connection()
    query = """
        SELECT
            id, common_id, municipality, name, address, lat, lon,
            COALESCE(shelter_type, '') AS shelter_type,
            COALESCE(disasters, '') AS disasters,
            COALESCE(pet_ok, 'unknown') AS pet_ok,
            COALESCE(indoor_companion, 'unknown') AS indoor_companion,
            COALESCE(note, '') AS note
        FROM shelters
        WHERE lat BETWEEN ? AND ?
          AND lon BETWEEN ? AND ?
    """
    df = pd.read_sql_query(
        query,
        conn,
        params=(lat - lat_delta, lat + lat_delta, lon - lon_delta, lon + lon_delta),
    )
    conn.close()

    if df.empty:
        return df

    df["distance_m"] = df.apply(
        lambda r: int(round(calculate_distance_m(lat, lon, float(r["lat"]), float(r["lon"])))),
        axis=1,
    )
    df["distance_km"] = (df["distance_m"] / 1000.0).round(2)
    df = df[df["distance_km"] <= radius_km]

    if filter_mode == "ペット受入可のみ（未確認を除く）":
        df = df[df["pet_ok"] == "yes"]
    elif filter_mode == "屋内同伴可のみ":
        df = df[df["indoor_companion"] == "yes"]
    elif filter_mode == "ペット不可を除外（未確認は表示）":
        df = df[df["pet_ok"] != "no"]

    if type_filter == "指定避難所を含む（避難生活可）":
        df = df[df["shelter_type"].str.contains("指定避難所", na=False)]
    elif type_filter == "指定緊急避難場所のみ":
        df = df[df["shelter_type"] == "指定緊急避難場所"]

    return df.sort_values("distance_m").reset_index(drop=True)


def update_shelter_pet_info(shelter_id, pet_ok, indoor_companion, note):
    """shelters.db のペット受入情報を更新する"""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE shelters
        SET pet_ok = ?, indoor_companion = ?, note = ?, checked_at = ?
        WHERE id = ?
        """,
        (pet_ok, indoor_companion, note, datetime.datetime.now().isoformat(), int(shelter_id)),
    )
    conn.commit()
    if hasattr(conn, "sync"):
        conn.sync()
    conn.close()


# ---------------------------------------------------------
# Web検索によるペット可否の自動判定エンジン
# ---------------------------------------------------------
def analyze_snippets_rule_based(snippets, source_label):
    """検索結果のスニペットからルールベースでペット受入・屋内同伴可否を判定（余計なページタイトルや啓発文を除外）"""
    combined = "\n".join(snippets)

    if any(w in combined for w in ["ペットの受け入れ不可", "ペット受入不可", "ペット不可", "動物の受け入れは行っていません", "同伴・同行不可"]):
        return "no", "no", f"【自動判定:{source_label}】ペット受入不可の記載あり / {snippets[0][:80]}..."

    if any(w in combined for w in ["屋内同伴", "同室避難", "室内同伴", "専用室で同伴", "ペット同伴避難所"]):
        return "yes", "yes", f"【自動判定:{source_label}】屋内同伴可の可能性あり / {snippets[0][:80]}..."

    if any(w in combined for w in ["同行避難", "ペットと同行", "ペットスペース", "屋外の指定場所", "ケージに入れ", "飼い主と別の場所"]):
        return "yes", "no", f"【自動判定:{source_label}】同行避難可（屋外/別室ケージ等） / {snippets[0][:80]}..."

    return "unknown", "unknown", ""


def analyze_with_gemini(api_key, municipality, name, snippets):
    """Gemini APIを利用して文脈から高精度に判定する（避難所の受入条件のみ抽出）"""
    try:
        client = genai.Client(api_key=api_key)
        prompt = f"""
以下のWeb検索結果から、避難所「{municipality} {name}」のペット受け入れ可否と具体的な避難条件のみを抽出し、JSONで返してください。
※防災の心構え・一般論・ホームページのタイトルなどは絶対に書かないでください。
※受入可否が判断できない場合は "unknown" にしてください。

検索結果:
{chr(10).join(snippets)}

出力フォーマット(JSON):
{{"pet_ok": "yes" | "no" | "unknown", "indoor_companion": "yes" | "no" | "unknown", "note": "条件の要約（50文字以内）"}}
"""
        res = client.models.generate_content(model="gemini-3.5-flash", contents=prompt)
        text = res.text.strip().removeprefix("```json").removesuffix("```").strip()
        data = json.loads(text)
        return (
            data.get("pet_ok", "unknown"),
            data.get("indoor_companion", "unknown"),
            f"【AI自動判定】{data.get('note', '')}" if data.get("pet_ok") != "unknown" else "",
        )
    except Exception:
        return analyze_snippets_rule_based(snippets, "Web検索")


def auto_judge_shelter(municipality, name, gemini_api_key=""):
    """Web検索を実行して避難所のペット可否を自動判定する"""
    if DDGS is None:
        return "unknown", "unknown", ""

    ddgs = DDGS()

    query_facility = f"{municipality} {name} ペット 避難"
    try:
        res_facility = ddgs.text(query_facility, max_results=4)
    except Exception:
        res_facility = []

    snippets_facility = [f"{r.get('title', '')}: {r.get('body', '')}" for r in res_facility if r.get("body")]
    if snippets_facility:
        if gemini_api_key:
            pet_ok, indoor_ok, note = analyze_with_gemini(gemini_api_key, municipality, name, snippets_facility)
        else:
            pet_ok, indoor_ok, note = analyze_snippets_rule_based(snippets_facility, "施設検索")
        if pet_ok != "unknown":
            return pet_ok, indoor_ok, note

    if municipality:
        query_muni = f"{municipality} 指定避難所 ペット 同行避難 同伴"
        try:
            res_muni = ddgs.text(query_muni, max_results=4)
        except Exception:
            res_muni = []

        snippets_muni = [f"{r.get('title', '')}: {r.get('body', '')}" for r in res_muni if r.get("body")]
        if snippets_muni:
            if gemini_api_key:
                pet_ok, indoor_ok, note = analyze_with_gemini(gemini_api_key, municipality, "指定避難所全般", snippets_muni)
            else:
                pet_ok, indoor_ok, note = analyze_snippets_rule_based(snippets_muni, "自治体方針")
            if pet_ok != "unknown":
                return pet_ok, indoor_ok, note

    return "unknown", "unknown", ""


# ---------------------------------------------------------
# pet_data.json の読み込み・保存（既存データと完全互換）
# ---------------------------------------------------------
def get_default_app_data():
    return {
        "pet_data": {
            "is_registered": False,
            "image": "",
            "type": "",
            "breed": "",
            "name": "",
            "age": "",
            "weight": "0",
            "microchip": "",
            "hospital": "",
            "illness": "",
            "personality": "",
            "custom_guide": "",
        },
        "user_stats": {
            "points": 0,
            "streak": 0,
            "quiz_streak": 0,
            "login_streak": 0,
            "last_login_date": "",
            "last_login_bonus_date": "",  
            "last_quiz_date": "",
            "last_checkin_date": "",
            "title": "見習い防災飼い主",
            "selected_title": "",         
            "unlocked_titles": [],
            "visited_shelters": [],
            "shelter_visit_counts": {},  
            "shelter_notes": {},
            "route_pins": [],         
            "daily_quiz": {},
        },
        "stock_data": {
            "md_text": "",
            "checked_items": [],
        },
        "saved_locations": {
            "loc1": {
                "name": "自宅",
                "address": "兵庫県神戸市中央区相生町",
                "lat": 34.6901,
                "lon": 135.1955,
                "shelters": [],
            },
            "loc2": {
                "name": "避難候補地 / 職場",
                "address": "兵庫県神戸市兵庫区",
                "lat": 34.6750,
                "lon": 135.1660,
                "shelters": [],
            },
        },
    }


def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()

def register_user(username: str, password: str) -> tuple[bool, str]:
    """新規ユーザー登録（初期データとしてデフォルト構成をDBに保存）"""
    if not username.strip() or not password:
        return False, "ユーザー名とパスワードを入力してください。"
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        default_json = json.dumps(get_default_app_data(), ensure_ascii=False)
        cur.execute(
            "INSERT INTO users (username, password_hash, app_data_json, created_at) VALUES (?, ?, ?, ?)",
            (username.strip(), hash_password(password), default_json, datetime.datetime.now().isoformat()),
        )
        conn.commit()
        if hasattr(conn, "sync"):
            conn.sync()
        return True, "登録が完了しました！ログインしてください。"
    except Exception as e:
        if "UNIQUE" in str(e).upper() or "IntegrityError" in str(type(e)):
            return False, "そのユーザー名はすでに使われています。"
        return False, f"登録エラー: {e}"
    finally:
        conn.close()

def authenticate_user(username: str, password: str):
    """ログイン認証。成功時は user_id を返す"""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT user_id FROM users WHERE username = ? AND password_hash = ?",
        (username.strip(), hash_password(password)),
    )
    row = cur.fetchone()
    conn.close()
    return row[0] if row else None

def load_app_data(user_id: int):
    """指定ユーザーのデータをSQLiteから読み込む"""
    data = get_default_app_data()
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT app_data_json FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    conn.close()

    if row and row[0]:
        try:
            loaded = json.loads(row[0])
            for key in ("pet_data", "user_stats", "stock_data", "saved_locations"):
                if key in loaded and isinstance(loaded[key], dict):
                    data[key].update(loaded[key])
        except Exception as e:
            st.error(f"データ読み込みエラー: {e}")
    return data

def save_app_data(data):
    """ログイン中ユーザーのデータをSQLiteに保存する"""
    user_id = st.session_state.get("user_id")
    if not user_id:
        return
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE users SET app_data_json = ? WHERE user_id = ?",
        (json.dumps(data, ensure_ascii=False), user_id),
    )
    conn.commit()
    if hasattr(conn, "sync"):
        conn.sync()
    conn.close()


def render_pet_image(image_source, width=200):
    """ローカルファイルパス / data:URI / URL のいずれでも安全にペット画像を表示"""
    if not image_source:
        st.info("📷 ペット写真は未登録です")
        return
    if image_source.startswith("data:image") or image_source.startswith("http"):
        st.image(image_source, width=width)
    elif os.path.exists(image_source):
        st.image(image_source, width=width)
    else:
        st.caption("📷 画像ファイルが見つかりません（編集から再アップロード可能）")

def update_login_streak(user_stats, app_data):
    """アプリ起動時の連続ログイン日数を更新し、連続ログインボーナスを自動付与する"""
    today = datetime.date.today()
    today_str = today.isoformat()
    last_login = user_stats.get("last_login_date", "")

    if last_login != today_str:
        if last_login:
            try:
                last_date = datetime.date.fromisoformat(last_login)
                if (today - last_date).days == 1:
                    user_stats["login_streak"] = user_stats.get("login_streak", 0) + 1
                else:
                    user_stats["login_streak"] = 1
            except ValueError:
                user_stats["login_streak"] = 1
        else:
            user_stats["login_streak"] = 1

        user_stats["last_login_date"] = today_str

    # 連続ログインボーナス（1日1回：基本5pt + 連続日数×2pt、最大+25pt）
    if user_stats.get("last_login_bonus_date") != today_str:
        streak_days = user_stats.get("login_streak", 1)
        bonus_pts = min(5 + (streak_days - 1) * 2, 25)
        user_stats["points"] = user_stats.get("points", 0) + bonus_pts
        user_stats["last_login_bonus_date"] = today_str
        st.session_state["login_bonus_toast"] = f"🎁 ログインボーナス！ **{streak_days}日連続ログイン** で **+{bonus_pts}pt** 獲得！"

    save_app_data(app_data)


def render_gps_locator():
    """streamlit_js_eval.get_geolocation() を使って貼り付け不要で現在地を完全自動取得する"""
    if "gps_fetching" not in st.session_state:
        st.session_state["gps_fetching"] = False

    col_btn, col_msg = st.columns([1.3, 2.7])
    with col_btn:
        if st.button("📡 現在地(GPS)を取得・更新する", type="primary", use_container_width=True):
            st.session_state["gps_fetching"] = True
            st.rerun()

    with col_msg:
        if st.session_state.get("gps_fetching"):
            st.info("📡 ブラウザから現在地を取得中です...（位置情報の許可ダイアログが出たら「許可」を押してください）")
        elif "gps_lat" in st.session_state and "gps_lon" in st.session_state:
            updated_time = st.session_state.get("gps_updated_at", "")
            st.success(
                f"📍 現在地取得済み: 緯度 `{st.session_state['gps_lat']:.6f}`, "
                f"経度 `{st.session_state['gps_lon']:.6f}`（{updated_time} 更新）"
            )
        else:
            st.caption("ボタンを押すと現在地を自動取得し、近くの避難所までの距離を計算します。")

    # 取得フラグがONの間だけ get_geolocation() を実行して値を受け取る
    if st.session_state.get("gps_fetching"):
        loc = get_geolocation(component_key="auto_gps_eval")
        if loc and isinstance(loc, dict) and "coords" in loc:
            coords = loc["coords"]
            st.session_state["gps_lat"] = float(coords["latitude"])
            st.session_state["gps_lon"] = float(coords["longitude"])
            st.session_state["gps_updated_at"] = datetime.datetime.now().strftime("%H:%M:%S")
            st.session_state["gps_fetching"] = False
            st.rerun()
        elif loc and isinstance(loc, dict) and "error" in loc:
            st.session_state["gps_fetching"] = False
            err_msg = loc["error"].get("message", "位置情報の取得が拒否されたかタイムアウトしました。")
            st.error(f"❌ 位置情報の取得に失敗しました: {err_msg}")


def evaluate_titles(user_stats):
    """ポイント・連続ログイン・連続正解・訪問避難所数からメイン称号と獲得称号一覧を判定"""
    pts = user_stats.get("points", 0)
    login_st = user_stats.get("login_streak", 0)
    quiz_st = user_stats.get("quiz_streak", user_stats.get("streak", 0))
    visited_cnt = len(user_stats.get("visited_shelters", []))

    # 1. ポイントによるメインランク称号
    point_ranks = [
        (0, "見習い防災飼い主"),
        (50, "駆け出し避難マスター"),
        (150, "ベテラン防災パートナー"),
        (300, "守護神ペットリーダー"),
        (500, "伝説のペット防災マイスター"),
    ]
    main_title = "見習い防災飼い主"
    for req_pts, t_name in point_ranks:
        if pts >= req_pts:
            main_title = t_name

    # 2. 多様な行動条件で獲得できる実績称号カタログ
    badge_catalog = [
        # (称号名, 達成条件の説明, 達成フラグ)
        ("🌱 防災の第一歩", "累計 10pt 以上獲得", pts >= 10),
        ("💎 ポイント長者", "累計 300pt 以上獲得", pts >= 300),
        ("📅 3日坊主卒業", "3日連続ログイン達成", login_st >= 3),
        ("🔥 習慣化の達人", "7日連続ログイン達成", login_st >= 7),
        ("👑 防災の鉄人", "30日連続ログイン達成", login_st >= 30),
        ("💡 閃き飼い主", "クイズ 3問連続正解", quiz_st >= 3),
        ("🎓 防災博士", "クイズ 5問連続正解", quiz_st >= 5),
        ("🧠 知識の守護者", "クイズ 10問連続正解", quiz_st >= 10),
        ("👟 避難ルート開拓者", "避難所を 3ヶ所 訪問確認", visited_cnt >= 3),
        ("🗺️ 地域の防災ナビゲーター", "避難所を 5ヶ所 訪問確認", visited_cnt >= 5),
        ("🏅 街の安全マスター", "避難所を 10ヶ所 訪問確認", visited_cnt >= 10),
    ]

    # 一度獲得した称号は永続保持する
    unlocked = set(user_stats.get("unlocked_titles", []))
    for title_name, _, achieved in badge_catalog:
        if achieved:
            unlocked.add(title_name)

    user_stats["title"] = main_title
    user_stats["unlocked_titles"] = list(unlocked)
    return main_title, badge_catalog, unlocked


def get_or_generate_daily_quiz(pet_data, user_stats, app_data, api_key):
    """ペット手帳の内容をもとに本日の4択クイズをAI生成（同日はキャッシュを返す）"""
    today_str = datetime.date.today().isoformat()
    cached = user_stats.get("daily_quiz", {})

    # 本日すでに生成済みの問題があれば再利用
    if cached.get("date") == today_str and cached.get("question"):
        return cached

    fallback_quizzes = [
        {
            "question": "同行避難の際、ペットフードや水は最低何日分用意するのが推奨されている？",
            "options": ["1日分", "3日分", "5〜7日分", "2週間分"],
            "answer": 2,
            "explanation": "支援物資が届くまで時間がかかるため、最低5日分〜7日分を用意するのが望ましいとされています。",
            "is_ai": False,
        },
        {
            "question": "避難所へ連れて行く際、猫の安全な移動方法として最も適しているのは？",
            "options": ["抱っこひも", "洗濯ネットに入れた上でキャリーバッグ", "首輪とリードのみ", "ダンボール箱"],
            "answer": 1,
            "explanation": "パニック時の逃亡を防ぐため、洗濯ネットに入れてからキャリーに入れると安全に運べます。",
            "is_ai": False,
        },
    ]

    # ペット手帳未登録またはAPIキーなしの場合はフォールバック
    if not pet_data.get("is_registered") or not api_key:
        q = fallback_quizzes[datetime.date.today().toordinal() % len(fallback_quizzes)].copy()
        q["date"] = today_str
        return q

    try:
        client = genai.Client(api_key=api_key)
        prompt = f"""
あなたはペット防災の専門家です。以下の「ペット手帳」に登録されたペットの特性・持病・体重・性格に合わせた、実践的なペット防災4択クイズを1問作成してください。

【ペット手帳データ】
- 名前: {pet_data.get('name', '不明')}
- 種類: {pet_data.get('type', '不明')}
- 品種: {pet_data.get('breed', '不明')}
- 年齢: {pet_data.get('age', '不明')}歳
- 体重: {pet_data.get('weight', '不明')}kg
- 既往歴・持病: {pet_data.get('illness', 'なし')}
- 性格・特徴: {pet_data.get('personality', 'なし')}

【作成ルール】
1. 問題文にはペットの名前（例：「{pet_data.get('name')}ちゃん」など）や特徴を自然に盛り込んでください。
2. 体重に応じた水・フードの必要量、性格（臆病・活発など）に応じた避難時の注意点、種類・品種特有の健康リスクなどから出題してください。
3. 選択肢は必ず4つにし、正解のインデックス（0〜3）を明記してください。
4. 出力は以下のJSONフォーマットのみとし、余計な文章は一切含めないでください。

{{
  "question": "問題文",
  "options": ["選択肢A", "選択肢B", "選択肢C", "選択肢D"],
  "answer": 0,
  "explanation": "解説文（100文字以内）"
}}
"""
        res = client.models.generate_content(model="gemini-3.5-flash", contents=prompt)
        raw_text = res.text.strip().removeprefix("```json").removesuffix("```").strip()
        quiz_obj = json.loads(raw_text)

        if (
            isinstance(quiz_obj.get("options"), list)
            and len(quiz_obj["options"]) == 4
            and isinstance(quiz_obj.get("answer"), int)
            and 0 <= quiz_obj["answer"] <= 3
        ):
            quiz_obj["date"] = today_str
            quiz_obj["is_ai"] = True
            user_stats["daily_quiz"] = quiz_obj
            save_app_data(app_data)
            return quiz_obj
    except Exception:
        pass

    q = fallback_quizzes[datetime.date.today().toordinal() % len(fallback_quizzes)].copy()
    q["date"] = today_str
    return q
# ---------------------------------------------------------
# 初期化とセッションステート構築
# ---------------------------------------------------------
ensure_database_ready()

if "user_id" not in st.session_state:
    st.title("🐾 ペット防災Web - ログイン")
    st.caption("端末をまたいでペット手帳や備蓄リスト・ポイントを同期するにはログインしてください。")

    tab_login, tab_signup = st.tabs(["🔑 ログイン", "📝 新規ユーザー登録"])

    with tab_login:
        with st.form("login_form"):
            l_user = st.text_input("ユーザー名")
            l_pass = st.text_input("パスワード", type="password")
            if st.form_submit_button("ログイン", type="primary", use_container_width=True):
                uid = authenticate_user(l_user, l_pass)
                if uid:
                    st.session_state["user_id"] = uid
                    st.session_state["username"] = l_user.strip()
                    st.rerun()
                else:
                    st.error("ユーザー名またはパスワードが正しくありません。")

    with tab_signup:
        with st.form("signup_form"):
            s_user = st.text_input("希望するユーザー名")
            s_pass = st.text_input("パスワード", type="password")
            s_pass2 = st.text_input("パスワード（確認）", type="password")
            if st.form_submit_button("新規登録する", type="primary", use_container_width=True):
                if s_pass != s_pass2:
                    st.error("パスワードが一致しません。")
                else:
                    ok, msg = register_user(s_user, s_pass)
                    if ok:
                        st.success(msg)
                    else:
                        st.error(msg)

    st.stop()  # ログイン完了までメイン画面を描画しない

if "app_data" not in st.session_state:
    st.session_state.app_data = load_app_data(st.session_state["user_id"])

if "app_data" not in st.session_state:
    st.session_state.app_data = load_app_data()

app_data = st.session_state.app_data
pet_data = app_data["pet_data"]
user_stats = app_data["user_stats"]
stock_data = app_data["stock_data"]
saved_locations = app_data["saved_locations"]

if "lat" not in st.session_state:
    loc1 = saved_locations.get("loc1", {})
    st.session_state.lat = float(loc1.get("lat", 34.6901))
    st.session_state.lon = float(loc1.get("lon", 135.1955))
    st.session_state.loc_label = f"{loc1.get('name', '自宅')}（{loc1.get('address', '')}）"

if "offline_mode_shelters" not in st.session_state:
    st.session_state.offline_mode_shelters = None

if "edit_pet_mode" not in st.session_state:
    st.session_state.edit_pet_mode = not pet_data.get("is_registered", False)

gemini_api_key = DEFAULT_GEMINI_API_KEY
total_db, known_db = get_db_stats()


# ---------------------------------------------------------
# メイン画面：ヘッダー＆5機能統合タブ（サイドバーなし）
# ---------------------------------------------------------
head_col1, head_col2 = st.columns([4, 1])
with head_col1:
    st.title("🐾 ペット防災Web")
with head_col2:
    st.caption(f"👤 {st.session_state.get('username')} さん")
    if st.button("ログアウト", use_container_width=True):
        for k in ["user_id", "username", "app_data", "lat", "lon", "loc_label", "edit_pet_mode"]:
            st.session_state.pop(k, None)
        st.rerun()

tab_map, tab_notebook, tab_stock, tab_guide, tab_walk = st.tabs(
    [
        "🗺️ 避難所マップ",
        "📑 ペット手帳",
        "🎒 AI備蓄リスト",
        "📚 防災ガイド",
        "🎁 ポイ活＆避難散歩",
    ]
)


# =========================================================
# タブ1：全国ペット対応 避難所検索マップ（住所・事前登録拠点設定を統合）
# =========================================================
with tab_map:
    st.subheader("🐾 全国対応ペット 避難所検索マップ")
    st.caption(
        f"基準地点: **{st.session_state.loc_label}** "
        f"（緯度: `{st.session_state.lat:.5f}`, 経度: `{st.session_state.lon:.5f}`） ｜ "
        f"🗄️ DB登録: **{total_db:,}** 件 / 判定済: **{known_db:,}** 件"
    )

    # 避難所案内画面内に移動した「現在地・事前登録拠点・住所設定」
    with st.expander("📍 現在地・事前登録拠点の設定 / 住所変更", expanded=False):
        loc_col1, loc_col2 = st.columns([1, 1.3])

        with loc_col1:
            st.markdown("#### 🔍 現在地・住所から基準地点を設定")
            use_gps = st.checkbox("📱 ブラウザ/スマホのGPSを使う")
            if use_gps:
                if get_geolocation is not None:
                    loc = get_geolocation()
                    if loc and "coords" in loc:
                        st.session_state.lat = float(loc["coords"]["latitude"])
                        st.session_state.lon = float(loc["coords"]["longitude"])
                        st.session_state.loc_label = "GPS現在地"
                        st.session_state.offline_mode_shelters = None
                        st.success(f"GPS取得成功 ({st.session_state.lat:.4f}, {st.session_state.lon:.4f})")
                else:
                    st.caption("※GPS連携モジュール未導入のため住所検索をご利用ください")

            address_input = st.text_input("住所・駅名で検索", placeholder="例: 神戸市中央区三宮町 / 渋谷駅")
            if st.button("🔍 住所から位置を設定", use_container_width=True) and address_input.strip():
                geo_res = geocode_address(address_input.strip())
                if geo_res:
                    st.session_state.lat, st.session_state.lon, st.session_state.loc_label = geo_res
                    st.session_state.offline_mode_shelters = None
                    st.success(f"設定完了: {st.session_state.loc_label}")
                    st.rerun()
                else:
                    st.error("該当する場所が見つかりませんでした。")

        with loc_col2:
            st.markdown("#### 🏠 事前登録拠点")
            q_cols = st.columns(2)
            for idx_loc, (loc_key, icon_emoji) in enumerate([("loc1", "🏠"), ("loc2", "🏢")]):
                loc = saved_locations[loc_key]
                with q_cols[idx_loc]:
                    with st.container(border=True):
                        st.markdown(f"**{icon_emoji} {loc['name']}**")
                        st.caption(f"{loc.get('address', '未設定')}（保存済: {len(loc.get('shelters', []))}件）")
                        if st.button("検索＆保存", key=f"map_db_{loc_key}", use_container_width=True):
                            st.session_state.lat = float(loc["lat"])
                            st.session_state.lon = float(loc["lon"])
                            st.session_state.loc_label = f"{loc['name']}（{loc.get('address', '')}）"
                            st.session_state.offline_mode_shelters = None
                            df_cache = search_nearby_shelters_db(st.session_state.lat, st.session_state.lon, radius_km=1.5)
                            loc["shelters"] = df_cache.to_dict(orient="records")
                            save_app_data(app_data)
                            st.rerun()
                        if st.button("保存済表示", key=f"map_cache_{loc_key}", use_container_width=True):
                            st.session_state.lat = float(loc["lat"])
                            st.session_state.lon = float(loc["lon"])
                            st.session_state.loc_label = f"{loc['name']}（保存済キャッシュ）"
                            cached_list = loc.get("shelters", [])
                            if cached_list:
                                st.session_state.offline_mode_shelters = pd.DataFrame(cached_list)
                            else:
                                st.session_state.offline_mode_shelters = None
                            st.rerun()

        st.divider()
        st.markdown("#### ⚙️ 事前登録拠点の住所変更")
        e_col1, e_col2, e_col3, e_col4 = st.columns([1, 1, 1.8, 1.2])
        with e_col1:
            edit_loc_key = st.selectbox(
                "編集する拠点",
                ["loc1", "loc2"],
                format_func=lambda k: f"{saved_locations[k]['name']} ({k})",
            )
        target_loc = saved_locations[edit_loc_key]
        with e_col2:
            new_loc_name = st.text_input("拠点名", value=target_loc["name"], key="edit_loc_name")
        with e_col3:
            new_loc_addr = st.text_input("住所", value=target_loc.get("address", ""), key="edit_loc_addr")
        with e_col4:
            st.write("")
            st.write("")
            if st.button("住所を保存して更新", use_container_width=True, type="primary"):
                geo = geocode_address(new_loc_addr)
                if geo:
                    target_loc["name"] = new_loc_name
                    target_loc["address"] = new_loc_addr
                    target_loc["lat"], target_loc["lon"], _ = geo
                    df_init = search_nearby_shelters_db(target_loc["lat"], target_loc["lon"], radius_km=1.5)
                    target_loc["shelters"] = df_init.to_dict(orient="records")
                    save_app_data(app_data)
                    st.success(f"更新完了！周辺避難所 {len(target_loc['shelters'])} 件を自動保存しました。")
                    st.rerun()
                else:
                    st.error("住所から座標を取得できませんでした。")

    with st.container(border=True):
        f_col1, f_col2, f_col3 = st.columns([1, 1.4, 1])
        with f_col1:
            radius_km = st.slider("検索半径 (km)", min_value=0.5, max_value=10.0, value=1.5, step=0.5)
        with f_col2:
            filter_mode = st.selectbox(
                "ペット受入条件",
                [
                    "すべて表示",
                    "ペット不可を除外（未確認は表示）",
                    "ペット受入可のみ（未確認を除く）",
                    "屋内同伴可のみ",
                ],
            )
        with f_col3:
            type_filter = st.selectbox(
                "施設区分（国土地理院CSV統合）",
                [
                    "すべて",
                    "指定避難所を含む（避難生活可）",
                    "指定緊急避難場所のみ",
                ],
            )

    if st.session_state.offline_mode_shelters is not None:
        results = st.session_state.offline_mode_shelters.copy()
        st.info("📦 事前保存済みの避難所データを表示しています。")
    else:
        results = search_nearby_shelters_db(
            st.session_state.lat,
            st.session_state.lon,
            radius_km=radius_km,
            filter_mode=filter_mode,
            type_filter=type_filter,
        )

    # 未登録一括自動判定バー
    unknown_df = (
        results[(results["pet_ok"] == "unknown") & (results["id"].notna())]
        if (not results.empty and "id" in results.columns)
        else pd.DataFrame()
    )
    if not unknown_df.empty:
        with st.container(border=True):
            col_info, col_btn = st.columns([2.6, 1])
            with col_info:
                st.write(
                    f"現在表示範囲に **受入情報未登録の避難所が {len(unknown_df)} 件** あります。"
                    "自動判定しますか？（最大15件ずつ処理）"
                )
            with col_btn:
                run_auto = st.button("🤖 未登録を自動判定する", type="primary", use_container_width=True)

            if run_auto:
                targets = unknown_df.head(15)
                progress = st.progress(0, text="Webから自治体の避難所情報を検索・判定中...")
                updated_count = 0

                for idx, (_, row) in enumerate(targets.iterrows()):
                    progress.progress((idx + 1) / len(targets), text=f"調査中 ({idx + 1}/{len(targets)}): {row['name']}")
                    p_ok, i_ok, note_txt = auto_judge_shelter(row["municipality"], row["name"], gemini_api_key)
                    if p_ok != "unknown":
                        update_shelter_pet_info(row["id"], p_ok, i_ok, note_txt)
                        updated_count += 1
                    time.sleep(0.8)

                progress.empty()
                st.success(
                    f"自動判定完了！ {len(targets)} 件中 **{updated_count} 件** のペット情報を登録しました。"
                )
                time.sleep(1.0)
                st.rerun()

    col_map, col_list = st.columns([1.25, 1])

    with col_map:
        m = folium.Map(location=[st.session_state.lat, st.session_state.lon], zoom_start=15)
        folium.Marker(
            [st.session_state.lat, st.session_state.lon],
            popup=f"<b>📍 基準地点</b><br>{st.session_state.loc_label}",
            tooltip="基準地点",
            icon=folium.Icon(color="blue", icon="user"),
        ).add_to(m)

        # 検索半径の円を表示
        folium.Circle(
            location=[st.session_state.lat, st.session_state.lon],
            radius=radius_km * 1000,
            color="#1976D2",
            weight=1.5,
            fill=True,
            fill_opacity=0.06,
        ).add_to(m)

        status_map = {
            ("yes", "yes"): ("green", "🟢 屋内同伴可"),
            ("yes", "no"): ("orange", "🟠 ペット可（屋外・別室等）"),
            ("yes", "unknown"): ("orange", "🟠 ペット可（屋内可否は要確認）"),
            ("no", "no"): ("red", "🔴 ペット不可"),
        }

        if not results.empty:
            for _, row in results.head(200).iterrows():
                p_ok = row.get("pet_ok", "unknown")
                i_ok = row.get("indoor_companion", "unknown")
                color, label = status_map.get((p_ok, i_ok), ("gray", "⚪ ペット受入：未登録"))
                s_type = row.get("shelter_type") or "避難施設"
                popup_html = f"""
                <div style="font-family:sans-serif; min-width:190px;">
                    <b>{row['name']}</b><br>
                    状態: {label}<br>
                    区分: {s_type}<br>
                    距離: {row['distance_km']} km<br>
                    住所: {row['address']}<br>
                    備考: {clean_note_text(row.get('note'))}
                </div>
                """
                folium.Marker(
                    [float(row["lat"]), float(row["lon"])],
                    popup=folium.Popup(popup_html, max_width=280),
                    tooltip=f"{row['name']} ({row['distance_km']}km)",
                    icon=folium.Icon(color=color, icon="home"),
                ).add_to(m)

        st_folium(m, width="100%", height=560, returned_objects=[])
        st.caption("例: 🔵 基準地点 ｜ 🟢 屋内同伴可 ｜ 🟠 ペット可(屋外/別室) ｜ 🔴 ペット不可 ｜ ⚪ 未登録")

    with col_list:
        st.markdown(f"### 検索結果: {len(results)} 件")
        if results.empty:
            st.info("条件に一致する避難所が見つかりませんでした。検索半径を広げるか条件を変更してください。")
        else:
            for idx, row in results.iterrows():
                p_ok = row.get("pet_ok", "unknown")
                i_ok = row.get("indoor_companion", "unknown")
                if i_ok == "yes":
                    badge = "🟢 屋内同伴可"
                elif p_ok == "yes":
                    badge = "🟠 ペット可（屋外/別室）"
                elif p_ok == "no":
                    badge = "🔴 ペット不可"
                else:
                    badge = "⚪ 受入情報未登録"

                with st.expander(f"#{idx + 1}  {row['distance_km']}km | {row['name']} 【{badge}】"):
                    st.write(f"**自治体:** {row.get('municipality') or '不明'}")
                    st.write(f"**住所:** {row.get('address') or '不明'}")
                    if row.get("shelter_type"):
                        st.write(f"**施設区分:** {row['shelter_type']}")
                    if row.get("disasters"):
                        st.write(f"**対応災害:** {row['disasters']}")
                    st.write(f"**詳細メモ:** {clean_note_text(row.get('note'))}")

                    col_s1, col_s2, col_s3 = st.columns(3)
                    with col_s1:
                        q_map = urllib.parse.quote(f"{row['name']} {row.get('address', '')}")
                        st.markdown(f"🗺️ [Googleマップ](https://www.google.com/maps/search/?api=1&query={q_map})")
                    with col_s2:
                        q_web = urllib.parse.quote(f"{row.get('municipality', '')} {row['name']} ペット 避難")
                        st.markdown(f"🔍 [Google検索](https://www.google.com/search?q={q_web})")
                    with col_s3:
                        if pd.notna(row.get("id")) and st.button("🤖 再自動判定", key=f"auto_{int(row['id'])}_{idx}"):
                            with st.spinner("検索・判定中..."):
                                p_res, i_res, n_res = auto_judge_shelter(
                                    row.get("municipality", ""), row["name"], gemini_api_key
                                )
                                if p_res != "unknown":
                                    update_shelter_pet_info(row["id"], p_res, i_res, n_res)
                                    st.success("判定結果を登録しました！")
                                    st.rerun()
                                else:
                                    st.warning("明確な情報が見つかりませんでした。")

                    if pd.notna(row.get("id")):
                        sid = int(row["id"])
                        with st.form(key=f"form_{sid}_{idx}"):
                            st.caption("✏️ 手動で修正・追記する場合")
                            cur_pet = p_ok if p_ok in ("unknown", "yes", "no") else "unknown"
                            cur_ind = i_ok if i_ok in ("unknown", "yes", "no") else "unknown"
                            new_pet = st.selectbox(
                                "ペット受け入れ有無",
                                ["unknown", "yes", "no"],
                                index=["unknown", "yes", "no"].index(cur_pet),
                                format_func=lambda x: {"unknown": "未登録", "yes": "受け入れ可", "no": "受け入れ不可"}[x],
                            )
                            new_indoor = st.selectbox(
                                "屋内同伴可否",
                                ["unknown", "yes", "no"],
                                index=["unknown", "yes", "no"].index(cur_ind),
                                format_func=lambda x: {
                                    "unknown": "未登録",
                                    "yes": "屋内同伴可",
                                    "no": "不可（屋外・ケージ別室）",
                                }[x],
                            )
                            cleaned_val = clean_note_text(row.get("note"))
                            new_note = st.text_input(
                                "備考（ケージ必須・専用室場所など）",
                                value="" if cleaned_val == "なし" else cleaned_val,
                            )
                            if st.form_submit_button("この内容で更新"):
                                update_shelter_pet_info(sid, new_pet, new_indoor, new_note)
                                st.success("データベースを更新しました！")
                                st.rerun()


# =========================================================
# タブ2：ペット手帳（登録・閲覧・編集）
# =========================================================
with tab_notebook:
    st.subheader("📑 ペット手帳")

    if not st.session_state.edit_pet_mode and pet_data.get("is_registered"):
        col_title, col_edit = st.columns([4, 1])
        with col_title:
            st.markdown(f"### 🐾 {pet_data.get('name')} のプロフィール")
        with col_edit:
            if st.button("✍️ 情報を編集", use_container_width=True):
                st.session_state.edit_pet_mode = True
                st.rerun()

        c_img, c_info = st.columns([1, 2])
        with c_img:
            render_pet_image(pet_data.get("image", ""), width=220)
        with c_info:
            with st.container(border=True):
                st.write(f"**名前:** {pet_data.get('name') or '未設定'}")
                st.write(f"**種類 / 品種:** {pet_data.get('type') or '未設定'} / {pet_data.get('breed') or '未設定'}")
                st.write(f"**年齢:** {pet_data.get('age') or '未設定'} 歳")
                st.write(f"**体重:** {pet_data.get('weight') or '0'} kg")
                st.write(f"**マイクロチップ番号:** {pet_data.get('microchip') or '未登録'}")
                st.write(f"**かかりつけ動物病院:** {pet_data.get('hospital') or '未登録'}")
                st.write(f"**病気・既往歴:** {pet_data.get('illness') or 'なし'}")
                st.write(f"**性格・特徴:** {pet_data.get('personality') or '記載なし'}")
    else:
        st.info("ペットの基本情報・持病・かかりつけ病院を登録しておくと、専用備蓄リストや防災カルテが作成できます。")
        with st.form("pet_notebook_form"):
            uploaded_photo = st.file_uploader("📷 ペットの写真を選択（PNG / JPG / WEBP）", type=["png", "jpg", "jpeg", "webp"])
            f_name = st.text_input("名前", value=pet_data.get("name", ""))
            col_p1, col_p2 = st.columns(2)
            with col_p1:
                f_type = st.text_input("ペットの種類（例: 犬、猫、トカゲ、インコなど）", value=pet_data.get("type", ""))
                f_age = st.text_input("年齢", value=str(pet_data.get("age", "")))
                f_microchip = st.text_input("マイクロチップ番号", value=pet_data.get("microchip", ""))
            with col_p2:
                f_breed = st.text_input("品種（例: チワワ、スコティッシュフォールドなど）", value=pet_data.get("breed", ""))
                f_weight = st.text_input("体重 (kg)", value=str(pet_data.get("weight", "0")))
                f_hospital = st.text_input("かかりつけ動物病院", value=pet_data.get("hospital", ""))

            f_illness = st.text_input("病気（既往歴・アレルギー・常備薬など）", value=pet_data.get("illness", ""))
            f_personality = st.text_area("性格・特徴", value=pet_data.get("personality", ""))

            c_save, c_cancel = st.columns(2)
            with c_save:
                submitted = st.form_submit_button("💾 保存する", type="primary", use_container_width=True)
            with c_cancel:
                cancelled = st.form_submit_button("キャンセル", use_container_width=True)

            if submitted:
                final_img = pet_data.get("image", "")
                if uploaded_photo is not None:
                    raw_bytes = uploaded_photo.getvalue()
                    mime = uploaded_photo.type or "image/png"
                    b64_str = base64.b64encode(raw_bytes).decode("utf-8")
                    final_img = f"data:{mime};base64,{b64_str}"

                pet_data["name"] = f_name
                pet_data["type"] = f_type
                pet_data["breed"] = f_breed
                pet_data["age"] = f_age
                pet_data["weight"] = f_weight if f_weight else "0"
                pet_data["microchip"] = f_microchip
                pet_data["hospital"] = f_hospital
                pet_data["illness"] = f_illness
                pet_data["personality"] = f_personality
                pet_data["image"] = final_img
                pet_data["is_registered"] = True
                save_app_data(app_data)
                st.session_state.edit_pet_mode = False
                st.success("✅ ペット手帳を保存しました！")
                st.rerun()

            if cancelled and pet_data.get("is_registered"):
                st.session_state.edit_pet_mode = False
                st.rerun()


# =========================================================
# タブ3：AIおまかせ備蓄リスト
# =========================================================
with tab_stock:
    st.subheader("🎒 おまかせ備蓄リスト")

    if not pet_data.get("is_registered"):
        st.warning("先に「📑 ペット手帳」からペットの情報を登録してください。")
    else:
        col_st1, col_st2 = st.columns([3, 1])
        with col_st1:
            st.markdown(f"**{pet_data['name']}ちゃん**（{pet_data['type']}・{pet_data['breed']}・体重{pet_data['weight']}kg）用の7日間備蓄リスト")
        with col_st2:
            regen_stock = st.button("🔄 作成 / 再生成", type="primary", use_container_width=True)

        if regen_stock or not stock_data.get("md_text"):
            if not gemini_api_key:
                st.error("APIキーが設定されていません。")
            else:
                with st.spinner(f"🤖 {pet_data['name']}ちゃん専用の7日分備蓄量と必要アイテムを計算中..."):
                    try:
                        prompt = f"""
あなたはペット専門の防災アドバイザーです。
以下のペット情報をもとに、災害時の避難生活（7日分）を生き抜くために必要な【飲料水・ご飯の具体的な量（グラムやリットル換算）】と、そのペット特有の【衛生用品・消耗品・その他備蓄】を提案してください。

【ペット情報】
名前: {pet_data['name']}
種類: {pet_data['type']}
品種: {pet_data['breed']}
年齢: {pet_data['age']}
体重: {pet_data['weight']}kg
既往歴・病気: {pet_data['illness']}
性格: {pet_data['personality']}

【出力ルール】
1. 準備すべき備蓄品のリストは、必ず `* [ ] 項目名` の形式（未チェックのタスクリスト）で出力してください。
2. 見出しには `#` や `##` を使用してください。
3. 数量や具体的な数値がある場合は、項目名の中に含めてください。
"""
                        client = genai.Client(api_key=gemini_api_key)
                        res = client.models.generate_content(model="gemini-3.5-flash", contents=prompt)
                        stock_data["md_text"] = res.text
                        stock_data["checked_items"] = []
                        save_app_data(app_data)
                        st.rerun()
                    except Exception as ex:
                        st.error(f"備蓄リストの生成に失敗しました: {ex}")

        if stock_data.get("md_text"):
            lines = stock_data["md_text"].splitlines()
            task_labels = []
            for line in lines:
                s = line.strip()
                if s.startswith(("* [ ]", "- [ ]", "* [x]", "- [x]")):
                    task_labels.append(s[5:].strip())

            checked_set = set(stock_data.get("checked_items", []))
            if task_labels:
                done_count = sum(1 for t in task_labels if t in checked_set)
                ratio = done_count / len(task_labels)
                st.progress(ratio, text=f"備蓄達成率: {done_count} / {len(task_labels)} 項目 ({int(ratio * 100)}%)")

            st.divider()
            updated_checked = list(checked_set)
            changed = False

            for idx, line in enumerate(lines):
                s = line.strip()
                if not s:
                    continue
                if s.startswith("#"):
                    st.markdown(s)
                elif s.startswith(("* [ ]", "- [ ]", "* [x]", "- [x]")):
                    label = s[5:].strip()
                    is_checked = label in checked_set
                    val = st.checkbox(label, value=is_checked, key=f"stock_chk_{idx}")
                    if val and label not in updated_checked:
                        updated_checked.append(label)
                        changed = True
                    elif not val and label in updated_checked:
                        updated_checked.remove(label)
                        changed = True
                else:
                    st.write(s)

            if changed:
                stock_data["checked_items"] = updated_checked
                save_app_data(app_data)
                st.rerun()


# =========================================================
# タブ4：ペット防災＆応急処置ガイド
# =========================================================
with tab_guide:
    st.subheader("📚 ペット防災＆応急処置ガイド")
    st.caption("ローカルファイル（pet_data.json）に保存されるため、オフライン環境でも確認できます。")

    st.markdown("### 🔒 あなたのペット専用マニュアル")
    if not pet_data.get("is_registered"):
        st.info("※「📑 ペット手帳」でペット情報を登録すると、その子専用のリスク＆応急処置カルテを生成できます。")
    else:
        col_g1, col_g2 = st.columns([3, 1])
        with col_g1:
            st.markdown(f"**🐶 {pet_data['name']}ちゃん専用 防災カルテ**")
        with col_g2:
            gen_guide = st.button("✨ 専用カルテを生成 / 更新", use_container_width=True)

        if gen_guide:
            if not gemini_api_key:
                st.error("APIキーが設定されていません。")
            else:
                with st.spinner(f"🤖 {pet_data['name']}ちゃん専用の災害時リスク・対処法を作成中..."):
                    try:
                        prompt = f"""
あなたはペット防災と獣医療の専門家です。
以下のペット情報をもとに、災害時・避難時にこのペット特有で予想されるリスクやトラブル、およびその具体的な対処法・応急処置を箇条書きで分かりやすく提案してください。

【ペット情報】
名前: {pet_data['name']}
種類: {pet_data['type']}
品種: {pet_data['breed']}
年齢: {pet_data['age']}
既往歴・病気: {pet_data['illness']}
性格: {pet_data['personality']}

【出力ルール】
・挨拶、前置き、自己紹介、補足説明、結びの言葉は一切書かないでください。
・出力の1行目から必ず見出し（##）で始めてください。
・見出し（##、###）と箇条書き（*）のみを使った純粋なMarkdownテキストだけを出力してください。
"""
                        client = genai.Client(api_key=gemini_api_key)
                        res = client.models.generate_content(model="gemini-3.5-flash", contents=prompt)
                        pet_data["custom_guide"] = res.text
                        save_app_data(app_data)
                        st.success("専用カルテを保存しました！")
                        st.rerun()
                    except Exception as ex:
                        st.error(f"カルテ生成エラー: {ex}")

        if pet_data.get("custom_guide"):
            with st.container(border=True):
                st.markdown(pet_data["custom_guide"])
        else:
            st.info(f"まだ {pet_data['name']}ちゃん専用の防災カルテが作成されていません。上のボタンを押して作成してください。")

    st.divider()
    st.markdown("### 📖 全ペット共通 応急処置＆防災ガイド")

    COMMON_GUIDE = {
        "🚨 応急処置": [
            ("出血の止め方", "清潔なガーゼやタオルで傷口を直接強く押さえます（直接圧迫止血）。包帯を巻く場合は締めつけすぎないよう注意してください。"),
            ("骨折が疑われる場合", "無理に動かさず、段ボールやタオルで体を固定してキャリーに入れます。足を引っ張ったり伸ばしたりしないでください。"),
            ("熱中症対策", "首元や脇の下、足の付け根を濡れタオルや冷えたペットボトルで冷やします。風通しの良い日陰へ移動させてください。"),
            ("誤飲・誤食", "無理に吐かせず、何をいつどれだけ食べたかをメモしてすぐに獣医師へ連絡します。"),
        ],
        "🎒 避難時の基本": [
            ("同行避難の基本", "ペットと一緒に避難場所まで移動すること（同行避難）が基本です。キャリーバッグやリードをすぐに取り出せる場所に配置しておきましょう。"),
            ("個体識別", "首輪・迷子札・マイクロチップが正しく機能しているか普段から確認しておきます。"),
        ],
    }

    for category, items in COMMON_GUIDE.items():
        with st.expander(category, expanded=(category == "🚨 応急処置")):
            for title, desc in items:
                st.markdown(f"**・{title}**")
                st.write(desc)


# =========================================================
# タブ5：防災ポイ活 ＆ 避難散歩
# =========================================================
with tab_walk:
    st.subheader("🎁 防災ポイ活 ＆ 避難散歩")
    st.caption("日々のログイン・ペット専用クイズ・避難所散歩でポイントをためて称号をコンプリートしよう！")

    # ログインボーナス通知（初回表示時）
    if st.session_state.get("login_bonus_toast"):
        st.toast(st.session_state.pop("login_bonus_toast"), icon="🎉")

    main_title, badge_catalog, unlocked_titles = evaluate_titles(user_stats)

    # 選択可能な全称号リスト（メインランク称号 ＋ 獲得済み実績バッジ）
    selectable_titles = [main_title] + [t for t in sorted(unlocked_titles) if t != main_title]
    current_equipped = user_stats.get("selected_title")
    if current_equipped not in selectable_titles:
        current_equipped = main_title
        user_stats["selected_title"] = current_equipped
    save_app_data(app_data)

    # ステータスダッシュボード（4指標 ＋ 装備中称号セレクト）
    with st.container(border=True):
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("💰 保有ポイント", f"{user_stats.get('points', 0)} pt")
        m2.metric("🔥 連続ログイン", f"{user_stats.get('login_streak', 1)} 日")
        m3.metric("🎯 連続クイズ正解", f"{user_stats.get('quiz_streak', 0)} 問")
        m4.metric("📍 訪問済み避難所", f"{len(user_stats.get('visited_shelters', []))} ヶ所")

        st.divider()
        eq_col1, eq_col2 = st.columns([2, 1])
        with eq_col1:
            st.markdown(f"**🎖️ 装備中のプロフィール称号:** `{current_equipped}`")
            st.caption(f"基本ランク: {main_title} ｜ 実績バッジ獲得数: {len(unlocked_titles)} / {len(badge_catalog)} 個")
        with eq_col2:
            chosen_title = st.selectbox(
                "セットする称号を選択",
                options=selectable_titles,
                index=selectable_titles.index(current_equipped),
                key="equip_title_select",
            )
            if chosen_title != current_equipped:
                user_stats["selected_title"] = chosen_title
                save_app_data(app_data)
                st.rerun()

    # 称号コレクション一覧
    with st.expander("🏆 獲得称号＆実績バッジ一覧を見る", expanded=False):
        b_cols = st.columns(3)
        for i, (b_name, b_cond, _) in enumerate(badge_catalog):
            is_got = b_name in unlocked_titles
            with b_cols[i % 3]:
                with st.container(border=True):
                    if is_got:
                        st.markdown(f"**{b_name}** ✅")
                        st.caption(f"達成済（{b_cond}）")
                    else:
                        st.markdown(f"🔒 **{b_name}**")
                        st.caption(f"条件: {b_cond}")

    st.divider()

    # ---------------------------------------------------------
    # ペット手帳連動・AI自動生成クイズ
    # ---------------------------------------------------------
    q_head1, q_head2 = st.columns([3, 1])
    with q_head1:
        if pet_data.get("is_registered"):
            st.markdown(f"### 🧠 {pet_data['name']}ちゃん専用 防災クイズ（正解で +10pt）")
        else:
            st.markdown("### 🧠 デイリー防災クイズ（正解で +10pt）")
    with q_head2:
        if pet_data.get("is_registered") and st.button("🔄 新しい問題を生成", use_container_width=True):
            user_stats["daily_quiz"] = {}
            save_app_data(app_data)
            st.rerun()

    if not pet_data.get("is_registered"):
        st.info("💡 「📑 ペット手帳」にペット情報を登録すると、その子の種類・体重・性格に合わせた問題がAIで自動生成されます！")

    today_str = datetime.date.today().isoformat()
    today_quiz = get_or_generate_daily_quiz(pet_data, user_stats, app_data, gemini_api_key)
    already_answered_today = user_stats.get("last_quiz_date") == today_str

    with st.container(border=True):
        if today_quiz.get("is_ai"):
            st.caption(f"✨ {pet_data.get('name')}ちゃんのペット手帳データをもとにAIが自動出題")
        st.write(f"**Q. {today_quiz['question']}**")

        selected_opt = st.radio(
            "回答を選択してください",
            today_quiz["options"],
            key=f"daily_quiz_radio_{today_quiz['question'][:15]}",
        )

        if st.button("回答を送信する", type="primary"):
            is_correct = today_quiz["options"].index(selected_opt) == today_quiz["answer"]
            if is_correct:
                new_quiz_streak = user_stats.get("quiz_streak", 0) + 1
                user_stats["quiz_streak"] = new_quiz_streak
                user_stats["streak"] = new_quiz_streak

                if not already_answered_today:
                    user_stats["points"] = user_stats.get("points", 0) + 10
                    user_stats["last_quiz_date"] = today_str
                    msg = f"⭕️ 正解！ **+10pt** 獲得！（現在 **{new_quiz_streak}問連続正解中** 🔥）"
                else:
                    msg = f"⭕️ 正解！（現在 **{new_quiz_streak}問連続正解中** 🔥 ※ポイントは1日1回まで）"

                evaluate_titles(user_stats)
                save_app_data(app_data)
                st.success(f"{msg}\n\n**解説:** {today_quiz['explanation']}")
            else:
                user_stats["quiz_streak"] = 0
                user_stats["streak"] = 0
                if not already_answered_today:
                    user_stats["last_quiz_date"] = today_str
                save_app_data(app_data)
                st.error(
                    f"❌ 不正解... 連続正解記録がリセットされました。\n\n"
                    f"**正解:** 「{today_quiz['options'][today_quiz['answer']]}」\n\n"
                    f"**解説:** {today_quiz['explanation']}"
                )

    st.divider()

   # ---------------------------------------------------------
    # 避難所お散歩ミッション（自宅デフォルト・マップピンメモ・ペット可フィルタ対応）
    # ---------------------------------------------------------
    st.markdown("### 🐾 避難所お散歩ミッション（チェックインで +50pt）")

    # 既存データ互換のためキーが存在しなければ初期化
    visit_counts = user_stats.setdefault("shelter_visit_counts", {})
    shelter_notes = user_stats.setdefault("shelter_notes", {})
    route_pins = user_stats.setdefault("route_pins", [])

    is_today_checked_in = user_stats.get("last_checkin_date") == today_str
    if is_today_checked_in:
        st.success("✅ 本日のチェックインは完了しています！（1日1回限定）")
    else:
        st.info("🚶 現在地(GPS)を取得し、ペットと行ける避難所の半径200m以内に近づくとチェックイン（訓練記録）ができます。")

    # 完全自動GPS取得UI
    render_gps_locator()

    # デフォルトは「事前登録している自宅（loc1）」。GPS取得済みの場合はGPS現在地を優先
    home_loc = saved_locations.get("loc1", {})
    home_lat = float(home_loc.get("lat", 34.6901))
    home_lon = float(home_loc.get("lon", 135.1955))
    home_name = home_loc.get("name", "自宅")

    has_gps = "gps_lat" in st.session_state and "gps_lon" in st.session_state
    if has_gps:
        search_lat = st.session_state["gps_lat"]
        search_lon = st.session_state["gps_lon"]
        origin_label = "📍 GPS現在地"
    else:
        search_lat = home_lat
        search_lon = home_lon
        origin_label = f"🏠 {home_name}（{home_loc.get('address', '')}）"
        st.caption(f"※GPS未取得のため、登録済みの **{origin_label}** を中心に表示しています。")

    # ① ペット可フィルタ ＆ 検索範囲（デフォルトを1.0km＝1000mに変更）
    wf_col1, wf_col2 = st.columns([2, 1])
    with wf_col1:
        walk_filter = st.selectbox(
            "🐾 お散歩先のペット条件フィルタ",
            [
                "ペット不可を除外（未確認は表示）",
                "ペット受入可のみ（未確認を除く）",
                "屋内同伴可のみ",
                "すべて表示",
            ],
            index=0,
            key="walk_filter_mode",
        )
    with wf_col2:
        walk_radius = st.slider(
            "表示範囲 (km)",
            min_value=0.5,
            max_value=5.0,
            value=1.0,  # ← デフォルトを1000m(1.0km)に
            step=0.5,
            key="walk_radius_km",
        )

    walk_df = search_nearby_shelters_db(
        search_lat,
        search_lon,
        radius_km=walk_radius,
        filter_mode=walk_filter,
    )

    if walk_df.empty:
        st.info("条件に一致する避難所が見つかりませんでした。フィルタを変更するか、表示範囲を広げてください。")
    else:
        shelter_rows = []
        for idx, row in walk_df.iterrows():
            dist_m = calculate_distance_m(search_lat, search_lon, float(row["lat"]), float(row["lon"]))
            shelter_rows.append((dist_m, idx, row))
        shelter_rows.sort(key=lambda x: x[0])
        top_shelters = shelter_rows[:15]

        # ② お散歩用ミニマップ
        with st.expander("🗺️ 周辺の避難所お散歩マップ", expanded=True):
            if "pin_mode" not in st.session_state:
                st.session_state["pin_mode"] = False

            pm_col1, pm_col2 = st.columns([1.4, 2.6])
            with pm_col1:
                if st.session_state["pin_mode"]:
                    if st.button("✖️ ピン追加モードを終了", type="primary", use_container_width=True):
                        st.session_state["pin_mode"] = False
                        st.session_state.pop("pending_pin", None)
                        st.rerun()
                else:
                    if st.button("📌 ピンを立てるモードにする", use_container_width=True):
                        st.session_state["pin_mode"] = True
                        st.session_state.pop("pending_pin", None)
                        st.rerun()
            with pm_col2:
                if st.session_state["pin_mode"]:
                    st.info("📌 **ピン追加モードON**：地図の好きな場所をクリックするとピンが刺せます。")
                else:
                    st.caption("通常モードです（地図の移動・避難所の確認ができます）。")

            # ★背景をシンプルな白・グレー基調(CartoDB positron)に変更してピンを見やすく！
            wm = folium.Map(
                location=[search_lat, search_lon],
                zoom_start=15,
                tiles="https://cyberjapandata.gsi.go.jp/xyz/pale/{z}/{x}/{y}.png",
                attr="国土地理院 淡色地図",
            )

            # 基準地点（自宅 または GPS現在地）マーカー
            folium.Marker(
                [search_lat, search_lon],
                popup=f"<b>{origin_label}</b>",
                tooltip=origin_label,
                icon=folium.Icon(color="blue", icon="home" if not has_gps else "user"),
            ).add_to(wm)

            # 200mチェックイン圏内の円（主張しすぎない柔らかい緑に）
            folium.Circle(
                location=[search_lat, search_lon],
                radius=200,
                color="#4CAF50",
                weight=1.5,
                dash_array="5, 5",
                fill=True,
                fill_opacity=0.06,
                tooltip="チェックイン可能範囲（200m）",
            ).add_to(wm)

            # 避難所マーカー
            for dist_m, _, row in top_shelters:
                s_name = row["name"]
                v_cnt = visit_counts.get(s_name, 0)
                p_ok = row.get("pet_ok", "unknown")
                i_ok = row.get("indoor_companion", "unknown")
                if i_ok == "yes":
                    pin_color = "green"
                elif p_ok == "yes":
                    pin_color = "orange"
                elif p_ok == "no":
                    pin_color = "red"
                else:
                    pin_color = "gray"

                popup_html = f"""
                <div style="font-family:sans-serif; min-width:170px;">
                    <b>{s_name}</b><br>
                    距離: 約 {int(dist_m)}m<br>
                    訓練回数: {v_cnt}回
                </div>
                """
                folium.Marker(
                    [float(row["lat"]), float(row["lon"])],
                    popup=folium.Popup(popup_html, max_width=240),
                    tooltip=f"{s_name} ({int(dist_m)}m / {v_cnt}回)",
                    icon=folium.Icon(color=pin_color, icon="paw", prefix="fa"),
                ).add_to(wm)

            # ★メモの種類ごとにピン色＆アイコンを分ける設定
            PIN_STYLE_MAP = {
                "⚠️ 暗い道・夜注意": ("darkblue", "moon"),
                "🚧 段差・狭い道": ("darkred", "exclamation-triangle"),
                "💧 水場・トイレ可": ("cadetblue", "tint"),
                "🐾 休憩しやすい": ("lightgreen", "leaf"),
                "📝 その他メモ": ("purple", "comment"),
            }

            for p in route_pins:
                cat = p.get("category", "📝 その他メモ")
                p_color, p_icon = PIN_STYLE_MAP.get(cat, ("purple", "info-sign"))
                p_popup = f"""
                <div style="font-family:sans-serif; min-width:160px;">
                    <b>{cat}</b><br>
                    {p.get('memo', '')}<br>
                    <small style="color:gray;">{p.get('created_at', '')}</small>
                </div>
                """
                folium.Marker(
                    [float(p["lat"]), float(p["lon"])],
                    popup=folium.Popup(p_popup, max_width=240),
                    tooltip=f"{cat}: {p.get('memo', '')[:15]}",
                    icon=folium.Icon(color=p_color, icon=p_icon, prefix="fa"),
                ).add_to(wm)

            # 仮ピン（クリック直後・保存前の赤いピン）
            if st.session_state["pin_mode"] and "pending_pin" in st.session_state:
                tmp_lat, tmp_lon = st.session_state["pending_pin"]
                folium.Marker(
                    [tmp_lat, tmp_lon],
                    tooltip="ここにメモピンを保存します",
                    icon=folium.Icon(color="red", icon="pushpin"),
                ).add_to(wm)

            # モードごとに key を分けてクリックイベントを確実に受け取る
            map_key = "walk_mini_map_pin" if st.session_state["pin_mode"] else "walk_mini_map_view"
            map_data = st_folium(
                wm,
                width="100%",
                height=380,
                returned_objects=["last_clicked"] if st.session_state["pin_mode"] else [],
                key=map_key,
            )

            # 凡例を避難所・メモピンで2行に分けてスッキリ表示
            st.caption("【避難所】🔵 自宅/現在地 ｜ 🟢 屋内同伴可 ｜ 🟠 ペット可 ｜ ⚪ 未確認")
            st.caption("【メモピン】🌙 紺: 暗い道 ｜ ▲ 赤茶: 段差・狭い道 ｜ 💧 青緑: 水場・トイレ ｜ 🍃 薄緑: 休憩 ｜ 💬 紫: その他")

            # ピンモードON中にクリックされたら仮ピン座標を保存して再描画
            if st.session_state["pin_mode"] and map_data and map_data.get("last_clicked"):
                clicked = map_data["last_clicked"]
                new_pos = (float(clicked["lat"]), float(clicked["lng"]))
                if st.session_state.get("pending_pin") != new_pos:
                    st.session_state["pending_pin"] = new_pos
                    st.rerun()

            # 仮ピンが置かれているときにメモ入力フォームを表示
            if st.session_state["pin_mode"] and "pending_pin" in st.session_state:
                p_lat, p_lon = st.session_state["pending_pin"]
                with st.container(border=True):
                    st.markdown(f"**📌 選択した位置にメモピンを立てる**（緯度 `{p_lat:.5f}`, 経度 `{p_lon:.5f}`）")
                    with st.form("add_route_pin_form"):
                        pin_cat = st.selectbox(
                            "種類",
                            ["⚠️ 暗い道・夜注意", "🚧 段差・狭い道", "💧 水場・トイレ可", "🐾 休憩しやすい", "📝 その他メモ"],
                        )
                        pin_memo = st.text_input("メモ内容", placeholder="例：街灯が少なく夜は暗いので懐中電灯必須")
                        p_btn1, p_btn2 = st.columns(2)
                        with p_btn1:
                            save_pin = st.form_submit_button("📌 この場所にピンを保存", type="primary", use_container_width=True)
                        with p_btn2:
                            cancel_pin = st.form_submit_button("キャンセル", use_container_width=True)

                        if save_pin:
                            if not pin_memo.strip():
                                st.warning("メモ内容を入力してください。")
                            else:
                                route_pins.append({
                                    "lat": p_lat,
                                    "lon": p_lon,
                                    "category": pin_cat,
                                    "memo": pin_memo.strip(),
                                    "created_at": datetime.date.today().isoformat(),
                                })
                                save_app_data(app_data)
                                st.session_state.pop("pending_pin", None)
                                st.session_state["pin_mode"] = False  # 保存したら通常モードに戻す
                                st.success("マップにメモピンを追加しました！")
                                st.rerun()
                        if cancel_pin:
                            st.session_state.pop("pending_pin", None)
                            st.rerun()

            # 登録済みメモピンの一覧・削除
            if route_pins:
                st.markdown("**📌 登録済みのルートメモピン一覧**")
                for p_idx, p in enumerate(route_pins):
                    pc1, pc2 = st.columns([4, 1])
                    with pc1:
                        st.caption(f"**{p.get('category', 'メモ')}**：{p.get('memo', '')} （{p.get('created_at', '')}）")
                    with pc2:
                        if st.button("削除", key=f"del_pin_{p_idx}", use_container_width=True):
                            route_pins.pop(p_idx)
                            save_app_data(app_data)
                            st.rerun()
        
        # ③ 避難所カード一覧（訪問回数・徒歩ルートリンク・避難所別メモ）
        for dist_m, idx, row in top_shelters:
            s_name = row["name"]
            s_lat = float(row["lat"])
            s_lon = float(row["lon"])
            p_ok = row.get("pet_ok", "unknown")
            i_ok = row.get("indoor_companion", "unknown")

            if i_ok == "yes":
                pet_badge = "🟢 屋内同伴可"
            elif p_ok == "yes":
                pet_badge = "🟠 ペット可"
            elif p_ok == "no":
                pet_badge = "🔴 ペット不可"
            else:
                pet_badge = "⚪ 未確認"

            v_cnt = visit_counts.get(s_name, 1 if s_name in user_stats.get("visited_shelters", []) else 0)
            if v_cnt >= 5:
                level_tag = f"👑 習得済（訓練 {v_cnt}回）"
            elif v_cnt >= 2:
                level_tag = f"🔥 慣れ中（訓練 {v_cnt}回）"
            elif v_cnt == 1:
                level_tag = "🐾 訓練 1回"
            else:
                level_tag = "🌱 未訪問（0回）"

            dist_label = f"現在地から約 {int(dist_m)}m" if has_gps else f"{home_name}から約 {int(dist_m)}m"
            in_range = has_gps and (dist_m <= 200.0)
            walk_url = f"https://www.google.com/maps/dir/?api=1&destination={s_lat},{s_lon}&travelmode=walking"

            with st.container(border=True):
                c_info, c_act = st.columns([3, 1.2])
                with c_info:
                    st.markdown(f"**{level_tag} | {s_name}** `{pet_badge}`")
                    st.caption(f"📍 {dist_label} ｜ 住所: {row.get('address', '')}")
                    saved_note = shelter_notes.get(s_name, "")
                    if saved_note:
                        st.caption(f"📝 **避難所メモ:** {saved_note}")
                with c_act:
                    st.link_button("🚶 徒歩ルート", walk_url, use_container_width=True)
                    btn_label = "📍 チェックイン (+50pt)" if in_range else "🚫 圏外 (200m以内)"
                    if st.button(
                        btn_label,
                        disabled=(is_today_checked_in or not in_range),
                        key=f"chk_auto_btn_{idx}",
                        type="primary" if in_range else "secondary",
                        use_container_width=True,
                    ):
                        user_stats["points"] = user_stats.get("points", 0) + 50
                        user_stats["last_checkin_date"] = today_str
                        if s_name not in user_stats["visited_shelters"]:
                            user_stats["visited_shelters"].append(s_name)
                        visit_counts[s_name] = v_cnt + 1
                        evaluate_titles(user_stats)
                        save_app_data(app_data)
                        st.success(
                            f"🎉 「{s_name}」へのチェックイン成功！ **+50pt** 獲得！"
                            f"（この避難所の訓練回数: **{visit_counts[s_name]}回**）"
                        )
                        time.sleep(1.0)
                        st.rerun()

                with st.expander("📝 避難所メモを編集", expanded=False):
                    with st.form(key=f"note_form_{idx}"):
                        new_note = st.text_area(
                            "気が付いたこと",
                            value=saved_note,
                            placeholder="例：ペット用の受付は裏口側。夜は街灯が少ない。",
                            height=80,
                        )
                        if st.form_submit_button("💾 メモを保存"):
                            shelter_notes[s_name] = new_note.strip()
                            save_app_data(app_data)
                            st.success("避難所メモを保存しました！")
                            st.rerun()
