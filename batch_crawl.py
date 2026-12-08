import argparse
import json
import sqlite3
import time
from datetime import datetime

try:
    from ddgs import DDGS
except ImportError:
    from duckduckgo_search import DDGS

DB_PATH = "shelters.db"

def ensure_schema():
    """既存のshelters.dbに調査日時カラム(checked_at)がなければ自動追加する"""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(shelters)")
    columns = [row[1] for row in cur.fetchall()]
    if "checked_at" not in columns:
        cur.execute("ALTER TABLE shelters ADD COLUMN checked_at TEXT")
        conn.commit()
    conn.close()

def analyze_snippets_rule_based(snippets, source_label):
    """検索結果のスニペットからペット受入・屋内同伴可否を判定"""
    combined = "\n".join(snippets)

    if any(w in combined for w in ["ペットの受け入れ不可", "ペット受入不可", "ペット不可", "動物の受け入れは行っていません", "同伴・同行不可"]):
        return "no", "no", f"【事前調査:{source_label}】ペット受入不可の記載あり / {snippets[0][:70]}..."

    if any(w in combined for w in ["屋内同伴", "同室避難", "室内同伴", "専用室で同伴", "ペット同伴避難所"]):
        return "yes", "yes", f"【事前調査:{source_label}】屋内同伴可の可能性あり / {snippets[0][:70]}..."

    if any(w in combined for w in ["同行避難", "ペットと同行", "ペットスペース", "屋外の指定場所", "ケージに入れ", "飼い主と別の場所"]):
        return "yes", "no", f"【事前調査:{source_label}】同行避難可（屋外/別室ケージ等） / {snippets[0][:70]}..."

    return "unknown", "unknown", ""

def analyze_with_gemini(api_key, target_name, snippets):
    """Gemini APIキー指定時に文脈から高精度に判定する"""
    try:
        from google import genai
        client = genai.Client(api_key=api_key)
        prompt = f"""
以下のWeb検索結果から、「{target_name}」のペット受け入れ状況を判定しJSONのみで返してください。
判断できない場合は "unknown" にしてください。

検索結果:
{chr(10).join(snippets)}

出力フォーマット(JSON):
{{"pet_ok": "yes" | "no" | "unknown", "indoor_companion": "yes" | "no" | "unknown", "note": "条件の要約（50文字以内）"}}
"""
        res = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
        text = res.text.strip().removeprefix("```json").removesuffix("```").strip()
        data = json.loads(text)
        return (
            data.get("pet_ok", "unknown"),
            data.get("indoor_companion", "unknown"),
            f"【AI事前調査】{data.get('note', '')}" if data.get("pet_ok") != "unknown" else ""
        )
    except Exception:
        return analyze_snippets_rule_based(snippets, "Web検索")

def run_municipality_batch(pref_filter="", gemini_key=""):
    """【第1段階】市区町村単位で方針を一括調査してDBに反映する"""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    query = "SELECT DISTINCT municipality FROM shelters WHERE municipality != ''"
    params = []
    if pref_filter:
        query += " AND municipality LIKE ?"
        params.append(f"{pref_filter}%")

    cur.execute(query, params)
    municipalities = [row[0] for row in cur.fetchall()]
    print(f"対象自治体数: {len(municipalities)} 件の調査を開始します...")

    ddgs = DDGS()
    updated_shelters = 0

    for idx, muni in enumerate(municipalities, 1):
        # その自治体に未登録(unknown)の施設が残っているか確認
        cur.execute("SELECT id, name FROM shelters WHERE municipality = ? AND pet_ok = 'unknown'", (muni,))
        unknown_rows = cur.fetchall()
        if not unknown_rows:
            continue

        print(f"[{idx}/{len(municipalities)}] {muni}（未登録 {len(unknown_rows)} 施設）を調査中...")
        try:
            res = ddgs.text(f"{muni} 指定避難所 ペット 同行避難 同伴", max_results=5)
            snippets = [f"{r.get('title', '')}: {r.get('body', '')}" for r in res if r.get("body")]
        except Exception as e:
            print(f"  -> 検索エラー（スキップ）: {e}")
            time.sleep(3)
            continue

        if not snippets:
            time.sleep(1.0)
            continue

        combined_text = "\n".join(snippets)

        # 1) 検索結果の中に特定の施設名が名指しで「屋内同伴」等と書かれている場合は個別優先更新
        pinpointed_ids = set()
        if any(w in combined_text for w in ["屋内同伴", "同室避難", "室内同伴", "ペット同伴避難所"]):
            for s_id, s_name in unknown_rows:
                if s_name and len(s_name) >= 3 and s_name in combined_text:
                    cur.execute("""
                        UPDATE shelters
                        SET pet_ok = 'yes', indoor_companion = 'yes',
                            note = ?, checked_at = ?
                        WHERE id = ?
                    """, (f"【事前調査:自治体名指し】屋内同伴可の対象施設として記載あり", datetime.now().isoformat(), s_id))
                    pinpointed_ids.add(s_id)
                    updated_shelters += 1

        # 2) 自治体全体の基本方針を判定して残りの未登録施設に反映
        if gemini_key:
            pet_ok, indoor_ok, note = analyze_with_gemini(gemini_key, f"{muni}の指定避難所全般", snippets)
        else:
            pet_ok, indoor_ok, note = analyze_snippets_rule_based(snippets, "自治体方針")

        if pet_ok != "unknown":
            now_str = datetime.now().isoformat()
            for s_id, _ in unknown_rows:
                if s_id not in pinpointed_ids:
                    cur.execute("""
                        UPDATE shelters
                        SET pet_ok = ?, indoor_companion = ?, note = ?, checked_at = ?
                        WHERE id = ?
                    """, (pet_ok, indoor_ok, note, now_str, s_id))
                    updated_shelters += 1

        conn.commit()
        time.sleep(1.0)  # 検索ブロック防止のウェイト

    conn.close()
    print(f"完了！自治体一括調査により合計 {updated_shelters} 施設の情報を更新しました。")

def run_facility_batch(pref_filter="", limit=0, gemini_key=""):
    """【第2段階】未登録の個別施設を1件ずつ調査（中断しても続きから再開可能）"""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    query = """
        SELECT id, municipality, name
        FROM shelters
        WHERE pet_ok = 'unknown' AND checked_at IS NULL
    """
    params = []
    if pref_filter:
        query += " AND (municipality LIKE ? OR address LIKE ?)"
        params.extend([f"{pref_filter}%", f"{pref_filter}%"])
    if limit > 0:
        query += f" LIMIT {int(limit)}"

    cur.execute(query, params)
    targets = cur.fetchall()
    print(f"個別調査の対象施設数: {len(targets)} 件（Ctrl+Cでいつでも中断・次回再開できます）")

    ddgs = DDGS()
    updated_count = 0

    try:
        for idx, (s_id, muni, name) in enumerate(targets, 1):
            print(f"[{idx}/{len(targets)}] {muni} {name} を調査中...", end="", flush=True)
            try:
                res = ddgs.text(f"{muni} {name} ペット 避難", max_results=4)
                snippets = [f"{r.get('title', '')}: {r.get('body', '')}" for r in res if r.get("body")]
            except Exception as e:
                print(f" -> エラー（後で再試行）: {e}")
                time.sleep(3)
                continue

            pet_ok, indoor_ok, note = "unknown", "unknown", ""
            if snippets:
                if gemini_key:
                    pet_ok, indoor_ok, note = analyze_with_gemini(gemini_key, f"{muni} {name}", snippets)
                else:
                    pet_ok, indoor_ok, note = analyze_snippets_rule_based(snippets, "個別施設")

            now_str = datetime.now().isoformat()
            if pet_ok != "unknown":
                cur.execute("""
                    UPDATE shelters
                    SET pet_ok = ?, indoor_companion = ?, note = ?, checked_at = ?
                    WHERE id = ?
                """, (pet_ok, indoor_ok, note, now_str, s_id))
                updated_count += 1
                print(f" -> 判明 ({pet_ok} / 屋内:{indoor_ok})")
            else:
                # 調査済みだが不明だったことを記録（次回スキップ用）
                cur.execute("UPDATE shelters SET checked_at = ? WHERE id = ?", (now_str, s_id))
                print(" -> 情報なし（未登録維持）")

            conn.commit()
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\nユーザー操作により中断しました。ここまでの調査結果はすべて保存されています。")
    finally:
        conn.close()
        print(f"今回の実行で新たに {updated_count} 件のペット情報を登録しました。")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="全国避難所ペット情報 事前一括調査バッチ")
    parser.add_argument("--mode", choices=["municipality", "facility"], default="municipality",
                        help="municipality: 自治体単位で一括調査 / facility: 未登録の個別施設を1件ずつ調査")
    parser.add_argument("--pref", default="", help="特定の都道府県のみ先に調査する場合に指定（例: 兵庫県）")
    parser.add_argument("--limit", type=int, default=0, help="facilityモード時の最大調査件数（0は無制限）")
    parser.add_argument("--gemini-key", default="", help="Gemini APIキー（任意）")
    args = parser.parse_args()

    ensure_schema()
    if args.mode == "municipality":
        run_municipality_batch(pref_filter=args.pref, gemini_key=args.gemini_key)
    else:
        run_facility_batch(pref_filter=args.pref, limit=args.limit, gemini_key=args.gemini_key)