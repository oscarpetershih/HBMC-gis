import io
import json
import os
import re
import time
import urllib.parse
import pandas as pd
import requests

OUTPUT_JSON = "clinics.json"

def clean_address(addr):
    # 全形轉半形
    half = "".join(
        chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else (" " if ord(c) == 0x3000 else c)
        for c in str(addr)
    )
    # 移除括號備註與樓層
    cleaned = re.sub(r"\(.*?\)", "", half).strip()
    cleaned = re.sub(r"\d+樓.*$|B\d+.*$", "", cleaned).strip()
    return cleaned

def geocode_taiwan_address(address, clinic_name=""):
    """使用支援台灣中文門牌的高命中率地理編碼端點（無需 API Key）"""
    cleaned = clean_address(address)
    # 備用查詢字串：去掉巷弄，只保留到「路/街/段 + 號」
    simplified = re.sub(r"\d+巷|\d+弄", "", cleaned).strip()
    
    queries = [cleaned]
    if simplified != cleaned:
        queries.append(simplified)
    if clinic_name:
        queries.append(f"{clinic_name} {cleaned[:6]}")

    for q in queries:
        # 端點 1：ArcGIS World Geocoding Service（對台灣中文門牌解析度極高，免費單筆查詢無需金鑰）
        arcgis_url = (
            "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates"
            f"?f=json&SingleLine={urllib.parse.quote(q)}&countryCode=TWN&maxLocations=1"
        )
        try:
            resp = requests.get(arcgis_url, timeout=10)
            if resp.status_code == 200:
                data = resp.json()
                candidates = data.get("candidates", [])
                if candidates and candidates[0].get("score", 0) >= 70:
                    loc = candidates[0]["location"]
                    return round(float(loc["y"]), 6), round(float(loc["x"]), 6)
        except Exception:
            pass
        time.sleep(0.25)

    return None, None

def load_existing_cache():
    if not os.path.exists(OUTPUT_JSON):
        return {}
    try:
        with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
            return {item["address"]: (item["lat"], item["lng"]) for item in data if item.get("lat")}
    except Exception:
        return {}

def main():
    print("開始從健保署開放資料平台下載最新居家醫療名冊...")
    csv_url = "https://info.nhi.gov.tw/api/iode0000s01/Dataset?rId=A21030000I-D2000H-001"
    resp = requests.get(csv_url, timeout=30)
    resp.raise_for_status()

    # 自動偵測 UTF-8 或 Big5 編碼
    for enc in ["utf-8-sig", "utf-8", "cp950"]:
        try:
            df = pd.read_csv(io.BytesIO(resp.content), encoding=enc)
            break
        except Exception:
            continue

    print(f"成功下載原始資料，共 {len(df)} 筆紀錄，欄位：{list(df.columns)}")

    # 篩選主責核心機構（主責機構註記 == 'V'）
    df_main = df[df["主責機構註記"].astype(str).str.strip() == "V"].copy()
    team_map = df.groupby("醫事機構代碼")["整合團隊名稱"].apply(
        lambda x: " / ".join(sorted(set(x.dropna().astype(str))))
    ).to_dict()
    df_unique = df_main.drop_duplicates(subset=["醫事機構代碼"])
    print(f"篩選出主責核心收案機構共 {len(df_unique)} 家，開始進行快速座標定位...")

    coord_cache = load_existing_cache()
    results = []

    for _, row in df_unique.iterrows():
        code = str(row["醫事機構代碼"]).strip()
        name = str(row["醫事機構名稱"]).strip()
        raw_addr = str(row["醫事機構地址"]).strip()
        phone = str(row["醫事機構電話"]).strip()
        teams = team_map.get(code, str(row["整合團隊名稱"]).strip())

        if raw_addr in coord_cache:
            lat, lng = coord_cache[raw_addr]
        else:
            lat, lng = geocode_taiwan_address(raw_addr, name)
            if lat and lng:
                coord_cache[raw_addr] = (lat, lng)

        if lat and lng:
            city_m = re.search(r"(.{2}[市縣])(.{2,3}[區鄉鎮市])", clean_address(raw_addr))
            city = city_m.group(1) if city_m else ""
            district = city_m.group(2) if city_m else ""

            results.append({
                "id": len(results) + 1,
                "name": name,
                "team": teams,
                "phone": phone,
                "city": city,
                "district": district,
                "address": raw_addr,
                "lat": lat,
                "lng": lng,
                "active3Months": True,
                "services": ["居家醫療", "重度居家醫療"]
            })
            if len(results) % 30 == 0:
                print(f"已完成 {len(results)} 家機構座標定位...")

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"更新完成！共成功寫入 {len(results)} 筆機構資料至 {OUTPUT_JSON}")

if __name__ == "__main__":
    main()
