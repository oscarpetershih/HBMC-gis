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

def extract_services_for_clinic(group_df):
    """從該機構的所有資料列與欄位文字中，精準解析實際承作的居家照護項目"""
    services = set()
    # 將該機構所有列的所有欄位文字串接起來比對，確保不論欄位名稱為「照護類別」或「服務項目」都能抓到
    all_text = " ".join(group_df.fillna("").astype(str).values.flatten())

    if "重度" in all_text:
        services.add("重度居家醫療")
    if "安寧" in all_text:
        services.add("安寧居家療護")
    if "在宅急症" in all_text or "急症" in all_text:
        services.add("在宅急症照護")
    if "呼吸" in all_text:
        services.add("居家呼吸照護")
    if "藥事" in all_text:
        services.add("居家藥事照護")
    if "居家醫療" in all_text or not services:
        services.add("居家醫療")

    # 依固定順序排列標籤
    order = ["居家醫療", "重度居家醫療", "安寧居家療護", "在宅急症照護", "居家呼吸照護", "居家藥事照護"]
    return [s for s in order if s in services]

def main():
    print("開始從健保署開放資料平台下載最新居家醫療名冊...")
    csv_url = "https://info.nhi.gov.tw/api/iode0000s01/Dataset?rId=A21030000I-D2000H-001"
    resp = requests.get(csv_url, timeout=30)
    resp.raise_for_status()

    for enc in ["utf-8-sig", "utf-8", "cp950"]:
        try:
            df = pd.read_csv(io.BytesIO(resp.content), encoding=enc)
            break
        except Exception:
            continue

    print(f"成功下載原始資料，共 {len(df)} 筆紀錄，欄位：{list(df.columns)}")

    # 取得所有主責核心機構的醫事機構代碼
    main_codes = set(
        df[df["主責機構註記"].astype(str).str.strip() == "V"]["醫事機構代碼"].astype(str).str.strip()
    )
    df_filtered = df[df["醫事機構代碼"].astype(str).str.strip().isin(main_codes)].copy()

    coord_cache = load_existing_cache()
    results = []

    for code, group in df_filtered.groupby("醫事機構代碼"):
        first_row = group.iloc[0]
        name = str(first_row["醫事機構名稱"]).strip()
        raw_addr = str(first_row["醫事機構地址"]).strip()
        phone = str(first_row["醫事機構電話"]).strip()
        teams = " / ".join(sorted(set(group["整合團隊名稱"].dropna().astype(str).str.strip())))
        services = extract_services_for_clinic(group)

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
                "services": services
            })

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"更新完成！共寫入 {len(results)} 筆機構資料至 {OUTPUT_JSON}")

if __name__ == "__main__":
    main()
