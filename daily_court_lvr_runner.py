# -*- coding: utf-8 -*-
"""
每日法院法拍屋與鄰近實價登錄比對整合主程式
1. 每天定時抓取法院法拍屋公告
2. 比對該案附近實價登錄成交行情
3. 產生相鄰兩欄對照報表 (CSV / Excel 與 HTML 視覺化互動儀表板)
4. 欄位格式嚴格遵循:
   - 欄位一 (法拍): 縣市 -> 住址 -> 法拍價格
   - 欄位二 (實價登錄): 縣市 -> 住址 -> 實價登錄價格
"""

import os
import sys
import csv
import json
import urllib.parse
import webbrowser
from datetime import datetime
from typing import List, Dict, Any

# 避免 Windows CP950 終端機印出特殊字元時報錯
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    from court_crawler import CourtAuctionCrawler
    from lvr_matcher import LvrMatcher
except ImportError:
    from taiwan_court_auction_lvr.court_crawler import CourtAuctionCrawler
    from taiwan_court_auction_lvr.lvr_matcher import LvrMatcher


class DailyCourtLvrRunner:
    def __init__(self, base_dir: str = None):
        if base_dir is None:
            base_dir = os.path.dirname(os.path.abspath(__file__))
        self.base_dir = base_dir
        self.output_dir = os.path.join(self.base_dir, "output")
        os.makedirs(self.output_dir, exist_ok=True)

        self.crawler = CourtAuctionCrawler()
        self.matcher = LvrMatcher()

    def run_daily_pipeline(
        self,
        max_pages: int = 3,
        page_size: int = 25,
        target_county: str = "",
        open_browser: bool = True
    ) -> Dict[str, Any]:
        """
        執行每日整合流程
        """
        today_str = datetime.now().strftime("%Y%m%d")
        now_display = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        print("=" * 65)
        print(f"[法院法拍屋 x 實價登錄] 臺南市與高雄市專屬比對系統啟動 [{now_display}]")
        print("=" * 65)

        # 1. 確保實價登錄資料庫已就緒
        print("\n[步驟 1/3] 檢驗內政部實價登錄資料庫 (臺南與高雄專區)...")
        self.matcher.download_and_import_season("114S1")

        # 2. 爬取司法院法拍公告 (僅針對臺南市與高雄市轄區地方法院)
        print(f"\n[步驟 2/3] 正在爬取臺南市與高雄市最新法拍公告 (涵蓋臺南地院、高雄地院、橋頭地院)...")
        if target_county in ["臺南市", "台南市"]:
            court_items = self.crawler.fetch_auctions(court="TND", proptype="C52", max_pages=max_pages, page_size=page_size)
            court_items = [it for it in court_items if it["county"].replace("台", "臺") == "臺南市"]
        elif target_county == "高雄市":
            ks_items = self.crawler.fetch_auctions(court="KSD", proptype="C52", max_pages=max_pages, page_size=page_size)
            ct_items = self.crawler.fetch_auctions(court="CTD", proptype="C52", max_pages=max_pages, page_size=page_size)
            court_items = [it for it in ks_items + ct_items if it["county"].replace("台", "臺") == "高雄市"]
        else:
            court_items = self.crawler.fetch_tainan_kaohsiung_auctions(max_pages_per_court=max_pages, page_size=page_size)

        if not court_items:
            print("⚠️ 未取得任何臺南市或高雄市法拍資料，可能是司法院網站維護或連線逾時。")
            return {"count": 0, "csv_path": "", "html_path": ""}

        # 3. P0-6 依「案號 + 標別」合併同一案件（主建物為主列，未保存/共同使用/附屬建物歸入子項）
        grouped_cases: Dict[tuple, List[Dict[str, Any]]] = {}
        case_order: List[tuple] = []
        for it in court_items:
            key = (it["county"], it["case_no"], it.get("batch_no") or "")
            if key not in grouped_cases:
                grouped_cases[key] = []
                case_order.append(key)
            grouped_cases[key].append(it)

        print(f"\n[步驟 3/3] 原始公告 {len(court_items)} 筆已依「案號+標別」合併為 {len(case_order)} 件獨立案件，正在下載公告 PDF、擷取關鍵欄位並以單價中位數比對可比實登...")
        combined_records = []
        docs_dir = os.path.join(self.base_dir, "docs")
        os.makedirs(docs_dir, exist_ok=True)
        csrf, token = self.crawler._get_tokens()
        pdf_details_cache: Dict[str, Dict[str, Any]] = {}

        def _is_sub_addr(addr: str) -> bool:
            return any(k in (addr or "") for k in ("同上", "共同使用部分", "未保存登記", "未辦保存登記", "共有部分"))

        for idx, case_key in enumerate(case_order, 1):
            group = grouped_cases[case_key]
            # 挑選主建物列：優先非子項且建物面積最大者
            group_sorted = sorted(
                group,
                key=lambda x: (1 if _is_sub_addr(x.get("address", "")) else 0, -(float(x.get("building_area") or 0)))
            )
            primary = group_sorted[0]
            subs_raw = group_sorted[1:]

            raw_addr = primary["address"]
            county = primary["county"]
            town = primary.get("town", "")
            map_url = self.crawler.make_google_map_url(raw_addr, county, town)

            # 下載法院公告公文 PDF 至 docs/ 資料夾並解析樓高與關鍵欄位 (P0-7)
            filenm = primary.get("doc_filenm", "")
            doc_relative_url = ""
            pdf_save_path = ""
            if filenm:
                safe_name = filenm.strip("/").replace("/", "_")
                pdf_save_path = os.path.join(docs_dir, safe_name)
                if not os.path.exists(pdf_save_path):
                    self.crawler.download_notice_pdf(filenm, pdf_save_path, csrf=csrf, token=token)
                if os.path.exists(pdf_save_path) and os.path.getsize(pdf_save_path) > 500:
                    doc_relative_url = f"docs/{safe_name}"

            if pdf_save_path and pdf_save_path in pdf_details_cache:
                pdf_details = pdf_details_cache[pdf_save_path]
            else:
                pdf_details = self.crawler.extract_pdf_details(pdf_save_path, raw_addr)
                if pdf_save_path:
                    pdf_details_cache[pdf_save_path] = pdf_details

            court_floor_info = self.crawler.extract_floor_info_from_pdf(pdf_save_path, raw_addr)
            btype_cat = self.crawler.classify_court_type(raw_addr, court_floor_info)

            # 計算主建物坪數與持分有效坪數 (P0-1, P0-6: 僅計主建物坪數，子項另行標示)
            building_ping = float(primary.get("building_ping") or 0.0)
            if building_ping <= 0 and pdf_details.get("building_ping_pdf", 0) > 0:
                building_ping = float(pdf_details["building_ping_pdf"])
            share_ratio = float(pdf_details.get("share_ratio") or 1.0)
            is_share = bool(pdf_details.get("is_share"))
            effective_ping = round(building_ping * share_ratio, 2) if building_ping > 0 else 0.0

            # 組織同案子項 (未保存登記、共同使用部分、附屬建物等)
            sub_items = []
            for s in subs_raw:
                s_ping = float(s.get("building_ping") or 0.0)
                sub_items.append({
                    "address": s.get("address", ""),
                    "building_ping": round(s_ping, 2) if s_ping > 0 else None,
                })

            # 傳入完整規格欄位進行可比實價登錄單價比對 (P0-1 ~ P0-4)
            enriched_court = dict(primary)
            enriched_court.update({
                "building_ping": building_ping,
                "effective_ping": effective_ping,
                "share_ratio": share_ratio,
                "is_share": is_share,
                "btype_cat": btype_cat,
            })
            lvr_match = self.matcher.find_nearby_transactions(enriched_court, limit=5)

            # 同時在 Google 地圖畫面上標示【法拍屋】與【鄰近實價登錄】兩點
            court_clean_addr = self.crawler.clean_court_address(raw_addr, county, town)
            lvr_clean_addr = self.matcher.clean_lvr_address(lvr_match["lvr_address"], lvr_match["lvr_county"]) if lvr_match.get("lvr_map_url") else ""
            if court_clean_addr and lvr_clean_addr:
                compare_map_url = f"https://www.google.com/maps/dir/?api=1&origin={urllib.parse.quote(court_clean_addr)}&destination={urllib.parse.quote(lvr_clean_addr)}&travelmode=walking"
            else:
                compare_map_url = ""

            court_unit_price = lvr_match.get("court_unit_price")
            if court_unit_price is None and effective_ping > 0 and primary["price"] > 0:
                court_unit_price = round((primary["price"] / effective_ping) / 10000.0, 2)

            combined = {
                # --- 【法拍資料區塊】(依序: 縣市 -> 住址 -> 法拍價格) ---
                "court_county": county,
                "court_town": town,
                "court_address": raw_addr,
                "court_price": primary["price"],
                "court_price_str": primary["price_str"],
                "court_unit_price": court_unit_price,
                "court_building_ping": round(building_ping, 2) if building_ping > 0 else None,
                "court_effective_ping": effective_ping if effective_ping > 0 else None,
                "court_share_text": pdf_details.get("share_text", "全部"),
                "court_is_share": is_share,
                "court_btype_cat": btype_cat,
                "court_deposit": pdf_details.get("deposit"),
                "court_deposit_str": pdf_details.get("deposit_str", "—"),
                "court_bid_time": pdf_details.get("bid_time", "—"),
                "court_usage_summary": pdf_details.get("usage_summary", "公告未載明"),
                "court_preemption": pdf_details.get("preemption_note", "公告未載明"),
                # 法拍補充
                "court_round": primary["sale_round"],
                "court_date": primary["sale_date"],
                "court_date_iso": primary.get("sale_date_iso", ""),
                "court_case_no": primary["case_no"],
                "court_batch_no": primary.get("batch_no", ""),
                "court_court_name": primary["court_name"],
                "court_check": primary["check_status"],
                "court_floor_info": court_floor_info,
                "sub_items": sub_items,
                "doc_filenm": filenm,
                "doc_url": doc_relative_url,
                "google_map_url": map_url,

                # --- 【實價登錄資料區塊】(依序: 縣市 -> 住址 -> 實價登錄價格) ---
                "lvr_county": lvr_match["lvr_county"],
                "lvr_address": lvr_match["lvr_address"],
                "lvr_price": lvr_match["lvr_price"],
                "lvr_price_str": lvr_match["lvr_price_str"],
                "lvr_unit_price": lvr_match["lvr_unit_price"],
                "lvr_median_unit_price": lvr_match.get("lvr_median_unit_price"),
                "lvr_q1_unit_price": lvr_match.get("lvr_q1_unit_price"),
                "lvr_q3_unit_price": lvr_match.get("lvr_q3_unit_price"),
                "lvr_deal_date": lvr_match["lvr_deal_date"],
                "lvr_months_ago": lvr_match.get("lvr_months_ago"),
                "lvr_is_old": lvr_match.get("lvr_is_old", False),
                "lvr_building_type": lvr_match["lvr_building_type"],
                "lvr_building_ping": lvr_match.get("lvr_building_ping"),
                "lvr_age_years": lvr_match.get("lvr_age_years"),
                "lvr_layout": lvr_match.get("lvr_layout", ""),
                "lvr_includes_parking": lvr_match.get("lvr_includes_parking", False),
                "lvr_floor_info": lvr_match.get("lvr_floor_info"),
                "lvr_match_type": lvr_match["match_type"],
                "comparable_status": lvr_match.get("comparable_status", "no_match"),
                "sample_count": lvr_match.get("sample_count", 0),
                "discount_main": lvr_match.get("discount_main"),
                "discount_low": lvr_match.get("discount_low"),
                "discount_high": lvr_match.get("discount_high"),
                "lvr_diff_analysis": lvr_match["diff_analysis"],
                "comparable_list": lvr_match.get("comparable_list", []),
                "lvr_map_url": lvr_match.get("lvr_map_url", ""),
                "compare_map_url": compare_map_url
            }
            combined_records.append(combined)

            if idx % 10 == 0 or idx == len(case_order):
                print(f"  -> 已比對並處理 {idx}/{len(case_order)} 件獨立案件...")

        # P0-9: 預設依投標日期升冪排序 (最近投標者在前)
        combined_records.sort(key=lambda r: (r.get("court_date_iso") or "9999-99-99", r.get("court_case_no") or ""))
        lvr_meta = self.matcher.get_lvr_date_range(["臺南市", "高雄市"])

        # 4. 產出現代化 HTML 雙欄視覺化報告 (內嵌完整比對資料，右上方保留 Excel 與 CSV 隨選下載按鈕)
        html_dated_path = os.path.join(self.output_dir, f"法拍與實價登錄比對儀表板_{today_str}.html")
        html_latest_path = os.path.join(self.output_dir, "法拍與實價登錄比對儀表板_最新.html")
        root_html_path = os.path.join(r"c:\download", "臺南高雄法拍屋與實價登錄比對系統.html")
        index_html_path = os.path.join(self.base_dir, "index.html")

        # 確保 c:\download\docs 與 PWA 檔案也能同步存取
        if os.path.exists(r"c:\download") and os.path.abspath(self.base_dir) != os.path.abspath(r"c:\download"):
            import shutil
            root_docs = os.path.join(r"c:\download", "docs")
            os.makedirs(root_docs, exist_ok=True)
            for f in os.listdir(docs_dir):
                src = os.path.join(docs_dir, f)
                dst = os.path.join(root_docs, f)
                if os.path.isfile(src) and not os.path.exists(dst):
                    try:
                        shutil.copy2(src, dst)
                    except Exception:
                        pass
            for pwa_file in ["manifest.webmanifest", "sw.js"]:
                src_pwa = os.path.join(self.base_dir, pwa_file)
                if os.path.exists(src_pwa):
                    try:
                        shutil.copy2(src_pwa, os.path.join(r"c:\download", pwa_file))
                    except Exception:
                        pass
            icons_src = os.path.join(self.base_dir, "icons")
            if os.path.isdir(icons_src):
                root_icons = os.path.join(r"c:\download", "icons")
                os.makedirs(root_icons, exist_ok=True)
                for icon_f in os.listdir(icons_src):
                    s_ic = os.path.join(icons_src, icon_f)
                    if os.path.isfile(s_ic):
                        try:
                            shutil.copy2(s_ic, os.path.join(root_icons, icon_f))
                        except Exception:
                            pass

        target_paths = [html_dated_path, html_latest_path, index_html_path]
        if os.path.exists(r"c:\download"):
            target_paths.append(root_html_path)

        self._export_html(combined_records, now_display, target_paths, lvr_meta=lvr_meta)
        print(f"[OK] 成功更新網頁版比對系統: {root_html_path} 與 {index_html_path}")
        print("     (依指示不預先生成 Excel 與 CSV 實體檔案，已在網頁右上方保留獨立下載按鍵，有需要時點擊即可立即下載)")

        print("\n" + "=" * 65)
        print(f"[完成] 每日比對作業完成！共處理 {len(combined_records)} 筆法拍物件與鄰近實價成交資料。")
        print("=" * 65)

        if open_browser:
            try:
                webbrowser.open(f"file:///{os.path.abspath(html_latest_path).replace(os.sep, '/')}")
            except Exception:
                pass

        return {
            "count": len(combined_records),
            "html_path": root_html_path,
            "records": combined_records
        }

    def _export_csv(self, records: List[Dict[str, Any]], paths: List[str]):
        """匯出 CSV，符合相鄰兩欄、先縣市再住址再價格的規定"""
        headers = [
            "【法拍】縣市",
            "【法拍】住址",
            "【法拍】拍賣底價(元)",
            "【法拍】拍次",
            "【法拍】拍賣日期",
            "【法拍】案號與法院",
            "【法拍】點交情形",
            "|",  # 分隔欄
            "【實價登錄】縣市",
            "【實價登錄】鄰近住址",
            "【實價登錄】成交價格(元)",
            "【實價登錄】每坪單價",
            "【實價登錄】成交年月",
            "【實價登錄】比對關聯說明",
            "【行情試算】折數與價差分析"
        ]

        for p in paths:
            with open(p, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(headers)
                for r in records:
                    writer.writerow([
                        r["court_county"],
                        r["court_address"],
                        r["court_price_str"],
                        r["court_round"],
                        r["court_date"],
                        f"{r['court_court_name']} {r['court_case_no']}",
                        r["court_check"],
                        "|",
                        r["lvr_county"],
                        r["lvr_address"],
                        r["lvr_price_str"],
                        r["lvr_unit_price"],
                        r["lvr_deal_date"],
                        r["lvr_match_type"],
                        r["lvr_diff_analysis"]
                    ])

    def _export_xlsx(self, records: List[Dict[str, Any]], paths: List[str]):
        """匯出 Microsoft Excel (.xlsx) 原生格式，具備彩色雙欄區隔與自適應欄寬"""
        try:
            import openpyxl
            from openpyxl.styles import Font, PatternFill, Alignment
            from openpyxl.utils import get_column_letter

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "南高法拍與實價比對"
            ws.views.sheetView[0].showGridLines = True

            headers = [
                "【法拍】縣市", "【法拍】住址", "【法拍】拍賣底價(元)", "【法拍】拍次", "【法拍】拍賣日期", "【法拍】案號與法院", "【法拍】點交情形",
                "|",
                "【實價登錄】縣市", "【實價登錄】鄰近住址", "【實價登錄】成交價格(元)", "【實價登錄】每坪單價", "【實價登錄】成交年月", "【實價登錄】比對說明", "【行情試算】折數與價差"
            ]
            ws.append(headers)

            court_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")
            court_font = Font(name="微軟正黑體", size=11, bold=True, color="991B1B")
            lvr_fill = PatternFill(start_color="E0F2FE", end_color="E0F2FE", fill_type="solid")
            lvr_font = Font(name="微軟正黑體", size=11, bold=True, color="075985")
            sep_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
            data_font = Font(name="微軟正黑體", size=10)

            for col_idx in range(1, 16):
                cell = ws.cell(row=1, column=col_idx)
                cell.alignment = Alignment(horizontal="center", vertical="center")
                if col_idx <= 7:
                    cell.fill = court_fill
                    cell.font = court_font
                elif col_idx == 8:
                    cell.fill = sep_fill
                else:
                    cell.fill = lvr_fill
                    cell.font = lvr_font

            for r in records:
                row_data = [
                    r["court_county"],
                    r["court_address"],
                    r["court_price_str"],
                    r["court_round"],
                    r["court_date"],
                    f"{r['court_court_name']} {r['court_case_no']}",
                    r["court_check"],
                    "|",
                    r["lvr_county"],
                    r["lvr_address"],
                    r["lvr_price_str"],
                    r["lvr_unit_price"],
                    r["lvr_deal_date"],
                    r["lvr_match_type"],
                    r["lvr_diff_analysis"]
                ]
                ws.append(row_data)

            # 設定樣式與欄寬
            for col in ws.columns:
                max_len = 0
                col_letter = get_column_letter(col[0].column)
                for cell in col:
                    if cell.row > 1:
                        cell.font = data_font
                        cell.alignment = Alignment(vertical="center")
                    val_str = str(cell.value or "")
                    max_len = max(max_len, len(val_str.encode("utf-8")))
                ws.column_dimensions[col_letter].width = max(max_len * 0.85, 12)

            ws.freeze_panes = "A2"

            for p in paths:
                wb.save(p)
        except Exception as e:
            print(f"[Excel 匯出失敗]: {e}")

    def _export_html(self, records: List[Dict[str, Any]], update_time: str, paths: List[str], lvr_meta: Dict[str, Any] = None):
        """產出專業優雅的 HTML 雙欄相鄰對照報表（符合專家規格書 P0 + P1 規範）"""
        records_json = json.dumps(records, ensure_ascii=False)
        if lvr_meta is None:
            lvr_meta = {"min_roc": "113/09", "max_roc": "114/04", "max_roc_zh": "114年04月", "is_stale": True, "months_lag": 20}
        lvr_period_str = f"{lvr_meta.get('min_roc', '—')}～{lvr_meta.get('max_roc', '—')}"
        stale_badge_html = (
            f'<span class="stale-pill">⚠️ 實登資料非即時，最新成交為 {lvr_meta.get("max_roc_zh", "—")}（距今約 {lvr_meta.get("months_lag", "?")} 個月）</span>'
            if lvr_meta.get("is_stale") else ""
        )

        html_template = f"""<!DOCTYPE html>
<html lang="zh-TW">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
    <meta name="apple-mobile-web-app-title" content="南高法拍實登">
    <meta name="theme-color" content="#0f172a">
    <link rel="manifest" href="manifest.webmanifest">
    <link rel="apple-touch-icon" sizes="180x180" href="icons/apple-touch-icon.png">
    <title>臺南高雄法拍屋 × 實價登錄 鄰近成交比對系統</title>
    <link href="https://fonts.googleapis.com/css2?family=Noto+Sans+TC:wght@400;500;700;900&display=swap" rel="stylesheet">
    <script src="https://cdn.jsdelivr.net/npm/xlsx@0.18.5/dist/xlsx.full.min.js"></script>
    <style>
        :root {{
            --bg: #f8fafc;
            --court-color: #dc2626;
            --court-bg: #fef2f2;
            --court-border: #fecaca;
            --lvr-color: #0284c7;
            --lvr-bg: #f0f9ff;
            --lvr-border: #bae6fd;
            --card-shadow: 0 4px 6px -1px rgb(0 0 0 / 0.1), 0 2px 4px -2px rgb(0 0 0 / 0.1);
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        html, body {{
            min-height: 100dvh;
            background: var(--bg);
        }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Noto Sans TC', sans-serif;
            color: #1e293b;
            padding-top: max(20px, env(safe-area-inset-top));
            padding-bottom: max(96px, calc(84px + env(safe-area-inset-bottom)));
            padding-left: max(16px, env(safe-area-inset-left));
            padding-right: max(16px, env(safe-area-inset-right));
            transition: padding-right 0.25s ease;
            -webkit-font-smoothing: antialiased;
        }}
        @media (min-width: 1024px) {{
            body.has-3d-open {{
                padding-right: calc(368px + max(16px, env(safe-area-inset-right)));
            }}
            body.has-3d-open .container {{
                max-width: 100%;
                margin: 0;
            }}
        }}
        @media (min-width: 769px) and (max-width: 1023px) {{
            #building3dPanel {{
                width: 300px;
            }}
            body.has-3d-open {{
                padding-right: calc(316px + max(12px, env(safe-area-inset-right)));
            }}
            body.has-3d-open .container {{
                max-width: 100%;
                margin: 0;
            }}
        }}
        button, a {{
            -webkit-tap-highlight-color: transparent;
            user-select: none;
        }}
        .offline-banner {{
            display: none;
            background: #fef3c7;
            color: #92400e;
            border: 1px solid #fcd34d;
            border-radius: 10px;
            padding: 10px 16px;
            margin-bottom: 16px;
            font-size: 14px;
            font-weight: 700;
            text-align: center;
        }}
        .container {{
            max-width: 1400px;
            margin: 0 auto;
        }}
        .header {{
            background: linear-gradient(135deg, #1e293b 0%, #0f172a 100%);
            color: white;
            padding: 14px 28px;
            border-radius: 14px;
            margin-bottom: 14px;
            box-shadow: 0 10px 15px -3px rgba(0,0,0,0.1);
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 12px;
        }}
        .header-title h1 {{
            font-size: 22px;
            font-weight: 900;
            letter-spacing: -0.5px;
            line-height: 1.25;
            display: flex;
            align-items: center;
            gap: 8px;
        }}
        .header-title p {{
            font-size: 13px;
            color: #94a3b8;
            margin-top: 3px;
            line-height: 1.25;
        }}
        .badge {{
            display: inline-block;
            background: #e2e8f0;
            color: #334155;
            font-size: 12px;
            font-weight: 700;
            padding: 4px 10px;
            border-radius: 9999px;
        }}
        .stats-bar {{
            display: flex;
            gap: 12px;
            flex-wrap: wrap;
            margin-bottom: 14px;
        }}
        .stat-card {{
            flex: 1;
            min-width: 200px;
            background: white;
            padding: 9px 16px;
            border-radius: 12px;
            border: 1px solid #e2e8f0;
            box-shadow: var(--card-shadow);
        }}
        .stat-card .label {{ font-size: 12px; color: #64748b; font-weight: 500; line-height: 1.2; }}
        .stat-card .val {{ font-size: 20px; font-weight: 900; color: #0f172a; margin-top: 2px; line-height: 1.2; }}

        .filter-section {{
            background: white;
            padding: 16px 20px;
            border-radius: 12px;
            border: 1px solid #e2e8f0;
            margin-bottom: 24px;
            display: flex;
            gap: 16px;
            align-items: center;
            justify-content: flex-start;
            flex-wrap: wrap;
        }}
        .filter-selects {{
            display: flex;
            gap: 12px;
            align-items: center;
            flex-wrap: wrap;
        }}
        .filter-search {{
            display: flex;
            gap: 10px;
            align-items: center;
            flex-wrap: wrap;
        }}
        .filter-search label {{
            font-weight: 700;
            font-size: 17.5px;
            white-space: nowrap;
        }}
        .filter-section input, .filter-section select {{
            padding: 10px 14px;
            border: 1px solid #cbd5e1;
            border-radius: 10px;
            font-size: 20px;
            min-height: 48px;
            font-family: inherit;
            background: #ffffff;
        }}
        .filter-section input {{ width: 340px; max-width: 100%; }}

        /* 雙欄相鄰的核心排版 */
        .comparison-table-wrapper {{
            background: white;
            border-radius: 16px;
            border: 1px solid #e2e8f0;
            box-shadow: var(--card-shadow);
            overflow: hidden;
        }}
        table.comparison-table {{
            width: 100%;
            border-collapse: collapse;
            text-align: left;
        }}
        table.comparison-table th {{
            padding: 16px 20px;
            font-size: 15px;
            font-weight: 700;
            background: #f1f5f9;
            border-bottom: 2px solid #cbd5e1;
        }}
        .th-court {{
            background: #fee2e2 !important;
            color: #991b1b;
            border-right: 2px solid #cbd5e1;
            width: 50%;
        }}
        .th-lvr {{
            background: #e0f2fe !important;
            color: #075985;
            width: 50%;
        }}

        table.comparison-table td {{
            padding: 20px;
            border-bottom: 1px solid #e2e8f0;
            vertical-align: top;
        }}
        .td-court {{
            border-right: 2px solid #e2e8f0;
            background: #fffafa;
        }}
        .td-lvr {{
            background: #f9fbff;
        }}

        .item-row {{
            margin-bottom: 8px;
            display: flex;
            align-items: baseline;
            gap: 8px;
        }}
        .tag-county {{
            background: #334155;
            color: white;
            font-size: 13px;
            font-weight: 700;
            padding: 3px 8px;
            border-radius: 6px;
            white-space: nowrap;
        }}
        .address-text {{
            font-size: 16px;
            font-weight: 700;
            color: #0f172a;
            line-height: 1.4;
        }}
        .price-box {{
            margin-top: 10px;
            padding: 10px 14px;
            border-radius: 10px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 6px;
        }}
        .court-price-box {{
            background: #fee2e2;
            border: 1px solid #fca5a5;
            color: #991b1b;
        }}
        .lvr-price-box {{
            background: #e0f2fe;
            border: 1px solid #7dd3fc;
            color: #0369a1;
        }}
        .price-label {{ font-size: 13px; font-weight: 500; }}
        .price-val {{ font-size: 22px; font-weight: 900; }}

        .meta-tags {{
            margin-top: 10px;
            display: flex;
            gap: 6px;
            flex-wrap: wrap;
        }}
        .meta-tag {{
            font-size: 12px;
            padding: 3px 8px;
            border-radius: 6px;
            background: #e2e8f0;
            color: #475569;
        }}
        .diff-tag {{
            background: #dcfce7;
            color: #166534;
            font-weight: 700;
            border: 1px solid #86efac;
        }}
        .btn-link {{
            color: #2563eb;
            text-decoration: none;
            font-size: 13px;
            font-weight: 600;
            display: inline-flex;
            align-items: center;
            gap: 4px;
        }}
        .meta-tag-link {{
            cursor: pointer;
            transition: all 0.2s ease;
        }}
        .meta-tag-link:hover {{
            transform: translateY(-1px);
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
        }}
        .meta-tag-doc {{
            background: #e0e7ff;
            color: #3730a3;
            font-weight: 700;
            border: 1px solid #c7d2fe;
            text-decoration: none;
            display: inline-flex;
            align-items: center;
            gap: 4px;
            cursor: pointer;
            transition: all 0.2s ease;
        }}
        .meta-tag-doc:hover {{
            background: #4338ca;
            color: #ffffff;
            border-color: #3730a3;
            transform: translateY(-1px);
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
        }}
        .btn-compare {{
            background: #f0fdf4;
            color: #166534;
            border: 1px solid #bbf7d0;
            padding: 3px 8px;
            border-radius: 6px;
            font-size: 12px;
            font-weight: 700;
            text-decoration: none;
            display: inline-flex;
            align-items: center;
            gap: 4px;
            transition: all 0.2s ease;
        }}
        .btn-compare:hover {{
            background: #16a34a;
            color: white;
            border-color: #15803d;
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
        }}
        .btn-3d {{
            border: 1px solid transparent;
            padding: 4px 10px;
            border-radius: 8px;
            font-size: 12px;
            font-weight: 700;
            cursor: pointer;
            display: inline-flex;
            align-items: center;
            gap: 4px;
            font-family: inherit;
            transition: all 0.2s ease;
        }}
        .btn-3d-court {{
            background: #fff1f2;
            color: #be123c;
            border-color: #fda4af;
        }}
        .btn-3d-court:hover {{
            background: #e11d48;
            color: #ffffff;
            border-color: #be123c;
        }}
        .btn-3d-lvr {{
            background: #e0f2fe;
            color: #0369a1;
            border-color: #7dd3fc;
        }}
        .btn-3d-lvr:hover {{
            background: #0284c7;
            color: #ffffff;
            border-color: #0369a1;
        }}
        table.comparison-table tbody tr {{
            transition: background-color 0.15s ease;
        }}
        table.comparison-table tbody tr.row-has-3d {{
            cursor: pointer;
        }}
        table.comparison-table tbody tr.row-selected td {{
            background-color: #f3ead8 !important;
            box-shadow: inset 0 2px 0 #b08968, inset 0 -2px 0 #b08968;
        }}

        /* 右下方 3D 建物立體模型檢視視窗 (Non-modal Popover Dialog) */
        @supports not selector(:popover-open) {{
            #building3dPanel[popover]:not(.\\:popover-open) {{
                display: none;
            }}
        }}
        #building3dPanel {{
            position: fixed;
            inset: auto max(18px, env(safe-area-inset-right)) max(18px, env(safe-area-inset-bottom)) auto;
            margin: 0;
            padding: 0;
            width: 348px;
            max-width: calc(100vw - 24px);
            border: 1px solid rgba(148, 163, 184, 0.35);
            border-radius: 18px;
            background: rgba(15, 23, 42, 0.96);
            color: #f8fafc;
            box-shadow: 0 20px 45px rgba(15, 23, 42, 0.45), 0 0 0 1px rgba(255,255,255,0.06) inset;
            overflow: hidden;
            backdrop-filter: blur(14px);
            -webkit-backdrop-filter: blur(14px);
            z-index: 1200;
        }}
        #building3dPanel:is(:popover-open, .\\:popover-open) {{
            display: flex;
            flex-direction: column;
        }}
        .b3d-header {{
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
            padding: 11px 14px;
            background: linear-gradient(135deg, #1e293b 0%, #0f172a 100%);
            border-bottom: 1px solid rgba(148, 163, 184, 0.2);
        }}
        .b3d-title {{
            font-size: 14px;
            font-weight: 800;
            display: flex;
            align-items: center;
            gap: 6px;
            color: #f8fafc;
            white-space: nowrap;
        }}
        .b3d-header-actions {{
            display: flex;
            align-items: center;
            gap: 4px;
        }}
        .b3d-icon-btn {{
            background: rgba(255, 255, 255, 0.1);
            color: #e2e8f0;
            border: 1px solid rgba(255, 255, 255, 0.14);
            border-radius: 8px;
            min-width: 32px;
            height: 32px;
            padding: 0 8px;
            font-size: 12px;
            font-weight: 700;
            cursor: pointer;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            font-family: inherit;
        }}
        .b3d-icon-btn:hover {{
            background: rgba(255, 255, 255, 0.2);
            color: #ffffff;
        }}
        .b3d-icon-btn.active {{
            background: #2563eb;
            border-color: #60a5fa;
            color: #ffffff;
        }}
        .b3d-tabs {{
            display: flex;
            gap: 6px;
            padding: 8px 12px;
            background: rgba(30, 41, 59, 0.75);
            border-bottom: 1px solid rgba(148, 163, 184, 0.15);
        }}
        .b3d-tab {{
            flex: 1;
            padding: 7px 8px;
            border-radius: 9px;
            border: 1px solid rgba(148, 163, 184, 0.25);
            background: rgba(15, 23, 42, 0.5);
            color: #94a3b8;
            font-size: 12px;
            font-weight: 700;
            cursor: pointer;
            font-family: inherit;
            transition: all 0.18s ease;
        }}
        .b3d-tab:disabled {{
            opacity: 0.35;
            cursor: not-allowed;
        }}
        #b3dTabCourt:not(:disabled) {{
            border: 1.5px solid #dc2626;
            color: #fca5a5;
        }}
        #b3dTabCourt:not(:disabled):hover {{
            background: rgba(220, 38, 38, 0.22);
            color: #ffffff;
        }}
        #b3dTabLvr:not(:disabled) {{
            border: 1.5px solid #0284c7;
            color: #7dd3fc;
        }}
        #b3dTabLvr:not(:disabled):hover {{
            background: rgba(2, 132, 199, 0.22);
            color: #ffffff;
        }}
        .b3d-tab.active-court {{
            background: #dc2626 !important;
            border-color: #f87171 !important;
            color: #ffffff !important;
        }}
        .b3d-tab.active-lvr {{
            background: #0284c7 !important;
            border-color: #38bdf8 !important;
            color: #ffffff !important;
        }}
        .b3d-canvas-wrap {{
            position: relative;
            width: 100%;
            height: 270px;
            background: radial-gradient(circle at 50% 35%, #1e293b 0%, #0b1120 100%);
            cursor: grab;
            touch-action: none;
        }}
        .b3d-canvas-wrap:active {{
            cursor: grabbing;
        }}
        #building3dCanvas {{
            width: 100%;
            height: 100%;
            display: block;
        }}
        .b3d-hint {{
            position: absolute;
            left: 10px;
            bottom: 8px;
            font-size: 11px;
            color: rgba(203, 213, 225, 0.75);
            background: rgba(15, 23, 42, 0.65);
            padding: 3px 8px;
            border-radius: 999px;
            pointer-events: none;
        }}
        .b3d-zoom-controls {{
            position: absolute;
            right: 10px;
            bottom: 8px;
            display: flex;
            gap: 4px;
        }}
        .b3d-info {{
            padding: 10px 14px 12px;
            background: #0f172a;
            border-top: 1px solid rgba(148, 163, 184, 0.2);
            display: flex;
            flex-direction: column;
            gap: 6px;
        }}
        .b3d-addr {{
            font-size: 13px;
            font-weight: 700;
            color: #f1f5f9;
            line-height: 1.35;
            word-break: break-all;
        }}
        .b3d-metrics {{
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
            flex-wrap: wrap;
        }}
        .b3d-pill {{
            font-size: 12px;
            font-weight: 800;
            padding: 4px 10px;
            border-radius: 999px;
        }}
        .b3d-pill-court {{
            background: rgba(239, 68, 68, 0.2);
            color: #fca5a5;
            border: 1px solid rgba(248, 113, 113, 0.5);
        }}
        .b3d-pill-lvr {{
            background: rgba(14, 165, 233, 0.2);
            color: #7dd3fc;
            border: 1px solid rgba(56, 189, 248, 0.5);
        }}
        .b3d-price {{
            font-size: 13px;
            font-weight: 800;
            color: #fde047;
        }}
        @keyframes b3dLauncherPulse {{
            0%, 100% {{ box-shadow: 0 10px 26px rgba(37, 99, 235, 0.5), 0 0 0 3px rgba(147, 197, 253, 0.55); }}
            50% {{ box-shadow: 0 12px 32px rgba(37, 99, 235, 0.72), 0 0 0 6px rgba(147, 197, 253, 0.35); }}
        }}
        #building3dLauncher {{
            position: fixed;
            right: max(18px, env(safe-area-inset-right));
            bottom: max(18px, env(safe-area-inset-bottom));
            z-index: 1150;
            display: none;
            align-items: center;
            gap: 8px;
            padding: 12px 22px;
            min-height: 48px;
            border-radius: 999px;
            border: 2px solid #93c5fd;
            background: linear-gradient(135deg, #2563eb 0%, #1d4ed8 100%);
            color: #ffffff;
            font-size: 16px;
            font-weight: 900;
            letter-spacing: 0.5px;
            font-family: inherit;
            cursor: pointer;
            animation: b3dLauncherPulse 2.4s ease-in-out infinite;
            transition: transform 0.18s ease, background 0.18s ease;
        }}
        #building3dLauncher:hover {{
            background: linear-gradient(135deg, #1d4ed8 0%, #1e40af 100%);
            transform: translateY(-2px) scale(1.03);
        }}

        /* iPhone / 小螢幕響應式原生風格適配 */
        @media (max-width: 768px) {{
            .header {{ padding: 20px 18px; }}
            .header-title h1 {{ font-size: 20px; }}
            .filter-selects, .filter-search {{ width: 100%; margin-left: 0; }}
            .filter-section select, .filter-section input {{ width: 100%; }}
            .stat-card {{ min-width: calc(50% - 10px); padding: 12px 14px; }}
            .stat-card .val {{ font-size: 20px; }}
            .comparison-table-wrapper {{ background: transparent; border: none; box-shadow: none; }}
            table.comparison-table thead {{ display: none; }}
            table.comparison-table, table.comparison-table tbody, table.comparison-table tr, table.comparison-table td {{
                display: block;
                width: 100%;
            }}
            table.comparison-table tr {{
                background: #ffffff;
                border-radius: 16px;
                margin-bottom: 16px;
                border: 1px solid #e2e8f0;
                box-shadow: var(--card-shadow);
                overflow: hidden;
            }}
            .td-court {{ border-right: none; border-bottom: 2px dashed #e2e8f0; }}
            table.comparison-table td {{ padding: 16px; }}
            .btn-3d, .btn-compare, .meta-tag-doc {{ min-height: 36px; }}
            #building3dPanel {{
                width: calc(100vw - 24px);
                right: max(12px, env(safe-area-inset-right));
                bottom: max(12px, env(safe-area-inset-bottom));
            }}
            body.has-3d-open {{
                padding-bottom: calc(430px + env(safe-area-inset-bottom));
            }}
            .b3d-canvas-wrap {{ height: 225px; }}
        }}

        /* 專家規格 P0/P1 新增樣式 */
        .stale-pill {{
            display: inline-flex;
            align-items: center;
            gap: 4px;
            background: rgba(245, 158, 11, 0.22);
            color: #fde68a;
            border: 1px solid rgba(251, 191, 36, 0.55);
            padding: 2px 9px;
            border-radius: 999px;
            font-size: 12px;
            font-weight: 700;
            margin-left: 6px;
        }}
        .kpi-scope {{
            font-size: 11px;
            color: #64748b;
            font-weight: 600;
            margin-top: 2px;
        }}
        .filter-section {{
            position: sticky;
            top: max(6px, env(safe-area-inset-top));
            z-index: 40;
            box-shadow: 0 4px 12px rgba(15, 23, 42, 0.08);
        }}
        .btn-clear-filter {{
            padding: 8px 14px;
            min-height: 44px;
            border-radius: 10px;
            border: 1px solid #cbd5e1;
            background: #f8fafc;
            color: #475569;
            font-size: 15px;
            font-weight: 700;
            cursor: pointer;
            font-family: inherit;
        }}
        .btn-clear-filter:hover {{
            background: #e2e8f0;
            color: #0f172a;
        }}
        .expired-toggle {{
            display: inline-flex;
            align-items: center;
            gap: 6px;
            font-size: 15px;
            font-weight: 600;
            color: #475569;
            cursor: pointer;
            user-select: none;
        }}
        .expired-toggle input {{
            width: 18px !important;
            min-height: 18px !important;
            height: 18px;
            margin: 0;
        }}
        .badge-today {{
            background: #dc2626;
            color: #ffffff;
            font-size: 12px;
            font-weight: 800;
            padding: 2px 8px;
            border-radius: 999px;
            white-space: nowrap;
        }}
        .badge-days {{
            background: #fef3c7;
            color: #92400e;
            border: 1px solid #fcd34d;
            font-size: 12px;
            font-weight: 700;
            padding: 2px 8px;
            border-radius: 999px;
            white-space: nowrap;
        }}
        .badge-expired {{
            background: #e2e8f0;
            color: #64748b;
            font-size: 12px;
            font-weight: 700;
            padding: 2px 8px;
            border-radius: 999px;
            white-space: nowrap;
        }}
        .badge-btype {{
            background: #f1f5f9;
            color: #334155;
            border: 1px solid #cbd5e1;
            font-size: 12px;
            font-weight: 700;
            padding: 2px 8px;
            border-radius: 6px;
            white-space: nowrap;
        }}
        .unit-price-sub {{
            font-size: 13px;
            font-weight: 700;
            opacity: 0.9;
            margin-left: 6px;
        }}
        .risk-box {{
            margin-top: 8px;
            padding: 7px 10px;
            border-radius: 8px;
            background: #fffbeb;
            border: 1px solid #fde68a;
            font-size: 12px;
            color: #92400e;
            line-height: 1.45;
        }}
        .sub-items-box {{
            margin-top: 8px;
            padding: 7px 10px;
            border-radius: 8px;
            background: #f8fafc;
            border: 1px dashed #cbd5e1;
            font-size: 12px;
            color: #475569;
        }}
        .sub-items-box summary {{
            cursor: pointer;
            font-weight: 700;
            color: #334155;
        }}
        .sub-items-box ul {{
            margin: 6px 0 0 18px;
            padding: 0;
        }}
        .sub-items-box li {{
            margin-bottom: 3px;
        }}
        .discount-pill {{
            display: inline-flex;
            align-items: center;
            gap: 5px;
            font-size: 13px;
            font-weight: 800;
            padding: 4px 10px;
            border-radius: 8px;
        }}
        .discount-good {{
            background: #dcfce7;
            color: #166534;
            border: 1px solid #86efac;
        }}
        .discount-neutral {{
            background: #f1f5f9;
            color: #334155;
            border: 1px solid #cbd5e1;
        }}
        .discount-warn {{
            background: #fef3c7;
            color: #92400e;
            border: 1px solid #fcd34d;
        }}
        .discount-muted {{
            background: #f1f5f9;
            color: #64748b;
            border: 1px dashed #cbd5e1;
        }}
        .comp-list {{
            margin-top: 10px;
            display: flex;
            flex-direction: column;
            gap: 6px;
        }}
        .comp-item {{
            padding: 8px 10px;
            border-radius: 8px;
            background: #ffffff;
            border: 1px solid #e2e8f0;
            font-size: 12px;
            line-height: 1.45;
        }}
        .comp-item-top {{
            display: flex;
            justify-content: space-between;
            align-items: baseline;
            gap: 8px;
            flex-wrap: wrap;
        }}
        .comp-addr {{
            font-weight: 700;
            color: #0f172a;
        }}
        .comp-price {{
            font-weight: 800;
            color: #0369a1;
            white-space: nowrap;
        }}
        .comp-meta {{
            margin-top: 3px;
            color: #475569;
            display: flex;
            gap: 8px;
            flex-wrap: wrap;
            align-items: center;
        }}
        .tag-old {{
            background: #fef3c7;
            color: #92400e;
            border: 1px solid #fcd34d;
            padding: 0 5px;
            border-radius: 4px;
            font-size: 11px;
            font-weight: 700;
        }}
        .site-footer {{
            margin-top: 28px;
            padding: 20px 24px;
            background: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 14px;
            font-size: 13px;
            color: #475569;
            line-height: 1.7;
        }}
        .site-footer h3 {{
            font-size: 14px;
            font-weight: 800;
            color: #0f172a;
            margin-bottom: 8px;
        }}
        .site-footer ul {{
            margin: 6px 0 10px 18px;
        }}
        .disclaimer-box {{
            margin-top: 10px;
            padding: 10px 14px;
            border-radius: 10px;
            background: #fef2f2;
            border: 1px solid #fecaca;
            color: #991b1b;
            font-weight: 700;
        }}
        #backToTopBtn {{
            position: fixed;
            left: max(18px, env(safe-area-inset-left));
            bottom: max(18px, env(safe-area-inset-bottom));
            z-index: 1100;
            display: none;
            padding: 10px 14px;
            min-height: 44px;
            border-radius: 999px;
            border: 1px solid #cbd5e1;
            background: rgba(255, 255, 255, 0.94);
            color: #0f172a;
            font-size: 13px;
            font-weight: 800;
            cursor: pointer;
            box-shadow: 0 6px 16px rgba(15, 23, 42, 0.16);
        }}
        #backToTopBtn:hover {{
            background: #0f172a;
            color: #ffffff;
        }}
    </style>
</head>
<body>
    <div class="container">
        <div id="offlineBanner" class="offline-banner">📡 目前處於離線模式，正顯示本機快取之最新比對資料</div>
        <!-- 頂部資訊列 (P0-8: 同時標示法拍更新時間與實登資料起訖期間) -->
        <div class="header">
            <div class="header-title">
                <h1>⚖️ 臺南市 × 高雄市【法拍屋 × 實價登錄】鄰近成交比對系統</h1>
                <p>
                    法拍公告更新：{update_time} ｜ 實登資料期間：{lvr_period_str}
                    {stale_badge_html}
                </p>
            </div>
            <div style="display: flex; gap: 10px; align-items: center; flex-wrap: wrap;">
                <button type="button" onclick="exportExcel()" style="padding: 10px 16px; min-height: 44px; background: #059669; color: white; border: none; border-radius: 10px; font-weight: 700; cursor: pointer; font-size: 14px; display: inline-flex; align-items: center; gap: 6px; box-shadow: 0 2px 4px rgba(0,0,0,0.1);">
                    📊 下載 Excel (.xlsx)
                </button>
                <button type="button" onclick="exportCSV()" style="padding: 10px 16px; min-height: 44px; background: #0284c7; color: white; border: none; border-radius: 10px; font-weight: 700; cursor: pointer; font-size: 14px; display: inline-flex; align-items: center; gap: 6px; box-shadow: 0 2px 4px rgba(0,0,0,0.1);">
                    📄 下載 CSV (.csv)
                </button>
            </div>
        </div>

        <!-- 數據統計區 (P0-5: 嚴格定義並隨篩選即時重算) -->
        <div class="stats-bar">
            <div class="stat-card">
                <div class="label">待拍案件數（依案號合併）</div>
                <div class="val" id="totalCount">{len(records)} 件</div>
                <div class="kpi-scope" id="kpiScope">全站待拍範圍</div>
            </div>
            <div class="stat-card">
                <div class="label">有可比實登比例</div>
                <div class="val" id="comparableRate" style="color: #0284c7;">計算中...</div>
                <div class="kpi-scope" id="comparableDetail">同型態・坪數±30%</div>
            </div>
            <div class="stat-card">
                <div class="label">折數中位數（單價比）</div>
                <div class="val" id="medianDiscount" style="color: #dc2626;">計算中...</div>
                <div class="kpi-scope" id="medianSample">排除異常與樣本不足</div>
            </div>
            <div class="stat-card">
                <div class="label">近期開標（今日 / 7日內）</div>
                <div class="val" id="upcomingCount" style="color: #b45309;">計算中...</div>
                <div class="kpi-scope" id="expiredSummary">預設隱藏已截止案件</div>
            </div>
        </div>

        <!-- 篩選與排序列 (P0-9 + P1: 行政區、點交、排序、清除篩選、URL同步) -->
        <div class="filter-section">
            <div class="filter-selects">
                <select id="countyFilter" onchange="onCountyChange()" aria-label="篩選縣市">
                    <option value="">全部直轄市 (臺南+高雄)</option>
                </select>
                <select id="townFilter" onchange="renderTable(true)" aria-label="篩選行政區">
                    <option value="">全部行政區</option>
                </select>
                <select id="roundFilter" onchange="renderTable(true)" aria-label="篩選拍次">
                    <option value="">全部拍次</option>
                    <option value="第1拍">第 1 拍</option>
                    <option value="第2拍">第 2 拍</option>
                    <option value="第3拍">第 3 拍</option>
                    <option value="第4拍">第 4 拍</option>
                </select>
                <select id="checkFilter" onchange="renderTable(true)" aria-label="篩選點交狀態">
                    <option value="">全部點交狀態</option>
                    <option value="點交">點交</option>
                    <option value="不點交">不點交</option>
                    <option value="部份點交">部份點交</option>
                </select>
                <select id="sortFilter" onchange="renderTable(true)" aria-label="排序方式">
                    <option value="date_asc">排序：投標日近→遠</option>
                    <option value="date_desc">排序：投標日遠→近</option>
                    <option value="price_asc">排序：底價低→高</option>
                    <option value="unit_asc">排序：法拍單價低→高</option>
                    <option value="discount_asc">排序：折數低→高</option>
                </select>
            </div>
            <div class="filter-search">
                <label for="searchInput">🔍 快速篩選：</label>
                <input type="text" id="searchInput" placeholder="輸入地址、路名、行政區或案號..." oninput="renderTable(true)">
                <button type="button" class="btn-clear-filter" onclick="clearAllFilters()">✕ 清除</button>
                <label class="expired-toggle" title="勾選後可一併檢視投標日已過之案件">
                    <input type="checkbox" id="showExpiredToggle" onchange="renderTable(true)">
                    <span id="expiredToggleLabel">顯示已截止</span>
                </label>
            </div>
        </div>

        <!-- 核心比對表格: 相鄰兩欄，先縣市再住址再價格 -->
        <div class="comparison-table-wrapper">
            <table class="comparison-table">
                <thead>
                    <tr>
                        <th class="th-court">🏛️ 【第一欄】司法院法拍案件（縣市 ➔ 住址 ➔ 底價／單價／保證金）</th>
                        <th class="th-lvr">🏡 【第二欄】同型態可比實價登錄（單價中位數折數區間 ➔ 3–5 筆明細）</th>
                    </tr>
                </thead>
                <tbody id="tableBody">
                    <!-- 動態由 JavaScript 載入 -->
                </tbody>
            </table>
        </div>

        <!-- 頁尾揭露：資料來源、比對方法與免責聲明 (B7 / P1) -->
        <footer class="site-footer" aria-label="資料來源與免責聲明">
            <h3>📌 比對方法、資料來源與揭露說明</h3>
            <ul>
                <li><strong>資料來源</strong>：法拍公告取自「司法院法拍屋查詢系統（臺南、高雄、橋頭地方法院）」，實價登錄取自「內政部不動產交易實價查詢服務網 Open Data（期間：{lvr_period_str}）」。系統每日定時自動更新法拍公告。</li>
                <li><strong>案件合併規則（P0-6）</strong>：以「案號＋標別」為主鍵，主建物為單一主列，同案未保存登記建物、共同使用部分與附屬建物收合於主列子項下，不重複計算筆數與底價。</li>
                <li><strong>單價折數與可比性規則（P0-1～P0-4）</strong>：法拍單價＝拍賣底價 ÷ 有效建物坪數（持分案以「建物坪數 × 持分比例」計算並標示持分）；實登單價＝扣除可拆分車位價後 ÷ 建物坪數。僅比較「同行政區＋同建物型態（大樓／華廈／公寓／透天）＋坪數差 ±30% 內」之有效成交，並剔除總價低於 10 萬元、日期異常及偏離區域中位數 ±70% 之異常樣本。折數主值＝法拍單價 ÷ 可比實登單價中位數 × 10，並呈現四分位折數區間；樣本不足 3 筆或折數超出 1～15 折者不列入統計。</li>
            </ul>
            <div class="disclaimer-box">
                ⚠️ 免責聲明：本系統所載之實價比對結果、單價與折數區間僅供初步篩選參考，不構成任何投標建議或估價意見。實際法拍權利義務、拍賣底價、保證金、坪數、持分、點交與使用情形，一律以司法院正式公告 PDF 原文為準。
            </div>
        </footer>
    </div>

    <!-- 回到頂部按鈕 -->
    <button type="button" id="backToTopBtn" onclick="window.scrollTo({{top:0, behavior:'smooth'}})" aria-label="回到頂部">↑ 頂部</button>

    <!-- 右下方 3D 建物樓層模型浮動視窗 (Non-modal Popover Dialog) -->
    <dialog id="building3dPanel" popover="manual" aria-labelledby="b3dTitle">
        <div class="b3d-header">
            <h2 id="b3dTitle" class="b3d-title">🏢 建物 3D 樓層模型</h2>
            <div class="b3d-header-actions">
                <button type="button" id="b3dAutoRotateBtn" class="b3d-icon-btn active" onclick="toggle3dAutoRotate()" title="自動旋轉開關">🔄</button>
                <button type="button" class="b3d-icon-btn" onclick="reset3dView()" title="重置視角">↺</button>
                <button type="button" class="b3d-icon-btn" onclick="close3dPanel()" aria-label="關閉 3D 建物視窗" title="縮小視窗">✕</button>
            </div>
        </div>
        <div class="b3d-tabs">
            <button type="button" id="b3dTabCourt" class="b3d-tab" onclick="switch3dMode('court')">🏛️ 法拍建物</button>
            <button type="button" id="b3dTabLvr" class="b3d-tab" onclick="switch3dMode('lvr')">🏡 實登建物</button>
        </div>
        <div class="b3d-canvas-wrap" id="b3dCanvasWrap">
            <canvas id="building3dCanvas"></canvas>
            <span class="b3d-hint">拖曳可 360° 旋轉建物</span>
            <div class="b3d-zoom-controls">
                <button type="button" class="b3d-icon-btn" onclick="zoom3d(1.15)" aria-label="放大">＋</button>
                <button type="button" class="b3d-icon-btn" onclick="zoom3d(0.87)" aria-label="縮小">－</button>
            </div>
        </div>
        <div class="b3d-info">
            <div id="b3dAddr" class="b3d-addr">請點選含樓高資料之物件</div>
            <div class="b3d-metrics">
                <span id="b3dFloorPill" class="b3d-pill b3d-pill-court">樓層標示</span>
                <span id="b3dPrice" class="b3d-price"></span>
            </div>
        </div>
    </dialog>

    <!-- 縮小後的右下方快速開啟按鈕 -->
    <button type="button" id="building3dLauncher" onclick="reopen3dPanel()" aria-label="開啟3D模型">
        🏢 開啟3D模型
    </button>

    <script>
        const rawData = {records_json};
        let currentFiltered = [];
        let selectedRecordIndex = -1;
        let current3dRecord = null;
        let current3dMode = 'court';
        let b3dState = {{
            yaw: -0.62,
            pitch: 0.34,
            zoom: 1.0,
            autoRotate: true,
            dragging: false,
            lastX: 0,
            lastY: 0,
            pulse: 0
        }};
        let b3dAnimId = null;

        // 依瀏覽器支援度條件載入 Popover Polyfill
        if (!Object.hasOwn(HTMLElement.prototype, 'popover')) {{
            const s = document.createElement('script');
            s.src = 'https://unpkg.com/@oddbird/popover-polyfill@latest/dist/popover.min.js';
            document.head.appendChild(s);
        }}

        // 註冊 PWA Service Worker 與離線偵測
        if ('serviceWorker' in navigator && location.protocol !== 'file:') {{
            window.addEventListener('load', () => {{
                navigator.serviceWorker.register('./sw.js').catch(() => {{}});
            }});
        }}
        function updateOnlineStatus() {{
            const banner = document.getElementById('offlineBanner');
            if (banner) banner.style.display = navigator.onLine ? 'none' : 'block';
        }}
        window.addEventListener('online', updateOnlineStatus);
        window.addEventListener('offline', updateOnlineStatus);

        function getTodayIso() {{
            const now = new Date();
            const y = now.getFullYear();
            const m = String(now.getMonth() + 1).padStart(2, '0');
            const d = String(now.getDate()).padStart(2, '0');
            return `${{y}}-${{m}}-${{d}}`;
        }}

        function getDaysDiff(isoDate) {{
            if (!isoDate) return null;
            const todayIso = getTodayIso();
            const t1 = new Date(todayIso + 'T00:00:00');
            const t2 = new Date(isoDate + 'T00:00:00');
            if (isNaN(t2.getTime())) return null;
            return Math.round((t2 - t1) / 86400000);
        }}

        function populateTownOptions(countySel, selectedTown = '') {{
            const townSel = document.getElementById('townFilter');
            if (!townSel) return;
            const towns = [...new Set(
                rawData
                    .filter(r => !countySel || r.court_county === countySel)
                    .map(r => r.court_town)
                    .filter(Boolean)
            )].sort();
            townSel.innerHTML = '<option value="">全部行政區</option>';
            towns.forEach(t => {{
                const opt = document.createElement('option');
                opt.value = t;
                opt.innerText = t;
                townSel.appendChild(opt);
            }});
            if (selectedTown && towns.includes(selectedTown)) {{
                townSel.value = selectedTown;
            }}
        }}

        function onCountyChange() {{
            const countySel = document.getElementById('countyFilter').value;
            populateTownOptions(countySel, '');
            renderTable(true);
        }}

        function clearAllFilters() {{
            document.getElementById('countyFilter').value = '';
            populateTownOptions('', '');
            document.getElementById('roundFilter').value = '';
            document.getElementById('checkFilter').value = '';
            document.getElementById('sortFilter').value = 'date_asc';
            document.getElementById('searchInput').value = '';
            document.getElementById('showExpiredToggle').checked = false;
            renderTable(true);
        }}

        function syncUrlParams() {{
            if (location.protocol === 'file:') return;
            const params = new URLSearchParams();
            const pairs = [
                ['county', document.getElementById('countyFilter').value],
                ['town', document.getElementById('townFilter').value],
                ['round', document.getElementById('roundFilter').value],
                ['check', document.getElementById('checkFilter').value],
                ['sort', document.getElementById('sortFilter').value],
                ['q', document.getElementById('searchInput').value.trim()],
                ['expired', document.getElementById('showExpiredToggle').checked ? '1' : '']
            ];
            pairs.forEach(([k, v]) => {{
                if (v && !(k === 'sort' && v === 'date_asc')) params.set(k, v);
            }});
            const qs = params.toString();
            const newUrl = qs ? `${{location.pathname}}?${{qs}}` : location.pathname;
            try {{ history.replaceState(null, '', newUrl); }} catch (e) {{}}
        }}

        function restoreUrlParams() {{
            const params = new URLSearchParams(location.search);
            const c = params.get('county') || '';
            const t = params.get('town') || '';
            if (c) document.getElementById('countyFilter').value = c;
            populateTownOptions(c, t);
            if (params.get('round')) document.getElementById('roundFilter').value = params.get('round');
            if (params.get('check')) document.getElementById('checkFilter').value = params.get('check');
            if (params.get('sort')) document.getElementById('sortFilter').value = params.get('sort');
            if (params.get('q')) document.getElementById('searchInput').value = params.get('q');
            if (params.get('expired') === '1') document.getElementById('showExpiredToggle').checked = true;
        }}

        window.addEventListener('scroll', () => {{
            const btn = document.getElementById('backToTopBtn');
            if (btn) btn.style.display = window.scrollY > 360 ? 'inline-flex' : 'none';
        }});

        function init() {{
            updateOnlineStatus();
            const counties = [...new Set(rawData.map(r => r.court_county).filter(Boolean))];
            const select = document.getElementById('countyFilter');
            counties.forEach(c => {{
                const opt = document.createElement('option');
                opt.value = c;
                opt.innerText = c;
                select.appendChild(opt);
            }});

            restoreUrlParams();
            setup3dInteractions();
            renderTable(false);

            // P1 / T10: 載入頁面不自動彈出 3D 視窗，改為顯示「開啟3D模型」按鈕，點擊才開啟
            const firstIdx = currentFiltered.findIndex(r => r.court_floor_info || r.lvr_floor_info);
            if (firstIdx !== -1) {{
                current3dRecord = currentFiltered[firstIdx];
                current3dMode = current3dRecord.court_floor_info ? 'court' : 'lvr';
                selectedRecordIndex = -1;
                document.getElementById('building3dLauncher').style.display = 'inline-flex';
            }}
        }}

        function updateKpis(activeList, expiredCount) {{
            const total = activeList.length;
            const compOk = activeList.filter(r => r.comparable_status === 'ok');
            const validDiscounts = compOk.map(r => r.discount_main).filter(v => typeof v === 'number' && v >= 1 && v <= 15).sort((a, b) => a - b);

            document.getElementById('totalCount').innerText = `${{total}} 件`;

            const scopeParts = [];
            const cSel = document.getElementById('countyFilter').value;
            const tSel = document.getElementById('townFilter').value;
            const rSel = document.getElementById('roundFilter').value;
            const kSel = document.getElementById('checkFilter').value;
            const kw = document.getElementById('searchInput').value.trim();
            if (cSel) scopeParts.push(cSel);
            if (tSel) scopeParts.push(tSel);
            if (rSel) scopeParts.push(rSel);
            if (kSel) scopeParts.push(kSel);
            if (kw) scopeParts.push(`「${{kw}}」`);
            document.getElementById('kpiScope').innerText = scopeParts.length ? scopeParts.join('・') : '全站待拍範圍';

            const rateEl = document.getElementById('comparableRate');
            const rateDetail = document.getElementById('comparableDetail');
            if (total > 0) {{
                const pct = ((compOk.length / total) * 100).toFixed(1);
                rateEl.innerText = `${{pct}}%`;
                rateDetail.innerText = `可比 ${{compOk.length}} / ${{total}} 件（樣本≥3筆）`;
            }} else {{
                rateEl.innerText = '—';
                rateDetail.innerText = '無符合案件';
            }}

            const medEl = document.getElementById('medianDiscount');
            const medSample = document.getElementById('medianSample');
            if (validDiscounts.length > 0) {{
                const mid = Math.floor(validDiscounts.length / 2);
                const med = validDiscounts.length % 2 === 0
                    ? (validDiscounts[mid - 1] + validDiscounts[mid]) / 2
                    : validDiscounts[mid];
                medEl.innerText = `${{med.toFixed(1)}} 折`;
                medSample.innerText = `中位數（有效樣本 n=${{validDiscounts.length}}）`;
            }} else {{
                medEl.innerText = '—';
                medSample.innerText = '尚無有效可比樣本';
            }}

            let todayCnt = 0, weekCnt = 0;
            activeList.forEach(r => {{
                const d = getDaysDiff(r.court_date_iso);
                if (d === 0) todayCnt++;
                if (d !== null && d >= 0 && d <= 7) weekCnt++;
            }});
            document.getElementById('upcomingCount').innerText = `${{todayCnt}} 件 / ${{weekCnt}} 件`;
            document.getElementById('expiredSummary').innerText = expiredCount > 0 ? `另有 ${{expiredCount}} 件已截止` : '無已截止案件';
            const expLabel = document.getElementById('expiredToggleLabel');
            if (expLabel) expLabel.innerText = `顯示已截止 (${{expiredCount}})`;
        }}

        function renderTable(syncUrl = false) {{
            if (syncUrl) syncUrlParams();
            const kw = document.getElementById('searchInput').value.trim().toLowerCase().replace(/台/g, '臺').replace(/巿/g, '市');
            const countySel = document.getElementById('countyFilter').value;
            const townSel = document.getElementById('townFilter').value;
            const roundSel = document.getElementById('roundFilter').value;
            const checkSel = document.getElementById('checkFilter').value;
            const sortSel = document.getElementById('sortFilter').value;
            const showExpired = document.getElementById('showExpiredToggle').checked;

            let expiredCount = 0;
            const matchedBase = rawData.filter(r => {{
                if (countySel && r.court_county !== countySel) return false;
                if (townSel && r.court_town !== townSel) return false;
                if (roundSel && r.court_round !== roundSel) return false;
                if (checkSel) {{
                    const st = r.court_check || '';
                    if (checkSel === '點交' && st !== '點交') return false;
                    if (checkSel === '不點交' && !st.includes('不點交')) return false;
                    if (checkSel === '部份點交' && !st.includes('部')) return false;
                }}
                if (kw) {{
                    const subText = (r.sub_items || []).map(s => s.address).join(' ');
                    const fullText = (r.court_county + r.court_town + r.court_address + r.court_case_no + r.lvr_address + subText)
                        .toLowerCase().replace(/台/g, '臺').replace(/巿/g, '市');
                    if (!fullText.includes(kw)) return false;
                }}
                const diffDays = getDaysDiff(r.court_date_iso);
                if (diffDays !== null && diffDays < 0) {{
                    expiredCount++;
                    if (!showExpired) return false;
                }}
                return true;
            }});

            // P0-9 排序邏輯（折數排序時，異常與樣本不足永遠排最後）
            const filtered = [...matchedBase].sort((a, b) => {{
                if (sortSel === 'date_asc') {{
                    return (a.court_date_iso || '9999-99-99').localeCompare(b.court_date_iso || '9999-99-99');
                }}
                if (sortSel === 'date_desc') {{
                    return (b.court_date_iso || '0000-00-00').localeCompare(a.court_date_iso || '0000-00-00');
                }}
                if (sortSel === 'price_asc') {{
                    return (a.court_price || 1e15) - (b.court_price || 1e15);
                }}
                if (sortSel === 'unit_asc') {{
                    return (a.court_unit_price || 1e9) - (b.court_unit_price || 1e9);
                }}
                if (sortSel === 'discount_asc') {{
                    const aValid = a.comparable_status === 'ok' && typeof a.discount_main === 'number';
                    const bValid = b.comparable_status === 'ok' && typeof b.discount_main === 'number';
                    if (aValid && !bValid) return -1;
                    if (!aValid && bValid) return 1;
                    if (aValid && bValid) return a.discount_main - b.discount_main;
                    return (a.court_date_iso || '9999-99-99').localeCompare(b.court_date_iso || '9999-99-99');
                }}
                return 0;
            }});

            currentFiltered = filtered;
            updateKpis(filtered, expiredCount);

            const tbody = document.getElementById('tableBody');
            tbody.innerHTML = '';

            if (filtered.length === 0) {{
                tbody.innerHTML = '<tr><td colspan="2" style="text-align:center; padding: 40px; color:#64748b;">查無符合篩選條件的待拍案件，可點擊「✕ 清除」重置條件。</td></tr>';
                return;
            }}

            filtered.forEach((r, idx) => {{
                const tr = document.createElement('tr');
                const docUrl = r.doc_url || '';
                const caseNo = r.court_case_no || '案號未明';
                const batchTag = r.court_batch_no ? ` (${{r.court_batch_no}})` : '';
                const has3d = Boolean(r.court_floor_info || r.lvr_floor_info);
                if (has3d) {{
                    tr.className = 'row-has-3d' + (idx === selectedRecordIndex ? ' row-selected' : '');
                    tr.addEventListener('click', (e) => {{
                        if (e.target.closest('a, button, details, summary')) return;
                        const mode = r.court_floor_info ? 'court' : 'lvr';
                        show3dForRecord(idx, mode);
                    }});
                }}

                // P0-9 時效徽章
                const dDiff = getDaysDiff(r.court_date_iso);
                let timeBadge = '';
                if (dDiff === 0) {{
                    timeBadge = '<span class="badge-today">🔥 今日投標</span>';
                }} else if (dDiff !== null && dDiff > 0) {{
                    timeBadge = `<span class="badge-days">剩餘 ${{dDiff}} 天</span>`;
                }} else if (dDiff !== null && dDiff < 0) {{
                    timeBadge = `<span class="badge-expired">已截止 (${{Math.abs(dDiff)}}天前)</span>`;
                }}

                const caseNoHtml = docUrl
                    ? `<a href="${{docUrl}}" target="_blank" rel="noopener noreferrer" class="meta-tag meta-tag-doc" title="在新分頁開啟司法院公告 PDF">📄 ${{caseNo}}${{batchTag}} ↗</a>`
                    : `<span class="meta-tag">📂 ${{caseNo}}${{batchTag}}</span>`;

                const court3dBtn = r.court_floor_info
                    ? `<button type="button" class="btn-3d btn-3d-court" onclick="show3dForRecord(${{idx}}, 'court')" title="開啟法拍建物 3D 樓層模型">🏢 ${{r.court_floor_info.summary}} (3D)</button>`
                    : '';

                const lvr3dBtn = r.lvr_floor_info
                    ? `<button type="button" class="btn-3d btn-3d-lvr" onclick="show3dForRecord(${{idx}}, 'lvr')" title="開啟實價登錄建物 3D 樓層模型">🏢 ${{r.lvr_floor_info.summary}} (3D)</button>`
                    : '';

                // 法拍單價顯示 (P0-1)
                const courtUnitHtml = r.court_unit_price
                    ? `<span class="unit-price-sub">單價 ${{r.court_unit_price}} 萬/坪${{r.court_is_share ? '（持分）' : ''}}</span>`
                    : '<span class="unit-price-sub">坪數資料不足，無法計算單價</span>';

                // 坪數與持分資訊 (P0-7)
                const pingStr = r.court_building_ping
                    ? (r.court_is_share ? `${{r.court_effective_ping}} 坪 (總${{r.court_building_ping}}坪×${{r.court_share_text}})` : `${{r.court_building_ping}} 坪`)
                    : '—';

                // 風險摘要 (P0-7)
                const riskLines = [];
                if (r.court_preemption && r.court_preemption !== '公告未載明') riskLines.push(`優先承買：${{r.court_preemption}}`);
                if (r.court_usage_summary && r.court_usage_summary !== '公告未載明') riskLines.push(`使用情形：${{r.court_usage_summary}}`);
                const riskHtml = riskLines.length
                    ? `<div class="risk-box">⚠️ ${{riskLines.join(' ｜ ')}}</div>`
                    : '';

                // 同案子項 (P0-6)
                const subs = r.sub_items || [];
                const subHtml = subs.length > 0
                    ? `<details class="sub-items-box"><summary>📎 同案併拍附屬／未保存／共用部分（共 ${{subs.length}} 項，不重複計底價）</summary><ul>${{subs.map(s => `<li>${{s.address}}${{s.building_ping ? `（${{s.building_ping}} 坪）` : ''}}</li>`).join('')}}</ul></details>`
                    : '';

                // 第二欄：折數與可比狀態徽章 (P0-1 ~ P0-4)
                let discountClass = 'discount-muted';
                let discountIcon = 'ℹ️';
                if (r.comparable_status === 'ok') {{
                    if (typeof r.discount_main === 'number' && r.discount_main < 10) {{
                        discountClass = 'discount-good';
                        discountIcon = '✅';
                    }} else {{
                        discountClass = 'discount-neutral';
                        discountIcon = '📊';
                    }}
                }} else if (r.comparable_status === 'abnormal') {{
                    discountClass = 'discount-warn';
                    discountIcon = '⚠️';
                }} else if (r.comparable_status === 'low_sample') {{
                    discountClass = 'discount-muted';
                    discountIcon = '📉';
                }}

                // 第二欄：鄰近 3~5 筆可比成交明細 (P0-4, P0-8)
                const comps = r.comparable_list || [];
                function renderCompItem(c) {{
                    const mAgo = c.months_ago !== null && c.months_ago !== undefined ? `・距今 ${{c.months_ago}} 個月` : '';
                    const oldTag = c.is_old ? '<span class="tag-old">舊行情</span>' : '';
                    const ageStr = c.age_years !== null && c.age_years !== undefined ? `屋齡約 ${{c.age_years}} 年` : '屋齡—';
                    const parkTag = c.includes_parking ? '・含車位' : '';
                    const layoutTag = c.layout ? `・${{c.layout}}` : '';
                    return `
                        <div class="comp-item">
                            <div class="comp-item-top">
                                <span class="comp-addr">${{c.address}}</span>
                                <span class="comp-price">${{c.unit_price}} 萬/坪（總價 NT$ ${{c.total_price_str}}）</span>
                            </div>
                            <div class="comp-meta">
                                <span>🗓️ ${{c.deal_date}}${{mAgo}}</span>
                                ${{oldTag}}
                                <span>📐 ${{c.building_ping}} 坪${{parkTag}}</span>
                                <span>🏗️ ${{ageStr}}</span>
                                <span>🏢 ${{c.floor_summary}}${{layoutTag}}</span>
                                ${{c.map_url ? `<a href="${{c.map_url}}" target="_blank" class="btn-link" style="margin-left:auto; font-size:12px;">📍地圖</a>` : ''}}
                            </div>
                        </div>
                    `;
                }}
                let compListHtml = '';
                if (comps.length > 0) {{
                    const firstTwo = comps.slice(0, 2).map(renderCompItem).join('');
                    const rest = comps.slice(2);
                    const restHtml = rest.length > 0
                        ? `<details class="sub-items-box" style="margin-top:4px;"><summary>展開其餘 ${{rest.length}} 筆鄰近可比成交（共 ${{comps.length}} 筆明細）</summary><div class="comp-list">${{rest.map(renderCompItem).join('')}}</div></details>`
                        : '';
                    compListHtml = `<div class="comp-list">${{firstTwo}}${{restHtml}}</div>`;
                }}

                const lvrSummaryPriceHtml = r.lvr_median_unit_price
                    ? `<div class="price-box lvr-price-box">
                           <span class="price-label">可比實登單價中位數（${{r.lvr_match_type}}）</span>
                           <span class="price-val">${{r.lvr_median_unit_price}} 萬/坪</span>
                       </div>`
                    : `<div class="price-box lvr-price-box" style="background:#f8fafc; border-color:#cbd5e1; color:#475569;">
                           <span class="price-label">可比狀態</span>
                           <span class="price-val" style="font-size:16px;">${{r.lvr_diff_analysis}}</span>
                       </div>`;

                tr.innerHTML = `
                    <!-- 欄位一: 法拍案件主列 -->
                    <td class="td-court">
                        <div class="item-row" style="flex-wrap:wrap;">
                            <span class="tag-county">${{r.court_county}}</span>
                            ${{r.court_town ? `<span class="badge-btype">${{r.court_town}}</span>` : ''}}
                            <span class="badge-btype">${{r.court_btype_cat || '未分類'}}</span>
                            ${{timeBadge}}
                            <span class="address-text" style="width:100%; margin-top:4px;">${{r.court_address}}</span>
                        </div>
                        <div class="price-box court-price-box">
                            <div>
                                <span class="price-label">法拍底價 (${{r.court_round}})</span>
                                ${{courtUnitHtml}}
                            </div>
                            <span class="price-val">NT$ ${{r.court_price_str}}</span>
                        </div>
                        <div class="meta-tags">
                            <span class="meta-tag">💰 保證金: ${{r.court_deposit_str !== '—' ? 'NT$ ' + r.court_deposit_str : '—'}}</span>
                            <span class="meta-tag">📐 建物: ${{pingStr}}</span>
                            <span class="meta-tag">⚖️ 持分: ${{r.court_share_text || '全部'}}</span>
                            <span class="meta-tag">📅 ${{r.court_date}}${{r.court_bid_time && r.court_bid_time !== '—' ? ' ' + r.court_bid_time : ''}}</span>
                            <span class="meta-tag">🏷️ ${{r.court_check}}</span>
                            <span class="meta-tag">🏛️ ${{r.court_court_name || '—'}}</span>
                            ${{caseNoHtml}}
                            ${{court3dBtn}}
                            <div style="margin-left:auto; display:flex; gap:8px; align-items:center;">
                                ${{r.compare_map_url ? `<a href="${{r.compare_map_url}}" target="_blank" class="btn-compare" title="在同一個 Google 地圖畫面同時標示法拍屋與實價登錄位置並規劃步行路線">🗺️ 雙點共同標示 ↗</a>` : ''}}
                                <a href="${{r.google_map_url}}" target="_blank" class="btn-link" title="僅查看法拍屋單點位置">📍 查看地圖</a>
                            </div>
                        </div>
                        ${{riskHtml}}
                        ${{subHtml}}
                    </td>

                    <!-- 欄位二: 同型態可比實價登錄與折數區間 -->
                    <td class="td-lvr">
                        <div class="item-row" style="justify-content:space-between; flex-wrap:wrap;">
                            <span class="discount-pill ${{discountClass}}">${{discountIcon}} ${{r.lvr_diff_analysis}}</span>
                            <div style="display:flex; gap:8px; align-items:center;">
                                ${{lvr3dBtn}}
                                ${{r.compare_map_url ? `<a href="${{r.compare_map_url}}" target="_blank" class="btn-compare" title="在同一個 Google 地圖畫面同時標示法拍屋與實價登錄位置">🗺️ 雙點共同標示 ↗</a>` : ''}}
                            </div>
                        </div>
                        ${{lvrSummaryPriceHtml}}
                        ${{compListHtml}}
                    </td>
                `;
                tbody.appendChild(tr);
            }});
        }}

        /* ================= 右下方 3D 建物樓層模型引擎 ================= */
        function open3dPopover() {{
            const panel = document.getElementById('building3dPanel');
            const launcher = document.getElementById('building3dLauncher');
            if (!panel) return;
            try {{
                if (typeof panel.showPopover === 'function') {{
                    if (!panel.matches(':popover-open')) panel.showPopover();
                }} else {{
                    panel.classList.add(':popover-open');
                    panel.style.display = 'flex';
                }}
            }} catch (e) {{
                panel.classList.add(':popover-open');
                panel.style.display = 'flex';
            }}
            if (launcher) launcher.style.display = 'none';
            document.body.classList.add('has-3d-open');
            start3dLoop();
        }}

        function close3dPanel() {{
            const panel = document.getElementById('building3dPanel');
            const launcher = document.getElementById('building3dLauncher');
            if (panel) {{
                try {{
                    if (typeof panel.hidePopover === 'function' && panel.matches(':popover-open')) {{
                        panel.hidePopover();
                    }} else {{
                        panel.classList.remove(':popover-open');
                        panel.style.display = 'none';
                    }}
                }} catch (e) {{
                    panel.classList.remove(':popover-open');
                    panel.style.display = 'none';
                }}
            }}
            if (b3dAnimId) {{
                cancelAnimationFrame(b3dAnimId);
                b3dAnimId = null;
            }}
            document.body.classList.remove('has-3d-open');
            if (launcher && current3dRecord) launcher.style.display = 'inline-flex';
        }}

        function reopen3dPanel() {{
            if (!current3dRecord) return;
            update3dPanelUI();
            open3dPopover();
        }}

        function show3dForRecord(idx, mode) {{
            const rec = currentFiltered[idx];
            if (!rec) return;
            const targetMode = (mode === 'court' && rec.court_floor_info) ? 'court'
                : (mode === 'lvr' && rec.lvr_floor_info) ? 'lvr'
                : (rec.court_floor_info ? 'court' : (rec.lvr_floor_info ? 'lvr' : null));
            if (!targetMode) return;

            selectedRecordIndex = idx;
            current3dRecord = rec;
            current3dMode = targetMode;

            // 高亮選中的表格列
            document.querySelectorAll('#tableBody tr').forEach((tr, i) => {{
                tr.classList.toggle('row-selected', i === idx);
            }});

            update3dPanelUI();
            open3dPopover();
        }}

        function switch3dMode(mode) {{
            if (!current3dRecord) return;
            if (mode === 'court' && !current3dRecord.court_floor_info) return;
            if (mode === 'lvr' && !current3dRecord.lvr_floor_info) return;
            current3dMode = mode;
            update3dPanelUI();
        }}

        function update3dPanelUI() {{
            if (!current3dRecord) return;
            const r = current3dRecord;
            const isCourt = current3dMode === 'court';
            const info = isCourt ? r.court_floor_info : r.lvr_floor_info;
            if (!info) return;

            const tabCourt = document.getElementById('b3dTabCourt');
            const tabLvr = document.getElementById('b3dTabLvr');
            tabCourt.disabled = !r.court_floor_info;
            tabLvr.disabled = !r.lvr_floor_info;
            tabCourt.className = 'b3d-tab' + (isCourt ? ' active-court' : '');
            tabLvr.className = 'b3d-tab' + (!isCourt ? ' active-lvr' : '');
            tabCourt.innerText = r.court_floor_info ? `🏛️ 法拍 (${{r.court_floor_info.target_label}})` : '🏛️ 法拍 (無樓高)';
            tabLvr.innerText = r.lvr_floor_info ? `🏡 實登 (${{r.lvr_floor_info.target_label}})` : '🏡 實登 (無樓高)';

            const addrEl = document.getElementById('b3dAddr');
            const pillEl = document.getElementById('b3dFloorPill');
            const priceEl = document.getElementById('b3dPrice');
            const launcher = document.getElementById('building3dLauncher');

            const fullAddr = isCourt ? r.court_address : r.lvr_address;
            addrEl.innerText = (isCourt ? '【法拍】' : '【實登】') + fullAddr;
            addrEl.title = fullAddr;

            const bsmtText = info.basement_floors > 0 ? `・地下${{info.basement_floors}}層` : '';
            pillEl.className = 'b3d-pill ' + (isCourt ? 'b3d-pill-court' : 'b3d-pill-lvr');
            pillEl.innerText = `📍 標的：${{info.target_label}} / 地上共 ${{info.total_floors}} 層${{bsmtText}}`;

            priceEl.innerText = isCourt
                ? `底價 NT$ ${{r.court_price_str}}`
                : `成交 NT$ ${{r.lvr_price_str}}`;

            if (launcher) {{
                launcher.innerText = '🏢 開啟3D模型';
            }}
        }}

        function toggle3dAutoRotate() {{
            b3dState.autoRotate = !b3dState.autoRotate;
            const btn = document.getElementById('b3dAutoRotateBtn');
            if (btn) btn.classList.toggle('active', b3dState.autoRotate);
        }}

        function reset3dView() {{
            b3dState.yaw = -0.62;
            b3dState.pitch = 0.34;
            b3dState.zoom = 1.0;
        }}

        function zoom3d(factor) {{
            b3dState.zoom = Math.max(0.65, Math.min(1.85, b3dState.zoom * factor));
        }}

        function setup3dInteractions() {{
            const wrap = document.getElementById('b3dCanvasWrap');
            if (!wrap) return;
            wrap.addEventListener('pointerdown', (e) => {{
                b3dState.dragging = true;
                b3dState.lastX = e.clientX;
                b3dState.lastY = e.clientY;
                b3dState.autoRotate = false;
                const btn = document.getElementById('b3dAutoRotateBtn');
                if (btn) btn.classList.remove('active');
                wrap.setPointerCapture(e.pointerId);
            }});
            wrap.addEventListener('pointermove', (e) => {{
                if (!b3dState.dragging) return;
                const dx = e.clientX - b3dState.lastX;
                const dy = e.clientY - b3dState.lastY;
                b3dState.lastX = e.clientX;
                b3dState.lastY = e.clientY;
                b3dState.yaw += dx * 0.012;
                b3dState.pitch = Math.max(0.08, Math.min(0.85, b3dState.pitch + dy * 0.008));
            }});
            const endDrag = () => {{ b3dState.dragging = false; }};
            wrap.addEventListener('pointerup', endDrag);
            wrap.addEventListener('pointercancel', endDrag);
            wrap.addEventListener('wheel', (e) => {{
                e.preventDefault();
                zoom3d(e.deltaY < 0 ? 1.08 : 0.92);
            }}, {{ passive: false }});
        }}

        function start3dLoop() {{
            if (b3dAnimId) return;
            function tick() {{
                b3dState.pulse += 0.06;
                if (b3dState.autoRotate && !b3dState.dragging) {{
                    b3dState.yaw += 0.006;
                }}
                render3dBuilding();
                b3dAnimId = requestAnimationFrame(tick);
            }}
            b3dAnimId = requestAnimationFrame(tick);
        }}

        function render3dBuilding() {{
            const canvas = document.getElementById('building3dCanvas');
            if (!canvas || !current3dRecord) return;
            const info = current3dMode === 'court' ? current3dRecord.court_floor_info : current3dRecord.lvr_floor_info;
            if (!info) return;

            const dpr = Math.min(window.devicePixelRatio || 1, 2);
            const rect = canvas.getBoundingClientRect();
            const W = Math.max(240, rect.width);
            const H = Math.max(180, rect.height);
            if (canvas.width !== Math.round(W * dpr) || canvas.height !== Math.round(H * dpr)) {{
                canvas.width = Math.round(W * dpr);
                canvas.height = Math.round(H * dpr);
            }}
            const ctx = canvas.getContext('2d');
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            ctx.clearRect(0, 0, W, H);

            const isCourt = current3dMode === 'court';
            const totalAbove = Math.max(1, info.total_floors || 1);
            const totalBelow = Math.max(0, info.basement_floors || 0);
            const totalLevels = totalAbove + totalBelow;
            const targetSet = new Set(info.target_floors || []);
            const isLowRise = totalAbove <= 4;

            // 根據總樓層數動態調整每層高度與建築寬度
            const maxH = H * 0.64 * b3dState.zoom;
            const floorH = isLowRise
                ? (totalAbove === 1 ? 42 * b3dState.zoom : Math.min(34 * b3dState.zoom, maxH / Math.max(totalLevels, 2.6)))
                : Math.min(26 * b3dState.zoom, maxH / Math.max(totalLevels, 3));
            const bWidth = isLowRise
                ? (totalAbove === 1 ? 112 * b3dState.zoom : 82 * b3dState.zoom)
                : Math.min(115, Math.max(58, 96 - totalAbove * 1.1)) * b3dState.zoom;
            const bDepth = isLowRise
                ? (totalAbove === 1 ? 84 * b3dState.zoom : 75 * b3dState.zoom)
                : bWidth * 0.72;

            const cosY = Math.cos(b3dState.yaw);
            const sinY = Math.sin(b3dState.yaw);
            const cosP = Math.cos(b3dState.pitch);
            const sinP = Math.sin(b3dState.pitch);

            // 將 3D 世界座標 (x, y向上, z) 投影到 2D 畫布
            const centerX = W * 0.45;
            const midYWorld = isLowRise
                ? ((totalAbove === 1 ? 0.85 : totalAbove * 0.52) - totalBelow * 0.5) * floorH
                : ((totalAbove - totalBelow) * 0.5) * floorH;
            const centerY = H * 0.55;

            function proj(x, y, z) {{
                const rx = x * cosY - z * sinY;
                const rz = x * sinY + z * cosY;
                const ry = y - midYWorld;
                const py = ry * cosP - rz * sinP;
                const pz = ry * sinP + rz * cosP;
                const persp = 680 / (680 - pz);
                return {{
                    x: centerX + rx * persp,
                    y: centerY - py * persp,
                    z: pz
                }};
            }}

            function drawPoly(pts, fill, stroke, lineWidth = 1) {{
                ctx.beginPath();
                ctx.moveTo(pts[0].x, pts[0].y);
                for (let i = 1; i < pts.length; i++) ctx.lineTo(pts[i].x, pts[i].y);
                ctx.closePath();
                if (fill) {{
                    ctx.fillStyle = fill;
                    ctx.fill();
                }}
                if (stroke) {{
                    ctx.strokeStyle = stroke;
                    ctx.lineWidth = lineWidth;
                    ctx.stroke();
                }}
            }}

            const hwBase = bWidth * 0.5;
            const hdBase = bDepth * 0.5;
            let anchorTargetY = null;
            const pulseAlpha = 0.78 + 0.22 * Math.sin(b3dState.pulse);

            if (isLowRise) {{
                // ============ 台灣常見住宅模型：1 層平房 & 2~4 層透天厝 ============
                const unit = bWidth / (totalAbove === 1 ? 3.2 : 2.4);
                const faces = [];

                function pushFace(worldPts, fill, stroke, lw = 0.9, zBias = 0) {{
                    const p = worldPts.map(pt => proj(pt[0], pt[1], pt[2]));
                    let zSum = 0;
                    for (let i = 0; i < p.length; i++) zSum += p[i].z;
                    faces.push({{ pts: p, fill, stroke, lw, z: (zSum / p.length) + zBias }});
                }}

                function pushBox(cx, cy, cz, w, h, d, pal, stroke, lw = 0.85, zBias = 0) {{
                    const x0 = cx - w / 2, x1 = cx + w / 2;
                    const y0 = cy - h / 2, y1 = cy + h / 2;
                    const z0 = cz - d / 2, z1 = cz + d / 2;
                    // +z 正面, -z 背面, +x 右面, -x 左面, +y 頂面
                    pushFace([[x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1]], pal.front, stroke, lw, zBias);
                    pushFace([[x1, y0, z0], [x0, y0, z0], [x0, y1, z0], [x1, y1, z0]], pal.back, stroke, lw, zBias);
                    pushFace([[x1, y0, z1], [x1, y0, z0], [x1, y1, z0], [x1, y1, z1]], pal.right, stroke, lw, zBias);
                    pushFace([[x0, y0, z0], [x0, y0, z1], [x0, y1, z1], [x0, y1, z0]], pal.left, stroke, lw, zBias);
                    pushFace([[x0, y1, z1], [x1, y1, z1], [x1, y1, z0], [x0, y1, z0]], pal.top, stroke, lw, zBias);
                }}

                function pushFrontWindow(wx, wy, faceZ, zBias = 2.0) {{
                    const fw = 0.52 * unit, fh = 0.56 * unit;
                    const gw = 0.40 * unit, gh = 0.44 * unit;
                    const zf = faceZ + 0.03 * unit;
                    const zg = faceZ + 0.05 * unit;
                    pushFace([
                        [wx - fw / 2, wy - fh / 2, zf], [wx + fw / 2, wy - fh / 2, zf],
                        [wx + fw / 2, wy + fh / 2, zf], [wx - fw / 2, wy + fh / 2, zf]
                    ], '#b9ab92', 'rgba(90,78,60,0.45)', 0.7, zBias);
                    pushFace([
                        [wx - gw / 2, wy - gh / 2, zg], [wx + gw / 2, wy - gh / 2, zg],
                        [wx + gw / 2, wy + gh / 2, zg], [wx - gw / 2, wy + gh / 2, zg]
                    ], '#5b7a8c', 'rgba(226,232,240,0.35)', 0.6, zBias + 0.6);
                }}

                // 1. 庭院草地平台與前方馬路 (y = 0)
                const gHalf = 2.35 * unit;
                const gPts = [
                    proj(-gHalf, 0, -gHalf), proj(gHalf, 0, -gHalf),
                    proj(gHalf, 0, gHalf), proj(-gHalf, 0, gHalf)
                ];
                drawPoly(gPts, 'rgba(176, 194, 162, 0.78)', 'rgba(148, 163, 184, 0.4)', 1);
                const roadZ0 = gHalf - 0.62 * unit, roadZ1 = gHalf;
                const roadPts = [
                    proj(-gHalf, 0.5, roadZ0), proj(gHalf, 0.5, roadZ0),
                    proj(gHalf, 0.5, roadZ1), proj(-gHalf, 0.5, roadZ1)
                ];
                drawPoly(roadPts, 'rgba(130, 128, 118, 0.88)', 'rgba(100, 100, 92, 0.45)', 0.8);

                // 地下層 (若有)
                const bsmtPal = {{ front: '#475569', right: '#334155', back: '#475569', left: '#1e293b', top: '#64748b' }};
                for (let b = totalBelow; b >= 1; b--) {{
                    const lvl = -b;
                    const isT = targetSet.has(lvl);
                    const y0 = lvl * floorH;
                    const pal = isT ? (isCourt
                        ? {{ front: `rgba(239,68,68,${{pulseAlpha.toFixed(2)}})`, right: '#b91c1c', back: '#dc2626', left: '#991b1b', top: '#fca5a5' }}
                        : {{ front: `rgba(14,165,233,${{pulseAlpha.toFixed(2)}})`, right: '#0369a1', back: '#0284c7', left: '#075985', top: '#bae6fd' }})
                        : bsmtPal;
                    pushBox(0, y0 + floorH * 0.5, 0, bWidth, floorH * 0.96, bDepth, pal, isT ? '#fde047' : 'rgba(148,163,184,0.35)', isT ? 1.5 : 0.7);
                    if (isT) anchorTargetY = y0 + floorH * 0.5;
                }}

                const wallCream = {{ front: '#e8dcc8', right: '#d2c3a8', back: '#ddd0ba', left: '#bfb094', top: '#f0e6d6' }};
                const trimPal = {{ front: '#b9ab92', right: '#a3947a', back: '#b0a288', left: '#94866d', top: '#cfc3ac' }};
                const flatRoofPal = {{ front: '#9aa3a8', right: '#808a90', back: '#929ca1', left: '#737d82', top: '#b2bbc0' }};
                const accentStroke = isCourt ? '#fde047' : '#38bdf8';
                const targetWallPal = isCourt
                    ? {{ front: `rgba(239,68,68,${{pulseAlpha.toFixed(2)}})`, right: '#b91c1c', back: '#dc2626', left: '#991b1b', top: '#fca5a5' }}
                    : {{ front: `rgba(14,165,233,${{pulseAlpha.toFixed(2)}})`, right: '#0369a1', back: '#0284c7', left: '#075985', top: '#bae6fd' }};

                const faceZ = bDepth / 2;

                if (totalAbove === 1) {{
                    // ---- 一層平房：米色牆面 + 紅瓦斜屋頂 + 中央木門與門階 + 左右窗戶 ----
                    const H1 = floorH;
                    const isT = targetSet.has(1);
                    const wallStroke = isT ? accentStroke : 'rgba(120, 108, 90, 0.55)';
                    pushBox(0, H1 / 2, 0, bWidth, H1, bDepth, wallCream, wallStroke, isT ? 1.8 : 0.9);
                    if (isT) anchorTargetY = H1 * 0.55;

                    // 中央木門 + 門前台階 + 左右窗戶
                    const dw = 0.52 * unit, dh = H1 * 0.68;
                    pushFace([
                        [-dw / 2, 0, faceZ + 0.03 * unit], [dw / 2, 0, faceZ + 0.03 * unit],
                        [dw / 2, dh, faceZ + 0.03 * unit], [-dw / 2, dh, faceZ + 0.03 * unit]
                    ], '#7a5c45', '#543d2c', 0.8, 2.0);
                    pushBox(0, 0.045 * unit, faceZ + 0.17 * unit, 0.85 * unit, 0.09 * unit, 0.34 * unit, trimPal, 'rgba(90,78,60,0.4)', 0.7, 1.5);
                    pushFrontWindow(-1.0 * unit, H1 * 0.54, faceZ, 2.0);
                    pushFrontWindow(1.0 * unit, H1 * 0.54, faceZ, 2.0);

                    // 紅瓦雙坡斜屋頂 (Gable Tile Roof)
                    const rW = (bWidth + 0.5 * unit) / 2;
                    const rD = (bDepth + 0.5 * unit) / 2;
                    const rH = 0.88 * unit;
                    const yRoof = H1;
                    // 前後山牆三角形
                    pushFace([[-rW, yRoof, rD], [rW, yRoof, rD], [0, yRoof + rH, rD]], '#d8cbb5', '#8c4b34', 0.9, 1.0);
                    pushFace([[rW, yRoof, -rD], [-rW, yRoof, -rD], [0, yRoof + rH, -rD]], '#bfb096', '#8c4b34', 0.9, 1.0);
                    // 左右紅瓦斜坡面
                    pushFace([[rW, yRoof, rD], [rW, yRoof, -rD], [0, yRoof + rH, -rD], [0, yRoof + rH, rD]], '#b5654a', '#8c4b34', 1.0, 1.2);
                    pushFace([[-rW, yRoof, -rD], [-rW, yRoof, rD], [0, yRoof + rH, rD], [0, yRoof + rH, -rD]], '#c97659', '#8c4b34', 1.0, 1.2);
                }} else {{
                    // ---- 2~4 層透天厝：逐層牆體 + 1F 鐵捲門/店面門 + 2F以上陽台欄杆 + 平屋頂與不鏽鋼水塔 ----
                    const isWholeHouse = info.is_whole || targetSet.size >= totalAbove;
                    for (let i = 0; i < totalAbove; i++) {{
                        const lvl = i + 1;
                        const isT = targetSet.has(lvl);
                        const y0 = i * floorH;
                        const yc = y0 + floorH / 2;
                        // 全棟拍賣保留溫潤米白透天外觀並加發光外框；單層標示則高亮該層色彩
                        const useColorHighlight = isT && !isWholeHouse;
                        const pal = useColorHighlight ? targetWallPal : wallCream;
                        const st = isT ? accentStroke : 'rgba(120, 108, 90, 0.45)';
                        const lw = isT ? (useColorHighlight ? 1.8 : 1.45) : 0.8;

                        pushBox(0, yc, 0, bWidth, floorH * 0.98, bDepth, pal, st, lw);
                        if (isT) anchorTargetY = yc;

                        if (i === 0) {{
                            // 1 樓：車庫/店面拉門 + 右側窗戶
                            const gw = 1.08 * unit, gh = floorH * 0.72;
                            const gx = -0.45 * unit;
                            pushFace([
                                [gx - gw / 2, 0, faceZ + 0.03 * unit], [gx + gw / 2, 0, faceZ + 0.03 * unit],
                                [gx + gw / 2, gh, faceZ + 0.03 * unit], [gx - gw / 2, gh, faceZ + 0.03 * unit]
                            ], '#7a5c45', '#523b2a', 0.8, 2.0);
                            pushFrontWindow(0.70 * unit, yc + 0.04 * floorH, faceZ, 2.0);
                        }} else {{
                            // 2~4 樓：雙窗 + 突出陽台底板與前緣欄杆
                            pushFrontWindow(-0.55 * unit, yc + 0.05 * floorH, faceZ, 2.0);
                            pushFrontWindow(0.55 * unit, yc + 0.05 * floorH, faceZ, 2.0);
                            const balW = 1.65 * unit, balD = 0.42 * unit;
                            const balZ = faceZ + balD / 2;
                            // 陽台底板
                            pushBox(0, y0 + 0.04 * floorH, balZ, balW, 0.08 * floorH, balD, trimPal, 'rgba(90,78,60,0.45)', 0.7, 2.5);
                            // 陽台前方欄杆頂桿與左右立柱
                            const railZ = faceZ + balD - 0.03 * unit;
                            const railH = floorH * 0.34;
                            pushBox(0, y0 + railH, railZ, balW, 0.045 * floorH, 0.04 * unit, trimPal, 'rgba(90,78,60,0.4)', 0.6, 3.0);
                            pushBox(-balW / 2 + 0.03 * unit, y0 + railH / 2, railZ, 0.045 * unit, railH, 0.04 * unit, trimPal, null, 0.5, 2.8);
                            pushBox(balW / 2 - 0.03 * unit, y0 + railH / 2, railZ, 0.045 * unit, railH, 0.04 * unit, trimPal, null, 0.5, 2.8);
                        }}
                    }}

                    // 平屋頂女兒牆簷板
                    const Htop = totalAbove * floorH;
                    pushBox(0, Htop + 0.06 * unit, 0, bWidth + 0.14 * unit, 0.12 * unit, bDepth + 0.14 * unit, flatRoofPal, 'rgba(100,116,139,0.55)', 0.9, 1.0);

                    // 屋頂台灣經典不鏽鋼圓形水塔 (8 邊柱體近似圓柱)
                    const tx = 0.58 * unit, tz = -0.45 * unit;
                    const tr = 0.26 * unit, th = 0.42 * unit;
                    const ty0 = Htop + 0.12 * unit, ty1 = ty0 + th;
                    const segs = 8;
                    const topRing = [];
                    for (let k = 0; k < segs; k++) {{
                        const a0 = (k / segs) * Math.PI * 2;
                        const a1 = ((k + 1) / segs) * Math.PI * 2;
                        const x0 = tx + Math.cos(a0) * tr, z0 = tz + Math.sin(a0) * tr;
                        const x1 = tx + Math.cos(a1) * tr, z1 = tz + Math.sin(a1) * tr;
                        topRing.push([x0, ty1, z0]);
                        const shade = k % 2 === 0 ? '#a8bcc1' : '#8da3a9';
                        pushFace([[x0, ty0, z0], [x1, ty0, z1], [x1, ty1, z1], [x0, ty1, z0]], shade, 'rgba(71,85,105,0.45)', 0.6, 1.5);
                    }}
                    pushFace(topRing, '#c4d5d9', 'rgba(71,85,105,0.5)', 0.7, 2.0);
                }}

                // 依深度由遠到近繪製所有立體面
                faces.sort((a, b) => a.z - b.z);
                for (let i = 0; i < faces.length; i++) {{
                    const f = faces[i];
                    drawPoly(f.pts, f.fill, f.stroke, f.lw);
                }}
            }} else {{
                // ============ 華廈與大樓模型 (5 層以上維持原設計不變) ============
                // 1. 繪製地面格線平台 (y = 0)
                const gHalf = bWidth * 1.18;
                const gPts = [
                    proj(-gHalf, 0, -gHalf),
                    proj(gHalf, 0, -gHalf),
                    proj(gHalf, 0, gHalf),
                    proj(-gHalf, 0, gHalf)
                ];
                drawPoly(gPts, 'rgba(30, 41, 59, 0.55)', 'rgba(100, 116, 139, 0.35)', 1);

                ctx.strokeStyle = 'rgba(148, 163, 184, 0.14)';
                ctx.lineWidth = 1;
                const gridSteps = 4;
                for (let i = -gridSteps; i <= gridSteps; i++) {{
                    const d = (i / gridSteps) * gHalf;
                    const p1 = proj(d, 0, -gHalf), p2 = proj(d, 0, gHalf);
                    ctx.beginPath(); ctx.moveTo(p1.x, p1.y); ctx.lineTo(p2.x, p2.y); ctx.stroke();
                    const q1 = proj(-gHalf, 0, d), q2 = proj(gHalf, 0, d);
                    ctx.beginPath(); ctx.moveTo(q1.x, q1.y); ctx.lineTo(q2.x, q2.y); ctx.stroke();
                }}

                // 繪製單一 3D 樓層方塊（由下往上疊加，確保 Painter's algorithm 遮擋正確）
                function drawSlab(y0, y1, hw, hd, colors, isTarget) {{
                    const v = [
                        proj(-hw, y0, -hd), proj(hw, y0, -hd), proj(hw, y0, hd), proj(-hw, y0, hd),
                        proj(-hw, y1, -hd), proj(hw, y1, -hd), proj(hw, y1, hd), proj(-hw, y1, hd)
                    ];
                    const sides = [
                        {{ pts: [v[0], v[1], v[5], v[4]], col: colors.front, z: (v[0].z + v[1].z + v[5].z + v[4].z) / 4, face: 'front' }},
                        {{ pts: [v[1], v[2], v[6], v[5]], col: colors.right, z: (v[1].z + v[2].z + v[6].z + v[5].z) / 4, face: 'right' }},
                        {{ pts: [v[2], v[3], v[7], v[6]], col: colors.back,  z: (v[2].z + v[3].z + v[7].z + v[6].z) / 4, face: 'back' }},
                        {{ pts: [v[3], v[0], v[4], v[7]], col: colors.left,  z: (v[3].z + v[0].z + v[4].z + v[7].z) / 4, face: 'left' }}
                    ];
                    sides.sort((a, b) => a.z - b.z);
                    for (let i = 2; i < 4; i++) {{
                        const s = sides[i];
                        drawPoly(s.pts, s.col, colors.stroke, isTarget ? 1.6 : 0.8);
                        if (floorH >= 7) {{
                            const wCols = s.face === 'front' || s.face === 'back' ? 4 : 3;
                            for (let c = 0; c < wCols; c++) {{
                                const t0 = (c + 0.18) / wCols;
                                const t1 = (c + 0.82) / wCols;
                                const b0 = {{ x: s.pts[0].x + (s.pts[1].x - s.pts[0].x) * t0, y: s.pts[0].y + (s.pts[1].y - s.pts[0].y) * t0 }};
                                const b1 = {{ x: s.pts[0].x + (s.pts[1].x - s.pts[0].x) * t1, y: s.pts[0].y + (s.pts[1].y - s.pts[0].y) * t1 }};
                                const u0 = {{ x: s.pts[3].x + (s.pts[2].x - s.pts[3].x) * t0, y: s.pts[3].y + (s.pts[2].y - s.pts[3].y) * t0 }};
                                const u1 = {{ x: s.pts[3].x + (s.pts[2].x - s.pts[3].x) * t1, y: s.pts[3].y + (s.pts[2].y - s.pts[3].y) * t1 }};
                                const wy0 = 0.24, wy1 = 0.78;
                                const wp = [
                                    {{ x: b0.x + (u0.x - b0.x) * wy0, y: b0.y + (u0.y - b0.y) * wy0 }},
                                    {{ x: b1.x + (u1.x - b1.x) * wy0, y: b1.y + (u1.y - b1.y) * wy0 }},
                                    {{ x: b1.x + (u1.x - b1.x) * wy1, y: b1.y + (u1.y - b1.y) * wy1 }},
                                    {{ x: b0.x + (u0.x - b0.x) * wy1, y: b0.y + (u0.y - b0.y) * wy1 }}
                                ];
                                drawPoly(wp, colors.window, null);
                            }}
                        }}
                    }}
                    drawPoly([v[4], v[5], v[6], v[7]], colors.top, colors.stroke, isTarget ? 1.5 : 0.7);
                }}

                const targetPalette = isCourt ? {{
                    front: `rgba(239, 68, 68, ${{pulseAlpha.toFixed(2)}})`,
                    right: `rgba(185, 28, 28, ${{pulseAlpha.toFixed(2)}})`,
                    back:  `rgba(220, 38, 38, ${{pulseAlpha.toFixed(2)}})`,
                    left:  `rgba(153, 27, 27, ${{pulseAlpha.toFixed(2)}})`,
                    top:   'rgba(252, 165, 165, 0.95)',
                    stroke:'#fef08a',
                    window:'rgba(254, 249, 195, 0.92)'
                }} : {{
                    front: `rgba(14, 165, 233, ${{pulseAlpha.toFixed(2)}})`,
                    right: `rgba(3, 105, 161, ${{pulseAlpha.toFixed(2)}})`,
                    back:  `rgba(2, 132, 199, ${{pulseAlpha.toFixed(2)}})`,
                    left:  `rgba(7, 89, 133, ${{pulseAlpha.toFixed(2)}})`,
                    top:   'rgba(186, 230, 253, 0.95)',
                    stroke:'#bae6fd',
                    window:'rgba(240, 249, 255, 0.95)'
                }};

                const normalPalette = {{
                    front: 'rgba(148, 163, 184, 0.42)',
                    right: 'rgba(100, 116, 139, 0.48)',
                    back:  'rgba(148, 163, 184, 0.40)',
                    left:  'rgba(71, 85, 105, 0.50)',
                    top:   'rgba(203, 213, 225, 0.38)',
                    stroke:'rgba(203, 213, 225, 0.38)',
                    window:'rgba(226, 232, 240, 0.25)'
                }};

                const basementPalette = {{
                    front: 'rgba(71, 85, 105, 0.52)',
                    right: 'rgba(51, 65, 85, 0.58)',
                    back:  'rgba(71, 85, 105, 0.50)',
                    left:  'rgba(30, 41, 59, 0.62)',
                    top:   'rgba(100, 116, 139, 0.35)',
                    stroke:'rgba(148, 163, 184, 0.3)',
                    window:'rgba(148, 163, 184, 0.14)'
                }};

                const levels = [];
                for (let b = totalBelow; b >= 1; b--) levels.push(-b);
                for (let f = 1; f <= totalAbove; f++) levels.push(f);

                levels.forEach(lvl => {{
                    const isTarget = targetSet.has(lvl);
                    const y0 = lvl > 0 ? (lvl - 1) * floorH : lvl * floorH;
                    const y1 = y0 + floorH * 0.94;
                    const expand = isTarget ? 1.07 : 1.0;
                    const pal = isTarget ? targetPalette : (lvl < 0 ? basementPalette : normalPalette);
                    drawSlab(y0, y1, hwBase * expand, hdBase * expand, pal, isTarget);
                    if (isTarget) {{
                        anchorTargetY = (y0 + y1) * 0.5;
                    }}
                }});

                // 屋頂機房 / 女兒牆點綴
                const roofY = totalAbove * floorH;
                drawSlab(roofY, roofY + Math.min(10, floorH * 0.6), hwBase * 0.42, hdBase * 0.42, {{
                    front: 'rgba(100, 116, 139, 0.7)',
                    right: 'rgba(71, 85, 105, 0.75)',
                    back:  'rgba(100, 116, 139, 0.68)',
                    left:  'rgba(51, 65, 85, 0.78)',
                    top:   'rgba(148, 163, 184, 0.82)',
                    stroke:'rgba(203, 213, 225, 0.5)',
                    window:'transparent'
                }}, false);
            }}

            // 4. 左側樓高標尺 (1F ~ 頂層)
            const rulerX = -hwBase * 1.45;
            const rBot = proj(rulerX, -totalBelow * floorH, 0);
            const rTop = proj(rulerX, totalAbove * floorH, 0);
            ctx.strokeStyle = 'rgba(148, 163, 184, 0.45)';
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.moveTo(rBot.x, rBot.y);
            ctx.lineTo(rTop.x, rTop.y);
            ctx.stroke();

            ctx.font = '700 10px -apple-system, BlinkMacSystemFont, sans-serif';
            ctx.fillStyle = '#94a3b8';
            ctx.textAlign = 'right';
            ctx.textBaseline = 'middle';
            const ticks = [1, totalAbove];
            if (totalAbove >= 8) ticks.push(Math.round(totalAbove / 2));
            if (totalBelow > 0) ticks.push(-totalBelow);
            [...new Set(ticks)].forEach(t => {{
                const ty = t > 0 ? (t - 0.5) * floorH : (t + 0.5) * floorH;
                const pt = proj(rulerX, ty, 0);
                ctx.fillText(t < 0 ? `B${{Math.abs(t)}}` : `${{t}}F`, pt.x - 5, pt.y);
            }});

            // 5. 右側標的物樓層引線與發光標籤
            if (anchorTargetY !== null) {{
                const pStart = proj(hwBase * 1.07, anchorTargetY, 0);
                const labelX = Math.min(W - 8, Math.max(pStart.x + 24, W * 0.67));
                const labelY = Math.max(24, Math.min(H - 36, pStart.y));

                ctx.strokeStyle = isCourt ? '#fde047' : '#38bdf8';
                ctx.lineWidth = 2;
                ctx.beginPath();
                ctx.moveTo(pStart.x, pStart.y);
                ctx.lineTo(labelX - 4, labelY);
                ctx.stroke();

                ctx.fillStyle = isCourt ? '#fef08a' : '#7dd3fc';
                ctx.beginPath();
                ctx.arc(pStart.x, pStart.y, 3.8, 0, Math.PI * 2);
                ctx.fill();

                const badgeTxt = `📍 ${{info.target_label}}`;
                ctx.font = '800 12px -apple-system, BlinkMacSystemFont, sans-serif';
                const tw = ctx.measureText(badgeTxt).width;
                const bw = tw + 14;
                const bh = 24;
                const bx = Math.min(W - bw - 6, labelX - 2);
                const by = labelY - bh / 2;

                ctx.fillStyle = isCourt ? '#dc2626' : '#0284c7';
                ctx.beginPath();
                ctx.roundRect ? ctx.roundRect(bx, by, bw, bh, 7) : ctx.rect(bx, by, bw, bh);
                ctx.fill();
                ctx.strokeStyle = isCourt ? '#fde047' : '#bae6fd';
                ctx.lineWidth = 1.2;
                ctx.stroke();

                ctx.fillStyle = '#ffffff';
                ctx.textAlign = 'left';
                ctx.textBaseline = 'middle';
                ctx.fillText(badgeTxt, bx + 7, by + bh / 2 + 0.5);
            }}
        }}

        function exportExcel() {{
            const headers = [
                "【法拍】縣市", "【法拍】行政區", "【法拍】住址", "【法拍】型態", "【法拍】拍賣底價(元)", "【法拍】保證金(元)", "【法拍】建物坪數", "【法拍】持分", "【法拍】法拍單價(萬/坪)", "【法拍】拍次", "【法拍】投標日期", "【法拍】案號與法院", "【法拍】點交",
                "|",
                "【實登】可比狀態", "【實登】可比樣本數", "【實登】單價中位數(萬/坪)", "【實登】單價比折數", "【實登】比對說明與折數區間"
            ];
            const dataRows = [headers];
            const exportList = currentFiltered.length ? currentFiltered : rawData;
            exportList.forEach(r => {{
                const caseStr = r.court_court_name ? (r.court_court_name + ' ' + (r.court_case_no || '')) : (r.court_case_no || '');
                dataRows.push([
                    r.court_county, r.court_town || '', r.court_address, r.court_btype_cat || '', r.court_price_str, r.court_deposit_str || '—',
                    r.court_effective_ping || '—', r.court_share_text || '全部', r.court_unit_price || '—', r.court_round, r.court_date, caseStr, r.court_check,
                    "|",
                    r.comparable_status || '', r.sample_count || 0, r.lvr_median_unit_price || '—',
                    (r.comparable_status === 'ok' && r.discount_main) ? (r.discount_main + ' 折') : '—',
                    r.lvr_diff_analysis
                ]);
            }});

            if (typeof XLSX !== 'undefined') {{
                const ws = XLSX.utils.aoa_to_sheet(dataRows);
                const wb = XLSX.utils.book_new();
                XLSX.utils.book_append_sheet(wb, ws, "南高法拍與實價比對");
                const todayStr = new Date().toISOString().slice(0, 10).replace(/-/g, '');
                XLSX.writeFile(wb, `臺南高雄法拍屋與實價登錄比對清單_${{todayStr}}.xlsx`);
            }} else {{
                alert("正在下載 Excel 檔案...");
                window.location.href = '/api/export?format=excel';
            }}
        }}

        function exportCSV() {{
            const headers = [
                "【法拍】縣市", "【法拍】行政區", "【法拍】住址", "【法拍】型態", "【法拍】拍賣底價(元)", "【法拍】保證金(元)", "【法拍】建物坪數", "【法拍】持分", "【法拍】法拍單價(萬/坪)", "【法拍】拍次", "【法拍】投標日期", "【法拍】案號與法院", "【法拍】點交",
                "|",
                "【實登】可比狀態", "【實登】可比樣本數", "【實登】單價中位數(萬/坪)", "【實登】單價比折數", "【實登】比對說明與折數區間"
            ];
            let csvContent = "\\uFEFF" + headers.join(",") + "\\n";
            const exportList = currentFiltered.length ? currentFiltered : rawData;
            exportList.forEach(r => {{
                const caseStr = r.court_court_name ? (r.court_court_name + ' ' + (r.court_case_no || '')) : (r.court_case_no || '');
                const row = [
                    r.court_county, r.court_town || '', r.court_address, r.court_btype_cat || '', r.court_price_str, r.court_deposit_str || '—',
                    r.court_effective_ping || '—', r.court_share_text || '全部', r.court_unit_price || '—', r.court_round, r.court_date, caseStr, r.court_check,
                    "|",
                    r.comparable_status || '', r.sample_count || 0, r.lvr_median_unit_price || '—',
                    (r.comparable_status === 'ok' && r.discount_main) ? (r.discount_main + ' 折') : '—',
                    r.lvr_diff_analysis
                ].map(v => `"${{String(v).replace(/"/g, '""')}}"` );
                csvContent += row.join(",") + "\\n";
            }});
            const blob = new Blob([csvContent], {{ type: 'text/csv;charset=utf-8;' }});
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            const todayStr = new Date().toISOString().slice(0, 10).replace(/-/g, '');
            a.download = `臺南高雄法拍屋與實價登錄比對清單_${{todayStr}}.csv`;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
        }}

        window.onload = init;
    </script>
</body>
</html>
"""
        for p in paths:
            with open(p, "w", encoding="utf-8") as f:
                f.write(html_template)


if __name__ == "__main__":
    runner = DailyCourtLvrRunner()
    # 執行比對（抓取前 2 頁，約 20~30 筆示範）
    runner.run_daily_pipeline(max_pages=2, page_size=15, open_browser=False)
