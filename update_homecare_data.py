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

def clean_address(addr):
    half = "".join(
        chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else (" " if ord(c) == 0x3000 else c)
        for c in str(addr)
    )
    cleaned = re.sub(r"\(.*?\)", "", half).strip()
    cleaned = re.sub(r"[;；].*$", "", cleaned).strip()
    cleaned = re.sub(r"、\d+號", "號", cleaned).strip()
    cleaned = re.sub(r"\d+樓.*$\vert{}B\d+.*$", "", cleaned).strip()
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
        time.sleep(0.08)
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
    resp = requests.get(url, timeout=45)
    resp.raise_for_status()
    for enc in ["utf-8-sig", "utf-8", "cp950"]:
        try:
            df = pd.read_csv(io.BytesIO(resp.content), encoding=enc, dtype=str)
            if not df.empty:
                return df
        except Exception:
            continue
    return pd.DataFrame()

def discover_nursing_datasets():
    """從健保署開放資料目錄自動搜尋『居家護理』與『呼吸照護』的真實資料集編號"""
    found_rids = set()
    # 常見健保特約居家護理機構 / 呼吸照護所已知資料集編號備援
    candidate_rids = [
        "A21030000I-D21008-001",
        "A21030000I-D21009-001",
        "A21030000I-D2100A-001",
        "A21030000I-D2100B-001",
        "A21030000I-D2100C-001",
        "A21030000I-D2100D-001",
        "A21030000I-D2100E-001",
        "A21030000I-D2100F-001",
        "A21030000I-D2100G-001",
    ]
    found_rids.update(candidate_rids)

    # 嘗試從開放資料目錄 API 動態擷取所有標題含「居家護理」或「呼吸照護」的 rId
    try:
        catalog_url = "https://info.nhi.gov.tw/api/iode0000s01/DatasetList"
        resp = requests.get(catalog_url, timeout=20)
        if resp.status_code == 200:
            text = resp.text
            matches = re.findall(r"A21030000I-[A-Z0-9]{6}-\d{3}", text)
            for m in matches:
                if m.startswith("A21030000I-D2"):
                    found_rids.add(m)
    except Exception as e:
        print(f"目錄查詢略過: {e}")

    dfs = []
    for rid in sorted(found_rids):
        if rid == "A21030000I-D2000H-001":
            continue
        try:
            df = fetch_nhi_csv(rid)
            if not df.empty:
                sample_text = " ".join(df.iloc[:30].fillna("").astype(str).values.flatten())
                if "居家護理" in sample_text or "呼吸照護" in sample_text:
                    print(f"成功匹配到居護/呼吸照護資料集：{rid}（共 {len(df)} 筆）")
                    dfs.append(df)
        except Exception:
            continue

    return pd.concat(dfs, ignore_index=True) if dfs else pd.DataFrame()

def main():
    print("1. 下載健保署居家醫療照護整合團隊名冊（醫院/診所）...")
    df_hbmc = fetch_nhi_csv("A21030000I-D2000H-001")
    df_hbmc["is_main"] = df_hbmc["主責機構註記"].astype(str).str.strip() == "V"

    print("2. 自動偵測並下載健保署特約居家護理所／呼吸照護所名冊...")
    df_nursing = discover_nursing_datasets()

    coord_cache = load_existing_cache()
    results = []
    seen_codes = set()
    new_geocoded_count = 0

    # 處理 2,944 家醫院與診所
    df_sorted = df_hbmc.sort_values(by=["is_main", "醫事機構地址"], ascending=[False, True])
    for code, group in df_sorted.groupby("醫事機構代碼", sort=False):
        code_str = str(code).strip()
        seen_codes.add(code_str)
        first_row = group.iloc[0]
        name = str(first_row["醫事機構名稱"]).strip()
        raw_addr = str(first_row["醫事機構地址"]).strip()
        phone = str(first_row["醫事機構電話"]).strip()
        is_primary = bool(group["is_main"].any())
        teams = " / ".join(sorted(set(group["整合團隊名稱"].dropna().astype(str).str.strip())))

        if "醫學中心" in str(first_row.get("特約類別", "")) or "附設醫院" in name or "總醫院" in name or "紀念醫院" in name:
            services = ["居家醫療", "重度居家醫療", "安寧居家療護", "在宅急症照護"]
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
                "active3Months": is_primary,
                "services": services
            })

    # 合併所有自動偵測到的居家護理所與呼吸照護所（含青禾、如己、好康等）
    if not df_nursing.empty:
        code_col = next((c for c in df_nursing.columns if "代碼" in c), None)
        name_col = next((c for c in df_nursing.columns if "名稱" in c), None)
        addr_col = next((c for c in df_nursing.columns if "地址" in c), None)
        tel_col = next((c for c in df_nursing.columns if "電話" in c), None)
        type_col = next((c for c in df_nursing.columns if "型態" in c or "類別" in c), None)

        if code_col and name_col and addr_col:
            for _, row in df_nursing.iterrows():
                code_str = str(row[code_col]).strip()
                if not code_str or code_str in seen_codes:
                    continue
                name = str(row[name_col]).strip()
                inst_type = str(row[type_col]).strip() if type_col else ""

                is_nursing = (
                    code_str.startswith("74")
                    or "居家護理" in name
                    or "居家護理" in inst_type
                    or "呼吸照護" in name
                    or "呼吸照護" in inst_type
                )
                if not is_nursing:
                    continue

                seen_codes.add(code_str)
                raw_addr = str(row[addr_col]).strip()
                phone = str(row[tel_col]).strip() if tel_col else ""

                if "呼吸" in name or "呼吸" in inst_type:
                    services = ["居家呼吸照護"]
                else:
                    services = ["居家醫療", "重度居家醫療", "安寧居家療護"]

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
                        "team": "健保特約居家護理所 / 呼吸照護所",
                        "phone": phone,
                        "city": city_m.group(1) if city_m else "",
                        "district": city_m.group(2) if city_m else "",
                        "address": raw_addr,
                        "lat": lat,
                        "lng": lng,
                        "isPrimary": False,
                        "active3Months": True,
                        "services": services
                    })

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"更新完成！總計收錄 {len(results)} 筆（新增定位 {new_geocoded_count} 筆）")

if __name__ == "__main__":
    main()
