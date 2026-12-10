import datetime
import json
import os
import random
import time
from zoneinfo import ZoneInfo
import requests

TZ_TW = ZoneInfo("Asia/Taipei")
STATE_FILE = "state.json"

# 測試開關：
# TEST_MODE = True -> 忽略 09:00~13:35 與週末限制，現在執行就會抓資料並推播
# IGNORE_DEDUP_FOR_TEST = True -> 測試期間每次執行都允許推播，方便連續測試
TEST_MODE = True
IGNORE_DEDUP_FOR_TEST = True

# 監測清單設定：
# - mode: "price"（個股到價）或 "etf_premium"（ETF 折溢價）
# - inav: 該 ETF 的估計淨值（iNAV）；若留 None，會先用昨收價 y 代替做粗估測試
# - premium_threshold_pct: 溢價門檻（%），例如 1.0 表示市價高於淨值 >= 1.0% 推播
# - discount_threshold_pct: 折價門檻（%），例如 -1.0 表示市價低於淨值 <= -1.0% 推播（可設 None 關閉）
# - report_every_run: True 表示每次排程都推播一次目前折溢價狀態
WATCHLIST = [
    {
        "code": "2330",
        "name": "台積電",
        "market": "tse",
        "mode": "price",
        "target_high": 1200.0,
        "target_low": 950.0,
    },
    {
        "code": "0050",
        "name": "元大台灣50",
        "market": "tse",
        "mode": "etf_premium",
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


def fetch_twse_quotes(items: list[dict]) -> dict[str, dict]:
    """透過 TWSE MIS 抓取即時報價"""
    ex_ch_list = [f"{item['market']}_{item['code']}.tw" for item in items]
    url = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
    params = {
        "ex_ch": "|".join(ex_ch_list),
        "json": "1",
        "delay": "0",
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://mis.twse.com.tw/stock/fibest.jsp",
    }

    time.sleep(random.uniform(1.0, 2.0))
    resp = requests.get(url, params=params, headers=headers, timeout=15)
    resp.raise_for_status()
    data = resp.json()

    result = {}
    for row in data.get("msgArray", []):
        code = row.get("c")
        if code:
            result[code] = row
    return result


def parse_price(raw_val: object) -> float | None:
    if raw_val is None or raw_val == "" or raw_val == "-":
        return None
    try:
        val = float(raw_val)
        return val if val > 0 else None
    except (ValueError, TypeError):
        return None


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
            print(f"[WARN] 查無 {code} ({name}) 報價")
            continue

        # 優先取最新成交價 'z'；若無成交（如收盤後或尚未撮合）則依序退回最佳買價 'b'、最佳賣價 'a'、昨收 'y'
        price = parse_price(row.get("z"))
        price_source = "最新成交價"
        if price is None:
            best_bids = [p for p in (row.get("b") or "").split("_") if parse_price(p)]
            best_asks = [p for p in (row.get("a") or "").split("_") if parse_price(p)]
            if best_bids:
                price = parse_price(best_bids[0])
                price_source = "最佳買價"
            elif best_asks:
                price = parse_price(best_asks[0])
                price_source = "最佳賣價"
            else:
                price = parse_price(row.get("y"))
                price_source = "昨收參考價"

        if price is None:
            continue

        mode = item.get("mode")

        if mode == "price":
            high = parse_price(item.get("target_high"))
            low = parse_price(item.get("target_low"))
            alert_key = None
            title = None
            desc = None
            color = 0x3498DB

            if high is not None and price >= high:
                alert_key = f"{code}_high_{high}"
                title = f"📈 {name} ({code}) 觸及高價目標"
                desc = f"{price_source}：**{price:.2f}**（設定門檻 ≥ {high}）"
                color = 0xE74C3C
            elif low is not None and price <= low:
                alert_key = f"{code}_low_{low}"
                title = f"📉 {name} ({code}) 觸及低價目標"
                desc = f"{price_source}：**{price:.2f}**（設定門檻 ≤ {low}）"
                color = 0x2ECC71
            elif TEST_MODE:
                title = f"🧪 [測試快照] {name} ({code})"
                desc = (
                    f"{price_source}：**{price:.2f}**\n"
                    f"設定區間：{low if low is not None else '-'} ～ {high if high is not None else '-'}"
                )
                color = 0x3498DB

            can_send = IGNORE_DEDUP_FOR_TEST or (alert_key and state.get(alert_key) != today_str)
            if title and desc and (can_send or (TEST_MODE and not alert_key)):
                embeds.append({
                    "title": title,
                    "description": desc,
                    "color": color,
                    "footer": {"text": f"台股監測｜{now.strftime('%Y-%m-%d %H:%M')}"},
                })
                if alert_key and not IGNORE_DEDUP_FOR_TEST:
                    state[alert_key] = today_str
                    state_changed = True

        elif mode == "etf_premium":
            inav = parse_price(item.get("inav"))
            inav_source = "估計淨值 (iNAV)"
            if inav is None:
                inav = parse_price(row.get("y"))
                inav_source = "昨收參考價（測試替代）"

            if inav is None or inav <= 0:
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
                    badge = "🧪 折溢價測試回報" if TEST_MODE else "📊 折溢價回報"
                    color = 0x95A5A6

                embeds.append({
                    "title": f"{badge}｜{name} ({code})",
                    "color": color,
                    "fields": [
                        {"name": price_source, "value": f"**{price:.2f}**", "inline": True},
                        {"name": inav_source, "value": f"**{inav:.2f}**", "inline": True},
                        {"name": "折溢價幅度", "value": f"**{premium_pct:+.2f}%**", "inline": True},
                    ],
                    "footer": {"text": f"台股監測｜{now.strftime('%Y-%m-%d %H:%M')}"},
                })

    if embeds:
        prefix = "🧪 **測試推播**" if TEST_MODE else "🕒 **台股盤中通知**"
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
