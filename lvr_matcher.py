# -*- coding: utf-8 -*-
"""
內政部實價登錄下載、快取與鄰近交易比對模組
資料來源: 內政部不動產交易實價查詢服務網 (Open Data)
"""

import os
import io
import re
import csv
import ssl
import math
import zipfile
import sqlite3
import statistics
import urllib.request
import urllib.parse
from datetime import datetime
from typing import Dict, Any, Optional, List, Tuple

# 縣市與內政部實價登錄 CSV 代號對應表
COUNTY_CODE_MAP = {
    "臺北市": "a", "台北市": "a",
    "臺中市": "b", "台中市": "b",
    "基隆市": "c",
    "臺南市": "d", "台南市": "d",
    "高雄市": "e",
    "新北市": "f",
    "宜蘭縣": "g",
    "桃園市": "h",
    "嘉義市": "i",
    "新竹縣": "j",
    "苗栗縣": "k",
    "南投縣": "m",
    "彰化縣": "n",
    "新竹市": "o",
    "雲林縣": "p",
    "嘉義縣": "q",
    "屏東縣": "t",
    "花蓮縣": "u",
    "臺東縣": "v", "台東縣": "v",
    "金門縣": "w",
    "澎湖縣": "x",
    "連江縣": "z",
}

CODE_TO_COUNTY = {
    "a": "臺北市", "b": "臺中市", "c": "基隆市", "d": "臺南市",
    "e": "高雄市", "f": "新北市", "g": "宜蘭縣", "h": "桃園市",
    "i": "嘉義市", "j": "新竹縣", "k": "苗栗縣", "m": "南投縣",
    "n": "彰化縣", "o": "新竹市", "p": "雲林縣", "q": "嘉義縣",
    "t": "屏東縣", "u": "花蓮縣", "v": "臺東縣", "w": "金門縣",
    "x": "澎湖縣", "z": "連江縣",
}


class LvrMatcher:
    def __init__(self, data_dir: Optional[str] = None):
        if data_dir is None:
            data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
        self.data_dir = data_dir
        os.makedirs(self.data_dir, exist_ok=True)
        self.db_path = os.path.join(self.data_dir, "lvr_transactions.db")
        self._init_db()

    def _init_db(self):
        """初始化 SQLite 資料表與索引"""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    county TEXT,
                    town TEXT,
                    road TEXT,
                    address TEXT,
                    total_price REAL,
                    unit_price_sqm REAL,
                    unit_price_ping REAL,
                    building_area REAL,
                    deal_date TEXT,
                    deal_ym INTEGER DEFAULT 0,
                    building_type TEXT,
                    btype_cat TEXT DEFAULT '',
                    target_type TEXT,
                    note TEXT,
                    floor_level TEXT DEFAULT '',
                    total_floors TEXT DEFAULT '',
                    build_date TEXT DEFAULT '',
                    layout TEXT DEFAULT '',
                    parking_type TEXT DEFAULT '',
                    parking_area REAL DEFAULT 0,
                    parking_price REAL DEFAULT 0
                )
            """)
            # 檢查舊資料庫是否缺少新欄位，若缺少則自動補齊
            cursor.execute("PRAGMA table_info(transactions)")
            existing_cols = {row[1] for row in cursor.fetchall()}
            migrations = [
                ("floor_level", "TEXT DEFAULT ''"),
                ("total_floors", "TEXT DEFAULT ''"),
                ("deal_ym", "INTEGER DEFAULT 0"),
                ("btype_cat", "TEXT DEFAULT ''"),
                ("build_date", "TEXT DEFAULT ''"),
                ("layout", "TEXT DEFAULT ''"),
                ("parking_type", "TEXT DEFAULT ''"),
                ("parking_area", "REAL DEFAULT 0"),
                ("parking_price", "REAL DEFAULT 0"),
            ]
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    cursor.execute(f"ALTER TABLE transactions ADD COLUMN {col_name} {col_def}")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_county_town ON transactions(county, town)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_road ON transactions(county, town, road)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_county_town_btype ON transactions(county, town, btype_cat)")
            conn.commit()

    def download_and_import_season(self, season: str = "114S1", force_reload: bool = False):
        """
        下載並解壓縮特定季度的實價登錄資料，匯入 SQLite
        season: 例如 '114S1', '113S4'
        """
        zip_path = os.path.join(self.data_dir, f"lvr_{season}.zip")
        if not os.path.exists(zip_path) or force_reload:
            print(f"[實價登錄] 正在從內政部下載 {season} 季最新實價登錄資料包...")
            url = f"https://plvr.land.moi.gov.tw//DownloadSeason?season={season}&type=zip&fileName=lvr_landcsv.zip"
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})

            try:
                with urllib.request.urlopen(req, context=ctx, timeout=60) as resp:
                    content = resp.read()
                with open(zip_path, "wb") as f:
                    f.write(content)
                print(f"[實價登錄] {season} 實價資料下載成功 ({len(content) // 1024} KB)！")
            except Exception as e:
                print(f"[實價登錄] 下載失敗: {e}，將嘗試讀取現有資料庫快取。")
                return

        # 檢查資料庫是否已匯入過該季資料（含樓層、型態分類與日期正規化欄位）
        with sqlite3.connect(self.db_path) as conn:
            c = conn.cursor()
            c.execute("SELECT COUNT(*) FROM transactions")
            cnt = c.fetchone()[0]
            c.execute("SELECT COUNT(*) FROM transactions WHERE btype_cat IS NOT NULL AND btype_cat != '' AND deal_ym > 0")
            ready_cnt = c.fetchone()[0]
            if cnt > 1000 and ready_cnt > 1000 and not force_reload:
                print(f"[實價登錄] 本地已有 {cnt:,} 筆實價登錄成交紀錄（含 {ready_cnt:,} 筆正規化可比索引），直接使用本機索引。")
                return
            if cnt > 0 and (ready_cnt <= 1000 or force_reload):
                print("[實價登錄] 偵測到舊版資料庫缺少屋齡／車位／型態分類欄位，正在重新匯入以升級索引...")
                c.execute("DELETE FROM transactions")
                conn.commit()

        print(f"[實價登錄] 正在解析並匯入全國買賣交易資料...")
        try:
            with zipfile.ZipFile(zip_path, "r") as z:
                total_inserted = 0
                for fname in z.namelist():
                    # 抓取各縣市的買賣主表: [a-z]_lvr_land_a.csv
                    if re.match(r"^[a-z]_lvr_land_a\.csv$", fname):
                        code = fname[0]
                        county = CODE_TO_COUNTY.get(code, "未知")
                        count = self._import_csv_content(z.read(fname), county)
                        total_inserted += count
                print(f"[實價登錄] 成功建立全國實價登錄索引，共 {total_inserted:,} 筆交易！")
        except Exception as e:
            print(f"[實價登錄] 解析 ZIP 失敗: {e}")

    def _import_csv_content(self, raw_bytes: bytes, county: str) -> int:
        """解析單一縣市 CSV 並寫入 SQLite"""
        text = raw_bytes.decode("utf-8", errors="ignore")
        reader = csv.reader(text.splitlines())
        rows_to_insert = []

        try:
            next(reader)  # 跳過中文表頭
            next(reader)  # 跳過英文表頭
        except StopIteration:
            return 0

        for row in reader:
            if len(row) < 22:
                continue

            town = row[0].strip()
            target_type = row[1].strip()
            address = row[2].strip().replace("巿", "市")
            deal_date = row[7].strip()
            deal_ym = self._parse_roc_ym(deal_date)

            # 總價 (元)
            try:
                total_price = float(row[21].strip() or 0)
            except ValueError:
                total_price = 0.0

            # 單價 (元/平方公尺)
            unit_price_sqm = 0.0
            if len(row) > 22 and row[22].strip():
                try:
                    unit_price_sqm = float(row[22].strip())
                except ValueError:
                    unit_price_sqm = 0.0

            # 建物移轉總面積 (平方公尺 -> 坪)
            building_area_ping = 0.0
            if len(row) > 15 and row[15].strip():
                try:
                    building_area_ping = round(float(row[15].strip()) * 0.3025, 2)
                except ValueError:
                    building_area_ping = 0.0

            # 車位類別、車位面積與車位總價
            parking_type = row[23].strip() if len(row) > 23 else ""
            parking_area_ping = 0.0
            if len(row) > 24 and row[24].strip():
                try:
                    parking_area_ping = round(float(row[24].strip()) * 0.3025, 2)
                except ValueError:
                    parking_area_ping = 0.0
            parking_price = 0.0
            if len(row) > 25 and row[25].strip():
                try:
                    parking_price = float(row[25].strip())
                except ValueError:
                    parking_price = 0.0

            # P0-1 實登單價 (萬元/坪)：車位價應扣除後再計，無車位拆分資料時以總價÷建物坪數計算
            if building_area_ping > 0 and total_price > 0:
                if parking_price > 0 and parking_area_ping > 0 and (building_area_ping - parking_area_ping) > 1.0:
                    unit_price_ping = round(((total_price - parking_price) / (building_area_ping - parking_area_ping)) / 10000.0, 2)
                elif parking_price > 0 and total_price > parking_price:
                    unit_price_ping = round(((total_price - parking_price) / building_area_ping) / 10000.0, 2)
                elif unit_price_sqm > 0:
                    unit_price_ping = round((unit_price_sqm * 3.305785) / 10000.0, 2)
                else:
                    unit_price_ping = round((total_price / building_area_ping) / 10000.0, 2)
            elif unit_price_sqm > 0:
                unit_price_ping = round((unit_price_sqm * 3.305785) / 10000.0, 2)
            else:
                unit_price_ping = 0.0

            floor_level = row[9].strip() if len(row) > 9 else ""
            total_floors = row[10].strip() if len(row) > 10 else ""
            building_type = row[11].strip() if len(row) > 11 else ""
            build_date = row[14].strip() if len(row) > 14 else ""
            rooms = row[16].strip() if len(row) > 16 else ""
            halls = row[17].strip() if len(row) > 17 else ""
            baths = row[18].strip() if len(row) > 18 else ""
            layout = f"{rooms}房{halls}廳{baths}衛" if (rooms.isdigit() and int(rooms) > 0) else ""
            note = row[26].strip() if len(row) > 26 else ""

            btype_cat = self.classify_lvr_type(building_type, target_type, total_floors)

            # 提取路名
            road = self._extract_road(address)

            rows_to_insert.append((
                county, town, road, address, total_price,
                unit_price_sqm, unit_price_ping, building_area_ping,
                deal_date, deal_ym, building_type, btype_cat, target_type, note,
                floor_level, total_floors, build_date, layout,
                parking_type, parking_area_ping, parking_price
            ))

        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.executemany("""
                INSERT INTO transactions (
                    county, town, road, address, total_price,
                    unit_price_sqm, unit_price_ping, building_area,
                    deal_date, deal_ym, building_type, btype_cat, target_type, note,
                    floor_level, total_floors, build_date, layout,
                    parking_type, parking_area, parking_price
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, rows_to_insert)
            conn.commit()

        return len(rows_to_insert)

    @staticmethod
    def _extract_road(addr: str) -> str:
        """從門牌地址提取主要路/街/大道/段"""
        # 移除非路段前綴
        clean_addr = re.sub(r"^(.*?市|.*?縣)?(.*?區|.*?市|.*?鎮|.*?鄉)?", "", addr)
        m = re.search(r"([^,，\s號]+?(?:大道|[路街巷]|[\d一二三四五六七八九十]+段))", clean_addr)
        if m:
            return m.group(1).strip()
        # 地段名稱 (如德厚段)
        m_sec = re.search(r"([^,，\s號]+?段)", clean_addr)
        if m_sec:
            return m_sec.group(1).strip()
        return ""

    @staticmethod
    def _parse_roc_ym(date_str: str) -> int:
        """將民國年月日 (如 1140215) 轉為西元 YYYYMM (如 202502)；異常或未來日期回傳 0"""
        if not date_str:
            return 0
        s = re.sub(r"\D", "", str(date_str).strip())
        if len(s) == 7:
            roc_y = int(s[:3])
            m = int(s[3:5])
            d = int(s[5:7])
        elif len(s) == 6:
            roc_y = int(s[:2])
            m = int(s[2:4])
            d = int(s[4:6])
        else:
            return 0
        west_y = roc_y + 1911
        now = datetime.now()
        # 剔除明顯錯誤年份 (例如民國 85/89 年誤植) 或未來日期
        if west_y < 2015 or m < 1 or m > 12 or d < 1 or d > 31:
            return 0
        ym = west_y * 100 + m
        if ym > (now.year * 100 + now.month):
            return 0
        return ym

    @staticmethod
    def _calc_months_ago(ym: int) -> Optional[int]:
        """計算 YYYYMM 距今月數"""
        if not ym or ym < 200001:
            return None
        now = datetime.now()
        y, m = ym // 100, ym % 100
        diff = (now.year - y) * 12 + (now.month - m)
        return max(0, diff)

    @staticmethod
    def _calc_age_years(build_date: str) -> Optional[int]:
        """從建築完成年月 (如 0980512 或 10511) 估算屋齡"""
        if not build_date:
            return None
        s = re.sub(r"\D", "", str(build_date).strip())
        if len(s) >= 5:
            roc_y = int(s[:3]) if len(s) in (5, 7) else int(s[:2])
            west_y = roc_y + 1911
            now_y = datetime.now().year
            if 1945 <= west_y <= now_y:
                return max(0, now_y - west_y)
        return None

    @staticmethod
    def classify_lvr_type(building_type: str, target_type: str, total_floors: str = "") -> str:
        """將實價登錄標的歸類為統一可比型態：大樓 / 華廈 / 公寓 / 透天 / 土地 / 車位 / 其他"""
        bt = (building_type or "").strip()
        tt = (target_type or "").strip()
        if tt == "土地":
            return "土地"
        if tt == "車位":
            return "車位"
        if "透天" in bt:
            return "透天"
        if "住宅大樓" in bt or "辦公商業大樓" in bt:
            return "大樓"
        if "華廈" in bt:
            return "華廈"
        if "公寓" in bt:
            return "公寓"
        if "套房" in bt:
            tf = LvrMatcher._cn_to_int(re.sub(r"[^0-9０-９一二三四五六七八九十兩]", "", total_floors or ""))
            if tf and tf >= 11:
                return "大樓"
            if tf and tf >= 6:
                return "華廈"
            return "公寓"
        return "其他"

    def get_lvr_date_range(self, counties: Optional[List[str]] = None) -> Dict[str, Any]:
        """P0-8: 取得實登資料庫有效成交起訖年月與落後月數"""
        if counties is None:
            counties = ["臺南市", "高雄市"]
        with sqlite3.connect(self.db_path) as conn:
            c = conn.cursor()
            placeholders = ",".join("?" for _ in counties)
            c.execute(
                f"SELECT MIN(deal_ym), MAX(deal_ym), COUNT(*) FROM transactions "
                f"WHERE county IN ({placeholders}) AND deal_ym >= 202001 AND total_price >= 100000",
                counties,
            )
            row = c.fetchone()
        min_ym, max_ym, total_cnt = row if row else (0, 0, 0)

        def fmt_roc(ym: int) -> str:
            if not ym:
                return "—"
            return f"{(ym // 100) - 1911}/{ym % 100:02d}"

        months_lag = self._calc_months_ago(max_ym) if max_ym else None
        max_roc_zh = f"{(max_ym // 100) - 1911}年{max_ym % 100:02d}月" if max_ym else "—"
        return {
            "min_ym": min_ym or 0,
            "max_ym": max_ym or 0,
            "min_roc": fmt_roc(min_ym or 0),
            "max_roc": fmt_roc(max_ym or 0),
            "max_roc_zh": max_roc_zh,
            "months_lag": months_lag,
            "is_stale": bool(months_lag is not None and months_lag > 3),
            "valid_count": total_cnt or 0,
        }

    @staticmethod
    def _quartiles(values: List[float]) -> Tuple[float, float, float]:
        """計算 (Q1, Median, Q3)"""
        s = sorted(values)
        n = len(s)
        if n == 0:
            return (0.0, 0.0, 0.0)
        if n == 1:
            return (s[0], s[0], s[0])
        med = statistics.median(s)
        mid = n // 2
        lower = s[:mid]
        upper = s[mid:] if n % 2 == 0 else s[mid + 1:]
        q1 = statistics.median(lower) if lower else med
        q3 = statistics.median(upper) if upper else med
        return (q1, med, q3)

    def find_nearby_transactions(self, court_item: Dict[str, Any], limit: int = 5) -> Dict[str, Any]:
        """
        依專家規格書 P0-1 ~ P0-4 執行可比實價登錄比對：
        1. 同建物型態過濾（大樓/華廈/公寓/透天；土地/車位/未保存標示不可比）
        2. 總價 < 10萬、異常日期、坪數缺失直接剔除
        3. 坪數差 <= ±30% 計入中位數；單價偏離區域同型態中位數 ±70% 視為異常剔除
        4. 取近 3~5 筆可比明細，以法拍單價 ÷ 可比實登單價中位數 × 10 計算折數與四分位區間
        """
        county = court_item.get("county", "").replace("台", "臺")
        town = court_item.get("town", "")
        raw_addr = court_item.get("address", "")
        court_price = float(court_item.get("price") or 0.0)
        effective_ping = float(court_item.get("effective_ping") or 0.0)
        building_ping = float(court_item.get("building_ping") or 0.0)
        court_btype = court_item.get("btype_cat") or ""
        is_share = bool(court_item.get("is_share"))
        road = self._extract_road(raw_addr)

        def make_empty(status: str, reason: str, match_type: str = "無可比實登成交", court_unit: Optional[float] = None) -> Dict[str, Any]:
            return {
                "lvr_county": county,
                "lvr_address": reason,
                "lvr_price": 0.0,
                "lvr_price_str": "—",
                "lvr_unit_price": "—",
                "lvr_median_unit_price": None,
                "lvr_q1_unit_price": None,
                "lvr_q3_unit_price": None,
                "lvr_deal_date": "—",
                "lvr_months_ago": None,
                "lvr_is_old": False,
                "lvr_building_type": "—",
                "lvr_target_type": "—",
                "lvr_floor_raw": "",
                "lvr_total_floors_raw": "",
                "lvr_floor_info": None,
                "lvr_building_ping": None,
                "lvr_age_years": None,
                "lvr_layout": "",
                "lvr_includes_parking": False,
                "match_type": match_type,
                "comparable_status": status,  # ok / low_sample / abnormal / non_comparable / no_area / no_match
                "comparable_reason": reason,
                "sample_count": 0,
                "court_unit_price": court_unit,
                "discount_main": None,
                "discount_low": None,
                "discount_high": None,
                "diff_analysis": reason,
                "lvr_map_url": "",
                "comparable_list": [],
                "all_matches": [],
            }

        # P0-2: 土地 / 車位 / 未保存 / 共同使用部分 -> 標示「不可比」，不計算折數
        if court_btype in ("土地", "車位", "未保存", "不可比", ""):
            label_cat = court_btype or "非標準住宅"
            return make_empty("non_comparable", f"不可比（{label_cat}）", f"不可比 ({label_cat})")

        # P0-1: 建物坪數缺失或為 0 不計算折數
        if effective_ping <= 0 or court_price <= 0:
            return make_empty("no_area", "坪數資料不足，無法計算單價", "坪數資料不足")

        court_unit_price = round((court_price / effective_ping) / 10000.0, 2)

        # 查詢同縣市、同行政區、同型態之有效實登候選 (P0-2 + P0-3)
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT * FROM transactions
                WHERE county = ? AND town = ? AND btype_cat = ?
                  AND total_price >= 100000
                  AND building_area > 1.0
                  AND unit_price_ping > 0.5
                  AND deal_ym >= 202001
                ORDER BY deal_ym DESC
                LIMIT 300
                """,
                (county, town, court_btype),
            )
            district_rows = [dict(r) for r in cursor.fetchall()]

        if not district_rows:
            return make_empty("no_match", f"{town}無同型態（{court_btype}）可比實登成交", f"無可比實登 ({town}・{court_btype})", court_unit_price)

        # P0-3: 計算區域同型態單價中位數，剔除偏離 ±70% 之異常值
        all_units = [r["unit_price_ping"] for r in district_rows if r["unit_price_ping"] > 0]
        dist_med = statistics.median(all_units) if all_units else 0.0
        clean_rows = []
        for r in district_rows:
            up = r["unit_price_ping"]
            if dist_med > 0 and abs(up - dist_med) / dist_med > 0.70:
                continue
            clean_rows.append(r)

        if not clean_rows:
            return make_empty("no_match", f"{town}可比實登皆經異常值剔除", "無可比實登成交", court_unit_price)

        # P0-2: 坪數差 <= ±30% (以法拍建物總坪數為基準，持分案仍比較同建物規模之單價)
        ref_ping = building_ping if building_ping > 0 else effective_ping
        same_road_strict = []
        same_town_strict = []
        for r in clean_rows:
            lvr_ping = float(r.get("building_area") or 0.0)
            if lvr_ping <= 0:
                continue
            area_diff_ratio = abs(lvr_ping - ref_ping) / ref_ping
            if area_diff_ratio > 0.30:
                continue
            months_ago = self._calc_months_ago(int(r.get("deal_ym") or 0))
            is_old = bool(months_ago is not None and months_ago > 12)
            r["_area_diff_ratio"] = area_diff_ratio
            r["_months_ago"] = months_ago
            r["_is_old"] = is_old
            r["_same_road"] = bool(road and road in (r.get("road") or "") or (road and road in (r.get("address") or "")))
            if r["_same_road"]:
                same_road_strict.append(r)
            else:
                same_town_strict.append(r)

        # 排序規則：近 12 個月優先，其次同路段優先，再依坪數差與最新年月排序
        def sort_key(r: Dict[str, Any]):
            return (1 if r["_is_old"] else 0, 0 if r["_same_road"] else 1, round(r["_area_diff_ratio"], 2), -(r.get("deal_ym") or 0))

        valid_pool = sorted(same_road_strict + same_town_strict, key=sort_key)

        if not valid_pool:
            return make_empty("no_match", f"無可比實登成交（{town}・{court_btype}・坪數±30%內無樣本）", f"無可比實登 ({court_btype})", court_unit_price)

        # 計算中位數與四分位數 (P0-1, P0-4)
        pool_units = [r["unit_price_ping"] for r in valid_pool]
        q1, med, q3 = self._quartiles(pool_units)
        sample_count = len(valid_pool)

        discount_main = round((court_unit_price / med) * 10.0, 1) if med > 0 else None
        discount_low = round((court_unit_price / q3) * 10.0, 1) if q3 > 0 else discount_main
        discount_high = round((court_unit_price / q1) * 10.0, 1) if q1 > 0 else discount_main

        # P0-3 & P0-4 狀態判定
        share_tag = "（持分）" if is_share else ""
        if discount_main is None or discount_main > 15.0 or discount_main < 1.0:
            comp_status = "abnormal"
            diff_analysis = "資料異常，待人工確認"
        elif sample_count < 3:
            comp_status = "low_sample"
            diff_analysis = f"樣本不足 (n={sample_count})・約 {discount_main} 折{share_tag}"
        else:
            comp_status = "ok"
            if discount_low is not None and discount_high is not None and discount_low != discount_high:
                diff_analysis = f"約 {discount_main} 折{share_tag}（區間 {discount_low}–{discount_high} 折，n={sample_count}）"
            else:
                diff_analysis = f"約 {discount_main} 折{share_tag}（n={sample_count}）"

        # 組織 3~5 筆鄰近可比成交明細 (P0-4, P0-7, P0-8)
        top_comps = valid_pool[:limit]
        comparable_list = []
        for r in top_comps:
            ym = int(r.get("deal_ym") or 0)
            deal_date_str = f"{(ym // 100) - 1911}/{ym % 100:02d}" if ym else str(r.get("deal_date") or "—")
            addr_full = f"{r['town']} {r['address']}".strip()
            fl_info = self.parse_floor_info(r.get("floor_level") or "", r.get("total_floors") or "", addr_full)
            inc_parking = bool(("車位" in (r.get("target_type") or "") or r.get("parking_type")) and not (r.get("parking_price") or 0))
            comparable_list.append({
                "address": addr_full,
                "deal_date": deal_date_str,
                "months_ago": r["_months_ago"],
                "is_old": r["_is_old"],
                "total_price_str": f"{int(r['total_price']):,}",
                "building_ping": round(float(r["building_area"]), 1),
                "unit_price": round(float(r["unit_price_ping"]), 1),
                "age_years": self._calc_age_years(r.get("build_date") or ""),
                "floor_summary": fl_info["summary"] if fl_info else (r.get("floor_level") or "—"),
                "layout": r.get("layout") or "",
                "includes_parking": inc_parking,
                "same_road": r["_same_road"],
                "map_url": self.make_lvr_map_url(addr_full, r["county"]),
            })

        best = top_comps[0]
        best_comp = comparable_list[0]
        best_floor_info = self.parse_floor_info(
            floor_text=best.get("floor_level") or "",
            total_text=best.get("total_floors") or "",
            address=best_comp["address"],
        )
        road_cnt = len(same_road_strict)
        match_scope = f"同路段 {road_cnt} 筆 / {town}共 {sample_count} 筆（{court_btype}）" if road_cnt > 0 else f"{town}同型態 {sample_count} 筆（{court_btype}）"

        return {
            "lvr_county": best["county"],
            "lvr_address": best_comp["address"],
            "lvr_price": float(best["total_price"]),
            "lvr_price_str": best_comp["total_price_str"],
            "lvr_unit_price": f"{round(med, 1)} 萬/坪（中位數）",
            "lvr_median_unit_price": round(med, 2),
            "lvr_q1_unit_price": round(q1, 2),
            "lvr_q3_unit_price": round(q3, 2),
            "lvr_deal_date": best_comp["deal_date"],
            "lvr_months_ago": best_comp["months_ago"],
            "lvr_is_old": best_comp["is_old"],
            "lvr_building_type": best.get("building_type") or court_btype,
            "lvr_target_type": best.get("target_type") or "",
            "lvr_floor_raw": best.get("floor_level") or "",
            "lvr_total_floors_raw": best.get("total_floors") or "",
            "lvr_floor_info": best_floor_info,
            "lvr_building_ping": best_comp["building_ping"],
            "lvr_age_years": best_comp["age_years"],
            "lvr_layout": best_comp["layout"],
            "lvr_includes_parking": best_comp["includes_parking"],
            "match_type": match_scope,
            "comparable_status": comp_status,
            "comparable_reason": diff_analysis,
            "sample_count": sample_count,
            "court_unit_price": court_unit_price,
            "discount_main": None if comp_status == "abnormal" else discount_main,
            "discount_low": None if comp_status == "abnormal" else discount_low,
            "discount_high": None if comp_status == "abnormal" else discount_high,
            "diff_analysis": diff_analysis,
            "lvr_map_url": best_comp["map_url"],
            "comparable_list": comparable_list,
            "all_matches": top_comps,
        }

    @staticmethod
    def _cn_to_int(s: str) -> Optional[int]:
        """將中文數字或阿拉伯數字轉為整數（支援 1~99）"""
        if not s:
            return None
        s = s.strip()
        table = str.maketrans("０１２３４５６７８９", "0123456789")
        s = s.translate(table)
        if s.isdigit():
            return int(s)
        cn_map = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4,
                  "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
        if s == "十":
            return 10
        if "十" in s:
            parts = s.split("十", 1)
            tens = cn_map.get(parts[0], 1) if parts[0] else 1
            ones = cn_map.get(parts[1], 0) if parts[1] else 0
            return tens * 10 + ones
        if s in cn_map:
            return cn_map[s]
        return None

    @classmethod
    def parse_floor_info(cls, floor_text: str = "", total_text: str = "", address: str = "") -> Optional[Dict[str, Any]]:
        """解析建物總樓層數與標的物所在樓層，回傳供 3D 立體模型渲染的結構化資料"""
        total_floors = None
        if total_text:
            m_tot = re.search(r"([0-9０-９一二三四五六七八九十兩]+)\s*[層樓]?", total_text)
            if m_tot:
                total_floors = cls._cn_to_int(m_tot.group(1))

        target_floors: List[int] = []
        basement_floors = 0
        is_whole = False

        # 從移轉層次解析
        if floor_text:
            if "全" in floor_text:
                is_whole = True
            # 地下室
            for m_b in re.finditer(r"地下([0-9０-９一二三四五六七八九十兩]+)?[層樓]?", floor_text):
                b_num = cls._cn_to_int(m_b.group(1)) if m_b.group(1) else 1
                if b_num and b_num <= 10:
                    target_floors.append(-b_num)
                    basement_floors = max(basement_floors, b_num)
            # 地上樓層
            clean_ft = re.sub(r"地下[0-9０-９一二三四五六七八九十兩]*[層樓]?", "", floor_text)
            for m_f in re.finditer(r"([0-9０-９一二三四五六七八九十兩]+)\s*[層樓]", clean_ft):
                f_num = cls._cn_to_int(m_f.group(1))
                if f_num and 1 <= f_num <= 100:
                    target_floors.append(f_num)

        # 若移轉層次未解析出目標樓層，嘗試從門牌地址補抓
        if not target_floors and not is_whole and address:
            m_addr_b = re.search(r"號.*?地下([0-9０-９一二三四五六七八九十兩]+)?[層樓]?", address)
            if m_addr_b:
                b_num = cls._cn_to_int(m_addr_b.group(1)) if m_addr_b.group(1) else 1
                if b_num and b_num <= 10:
                    target_floors.append(-b_num)
                    basement_floors = max(basement_floors, b_num)
            m_addr_f = re.search(r"號.*?([0-9０-９一二三四五六七八九十兩]+)\s*[層樓F]", address)
            if m_addr_f:
                f_num = cls._cn_to_int(m_addr_f.group(1))
                if f_num and 1 <= f_num <= 100:
                    target_floors.append(f_num)

        if not total_floors or total_floors <= 0:
            return None

        if is_whole:
            target_floors = list(range(1, total_floors + 1))

        target_floors = sorted(set(target_floors))
        if target_floors:
            max_pos = max([f for f in target_floors if f > 0], default=0)
            if max_pos > total_floors:
                total_floors = max_pos

        # 格式化易讀標籤
        if is_whole:
            target_label = f"全棟 (1F~{total_floors}F)"
        elif target_floors:
            parts = [f"B{abs(f)}" if f < 0 else f"{f}F" for f in target_floors]
            target_label = "、".join(parts)
        else:
            target_label = "未指定樓層"

        return {
            "total_floors": total_floors,
            "basement_floors": basement_floors,
            "target_floors": target_floors,
            "is_whole": is_whole,
            "target_label": target_label,
            "summary": f"{target_label} / 共{total_floors}層"
        }

    @staticmethod
    def clean_lvr_address(address: str, county: str = "") -> str:
        """清洗實價登錄地址，去除樓層、地下室等，保留純門牌或地段號字串"""
        if not address or "尚無" in address:
            return ""

        target = address.strip()
        # 全形數字/英文字元轉半形
        table = str.maketrans(
            "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ",
            "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
        )
        target = target.translate(table)

        # 處理 '佳里區 臺南市佳里區延平路...' 或 '鹽水區 南港段479地號'
        m_town = re.match(r"^([^\s]+[區鄉鎮市])\s*(.*)$", target)
        if m_town:
            town_prefix = m_town.group(1)
            rest = m_town.group(2)
            if rest.startswith("臺南") or rest.startswith("台南") or rest.startswith("高雄"):
                target = rest
            else:
                target = f"{town_prefix}{rest}"

        target = target.replace("巿", "市").strip()

        # 補齊縣市名稱
        if county:
            clean_c = county.replace("台", "臺")
            if not target.startswith("臺南") and not target.startswith("台南") and not target.startswith("高雄"):
                target = clean_c + target

        # 移除括號備註
        target = re.sub(r"[\(（].*?[\)）]", "", target).strip()

        # 鎖定主門牌號碼，去除樓層、地下室等
        if "號" in target:
            target = re.sub(r"([0-9一二三四五六七八九十]+(?:之[0-9]+)?號)附[0-9]+.*$", r"\1", target)
            target = re.sub(r"([0-9]+號).*?[、,].*$", r"\1", target)
            target = re.sub(r"([0-9一二三四五六七八九十]+(?:之[0-9]+)?號)(?:[0-9一二三四五六七八九十]+樓|地下\w*層|頂層|頂樓|\d+F|\d+室|之\d+).*$", r"\1", target)
            target = re.sub(r"([0-9]+號).*$", r"\1", target)

        return target

    @classmethod
    def make_lvr_map_url(cls, address: str, county: str = "") -> str:
        """清洗實價登錄地址並產出 Google Maps 精準定位網址"""
        target = cls.clean_lvr_address(address, county)
        if not target:
            return ""
        encoded = urllib.parse.quote(target)
        return f"https://www.google.com/maps/search/?api=1&query={encoded}"


if __name__ == "__main__":
    matcher = LvrMatcher()
    matcher.download_and_import_season("114S1")
    # 測試比對
    test_court = {
        "county": "新北市",
        "town": "三重區",
        "section": "德厚段",
        "address": "新北市三重區中正北路27號11樓之2",
        "price": 14600000.0
    }
    res = matcher.find_nearby_transactions(test_court)
    print("比對結果:")
    print("實登縣市:", res["lvr_county"])
    print("實登住址:", res["lvr_address"])
    print("實登價格:", res["lvr_price_str"])
    print("比對分析:", res["diff_analysis"])
