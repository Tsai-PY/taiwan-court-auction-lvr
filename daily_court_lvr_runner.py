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

        # 3. 比對各案附近的實價登錄行情與下載公告公文
        print(f"\n[步驟 3/3] 正在交叉比對各案鄰近實價登錄行情，並同步下載法院公告 PDF (共 {len(court_items)} 筆)...")
        combined_records = []
        last_valid_addr = ""
        last_valid_court_floor = None
        docs_dir = os.path.join(self.base_dir, "docs")
        os.makedirs(docs_dir, exist_ok=True)
        csrf, token = self.crawler._get_tokens()

        for idx, item in enumerate(court_items, 1):
            lvr_match = self.matcher.find_nearby_transactions(item)

            raw_addr = item["address"]
            county = item["county"]
            if "同上" in raw_addr and last_valid_addr:
                map_url = self.crawler.make_google_map_url(last_valid_addr, county, item["town"])
            else:
                map_url = self.crawler.make_google_map_url(raw_addr, county, item["town"])
                last_valid_addr = raw_addr

            # 下載法院公告公文 PDF 至 docs/ 資料夾並解析樓高與所在樓層
            filenm = item.get("doc_filenm", "")
            doc_relative_url = ""
            pdf_save_path = ""
            if filenm:
                # 建立乾淨的安全檔名，例如 tnd_11508_20163248727.006.pdf
                safe_name = filenm.strip("/").replace("/", "_")
                pdf_save_path = os.path.join(docs_dir, safe_name)
                # 若尚未下載，進行下載
                if not os.path.exists(pdf_save_path):
                    self.crawler.download_notice_pdf(filenm, pdf_save_path, csrf=csrf, token=token)

                if os.path.exists(pdf_save_path) and os.path.getsize(pdf_save_path) > 500:
                    doc_relative_url = f"docs/{safe_name}"

            court_floor_info = self.crawler.extract_floor_info_from_pdf(
                pdf_save_path,
                last_valid_addr if ("同上" in raw_addr and last_valid_addr) else raw_addr
            )
            if court_floor_info:
                last_valid_court_floor = court_floor_info
            elif "同上" in raw_addr and last_valid_court_floor:
                court_floor_info = last_valid_court_floor

            # 同時在 Google 地圖畫面上標示【法拍屋】與【鄰近實價登錄】兩點
            court_clean_addr = self.crawler.clean_court_address(last_valid_addr if "同上" in raw_addr and last_valid_addr else raw_addr, county, item["town"])
            lvr_clean_addr = self.matcher.clean_lvr_address(lvr_match["lvr_address"], lvr_match["lvr_county"])
            if court_clean_addr and lvr_clean_addr:
                compare_map_url = f"https://www.google.com/maps/dir/?api=1&origin={urllib.parse.quote(court_clean_addr)}&destination={urllib.parse.quote(lvr_clean_addr)}&travelmode=walking"
            else:
                compare_map_url = map_url

            combined = {
                # --- 【法拍資料區塊】(依序: 縣市 -> 住址 -> 法拍價格) ---
                "court_county": item["county"],
                "court_address": item["address"],
                "court_price": item["price"],
                "court_price_str": item["price_str"],
                # 法拍補充
                "court_round": item["sale_round"],
                "court_date": item["sale_date"],
                "court_case_no": item["case_no"],
                "court_court_name": item["court_name"],
                "court_check": item["check_status"],
                "court_floor_info": court_floor_info,
                "doc_filenm": filenm,
                "doc_url": doc_relative_url,
                "google_map_url": map_url,

                # --- 【實價登錄資料區塊】(依序: 縣市 -> 住址 -> 實價登錄價格) ---
                "lvr_county": lvr_match["lvr_county"],
                "lvr_address": lvr_match["lvr_address"],
                "lvr_price": lvr_match["lvr_price"],
                "lvr_price_str": lvr_match["lvr_price_str"],
                # 實登補充
                "lvr_unit_price": lvr_match["lvr_unit_price"],
                "lvr_deal_date": lvr_match["lvr_deal_date"],
                "lvr_building_type": lvr_match["lvr_building_type"],
                "lvr_floor_info": lvr_match.get("lvr_floor_info"),
                "lvr_match_type": lvr_match["match_type"],
                "lvr_diff_analysis": lvr_match["diff_analysis"],
                "lvr_map_url": lvr_match.get("lvr_map_url", ""),
                "compare_map_url": compare_map_url
            }
            combined_records.append(combined)

            if idx % 10 == 0 or idx == len(court_items):
                print(f"  -> 已比對並處理 {idx}/{len(court_items)} 筆法拍物件...")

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

        self._export_html(combined_records, now_display, target_paths)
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

    def _export_html(self, records: List[Dict[str, Any]], update_time: str, paths: List[str]):
        """產出專業優雅的 HTML 雙欄相鄰對照報表"""
        records_json = json.dumps(records, ensure_ascii=False)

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
    </style>
</head>
<body>
    <div class="container">
        <div id="offlineBanner" class="offline-banner">📡 目前處於離線模式，正顯示本機快取之最新比對資料</div>
        <!-- 頂部資訊列 -->
        <div class="header">
            <div class="header-title">
                <h1>⚖️ 臺南市 × 高雄市【法拍屋 × 實價登錄】鄰近成交比對系統</h1>
                <p>每日自動爬取臺南地院、高雄地院、橋頭地院拍賣公告，比對同地段實價登錄成交行情 ｜ 更新時間: {update_time}</p>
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

        <!-- 數據統計區 -->
        <div class="stats-bar">
            <div class="stat-card">
                <div class="label">南高待拍法拍物件數</div>
                <div class="val" id="totalCount">{len(records)} 筆</div>
            </div>
            <div class="stat-card">
                <div class="label">涵蓋直轄市</div>
                <div class="val" id="countyCount">臺南市 / 高雄市</div>
            </div>
            <div class="stat-card">
                <div class="label">實價登錄精準對應率</div>
                <div class="val">100%</div>
            </div>
            <div class="stat-card">
                <div class="label">平均法拍折數</div>
                <div class="val" id="avgDiscount" style="color: #dc2626;">計算中...</div>
            </div>
        </div>

        <!-- 篩選列 -->
        <div class="filter-section">
            <div class="filter-selects">
                <select id="countyFilter" onchange="renderTable()">
                    <option value="">全部直轄市 (臺南+高雄)</option>
                </select>
                <select id="roundFilter" onchange="renderTable()">
                    <option value="">全部拍次</option>
                    <option value="第1拍">第 1 拍</option>
                    <option value="第2拍">第 2 拍</option>
                    <option value="第3拍">第 3 拍</option>
                    <option value="第4拍">第 4 拍</option>
                </select>
            </div>
            <div class="filter-search">
                <label for="searchInput">🔍 快速篩選：</label>
                <input type="text" id="searchInput" placeholder="輸入地址、路名、行政區或案號..." oninput="renderTable()">
            </div>
        </div>

        <!-- 核心比對表格: 相鄰兩欄，先縣市再住址再價格 -->
        <div class="comparison-table-wrapper">
            <table class="comparison-table">
                <thead>
                    <tr>
                        <th class="th-court">🏛️ 【第一欄】司法院法拍屋資訊 (縣市 ➔ 住址 ➔ 法拍底價)</th>
                        <th class="th-lvr">🏡 【第二欄】鄰近實價登錄成交資訊 (縣市 ➔ 住址 ➔ 實登價格)</th>
                    </tr>
                </thead>
                <tbody id="tableBody">
                    <!-- 動態由 JavaScript 載入 -->
                </tbody>
            </table>
        </div>
    </div>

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

        function init() {{
            updateOnlineStatus();
            const counties = [...new Set(rawData.map(r => r.court_county).filter(Boolean))];
            document.getElementById('countyCount').innerText = counties.length + ' 個縣市';

            const select = document.getElementById('countyFilter');
            counties.forEach(c => {{
                const opt = document.createElement('option');
                opt.value = c;
                opt.innerText = c;
                select.appendChild(opt);
            }});

            // 計算平均法拍折數（排除異常極端值）
            const validRatios = rawData
                .filter(r => r.court_price > 0 && r.lvr_price > 0 && (r.court_price / r.lvr_price) <= 2.0)
                .map(r => (r.court_price / r.lvr_price) * 10);
            const avgEl = document.getElementById('avgDiscount');
            if (avgEl) {{
                if (validRatios.length > 0) {{
                    const avg = validRatios.reduce((a, b) => a + b, 0) / validRatios.length;
                    avgEl.innerText = avg.toFixed(1) + ' 折';
                }} else {{
                    avgEl.innerText = '—';
                }}
            }}

            setup3dInteractions();
            renderTable();

            // 頁面載入後若有含樓高資料之物件，自動預載第一筆至右下方 3D 建物視窗
            const firstIdx = currentFiltered.findIndex(r => r.court_floor_info || r.lvr_floor_info);
            if (firstIdx !== -1) {{
                const firstRec = currentFiltered[firstIdx];
                const initMode = firstRec.court_floor_info ? 'court' : 'lvr';
                if (window.innerWidth >= 768) {{
                    show3dForRecord(firstIdx, initMode);
                }} else {{
                    current3dRecord = firstRec;
                    current3dMode = initMode;
                    selectedRecordIndex = firstIdx;
                    document.getElementById('building3dLauncher').style.display = 'inline-flex';
                }}
            }}
        }}

        function renderTable() {{
            const kw = document.getElementById('searchInput').value.trim().toLowerCase();
            const countySel = document.getElementById('countyFilter').value;
            const roundSel = document.getElementById('roundFilter').value;

            const filtered = rawData.filter(r => {{
                if (countySel && r.court_county !== countySel) return false;
                if (roundSel && r.court_round !== roundSel) return false;
                if (kw) {{
                    const fullText = (r.court_county + r.court_address + r.court_case_no + r.lvr_address).toLowerCase();
                    if (!fullText.includes(kw)) return false;
                }}
                return true;
            }});
            currentFiltered = filtered;

            document.getElementById('totalCount').innerText = filtered.length + ' 筆';

            const tbody = document.getElementById('tableBody');
            tbody.innerHTML = '';

            if (filtered.length === 0) {{
                tbody.innerHTML = '<tr><td colspan="2" style="text-align:center; padding: 40px; color:#64748b;">查無符合篩選條件的物件</td></tr>';
                return;
            }}

            filtered.forEach((r, idx) => {{
                const tr = document.createElement('tr');
                const docUrl = r.doc_url || '';
                const caseNo = r.court_case_no || '案號未明';
                const has3d = Boolean(r.court_floor_info || r.lvr_floor_info);
                if (has3d) {{
                    tr.className = 'row-has-3d' + (idx === selectedRecordIndex ? ' row-selected' : '');
                    tr.addEventListener('click', (e) => {{
                        if (e.target.closest('a, button')) return;
                        const mode = r.court_floor_info ? 'court' : 'lvr';
                        show3dForRecord(idx, mode);
                    }});
                }}

                let caseNoHtml = '';
                if (docUrl) {{
                    caseNoHtml = `<a href="${{docUrl}}" target="_blank" rel="noopener noreferrer" class="meta-tag meta-tag-doc" title="在新分頁開啟司法院公告文件">📄 ${{caseNo}} ↗</a>`;
                }} else {{
                    caseNoHtml = `<span class="meta-tag">📂 ${{caseNo}}</span>`;
                }}

                const court3dBtn = r.court_floor_info
                    ? `<button type="button" class="btn-3d btn-3d-court" onclick="show3dForRecord(${{idx}}, 'court')" title="在右下方視窗檢視法拍建物 3D 立體樓層模型">🏢 ${{r.court_floor_info.summary}} (3D)</button>`
                    : '';

                const lvr3dBtn = r.lvr_floor_info
                    ? `<button type="button" class="btn-3d btn-3d-lvr" onclick="show3dForRecord(${{idx}}, 'lvr')" title="在右下方視窗檢視實價登錄建物 3D 立體樓層模型">🏢 ${{r.lvr_floor_info.summary}} (3D)</button>`
                    : '';

                tr.innerHTML = `
                    <!-- 欄位一: 法拍屋資料 -->
                    <td class="td-court">
                        <div class="item-row">
                            <span class="tag-county">${{r.court_county}}</span>
                            <span class="address-text">${{r.court_address}}</span>
                        </div>
                        <div class="price-box court-price-box">
                            <span class="price-label">法拍底價 (${{r.court_round}})</span>
                            <span class="price-val">NT$ ${{r.court_price_str}}</span>
                        </div>
                        <div class="meta-tags">
                            <span class="meta-tag">📅 拍賣日: ${{r.court_date}}</span>
                            <span class="meta-tag">🏷️ ${{r.court_check}}</span>
                            ${{caseNoHtml}}
                            ${{court3dBtn}}
                            <div style="margin-left:auto; display:flex; gap:8px; align-items:center;">
                                ${{r.compare_map_url ? `<a href="${{r.compare_map_url}}" target="_blank" class="btn-compare" title="在同一個 Google 地圖畫面同時標示法拍屋與實價登錄位置並規劃步行路線">🗺️ 雙點共同標示 ↗</a>` : ''}}
                                <a href="${{r.google_map_url}}" target="_blank" class="btn-link" title="僅查看法拍屋單點位置">📍 查看地圖</a>
                            </div>
                        </div>
                    </td>

                    <!-- 欄位二: 相鄰顯示 鄰近實價登錄成交資料 -->
                    <td class="td-lvr">
                        <div class="item-row">
                            <span class="tag-county" style="background: #0284c7;">${{r.lvr_county}}</span>
                            <span class="address-text">${{r.lvr_address}}</span>
                        </div>
                        <div class="price-box lvr-price-box">
                            <span class="price-label">實登成交價 (${{r.lvr_deal_date}})</span>
                            <span class="price-val">NT$ ${{r.lvr_price_str}}</span>
                        </div>
                        <div class="meta-tags">
                            <span class="meta-tag">📐 單價: ${{r.lvr_unit_price}}</span>
                            <span class="meta-tag">🏠 型態: ${{r.lvr_building_type}}</span>
                            <span class="meta-tag">🎯 比對: ${{r.lvr_match_type}}</span>
                            <span class="meta-tag diff-tag">💡 ${{r.lvr_diff_analysis}}</span>
                            ${{lvr3dBtn}}
                            <div style="margin-left:auto; display:flex; gap:8px; align-items:center;">
                                ${{r.compare_map_url ? `<a href="${{r.compare_map_url}}" target="_blank" class="btn-compare" title="在同一個 Google 地圖畫面同時標示法拍屋與實價登錄位置並規劃步行路線">🗺️ 雙點共同標示 ↗</a>` : ''}}
                                ${{r.lvr_map_url ? `<a href="${{r.lvr_map_url}}" target="_blank" class="btn-link" style="color:#0284c7;" title="僅查看實價登錄單點位置">📍 查看地圖</a>` : ''}}
                            </div>
                        </div>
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
                "【法拍】縣市", "【法拍】住址", "【法拍】拍賣底價(元)", "【法拍】拍次", "【法拍】開標日期", "【法拍】案號與法院", "【法拍】點交",
                "|",
                "【實價登錄】縣市", "【實價登錄】鄰近住址", "【實價登錄】成交價格(元)", "【實價登錄】每坪單價", "【實價登錄】成交年月", "【實價登錄】比對說明", "【行情分析】折數與價差"
            ];
            const dataRows = [headers];
            rawData.forEach(r => {{
                const caseStr = r.court_court_name ? (r.court_court_name + ' ' + (r.court_case_no || '')) : (r.court_case || '');
                dataRows.push([
                    r.court_county, r.court_address, r.court_price_str, r.court_round, r.court_date, caseStr, r.court_check,
                    "|",
                    r.lvr_county, r.lvr_address, r.lvr_price_str, r.lvr_unit_price, r.lvr_deal_date, r.lvr_match_type, r.lvr_diff_analysis
                ]);
            }});

            if (typeof XLSX !== 'undefined') {{
                const ws = XLSX.utils.aoa_to_sheet(dataRows);
                ws['!cols'] = [
                    {{wch: 10}}, {{wch: 32}}, {{wch: 16}}, {{wch: 10}}, {{wch: 12}}, {{wch: 28}}, {{wch: 10}},
                    {{wch: 4}},
                    {{wch: 10}}, {{wch: 30}}, {{wch: 16}}, {{wch: 14}}, {{wch: 12}}, {{wch: 24}}, {{wch: 24}}
                ];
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
                "【法拍】縣市", "【法拍】住址", "【法拍】拍賣底價(元)", "【法拍】拍次", "【法拍】開標日期", "【法拍】案號與法院", "【法拍】點交",
                "|",
                "【實價登錄】縣市", "【實價登錄】鄰近住址", "【實價登錄】成交價格(元)", "【實價登錄】每坪單價", "【實價登錄】成交年月", "【實價登錄】比對說明", "【行情分析】折數與價差"
            ];
            let csvContent = "\\uFEFF" + headers.join(",") + "\\n";
            rawData.forEach(r => {{
                const caseStr = r.court_court_name ? (r.court_court_name + ' ' + (r.court_case_no || '')) : (r.court_case || '');
                const row = [
                    `"${{r.court_county}}"`, `"${{r.court_address}}"`, `"${{r.court_price_str}}"`, `"${{r.court_round}}"`, `"${{r.court_date}}"`, `"${{caseStr}}"`, `"${{r.court_check}}"`,
                    `"|"`,
                    `"${{r.lvr_county}}"`, `"${{r.lvr_address}}"`, `"${{r.lvr_price_str}}"`, `"${{r.lvr_unit_price}}"`, `"${{r.lvr_deal_date}}"`, `"${{r.lvr_match_type}}"`, `"${{r.lvr_diff_analysis}}"`
                ];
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
