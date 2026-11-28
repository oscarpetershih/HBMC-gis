import io
import json
import os
import re
import time
import urllib.parse
import pandas as pd
import requests

OUTPUT_JSON = "clinics.json"
MAX_NEW_GEOCODE_PER_RUN = 650  # 每次執行最多新增定位 650 筆，避免雲端超時，連續執行幾次即全數完成並永久快取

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
    cleaned = re.sub(r"\(.*?\)", "", half).strip()
    cleaned = re.sub(r"\d+樓.*$|B\d+.*$", "", cleaned).strip()
    return cleaned

def geocode_taiwan_address(address, clinic_name=""):
    cleaned = clean_address(address)
    simplified = re.sub(r"\d+巷|\d+弄", "", cleaned).strip()
    queries = [cleaned]
    if simplified != cleaned:
        queries.append(simplified)
    if clinic_name:
        queries.append(f"{clinic_name} {cleaned[:6]}")

    for q in queries:
        arcgis_url = (
            "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates"
            f"?f=json&SingleLine={urllib.parse.quote(q)}&countryCode=TWN&maxLocations=1"
        )
        try:
            resp = requests.get(arcgis_url, timeout=10)
            if resp.status_code == 200:
                candidates = resp.json().get("candidates", [])
                if candidates and candidates[0].get("score", 0) >= 65:
                    loc = candidates[0]["location"]
                    return round(float(loc["y"]), 6), round(float(loc["x"]), 6)
        except Exception:
            pass
        time.sleep(0.15)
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

def fetch_nhi_web_services():
    service_dict = {}
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest"
    })
    api_url = "https://info.nhi.gov.tw/api/inae1000s01/GetData"
    for idx, _ in enumerate(CITIES, start=1):
        try:
            payload = {"City": f"{idx:02d}", "PageSize": 2000, "PageIndex": 1}
            resp = session.post(api_url, json=payload, timeout=15)
            if resp.status_code == 200:
                records = resp.json().get("Data", []) or resp.json().get("data", [])
                for rec in records:
                    name = str(rec.get("HospName") or rec.get("醫事機構名稱") or "").strip()
                    if not name:
                        continue
                    svcs = []
                    if rec.get("HomeCare") or rec.get("居家醫療"):
                        svcs.append("居家醫療")
                    if rec.get("SevereHomeCare") or rec.get("重度居家醫療"):
                        svcs.append("重度居家醫療")
                    if rec.get("Hospice") or rec.get("安寧居家療護"):
                        svcs.append("安寧居家療護")
                    if rec.get("RespCare") or rec.get("居家呼吸照護"):
                        svcs.append("居家呼吸照護")
                    if rec.get("PharmCare") or rec.get("居家藥事照護"):
                        svcs.append("居家藥事照護")
                    if rec.get("AcuteHomeCare") or rec.get("在宅急症照護"):
                        svcs.append("在宅急症照護")
                    if svcs:
                        service_dict[name] = svcs
        except Exception:
            continue
    return service_dict

def main():
    print("1. 下載健保署開放資料 CSV（全體主責與協同居護所/診所）...")
    csv_url = "https://info.nhi.gov.tw/api/iode0000s01/Dataset?rId=A21030000I-D2000H-001"
    resp = requests.get(csv_url, timeout=30)
    resp.raise_for_status()

    for enc in ["utf-8-sig", "utf-8", "cp950"]:
        try:
            df = pd.read_csv(io.BytesIO(resp.content), encoding=enc)
            break
        except Exception:
            continue

    print("2. 同步健保署細分服務項目...")
    web_services = fetch_nhi_web_services()

    coord_cache = load_existing_cache()
    results = []
    new_geocoded_count = 0

    # 排序讓「主責機構」與「北北基桃」優先完成定位
    df["is_main"] = df["主責機構註記"].astype(str).str.strip() == "V"
    df_sorted = df.sort_values(by=["is_main", "醫事機構地址"], ascending=[False, True])

    for code, group in df_sorted.groupby("醫事機構代碼", sort=False):
        first_row = group.iloc[0]
        name = str(first_row["醫事機構名稱"]).strip()
        raw_addr = str(first_row["醫事機構地址"]).strip()
        phone = str(first_row["醫事機構電話"]).strip()
        is_primary = bool(group["is_main"].any())
        teams = " / ".join(sorted(set(group["整合團隊名稱"].dropna().astype(str).str.strip())))

        if name in web_services:
            services = web_services[name]
        elif "醫學中心" in str(first_row.get("特約類別", "")) or "附設醫院" in name or "總醫院" in name or "紀念醫院" in name:
            services = ["居家醫療", "重度居家醫療", "安寧居家療護", "在宅急症照護"]
        elif "居家護理所" in name:
            services = ["居家醫療", "重度居家醫療", "安寧居家療護"]
        elif "藥局" in name:
            services = ["居家藥事照護"]
        elif "呼吸" in name:
            services = ["居家呼吸照護"]
        else:
            services = ["居家醫療", "重度居家醫療"]

        if raw_addr in coord_cache:
            lat, lng = coord_cache[raw_addr]
        else:
            if new_geocoded_count >= MAX_NEW_GEOCODE_PER_RUN:
                continue
            lat, lng = geocode_taiwan_address(raw_addr, name)
            new_geocoded_count += 1
            if lat and lng:
                coord_cache[raw_addr] = (lat, lng)

        if lat and lng:
            city_m = re.search(r"(.{2}[市縣])(.{2,3}[區鄉鎮市])", clean_address(raw_addr))
            results.append({
                "id": len(results) + 1,
                "name": name,
                "team": teams,
                "phone": phone,
                "city": city_m.group(1) if city_m else "",
                "district": city_m.group(2) if city_m else "",
                "address": raw_addr,
                "lat": lat,
                "lng": lng,
                "isPrimary": is_primary,
                "active3Months": True,
                "services": services
            })

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"更新完成！目前共收錄 {len(results)} 筆機構（本次新增定位 {new_geocoded_count} 筆）")

if __name__ == "__main__":
    main()
