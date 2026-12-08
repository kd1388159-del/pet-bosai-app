import glob
import os
import re
import sqlite3
import pandas as pd

DB_PATH = "shelters.db"

def load_local_csv():
    """同じフォルダ内にあるCSVファイルを自動検出して読み込む"""
    csv_files = glob.glob("*.csv")
    if not csv_files:
        raise FileNotFoundError(
            "フォルダ内にCSVファイルが見つかりません。"
            "国土地理院サイトからダウンロードしたCSVをこのフォルダに置いてください。"
        )

    # 一番ファイルサイズが大きいCSV（全国版など）を優先して選択
    target_csv = max(csv_files, key=os.path.getsize)
    print(f"CSVファイルを読み込み中: {target_csv}")

    for enc in ("utf-8-sig", "cp932", "utf-8"):
        try:
            return pd.read_csv(target_csv, encoding=enc, dtype=str)
        except UnicodeDecodeError:
            continue
    raise UnicodeDecodeError("CSVの文字コードを判別できませんでした。")

def extract_municipality(address):
    """都道府県別CSVなどで自治体名列がない場合、住所から市区町村名を抽出する"""
    if not isinstance(address, str):
        return ""
    m = re.match(r"^(東京都|北海道|(?:京都|大阪)府|.{2,3}県)(.+?[市区町村])", address)
    return f"{m.group(1)}{m.group(2)}" if m else ""

def infer_pet_status(combined_text):
    """備考・受入対象者などのテキストから初期のペット受入状態を判定"""
    if not combined_text:
        return "unknown", "unknown"
    if "ペット" not in combined_text and "動物" not in combined_text:
        return "unknown", "unknown"

    if any(w in combined_text for w in ["ペット不可", "動物不可", "同伴不可", "同行不可"]):
        return "no", "no"
    if any(w in combined_text for w in ["屋内同伴", "同室", "室内可"]):
        return "yes", "yes"
    if any(w in combined_text for w in ["ペット可", "同行避難", "ペットスペース", "屋外"]):
        return "yes", "no"

    return "unknown", "unknown"

def build_database():
    df = load_local_csv()
    print(f"読み込み完了: {len(df)} 行のデータを処理中...")

    records = []
    for _, row in df.iterrows():
        lat = pd.to_numeric(row.get("緯度"), errors="coerce")
        lon = pd.to_numeric(row.get("経度"), errors="coerce")
        if pd.isna(lat) or pd.isna(lon):
            continue

        address = str(row.get("住所", "")).strip() if pd.notna(row.get("住所")) else ""
        municipality = (
            str(row.get("都道府県名及び市町村名", "")).strip()
            if pd.notna(row.get("都道府県名及び市町村名"))
            else extract_municipality(address)
        )

        # 備考・受入対象者・その他事項をまとめてチェック
        notes = []
        for col in ["備考", "受入対象者", "その他市町村長が必要と認める事項"]:
            val = row.get(col)
            if pd.notna(val) and str(val).strip() and str(val).strip() != "nan":
                notes.append(str(val).strip())
        combined_note = " / ".join(dict.fromkeys(notes))

        pet_ok, indoor_ok = infer_pet_status(combined_note)

        records.append((
            str(row.get("共通ID", "")),
            municipality,
            str(row.get("施設・場所名", "")),
            address,
            float(lat),
            float(lon),
            pet_ok,
            indoor_ok,
            combined_note
        ))

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("DROP TABLE IF EXISTS shelters")
    cur.execute("""
        CREATE TABLE shelters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            common_id TEXT,
            municipality TEXT,
            name TEXT,
            address TEXT,
            lat REAL,
            lon REAL,
            pet_ok TEXT DEFAULT 'unknown',
            indoor_companion TEXT DEFAULT 'unknown',
            note TEXT
        )
    """)
    cur.execute("CREATE INDEX idx_lat_lon ON shelters (lat, lon)")
    cur.executemany("""
        INSERT INTO shelters (common_id, municipality, name, address, lat, lon, pet_ok, indoor_companion, note)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, records)
    conn.commit()
    conn.close()
    print(f"完了！SQLiteデータベース ({DB_PATH}) に {len(records)} 件を保存しました。")

if __name__ == "__main__":
    build_database()