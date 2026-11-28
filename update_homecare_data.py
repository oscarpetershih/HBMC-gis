import json
import os
import re
import time
import urllib.parse
import requests
from bs4 import BeautifulSoup

# 輸出檔案路徑
OUTPUT_JSON = "clinics.json"

# 全台灣 22 縣市代碼（對應健保署查詢系統下拉選單）
CITIES = [
    "臺北市", "新北市", "基隆市", "桃園市", "新竹市", "新竹縣", "苗栗縣",
    "臺中市", "彰化縣", "南投縣", "雲林縣", "嘉義市", "嘉義縣", "臺南市",
    "高雄市", "屏東縣", "宜蘭縣", "花蓮縣", "臺東縣", "澎湖縣", "金門縣", "連江縣"
]

def clean_address(addr):
    """清理全形數字與括號備註（如：（代表）、（地圖）），提高定位準確率"""
    # 全形轉半形
    half = "".join(
        chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else (" " if ord(c) == 0x3000 else c)
        for c in addr
    )
    # 移除括號與其內容
    cleaned = re.sub(r"\(.*?\)", "", half).strip()
    return cleaned

def geocode_address(address):
    """使用 OpenStreetMap Nominatim 免費 API 將台灣地址轉為經緯度（可依需求替換為 Google Maps / TGOS API）"""
    cleaned = clean_address(address)
    url = f"https://nominatim.openstreetmap.org/search?format=json&q={urllib.parse.quote(cleaned)}&countrycodes=tw&limit=1"
    headers = {"User-Agent": "TaiwanHomecareGIS/1.0 (contact@example.com)"}
    try:
        resp = requests.get(url, headers=headers, timeout=10)
        data = resp.json()
        if data:
            return float(data[0]["lat"]), float(data[0]["lon"])
    except Exception as e:
        print(f"定位失敗 [{cleaned}]: {e}")
    return None, None

def load_existing_cache():
    """讀取既有 JSON 快取，避免重複對同一地址進行地理編碼"""
    if not os.path.exists(OUTPUT_JSON):
        return {}
    try:
        with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
            return {item["address"]: (item["lat"], item["lng"]) for item in data if item.get("lat")}
    except Exception:
        return {}

def fetch_nhi_active_clinics():
    """
    向健保署居家醫療照護服務查詢系統 (INAE1030S01) 抓取資料，
    並只保留「近三個月有收案」有打勾 (✓) 的醫事機構。
    """
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    })
    
    base_url = "https://info.nhi.gov.tw/INAE1000/INAE1030S01"
    # 先訪問首頁取得 ASP.NET 所需的 __VIEWSTATE 等隱藏表單驗證欄位
    init_resp = session.get(base_url, timeout=15)
    soup = BeautifulSoup(init_resp.text, "html.parser")
    
    viewstate = soup.find("input", {"id": "__VIEWSTATE"})
    eventvalidation = soup.find("input", {"id": "__EVENTVALIDATION"})
    
    if not viewstate:
        print("無法取得健保署表單驗證碼，請確認網路連線或網頁結構是否變更。")
        return []

    coord_cache = load_existing_cache()
    results = []
    seen_clinics = set()

    for city in CITIES:
        print(f"正在抓取：{city} ...")
        # 組合查詢表單參數（實際欄位名稱可依網頁 F12 Network 封包微調）
        payload = {
            "__VIEWSTATE": viewstate["value"],
            "__EVENTVALIDATION": eventvalidation["value"] if eventvalidation else "",
            "ctl00$ContentPlaceHolder1$ddlCity": city,
            "ctl00$ContentPlaceHolder1$ddlPageSize": "500", # 一次顯示最大筆數減少翻頁
            "ctl00$ContentPlaceHolder1$btnQuery": "查詢"
        }
        
        try:
            res = session.post("https://info.nhi.gov.tw/INAE1000/INAE1030S02?friendly=1", data=payload, timeout=20)
            res_soup = BeautifulSoup(res.text, "html.parser")
            table = res_soup.find("table")
            if not table:
                continue

            rows = table.find_all("tr")[1:] # 跳過表頭
            for row in rows:
                cols = [td.get_text(" ", strip=True) for td in row.find_all("td")]
                if len(cols) < 12:
                    continue
                
                # 欄位對應截圖 INAE1030S02：
                # [0]照護團隊/電話, [1]醫事機構名稱, [2]機構電話, [3]地址,
                # [4]居家醫療, [5]重度居家, [6]安寧居家, [7]居家呼吸, [8]居家藥事, [9]居家牙醫/中醫, [10]在宅急症, [11]近三個月有收案
                has_active_3m = "✓" in cols[-1] or "V" in cols[-1].upper()
                if not has_active_3m:
                    continue  # 核心過濾：跳過近三個月無收案者

                clinic_name = cols[1]
                raw_addr = cols[3].replace("（地圖）", "").strip()
                unique_key = f"{clinic_name}_{raw_addr}"
                if unique_key in seen_clinics:
                    continue
                seen_clinics.add(unique_key)

                # 解析照護服務項目
                services = []
                service_map = {
                    4: "居家醫療",
                    5: "重度居家醫療",
                    6: "安寧居家療護",
                    7: "居家呼吸照護",
                    8: "居家藥事照護",
                    10: "在宅急症照護"
                }
                for idx, s_name in service_map.items():
                    if idx < len(cols) and ("✓" in cols[idx] or "V" in cols[idx].upper()):
                        services.append(s_name)

                # 取得經緯度（優先使用快取）
                if raw_addr in coord_cache:
                    lat, lng = coord_cache[raw_addr]
                else:
                    lat, lng = geocode_address(raw_addr)
                    if lat and lng:
                        coord_cache[raw_addr] = (lat, lng)
                    time.sleep(1.1) # 遵守免費 Nominatim API 每秒 1 次請求限制

                if lat and lng:
                    # 擷取行政區
                    dist_match = re.search(r"(.{2}[市縣])(.{2,3}[區鄉鎮市])", raw_addr)
                    district = dist_match.group(2) if dist_match else ""

                    results.append({
                        "id": len(results) + 1,
                        "name": clinic_name,
                        "team": cols[0].split(" ")[0],
                        "teamPhone": cols[0],
                        "phone": cols[2],
                        "city": city,
                        "district": district,
                        "address": raw_addr,
                        "lat": lat,
                        "lng": lng,
                        "active3Months": True,
                        "services": services
                    })
        except Exception as e:
            print(f"抓取 {city} 時發生錯誤: {e}")

    return results

if __name__ == "__main__":
    print("=== 開始更新健保署居家醫療 GIS 資料 ===")
    clinics = fetch_nhi_active_clinics()
    if clinics:
        with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
            json.dump(clinics, f, ensure_ascii=False, indent=2)
        print(f"更新完成！共寫入 {len(clinics)} 筆「近三個月有收案」機構至 {OUTPUT_JSON}")
    else:
        print("本次未抓到新資料，保留原有檔案。")