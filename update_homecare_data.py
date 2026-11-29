import io
import json
import os
import random
import re
import time
import urllib.parse
import pandas as pd
import requests

OUTPUT_JSON = "clinics.json"
MAX_NEW_GEOCODE_PER_RUN = 1000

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
    cleaned = re.sub(r"[;；].*$", "", cleaned).strip()
    cleaned = re.sub(r"、\d+號", "號", cleaned).strip()
    cleaned = re.sub(r"\d+樓.*$|B\d+.*$", "", cleaned).strip()
    return cleaned

def geocode_taiwan_address(address, clinic_name=""):
    cleaned = clean_address(address)
    simplified = re.sub(r"\d+巷|\d+弄", "", cleaned).strip()
    district_only_m = re.search(r"(.{2}[市縣].{2,3}[區鄉鎮市])", cleaned)
    district_only = district_only_m.group(1) if district_only_m else ""

    queries = [cleaned]
    if simplified != cleaned:
        queries.append(simplified)
    if clinic_name and district_only:
        queries.append(f"{district_only} {clinic_name}")
    if district_only:
        queries.append(district_only)

    for q in queries:
        arcgis_url = (
            "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates"
            f"?f=json&SingleLine={urllib.parse.quote(q)}&countryCode=TWN&maxLocations=1"
        )
        try:
            resp = requests.get(arcgis_url, timeout=10)
            if resp.status_code == 200:
                candidates = resp.json().get("candidates", [])
                if candidates and candidates[0].get("score", 0) >= 50:
                    loc = candidates[0]["location"]
                    lat, lng = float(loc["y"]), float(loc["x"])
                    if q == district_only:
                        lat += random.uniform(-0.004, 0.004)
                        lng += random.uniform(-0.004, 0.004)
                    return round(lat, 6), round(lng, 6)
        except Exception:
            pass
        time.sleep(0.1)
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

def fetch_nhi_csv(rid):
    url = f"https://info.nhi.gov.tw/api/iode0000s01/Dataset?rId={rid}"
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    for enc in ["utf-8-sig", "utf-8", "cp950"]:
        try:
            df = pd.read_csv(io.BytesIO(resp.content), encoding=enc)
            if not df.empty:
                return df
        except Exception:
            continue
    return pd.DataFrame()

def fetch_all_nhi_institutions():
    """直接呼叫健保署特約醫事機構查詢 API 抓取所有『居家護理所』與『居家醫療照護機構』"""
    nursing_list = []
    detail_dict = {}
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "https://info.nhi.gov.tw",
        "Referer": "https://info.nhi.gov.tw/INAE1000/INAE1030S01"
    })

    # 1. 抓取健保署特約醫事機構查詢系統（INAE1000S01）中「特約類別 = 居家護理所 (7)」與「呼吸照護所」
    hosp_api = "https://info.nhi.gov.tw/api/inae1000s01/GetHospList"
    for hosp_type in ["7", "8", "9", "A", "B"]:
        try:
            payload = {"HospType": hosp_type, "PageSize": 3000, "PageIndex": 1}
            resp = session.post(hosp_api, json=payload, timeout=20)
            if resp.status_code == 200:
                items = resp.json().get("Data", []) or resp.json().get("data", [])
                for item in items:
                    name = str(item.get("HospName") or item.get("醫事機構名稱") or "").strip()
                    if "護理" in name or "呼吸" in name or "居家" in name:
                        nursing_list.append({
                            "code": str(item.get("HospId") or item.get("醫事機構代碼") or "").strip(),
                            "name": name,
                            "address": str(item.get("Address") or item.get("地址") or "").strip(),
                            "phone": str(item.get("Tel") or item.get("電話") or "").strip()
                        })
        except Exception:
            continue

    # 2. 抓取居家醫療照護整合計畫查詢端點（INAE1030S01）取得各機構真實開辦服務與收案狀態
    hbmc_api = "https://info.nhi.gov.tw/api/inae1000s01/GetData"
    for idx, _ in enumerate(CITIES, start=1):
        try:
            payload = {"City": f"{idx:02d}", "PageSize": 2000, "PageIndex": 1}
            resp = session.post(hbmc_api, json=payload, timeout=15)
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

                    is_active_3m = bool(
                        rec.get("RecentCase") or rec.get("Active3M") or rec.get("近三個月有收案") or rec.get("IsActive")
                    )
                    detail_dict[name] = {"services": svcs, "active3Months": is_active_3m}

                    # 若此機構（如青禾、如己居護所）未在主表 CSV 中，一併加入 nursing_list
                    addr = str(rec.get("Address") or rec.get("醫事機構地址") or "").strip()
                    if addr:
                        nursing_list.append({
                            "code": str(rec.get("HospId") or rec.get("醫事機構代碼") or name).strip(),
                            "name": name,
                            "address": addr,
                            "phone": str(rec.get("Tel") or rec.get("醫事機構電話") or "").strip()
                        })
        except Exception:
            continue

    return nursing_list, detail_dict

def main():
    print("1. 下載健保署居家醫療整合團隊醫院/診所名冊...")
    df_hbmc = fetch_nhi_csv("A21030000I-D2000H-001")
    df_hbmc["is_main"] = df_hbmc["主責機構註記"].astype(str).str.strip() == "V"

    print("2. 嘗試下載健保署特約居家護理機構開放資料集（多組代碼備援）...")
    df_open_nursing = pd.DataFrame()
    for rid in ["A21030000I-D21004-001", "A21030000I-D21005-001", "A21030000I-D21007-001", "A21030000I-D20004-001"]:
        try:
            temp_df = fetch_nhi_csv(rid)
            if not temp_df.empty and any("護理" in str(v) for v in temp_df.iloc[:50].values.flatten()):
                df_open_nursing = temp_df
                print(f"成功取得居護所開放資料集：{rid}，共 {len(temp_df)} 筆")
                break
        except Exception:
            continue

    print("3. 同步健保署查詢系統之居護所名冊與近三個月收案狀態...")
    api_nursing_list, web_details = fetch_all_nhi_institutions()

    coord_cache = load_existing_cache()
    results = []
    seen_names = set()
    new_geocoded_count = 0

    # 處理主表醫院與診所
    df_sorted = df_hbmc.sort_values(by=["is_main", "醫事機構地址"], ascending=[False, True])
    for code, group in df_sorted.groupby("醫事機構代碼", sort=False):
        first_row = group.iloc[0]
        name = str(first_row["醫事機構名稱"]).strip()
        seen_names.add(name)
        raw_addr = str(first_row["醫事機構地址"]).strip()
        phone = str(first_row["醫事機構電話"]).strip()
        is_primary = bool(group["is_main"].any())
        teams = " / ".join(sorted(set(group["整合團隊名稱"].dropna().astype(str).str.strip())))

        if name in web_details:
            services = web_details[name]["services"] or ["居家醫療", "重度居家醫療"]
            active_3m = web_details[name]["active3Months"]
        else:
            if "醫學中心" in str(first_row.get("特約類別", "")) or "附設醫院" in name or "總醫院" in name or "紀念醫院" in name:
                services = ["居家醫療", "重度居家醫療", "安寧居家療護", "在宅急症照護"]
            else:
                services = ["居家醫療", "重度居家醫療"]
            active_3m = is_primary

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
                "active3Months": active_3m,
                "services": services
            })

    # 合併開放資料居護所與 API 抓到的居護所（青禾、如己、好康等）
    extra_records = []
    if not df_open_nursing.empty:
        name_col = next((c for c in df_open_nursing.columns if "名稱" in c), None)
        addr_col = next((c for c in df_open_nursing.columns if "地址" in c), None)
        tel_col = next((c for c in df_open_nursing.columns if "電話" in c), None)
        if name_col and addr_col:
            for _, r in df_open_nursing.iterrows():
                extra_records.append({
                    "name": str(r[name_col]).strip(),
                    "address": str(r[addr_col]).strip(),
                    "phone": str(r[tel_col]).strip() if tel_col else ""
                })
    extra_records.extend(api_nursing_list)

    for item in extra_records:
        name = item["name"]
        raw_addr = item["address"]
        if not name or not raw_addr or name in seen_names:
            continue
        seen_names.add(name)
        phone = item["phone"]

        if name in web_details:
            services = web_details[name]["services"] or (["居家呼吸照護"] if "呼吸" in name else ["居家醫療", "重度居家醫療", "安寧居家療護"])
            active_3m = web_details[name]["active3Months"]
        else:
            services = ["居家呼吸照護"] if "呼吸" in name else ["居家醫療", "重度居家醫療", "安寧居家療護"]
            active_3m = True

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
                "team": "特約居家護理所 / 呼吸照護所",
                "phone": phone,
                "city": city_m.group(1) if city_m else "",
                "district": city_m.group(2) if city_m else "",
                "address": raw_addr,
                "lat": lat,
                "lng": lng,
                "isPrimary": False,
                "active3Months": active_3m,
                "services": services
            })

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"更新完成！總計收錄 {len(results)} 筆（新增定位 {new_geocoded_count} 筆）")

if __name__ == "__main__":
    main()
