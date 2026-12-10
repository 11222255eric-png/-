import datetime
import json
import os
import random
import re
import time
from zoneinfo import ZoneInfo
import requests

TZ_TW = ZoneInfo("Asia/Taipei")
STATE_FILE = "state.json"

# 測試開關：
# TEST_MODE = True -> 現在執行就會抓資料並推播到 Discord
# IGNORE_DEDUP_FOR_TEST = True -> 測試期間每次執行都允許推播
TEST_MODE = True
IGNORE_DEDUP_FOR_TEST = True

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://mis.twse.com.tw/stock/fibest.jsp",
}

WATCHLIST = [
    {
        "code": "009826",
        "name": "貝萊德世界股票",
        "market": "tse",
        "mode": "etf_premium",
        # 若想強制指定淨值測試，可填數字如 9.74；填 None 則自動嘗試抓淨值，抓不到時退回昨收參考價 y
        "inav": None,
        "premium_threshold_pct": 1.0,
        "discount_threshold_pct": -1.0,
        "report_every_run": True,
    },
]


def is_tw_market_open(now: datetime.datetime) -> bool:
    """確認是否為週一至週五 09:00 ~ 13:35 台灣時間"""
    if now.weekday() >= 5:
        return False
    current_hm = now.hour * 100 + now.minute
    return 900 <= current_hm <= 1335


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def send_discord(content: str, embeds: list[dict] | None = None) -> None:
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook_url:
        raise RuntimeError(
            "找不到環境變數 DISCORD_WEBHOOK_URL！請確認已在 GitHub Secrets 設定，且 main.yml 有傳入 env。"
        )

    payload: dict = {"content": content}
    if embeds:
        payload["embeds"] = embeds[:10]

    resp = requests.post(webhook_url, json=payload, timeout=15)
    resp.raise_for_status()


def parse_price(raw_val: object) -> float | None:
    if raw_val is None or raw_val == "" or raw_val == "-":
        return None
    try:
        val = float(str(raw_val).replace(",", "").strip())
        return val if val > 0 else None
    except (ValueError, TypeError):
        return None


def fetch_twse_quotes(items: list[dict]) -> dict[str, dict]:
    """透過證交所 MIS 抓取即時／最近報價"""
    ex_ch_list = [f"{item['market']}_{item['code']}.tw" for item in items]
    url = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
    params = {
        "ex_ch": "|".join(ex_ch_list),
        "json": "1",
        "delay": "0",
    }

    time.sleep(random.uniform(1.0, 2.0))
    resp = requests.get(url, params=params, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    data = resp.json()

    result = {}
    for row in data.get("msgArray", []):
        code = row.get("c")
        if code:
            result[code] = row
    return result


def fetch_etf_nav_from_web(code: str) -> tuple[float | None, str]:
    """
    嘗試從公開網頁擷取 ETF 淨值（以 009826 為例）。
    若網頁結構調整或被擋，回傳 (None, "")，由主流程決定備援參考價。
    """
    if code == "009826":
        candidate_urls = [
            ("BlackRock 官網", "https://www.blackrock.com/tw/products/351824/blackrock-ishares-global-all-cap-etf"),
            ("玩股網淨值頁", "https://www.wantgoo.com/stock/etf/009826/discount-premium"),
        ]
        for source_label, url in candidate_urls:
            try:
                resp = requests.get(
                    url,
                    headers={"User-Agent": HEADERS["User-Agent"]},
                    timeout=12,
                )
                if resp.status_code != 200:
                    continue
                text = resp.text

                # 嘗試抓常見「淨值」字樣附近的數值（例如 9.74）
                patterns = [
                    r"淨值[^0-9]{0,25}(\d+\.\d{2,4})",
                    r"NAV[^0-9]{0,25}(\d+\.\d{2,4})",
                ]
                for pat in patterns:
                    m = re.search(pat, text, flags=re.IGNORECASE)
                    if m:
                        val = parse_price(m.group(1))
                        if val is not None:
                            return val, f"{source_label}淨值"
            except Exception as e:
                print(f"[WARN] 抓取 {source_label} 淨值失敗：{e}")

    return None, ""


def extract_market_price(row: dict) -> tuple[float | None, str]:
    """依序取最新成交價 z -> 最佳買價 b -> 最佳賣價 a -> 昨收/參考價 y"""
    price = parse_price(row.get("z"))
    if price is not None:
        return price, "最新成交價"

    best_bids = [p for p in (row.get("b") or "").split("_") if parse_price(p)]
    if best_bids:
        return parse_price(best_bids[0]), "最佳買價"

    best_asks = [p for p in (row.get("a") or "").split("_") if parse_price(p)]
    if best_asks:
        return parse_price(best_asks[0]), "最佳賣價"

    prev_close = parse_price(row.get("y"))
    if prev_close is not None:
        return prev_close, "昨收參考價"

    return None, "無報價"


def main() -> None:
    now = datetime.datetime.now(TZ_TW)
    if not TEST_MODE and not is_tw_market_open(now):
        print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] 非盤中監測時段，略過。")
        return

    quotes = fetch_twse_quotes(WATCHLIST)
    state = load_state()
    embeds: list[dict] = []
    state_changed = False
    today_str = now.strftime("%Y-%m-%d")

    for item in WATCHLIST:
        code = item["code"]
        name = item["name"]
        row = quotes.get(code)
        if not row:
            print(f"[WARN] 證交所 MIS 查無 {code} ({name}) 報價")
            continue

        price, price_source = extract_market_price(row)
        if price is None:
            print(f"[WARN] {code} ({name}) 無法取得有效價格")
            continue

        manual_inav = parse_price(item.get("inav"))
        if manual_inav is not None:
            inav = manual_inav
            inav_source = "手動設定淨值"
        else:
            web_nav, web_source = fetch_etf_nav_from_web(code)
            if web_nav is not None:
                inav = web_nav
                inav_source = web_source
            else:
                inav = parse_price(row.get("y"))
                inav_source = "證交所昨收參考價（備援）"

        if inav is None or inav <= 0:
            print(f"[WARN] {code} ({name}) 無法取得淨值／參考價")
            continue

        premium_pct = (price - inav) / inav * 100.0
        up_th = item.get("premium_threshold_pct")
        dn_th = item.get("discount_threshold_pct")
        report_every_run = bool(item.get("report_every_run", False))

        triggered_type = None
        if up_th is not None and premium_pct >= float(up_th):
            triggered_type = "premium"
        elif dn_th is not None and premium_pct <= float(dn_th):
            triggered_type = "discount"

        alert_key = f"{code}_{triggered_type}_{today_str}" if triggered_type else None
        should_send = False

        if report_every_run or TEST_MODE:
            should_send = True
        elif triggered_type and (IGNORE_DEDUP_FOR_TEST or state.get(alert_key) != today_str):
            should_send = True
            if not IGNORE_DEDUP_FOR_TEST:
                state[alert_key] = today_str
                state_changed = True

        if should_send:
            if triggered_type == "premium":
                badge = "⚠️ 溢價達標"
                color = 0xE67E22
            elif triggered_type == "discount":
                badge = "🎯 折價達標"
                color = 0x1ABC9C
            else:
                badge = "🧪 009826 折溢價測試" if TEST_MODE else "📊 009826 折溢價回報"
                color = 0x3498DB

            embeds.append({
                "title": f"{badge}｜{name} ({code})",
                "color": color,
                "fields": [
                    {"name": f"市價（{price_source}）", "value": f"**{price:.2f}**", "inline": True},
                    {"name": inav_source, "value": f"**{inav:.2f}**", "inline": True},
                    {"name": "折溢價幅度", "value": f"**{premium_pct:+.2f}%**", "inline": True},
                ],
                "footer": {"text": f"證交所市價＋折溢價監測｜{now.strftime('%Y-%m-%d %H:%M')}"},
            })

    if embeds:
        prefix = "🧪 **009826 測試推播**" if TEST_MODE else "🕒 **009826 盤中折溢價通知**"
        send_discord(
            content=f"{prefix}（{now.strftime('%Y-%m-%d %H:%M')}）",
            embeds=embeds,
        )
        if state_changed:
            save_state(state)
        print(f"[{now.strftime('%H:%M:%S')}] 已發送 {len(embeds)} 則 Discord 通知。")
    else:
        print(f"[{now.strftime('%H:%M:%S')}] 檢查完成，無新觸發通知。")


if __name__ == "__main__":
    main()
