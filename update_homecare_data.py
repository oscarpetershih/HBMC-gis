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
    # 移除括號備註如（代表）、（地圖）
    cleaned = re.sub(r"\(.*?\)", "", half).strip()
    # 移除樓層資訊以提高地理編碼命中率（例如：4樓、1樓之2）
    cleaned = re.sub(r"\d+樓.*$", "", cleaned).strip()
    return cleaned

def geocode_address(address):
    """雙重地理編碼：先查完整門牌，若無結果則退回查詢路名+鄉鎮市區，確保高命中率"""
    cleaned = clean_address(address)
    headers = {"User-Agent": "TaiwanHomecareGIS/2.0 (hbmc-gis@example.com)"}
    
    # 嘗試 1：完整地址
    candidates = [cleaned]
    # 嘗試 2：去掉「號」之後的細節，保留到路/街/段
    road_only = re.sub(r"\d+巷.*|\d+弄.*|\d+號.*", "", cleaned).strip()
    if road_only and road_only != cleaned:
        candidates.append(road_only)

    for query in candidates:
        url = f"https://nominatim.openstreetmap.org/search?format=json&q={urllib.parse.quote(query)}&countrycodes=tw&limit=1"
        try:
            resp = requests.get(url, headers=headers, timeout=10)
            if resp.status_code == 200:
                data = resp.json()
                if data:
                    return float(data[0]["lat"]), float(data[0]["lon"])
        except Exception:
            pass
        time.sleep(1.05)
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
    # 健保署居家醫療照護整合計畫特約醫事機構官方開放資料 CSV
    csv_url = "https://info.nhi.gov.tw/api/iode0000s01/Dataset?rId=A21030000I-D2000H-001"
    resp = requests.get(csv_url, timeout=30)
    resp.raise_for_status()
    
    df = pd.read_csv(io.BytesIO(resp.content))
    print(f"成功下載原始資料，共 {len(df)} 筆紀錄")

    # 篩選主責核心機構（主責機構註記 == 'V'），並依醫事機構代碼去重，同時整合其參與的所有團隊名稱
    df_main = df[df["主責機構註記"] == "V"].copy()
    
    # 將同一家機構的多個團隊名稱合併顯示
    team_map = df.groupby("醫事機構代碼")["整合團隊名稱"].apply(lambda x: " / ".join(sorted(set(x.dropna())))).to_dict()
    df_unique = df_main.drop_duplicates(subset=["醫事機構代碼"])
    print(f"篩選出主責核心收案機構共 {len(df_unique)} 家，開始進行地理座標轉換...")

    coord_cache = load_existing_cache()
    results = []

    for idx, row in df_unique.iterrows():
        code = str(row["醫事機構代碼"])
        name = str(row["醫事機構名稱"]).strip()
        raw_addr = str(row["醫事機構地址"]).strip()
        phone = str(row["醫事機構電話"]).strip()
        teams = team_map.get(code, str(row["整合團隊名稱"]))

        if raw_addr in coord_cache:
            lat, lng = coord_cache[raw_addr]
        else:
            lat, lng = geocode_address(raw_addr)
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
            if len(results) % 20 == 0:
                print(f"已完成 {len(results)} 家機構座標定位...")

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"更新完成！共成功寫入 {len(results)} 筆機構資料至 {OUTPUT_JSON}")

if __name__ == "__main__":
    main()
