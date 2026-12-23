# -*- coding: utf-8 -*-
"""
司法院法拍屋資訊爬蟲模組
官方網址: https://aomp109.judicial.gov.tw/judbp/wkw/WHD1A02.htm
"""

import os
import urllib.request
import urllib.parse
import http.cookiejar
import re
import json
import time
from typing import List, Dict, Any, Optional


class CourtAuctionCrawler:
    BASE_URL = "https://aomp109.judicial.gov.tw/judbp"
    V2_URL = f"{BASE_URL}/wkw/WHD1A02/V2.htm"
    QUERY_URL = f"{BASE_URL}/wkw/WHD1A02/QUERY.htm"

    def __init__(self, timeout: int = 20):
        self.timeout = timeout
        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": self.V2_URL,
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        }

    def _get_tokens(self) -> tuple[str, str]:
        """從 V2.htm 取得 Session Cookie 與 CSRF / Token"""
        req = urllib.request.Request(self.V2_URL, headers=self.headers)
        with self.opener.open(req, timeout=self.timeout) as resp:
            html = resp.read().decode("utf-8", errors="ignore")

        csrf_m = re.search(r'name=["\']_csrf["\'] value=["\']([^"\']+)["\']', html)
        token_m = re.search(r'name=["\']token["\'] value=["\']([^"\']+)["\']', html)

        csrf = csrf_m.group(1) if csrf_m else ""
        token = token_m.group(1) if token_m else ""
        return csrf, token

    def fetch_auctions(
        self,
        court: str = "",
        county: str = "",
        proptype: str = "C52",  # C52: 房屋, C51: 土地, C51C52: 房地全部
        saletype: str = "1",   # 拍賣程序: 1=一般拍賣, 2=特別拍賣 (不可為空)
        max_pages: int = 5,
        page_size: int = 20,
    ) -> List[Dict[str, Any]]:
        """
        抓取司法院法拍公告清單
        """
        target_name = court or county or "全國"
        print(f"[法院爬蟲] 正在連接司法院拍賣公告系統 (目標: {target_name})...")
        try:
            csrf, token = self._get_tokens()
        except Exception as e:
            print(f"[法院爬蟲] 取得 Session 失敗: {e}")
            return []

        all_items: List[Dict[str, Any]] = []

        for page in range(1, max_pages + 1):
            print(f"[法院爬蟲] 正在查詢第 {page}/{max_pages} 頁法拍資料 (每頁 {page_size} 筆)...")
            payload = {
                "gov": "",
                "crtnm": "",
                "court": court,
                "county": county,
                "town": "",
                "proptype": proptype,
                "saletype": saletype,
                "keyword": "",
                "saledate1": "",
                "saledate2": "",
                "minprice1": "",
                "minprice2": "",
                "saleno": "",
                "crmyy": "",
                "crmid": "",
                "crmno": "",
                "dpt": "",
                "comm_yn": "",
                "stopitem": "",
                "sec": "",
                "rrange": "",
                "area1": "",
                "area2": "",
                "debtor": "",
                "checkyn": "",
                "emptyyn": "",
                "ttitle": "",
                "sorted_column": "A.SALEDATE,A.CRMYY,A.CRMID,A.CRMNO,A.SALENO,A.ROWID",
                "sorted_type": "ASC",
                "_ORDER_BY": "",
                "pageNum": str(page),
                "pageSize": str(page_size),
                "token": token,
                "_csrf": csrf,
            }

            data_encoded = urllib.parse.urlencode(payload).encode("utf-8")
            post_headers = dict(self.headers)
            post_headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
            post_headers["Origin"] = "https://aomp109.judicial.gov.tw"

            req_post = urllib.request.Request(self.QUERY_URL, data=data_encoded, headers=post_headers)

            try:
                with self.opener.open(req_post, timeout=self.timeout) as resp:
                    resp_data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            except Exception as e:
                print(f"[法院爬蟲] 第 {page} 頁請求失敗: {e}")
                break

            records = resp_data.get("data", [])
            if not records:
                print(f"[法院爬蟲] 無更多資料或已達最後一頁。")
                break

            for rec in records:
                parsed = self._parse_record(rec)
                if parsed:
                    all_items.append(parsed)

            total_pages = resp_data.get("pageInfo", {}).get("totalPage", page)
            if page >= total_pages:
                break

            time.sleep(1.0)  # 禮貌防禦，避免過度請求

        print(f"[法院爬蟲] 成功擷取 {len(all_items)} 筆法拍物件！")
        return all_items

    def fetch_tainan_kaohsiung_auctions(
        self,
        max_pages_per_court: int = 2,
        page_size: int = 20,
        proptype: str = "C52"
    ) -> List[Dict[str, Any]]:
        """
        專屬抓取直轄市「臺南市」與「高雄市」之法拍屋資料
        涵蓋: 臺灣臺南地方法院(TND)、臺灣高雄地方法院(KSD)、臺灣橋頭地方法院(CTD)
        """
        courts = [
            ("TND", "臺灣臺南地方法院"),
            ("KSD", "臺灣高雄地方法院"),
            ("CTD", "臺灣橋頭地方法院(高雄北區)")
        ]
        all_results = []
        for court_code, court_name in courts:
            print(f"\n[直轄市專案] 正在抓取【{court_name}】最新法拍公告...")
            items = self.fetch_auctions(
                court=court_code,
                proptype=proptype,
                max_pages=max_pages_per_court,
                page_size=page_size
            )
            for it in items:
                # 嚴格篩選僅保留臺南市與高雄市
                clean_c = it["county"].replace("台", "臺")
                if clean_c in ["臺南市", "高雄市"]:
                    it["county"] = clean_c
                    all_results.append(it)

        # 依案號與住址去重
        unique_results = []
        seen = set()
        for r in all_results:
            key = (r["county"], r["address"], r["case_no"])
            if key not in seen:
                seen.add(key)
                unique_results.append(r)

        print(f"\n[直轄市專案] 臺南市與高雄市法拍資料抓取完成，共 {len(unique_results)} 筆！")
        return unique_results

    def _parse_record(self, raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """清理與規範化單筆法拍資料"""
        county = (raw.get("hsimun") or "").strip().replace("巿", "市").replace("台", "臺")
        town = (raw.get("ctmd") or "").strip()
        address = (raw.get("budadd") or "").strip().replace("巿", "市")
        sec = (raw.get("sec") or "").strip()

        # 如果住址為空但有土地坐落
        if not address:
            address = f"{county}{town}{sec}" + (raw.get("landno") or "")
        # A8: 若地址缺少縣市或行政區前綴（且非「同上」），補齊縣市行政區以利搜尋
        if address and not address.startswith("同上") and not address.startswith("未"):
            if county and not (address.startswith("臺南") or address.startswith("台南") or address.startswith("高雄")):
                if town and not address.startswith(town):
                    address = f"{county}{town}{address}"
                else:
                    address = f"{county}{address}"

        clean_county = county

        # 拍賣底價
        summinprc = raw.get("summinprc") or 0
        try:
            price_val = float(summinprc)
        except (ValueError, TypeError):
            price_val = 0.0

        # 格式化價格 (新台幣元)
        price_str = raw.get("summinprcstr") or f"{int(price_val):,}"

        # 拍次
        saleno = str(raw.get("saleno") or "")
        sale_round_str = f"第{saleno}拍" if saleno else "拍次未標明"

        # 拍賣日期 (民國年月日 -> 格式化與西元 ISO 日期供精準排序與剩餘天數計算)
        saledate = re.sub(r"\D", "", str(raw.get("saledate1") or raw.get("saledate") or ""))
        sale_date_iso = ""
        if len(saledate) == 7:  # e.g. 1151223 -> 115/12/23 & 2026-12-23
            date_formatted = f"{saledate[:3]}/{saledate[3:5]}/{saledate[5:]}"
            try:
                west_y = int(saledate[:3]) + 1911
                sale_date_iso = f"{west_y:04d}-{int(saledate[3:5]):02d}-{int(saledate[5:7]):02d}"
            except ValueError:
                sale_date_iso = ""
        else:
            date_formatted = saledate

        # 案號與標別 (P0-6 主鍵)
        crmyy = raw.get("crmyy") or ""
        crmid = raw.get("crmid") or ""
        crmno = raw.get("crmno") or ""
        case_no = f"{crmyy}年度{crmid}字第{crmno}號" if crmyy else (raw.get("crm") or "")
        batch_no = str(raw.get("batchno") or "").strip()

        # 點交情形
        checkyn = (raw.get("checkynstr") or "").strip()
        if not checkyn:
            checkyn = "點交" if raw.get("checkyn") == "Y" else "不點交"

        # 建物面積 (平方公尺 -> 坪) 與權利範圍
        try:
            btotal_sqm = float(raw.get("btotal") or 0)
        except (ValueError, TypeError):
            btotal_sqm = 0.0
        building_ping = round(btotal_sqm * 0.3025, 2) if btotal_sqm > 0 else 0.0
        rrange_raw = str(raw.get("rrange") or "").strip()

        filenm = (raw.get("filenm") or "").strip()
        doc_url = f"{self.BASE_URL}/wkw/WHD1A02/DO_VIEWPDF.htm?filenm={urllib.parse.quote(filenm)}" if filenm else ""

        return {
            "county": clean_county or county,
            "town": town,
            "section": sec,
            "address": address,
            "price": price_val,
            "price_str": price_str,
            "sale_round": sale_round_str,
            "sale_date": date_formatted,
            "sale_date_iso": sale_date_iso,
            "court_name": (raw.get("crtnm") or "").strip(),
            "case_no": case_no,
            "batch_no": batch_no,
            "check_status": checkyn,
            "building_area": btotal_sqm,
            "building_ping": building_ping,
            "rrange_raw": rrange_raw,
            "raw_id": raw.get("rowid") or "",
            "doc_filenm": filenm,
            "doc_url": doc_url,
            "google_map_url": self.make_google_map_url(address, clean_county or county, town),
        }

    @staticmethod
    def clean_court_address(address: str, county: str = "", town: str = "") -> str:
        """清洗法拍地址，去除樓層、室、地下室、附號與備註等，保留純門牌字串"""
        if not address:
            return f"{county}{town}"

        target = address.replace("巿", "市").strip()
        # 清除前綴 (例如: 未辦保存登記建物門牌:、未保存登記建物門牌: 等)
        target = re.sub(r'^(?:未[辦辦]?保存登記建物)?(?:門牌)?[:：]?', '', target).strip()
        # 移除括號備註 (例如 (未保存登記部分)、(未辦保存登記建物))
        target = re.sub(r'[\(（].*?[\)）]', '', target).strip()
        # 補齊縣市
        if county:
            clean_c = county.replace("台", "臺")
            if not target.startswith("臺南") and not target.startswith("台南") and not target.startswith("高雄"):
                target = clean_c + target

        # 處理附號: 2號附10 -> 2號
        target = re.sub(r'([0-9一二三四五六七八九十]+(?:之[0-9]+)?號)附[0-9]+.*$', r'\1', target)
        # 去除並列多門牌: 577號12樓之1、579號12樓之1 -> 577號
        target = re.sub(r'([0-9]+號).*?[、,].*$', r'\1', target)
        target = re.sub(r'([0-9]+(?:、[0-9]+)+號).*$', lambda m: m.group(1).split('、')[0] + '號', target)
        # 鎖定主門牌號碼，去除後方之樓層、地下室、頂樓、頂層、室、未保存登記等後綴
        target = re.sub(r'([0-9一二三四五六七八九十]+(?:之[0-9]+)?號)(?:[0-9一二三四五六七八九十]+樓|地下\w*層|頂層|頂樓|\d+F|\d+室|之\d+|未[辦辦]?保存登記.*).*$', r'\1', target)
        # 去除殘留頓號、逗號或贅詞
        target = re.sub(r'([0-9]+號).*$', r'\1', target)
        return target

    @classmethod
    def make_google_map_url(cls, address: str, county: str = "", town: str = "") -> str:
        """
        清洗法拍地址，去除樓層、室、地下室、附號與備註等，使 Google 地圖能精準掉落大紅圖釘 (Pin Marker)
        """
        target = cls.clean_court_address(address, county, town)
        encoded = urllib.parse.quote(target)
        return f"https://www.google.com/maps/search/?api=1&query={encoded}"

    def download_notice_pdf(self, filenm: str, save_path: str, csrf: str = "", token: str = "") -> bool:
        """
        透過 Session 與 VIEW.htm 驗證下載司法院公告 PDF 至本機
        """
        if not filenm:
            return False

        if not csrf or not token:
            csrf, token = self._get_tokens()

        try:
            # 1. 呼叫 VIEW.htm 取得存取權限
            view_url = f"{self.BASE_URL}/wkw/WHD1A02/VIEW.htm"
            post_headers = dict(self.headers)
            post_headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
            view_payload = urllib.parse.urlencode({"filenm": filenm, "token": token, "_csrf": csrf}).encode("utf-8")
            req_v = urllib.request.Request(view_url, data=view_payload, headers=post_headers)

            with self.opener.open(req_v, timeout=self.timeout) as r_v:
                res_v = json.loads(r_v.read().decode("utf-8", errors="ignore"))

            if res_v.get("status") != "SUCCESS":
                return False

            # 2. 下載 PDF 內容
            pdf_url = f"{self.BASE_URL}/wkw/WHD1A02/DO_VIEWPDF.htm?filenm={urllib.parse.quote(filenm)}"
            req_pdf = urllib.request.Request(pdf_url, headers=self.headers)
            with self.opener.open(req_pdf, timeout=self.timeout) as r_pdf:
                content = r_pdf.read()

            if len(content) > 500 and content.startswith(b"%PDF"):
                os.makedirs(os.path.dirname(os.path.abspath(save_path)), exist_ok=True)
                with open(save_path, "wb") as f_out:
                    f_out.write(content)
                return True
        except Exception as e:
            print(f"[法院爬蟲] 下載公告 PDF 失敗 ({filenm}): {e}")

        return False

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
    def extract_floor_info_from_pdf(cls, pdf_path: str, address: str = "") -> Optional[Dict[str, Any]]:
        """
        從已下載的法院公告 PDF 與法拍地址解析建物總樓層數與標的物所在樓層
        """
        total_floors: Optional[int] = None
        basement_floors = 0
        pdf_listed_floors: List[int] = []

        if pdf_path and os.path.exists(pdf_path):
            try:
                import pypdf
                reader = pypdf.PdfReader(pdf_path)
                full_text = "\n".join((p.extract_text() or "") for p in reader.pages)
                compact = re.sub(r"[ \t\u3000]+", "", full_text)

                # 1. 優先從附表「屋層數 / 建物式樣」找總樓層數 (例如: 5層樓房、12層樓、地上14層)
                tot_candidates: List[int] = []
                for m in re.finditer(r"(?:地上|共)?([0-9０-９一二三四五六七八九十兩]+)\s*層\s*(?:樓房|樓|式|建築|鋼筋|加強|磚造|鐵造|住商|住宅|公寓|大廈|大樓|商業|辦公)", compact):
                    val = cls._cn_to_int(m.group(1))
                    if val and 1 <= val <= 80:
                        tot_candidates.append(val)
                if tot_candidates:
                    total_floors = max(tot_candidates)

                # 2. 偵測地下層數
                for m_b in re.finditer(r"地下([0-9０-９一二三四五六七八九十兩]+)\s*層", compact):
                    val = cls._cn_to_int(m_b.group(1))
                    if val and 1 <= val <= 10:
                        basement_floors = max(basement_floors, val)

                # 3. 從「樓層面積」區塊 (如 一層: 39.65 二層: 55.40 ...) 捕捉各層數
                for m_fl in re.finditer(r"(?:^|\n)([0-9０-９一二三四五六七八九十兩]+)層[:：]\s*[0-9]+", compact):
                    val = cls._cn_to_int(m_fl.group(1))
                    if val and 1 <= val <= 80:
                        pdf_listed_floors.append(val)
                if pdf_listed_floors and not total_floors:
                    total_floors = max(pdf_listed_floors)
            except Exception:
                pass

        # 從法拍門牌地址解析標的物樓層
        target_floors: List[int] = []
        is_whole = False
        is_rooftop = False
        if address:
            if "頂層" in address or "頂樓" in address:
                is_rooftop = True
            for m_b in re.finditer(r"地下([0-9０-９一二三四五六七八九十兩]+)?[層樓室]?", address):
                b_num = cls._cn_to_int(m_b.group(1)) if m_b.group(1) else 1
                if b_num and 1 <= b_num <= 10:
                    target_floors.append(-b_num)
                    basement_floors = max(basement_floors, b_num)
            clean_addr = re.sub(r"地下[0-9０-９一二三四五六七八九十兩]*[層樓室]?", "", address)
            # A8 修正：正確匹配「五之1樓」-> 5F、「十樓之6」-> 10F，避免誤抓「之1」成為 1F
            for m_f in re.finditer(r"號[^號]*?([0-9０-９一二三四五六七八九十兩]+)(?:之[0-9０-９]+)?\s*[樓層F]", clean_addr):
                val = cls._cn_to_int(m_f.group(1))
                if val and 1 <= val <= 80:
                    target_floors.append(val)

        if not total_floors or total_floors <= 0:
            return None

        if is_rooftop and not target_floors:
            target_floors = [total_floors]

        if not target_floors:
            # 若地址未指定特定樓層，檢查 PDF 是否列出多層（透天全棟）或 1 層
            uniq_pdf = sorted(set(pdf_listed_floors))
            if len(uniq_pdf) >= 2 or total_floors <= 5:
                is_whole = True
                target_floors = list(range(1, total_floors + 1))
            elif len(uniq_pdf) == 1:
                target_floors = uniq_pdf

        target_floors = sorted(set(target_floors))
        max_pos = max([f for f in target_floors if f > 0], default=0)
        if max_pos > total_floors:
            total_floors = max_pos

        if is_whole:
            target_label = f"全棟 (1F~{total_floors}F)"
        elif is_rooftop and target_floors == [total_floors]:
            target_label = f"頂層 ({total_floors}F)"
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

    @classmethod
    def extract_pdf_details(cls, pdf_path: str, address: str = "") -> Dict[str, Any]:
        """
        P0-7: 從法院公告 PDF 解析保證金、投標時間、持分比例、使用情形與優先承買權
        """
        result: Dict[str, Any] = {
            "deposit": None,
            "deposit_str": "—",
            "bid_time": "—",
            "share_ratio": 1.0,
            "share_text": "全部",
            "is_share": False,
            "building_ping_pdf": 0.0,
            "usage_summary": "公告未載明",
            "preemption_note": "公告未載明",
        }
        if not pdf_path or not os.path.exists(pdf_path):
            return result

        try:
            import pypdf
            reader = pypdf.PdfReader(pdf_path)
            full_text = "\n".join((p.extract_text() or "") for p in reader.pages)
            compact = re.sub(r"[ \t\u3000]+", "", full_text)

            # 1. 保證金 (目標解析率 >= 95%)
            m_dep = re.search(r"保證金(?:金額)?(?:合計)?(?:為)?(?:新台幣|新臺幣)?[:：]?\s*([0-9,]+)\s*元", compact)
            if not m_dep:
                m_dep = re.search(r"保證金(?:新台幣|新臺幣)?[:：]?\s*([0-9,]+)", compact)
            if m_dep:
                dep_num = int(m_dep.group(1).replace(",", ""))
                if dep_num > 0:
                    result["deposit"] = dep_num
                    result["deposit_str"] = f"{dep_num:,}"

            # 2. 投標日期與時間
            m_time = re.search(r"(?:投標日期|開標日期|拍賣日期|訂於)[:：]?(?:中華民國|民國)?\d+年\d+月\d+日([上下]午[0-9點時分至到\-:：~～]+)", compact)
            if not m_time:
                m_time = re.search(r"([上下]午\d+[點時]\d*分?(?:至|到|-|~)[上下]?午?\d+[點時]\d*分?)", compact)
            if m_time:
                result["bid_time"] = m_time.group(1)[:24]

            # 3. 持分比例 (權利範圍)
            if re.search(r"拍賣(?:標的)?(?:係|為|均係)?(?:不動產)?應有部[分份]", compact):
                result["is_share"] = True
            m_share = re.search(r"([0-9]+)分之([0-9]+)", compact)
            if m_share and not re.search(r"權利範圍\s*全部", compact):
                denom = int(m_share.group(1))
                numer = int(m_share.group(2))
                if denom > 1 and 0 < numer < denom:
                    # 若文中明確提到應有部分，或權利範圍欄位不是全部
                    if result["is_share"] or "持分" in compact or "共有人" in compact:
                        result["share_ratio"] = round(numer / denom, 4)
                        result["share_text"] = f"{denom}分之{numer}"
                        result["is_share"] = True

            # 4. PDF 建物合計面積 (平方公尺 -> 坪)
            m_area = re.search(r"合計[:：]([0-9]+(?:\.[0-9]+)?)", compact)
            if m_area:
                sqm = float(m_area.group(1))
                if 1.0 <= sqm <= 50000.0:
                    result["building_ping_pdf"] = round(sqm * 0.3025, 2)

            # 5. 使用情形摘要
            m_use = re.search(r"使用情形\s*([^\n]{6,120}(?:\n[^\n]{1,60})?)", full_text)
            if m_use:
                use_clean = re.sub(r"\s+", "", m_use.group(1))
                use_clean = re.split(r"備註|一、", use_clean)[0].strip()
                if use_clean:
                    result["usage_summary"] = (use_clean[:72] + "…") if len(use_clean) > 72 else use_clean

            # 6. 優先承買權
            if re.search(r"無優先承[買購]權", compact):
                result["preemption_note"] = "無優先承買權"
            elif re.search(r"優先承[買購]權", compact):
                result["preemption_note"] = "有優先承買權（詳公告）"
        except Exception:
            pass

        return result

    @staticmethod
    def classify_court_type(address: str, floor_info: Optional[Dict[str, Any]]) -> str:
        """P0-2: 依建物樓高與地址分類法拍物件型態：大樓 / 華廈 / 公寓 / 透天 / 車位 / 未保存 / 土地 / 不可比"""
        addr = address or ""
        if "共同使用部分" in addr or "同上" in addr:
            return "不可比"
        if ("未保存登記" in addr or "未辦保存登記" in addr) and "號" not in addr:
            return "未保存"
        if "地號" in addr and "號" not in addr.replace("地號", ""):
            return "土地"
        if floor_info:
            tf = floor_info.get("total_floors") or 0
            t_floors = floor_info.get("target_floors") or []
            if t_floors and all(f < 0 for f in t_floors):
                return "車位"
            if tf >= 11:
                return "大樓"
            if 6 <= tf <= 10:
                return "華廈"
            if 1 <= tf <= 5:
                if floor_info.get("is_whole") or tf == 1:
                    return "透天"
                return "公寓"
        return "不可比"


if __name__ == "__main__":
    crawler = CourtAuctionCrawler()
    results = crawler.fetch_auctions(max_pages=1, page_size=5)
    for r in results:
        print(f"[{r['county']}] {r['address']} | 底價: {r['price_str']} 元 ({r['sale_round']})")
