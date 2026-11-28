import io
import json
import os
import re
import time
import urllib.parse
import pandas as pd
import requests
from playwright.sync_api import sync_playwright

OUTPUT_JSON = "clinics.json"

CITIES = [
    "臺北市", "新北市", "基隆市", "桃園市", "新竹市", "新竹縣", "苗栗縣",
    "臺中市", "彰化縣", "南投縣", "雲林縣", "嘉義市", "嘉義縣", "臺南市",
    "高雄市", "屏東縣", "宜蘭縣", "花蓮縣", "臺東縣", "澎湖縣", "金門縣", "連江縣"
]

def clean_address(addr):
    half = "".join(
        chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else (" " if ord(c) == 0x3000 else c)
        for c in str(addr)
    )
    return re.sub(r"\(.*?\)", "", half).strip()

def geocode_address(address):
    cleaned = clean_address(address)
    url = f"https://nominatim.openstreetmap.org/search?format=json&q={urllib.parse.quote(cleaned)}&countrycodes=tw&limit=1"
    headers = {"User-Agent": "TaiwanHomecareGIS/1.0"}
    try:
        resp = requests.get(url, headers=headers, timeout=10)
        data = resp.json()
        if data:
            return float(data[0]["lat"]), float(data[0]["lon"])
    except Exception:
        pass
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

def fetch_via_playwright(coord_cache):
    """使用真實 Chromium 瀏覽器查詢健保署系統，精準取得『近三個月有收案』與細分照護項目"""
    results = []
    seen = set()
    print("啟動無頭瀏覽器連線至健保署查詢系統...")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto("https://info.nhi.gov.tw/INAE1000/INAE1030S01", timeout=30000)
            page.wait_for_load_state("networkidle")

            for city in CITIES:
                print(f"正在查詢：{city}")
                try:
                    # 選擇縣市與每頁最大筆數
                    selects = page.locator("select")
                    if selects.count() >= 2:
                        selects.nth(1).select_option(label=city)
                        time.sleep(1)
                    
                    # 點擊查詢按鈕
                    page.locator("button:has-text('查詢'), input[value='查詢']").first.click()
                    page.wait_for_load_state("networkidle")
                    time.sleep(1.5)

                    rows = page.locator("table tr").all()
                    for row in rows[1:]:
                        cols = [c.inner_text().strip() for c in row.locator("td").all()]
                        if len(cols) < 12:
                            continue
                        
                        # 檢查最後一欄『近三個月有收案』
                        if not cols[-1]:
                            continue

                        name = cols[1]
                        addr = cols[3].replace("（地圖）", "").strip()
                        key = f"{name}_{addr}"
                        if key in seen:
                            continue
                        seen.add(key)

                        services = []
                        s_map = {4: "居家醫療", 5: "重度居家醫療", 6: "安寧居家療護", 7: "居家呼吸照護", 9: "居家藥事照護", 10: "在宅急症照護"}
                        for idx, s_name in s_map.items():
                            if idx < len(cols) and cols[idx]:
                                services.append(s_name)

                        if addr in coord_cache:
                            lat, lng = coord_cache[addr]
                        else:
                            lat, lng = geocode_address(addr)
                            if lat and lng:
                                coord_cache[addr] = (lat, lng)
                            time.sleep(1.05)

                        if lat and lng:
                            dist_m = re.search(r"(.{2}[市縣])(.{2,3}[區鄉鎮市])", addr)
                            results.append({
                                "id": len(results) + 1,
                                "name": name,
                                "team": cols[0].split("\n")[0],
                                "phone": cols[2],
                                "city": city,
                                "district": dist_m.group(2) if dist_m else "",
                                "address": addr,
                                "lat": lat,
                                "lng": lng,
                                "active3Months": True,
                                "services": services or ["居家醫療"]
                            })

                    # 返回查詢頁繼續下一個縣市
                    page.goto("https://info.nhi.gov.tw/INAE1000/INAE1030S01", timeout=30000)
                    page.wait_for_load_state("networkidle")
                except Exception as e:
                    print(f"查詢 {city} 略過: {e}")
                    page.goto("https://info.nhi.gov.tw/INAE1000/INAE1030S01", timeout=30000)

            browser.close()
    except Exception as e:
        print(f"瀏覽器連線異常: {e}")
    return results

def fetch_via_opendata_fallback(coord_cache):
    """備援方案：直接下載政府資料開放平臺最新健保署居家醫療 CSV（篩選主責核心機構）"""
    print("啟動備援方案：從政府資料開放平臺下載最新健保署 CSV...")
    csv_url = "https://info.nhi.gov.tw/api/iode0000s01/Dataset?rId=A21030000I-D2000H-001"
    resp = requests.get(csv_url, timeout=30)
    df = pd.read_csv(io.BytesIO(resp.content))
    
    # 優先篩選主責機構 (V) 確保首批快速完成地理編碼並上線
    df_active = df[df["主責機構註記"] == "V"].drop_duplicates(subset=["醫事機構代碼"])
    results = []
    for _, row in df_active.iterrows():
        addr = clean_address(row["醫事機構地址"])
        if addr in coord_cache:
            lat, lng = coord_cache[addr]
        else:
            lat, lng = geocode_address(addr)
            if lat and lng:
                coord_cache[addr] = (lat, lng)
            time.sleep(1.05)

        if lat and lng:
            city_m = re.search(r"(.{2}[市縣])(.{2,3}[區鄉鎮市])", addr)
            results.append({
                "id": len(results) + 1,
                "name": row["醫事機構名稱"],
                "team": row["整合團隊名稱"],
                "phone": str(row["醫事機構電話"]),
                "city": city_m.group(1) if city_m else "",
                "district": city_m.group(2) if city_m else "",
                "address": addr,
                "lat": lat,
                "lng": lng,
                "active3Months": True,
                "services": ["居家醫療", "重度居家醫療"]
            })
    return results

if __name__ == "__main__":
    cache = load_existing_cache()
    clinics = fetch_via_playwright(cache)
    if not clinics:
        clinics = fetch_via_opendata_fallback(cache)

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(clinics, f, ensure_ascii=False, indent=2)
    print(f"成功寫入 {len(clinics)} 筆機構資料至 {OUTPUT_JSON}")
