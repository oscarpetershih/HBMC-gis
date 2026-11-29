import io
import json
import os
import random
import re
import time
import urllib.parse
import pandas as pd
import requests
from playwright.sync_api import sync_playwright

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

def fetch_nhi_via_browser():
    """使用真實瀏覽器開啟健保署查詢系統，攔截所有回傳的居家醫療與居護所名單"""
    captured_records = []
    print("啟動無頭瀏覽器連線健保署查詢系統 (INAE1030S01)...")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36"
            )
            page = context.new_page()

            def handle_response(response):
                if "api/" in response.url and response.status == 200:
                    try:
                        data = response.json()
                        items = None
                        if isinstance(data, dict):
                            items = data.get("Data") or data.get("data") or data.get("Result") or data.get("result")
                        elif isinstance(data, list):
                            items = data
                        if isinstance(items, list) and len(items) > 0:
                            sample = str(items[0])
                            if "機構" in sample or "Hosp" in sample or "地址" in sample or "Address" in sample:
                                captured_records.extend(items)
                    except Exception:
                        pass

            page.on("response", handle_response)
            page.goto("https://info.nhi.gov.tw/INAE1000/INAE1030S01", wait_until="networkidle", timeout=60000)
            page.wait_for_timeout(3000)

            # 嘗試點擊「查詢」按鈕觸發全台灣資料載入
            for btn_text in ["查詢", "搜尋", "送出"]:
                btn = page.locator(f"button:has-text('{btn_text}')").first
                if btn.count() > 0:
                    btn.click()
                    page.wait_for_timeout(5000)
                    break

            # 嘗試切換「每頁顯示筆數」為最大（如 100 或 500 或全部）以取得完整清冊
            page.evaluate("""() => {
                const selects = document.querySelectorAll('select');
                selects.forEach(s => {
                    for (let i = s.options.length - 1; i >= 0; i--) {
                        if (parseInt(s.options[i].value) >= 100 || s.options[i].text.includes('全')) {
                            s.selectedIndex = i;
                            s.dispatchEvent(new Event('change', { bubbles: true }));
                            break;
                        }
                    }
                });
            }""")
            page.wait_for_timeout(4000)

            # 逐頁翻頁抓取所有居護所與院所（最多翻 60 頁）
            for _ in range(60):
                next_btn = page.locator("li.next:not(.disabled) a, button:has-text('下一頁'):not([disabled]), a:has-text('下一頁')").first
                if next_btn.count() > 0 and next_btn.is_visible():
                    next_btn.click()
                    page.wait_for_timeout(1500)
                else:
                    break

            # 若表格已渲染在 DOM 中，直接解析表格文字作為雙重保障
            rows = page.locator("table tbody tr").all()
            for r in rows:
                cols = [c.inner_text().strip() for c in r.locator("td").all()]
                if len(cols) >= 4:
                    captured_records.append({"_raw_cols": cols})

            browser.close()
    except Exception as e:
        print(f"瀏覽器擷取異常: {e}")

    print(f"瀏覽器共攔截到 {len(captured_records)} 筆原始紀錄")
    return captured_records

def main():
    print("1. 下載健保署開放資料 CSV（既有 2,944 家醫院與診所）...")
    csv_url = "https://info.nhi.gov.tw/api/iode0000s01/Dataset?rId=A21030000I-D2000H-001"
    resp = requests.get(csv_url, timeout=30)
    for enc in ["utf-8-sig", "utf-8", "cp950"]:
        try:
            df_hbmc = pd.read_csv(io.BytesIO(resp.content), encoding=enc)
            break
        except Exception:
            continue
    df_hbmc["is_main"] = df_hbmc["主責機構註記"].astype(str).str.strip() == "V"

    print("2. 透過無頭瀏覽器抓取健保署完整居護所、呼吸照護所與收案狀態...")
    browser_items = fetch_nhi_via_browser()

    web_details = {}
    extra_nursing = []

    for rec in browser_items:
        if "_raw_cols" in rec:
            cols = rec["_raw_cols"]
            # 健保署表格欄位順序：團隊名稱(0), 機構名稱(1), 電話(2), 地址(3), 居家(4), 重度(5), 安寧(6), 呼吸(7), 中醫(8), 藥事(9), 急症(10), 近三月收案(11)
            team_txt = cols[0] if len(cols) > 0 else ""
            name = cols[1].strip() if len(cols) > 1 else ""
            phone = cols[2].strip() if len(cols) > 2 else ""
            addr = re.sub(r"（地圖）|\(地圖\)", "", cols[3]).strip() if len(cols) > 3 else ""
            if not name or not addr:
                continue
            svcs = []
            if len(cols) > 4 and ("✓" in cols[4] or "V" in cols[4] or "✔" in cols[4]): svcs.append("居家醫療")
            if len(cols) > 5 and ("✓" in cols[5] or "V" in cols[5] or "✔" in cols[5]): svcs.append("重度居家醫療")
            if len(cols) > 6 and ("✓" in cols[6] or "V" in cols[6] or "✔" in cols[6]): svcs.append("安寧居家療護")
            if len(cols) > 7 and ("✓" in cols[7] or "V" in cols[7] or "✔" in cols[7]): svcs.append("居家呼吸照護")
            if len(cols) > 9 and ("✓" in cols[9] or "V" in cols[9] or "✔" in cols[9]): svcs.append("居家藥事照護")
            if len(cols) > 10 and ("✓" in cols[10] or "V" in cols[10] or "✔" in cols[10]): svcs.append("在宅急症照護")
            is_active = len(cols) > 11 and ("✓" in cols[11] or "V" in cols[11] or "✔" in cols[11])

            web_details[name] = {"services": svcs, "active3Months": is_active, "team": team_txt}
            extra_nursing.append({"name": name, "address": addr, "phone": phone, "team": team_txt})
        else:
            name = str(rec.get("HospName") or rec.get("醫事機構名稱") or "").strip()
            addr = str(rec.get("Address") or rec.get("醫事機構地址") or "").strip()
            phone = str(rec.get("Tel") or rec.get("醫事機構電話") or "").strip()
            team_txt = str(rec.get("TeamName") or rec.get("整合團隊名稱") or "特約居家照護機構").strip()
            if not name or not addr:
                continue
            svcs = []
            if rec.get("HomeCare") or rec.get("居家醫療"): svcs.append("居家醫療")
            if rec.get("SevereHomeCare") or rec.get("重度居家醫療"): svcs.append("重度居家醫療")
            if rec.get("Hospice") or rec.get("安寧居家療護"): svcs.append("安寧居家療護")
            if rec.get("RespCare") or rec.get("居家呼吸照護"): svcs.append("居家呼吸照護")
            if rec.get("PharmCare") or rec.get("居家藥事照護"): svcs.append("居家藥事照護")
            if rec.get("AcuteHomeCare") or rec.get("在宅急症照護"): svcs.append("在宅急症照護")
            is_active = bool(rec.get("RecentCase") or rec.get("Active3M") or rec.get("近三個月有收案") or rec.get("IsActive"))

            web_details[name] = {"services": svcs, "active3Months": is_active, "team": team_txt}
            extra_nursing.append({"name": name, "address": addr, "phone": phone, "team": team_txt})

    coord_cache = load_existing_cache()
    results = []
    seen_names = set()
    new_geocoded_count = 0

    # 先合併既有的 2,944 家醫院與診所
    df_sorted = df_hbmc.sort_values(by=["is_main", "醫事機構地址"], ascending=[False, True])
    for _, group in df_sorted.groupby("醫事機構代碼", sort=False):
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

    # 加入瀏覽器抓到的居家護理所、呼吸照護所（青禾、如己、好康等）
    for item in extra_nursing:
        name = item["name"]
        raw_addr = item["address"]
        if name in seen_names:
            continue
        seen_names.add(name)
        phone = item["phone"]
        teams = item["team"] or "特約居家護理所 / 呼吸照護所"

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
                "team": teams,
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
