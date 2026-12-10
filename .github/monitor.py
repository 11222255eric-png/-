import datetime
import json
import os
import random
import time
from zoneinfo import ZoneInfo
import requests

TZ_TW = ZoneInfo("Asia/Taipei")
STATE_FILE = "state.json"

# 監測清單範例：
# market: "tse" (上市) 或 "otc" (上櫃)
# mode: "price" (個股價格) 或 "etf_premium" (ETF 折溢價)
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
        "premium_threshold_pct": 1.0,   # 溢價 >= 1.0% 提醒
        "discount_threshold_pct": -1.0, # 折價 <= -1.0% 提醒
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


def send_telegram(text: str) -> None:
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[WARN] 未設定 TG_BOT_TOKEN 或 TG_CHAT_ID，改印至 Console：")
        print(text)
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
    }
    resp = requests.post(url, json=payload, timeout=15)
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

    # 避免連續請求過快
    time.sleep(random.uniform(1.0, 2.5))
    resp = requests.get(url, params=params, headers=headers, timeout=15)
    resp.raise_for_status()
    data = resp.json()

    result = {}
    for row in data.get("msgArray", []):
        code = row.get("c")
        if code:
            result[code] = row
    return result


def parse_price(raw_val: str | None) -> float | None:
    if not raw_val or raw_val == "-":
        return None
    try:
        val = float(raw_val)
        return val if val > 0 else None
    except ValueError:
        return None


def main() -> None:
    now = datetime.datetime.now(TZ_TW)
    if not is_tw_market_open(now):
        print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] 非盤中監測時段，略過。")
        return

    quotes = fetch_twse_quotes(WATCHLIST)
    state = load_state()
    alerts = []

    for item in WATCHLIST:
        code = item["code"]
        name = item["name"]
        row = quotes.get(code)
        if not row:
            print(f"[WARN] 查無 {code} ({name}) 報價")
            continue

        # 'z' 為最近一筆成交價；若尚未成交則退回最佳買價 'b' 第一檔
        price = parse_price(row.get("z"))
        if price is None:
            best_bids = (row.get("b") or "").split("_")
            price = parse_price(best_bids[0] if best_bids else None)

        if price is None:
            continue

        mode = item["mode"]
        alert_key = None
        msg = None

        if mode == "price":
            high = item.get("target_high")
            low = item.get("target_low")
            if high is not None and price >= high:
                alert_key = f"{code}_high_{high}"
                msg = f"📈 <b>{name} ({code})</b> 觸及高價目標\n現價：<b>{price}</b>（設定 ≥ {high}）"
            elif low is not None and price <= low:
                alert_key = f"{code}_low_{low}"
                msg = f"📉 <b>{name} ({code})</b> 觸及低價目標\n現價：<b>{price}</b>（設定 ≤ {low}）"

        elif mode == "etf_premium":
            # 範例邏輯：若你另外有即時淨值來源，可將 nav 替換為即時估計淨值
            # 此處先以參考價/前收 'y' 作示範占位，實務請接即時 iNAV 來源
            inav = parse_price(item.get("inav_override")) or parse_price(row.get("y"))
            if inav and inav > 0:
                diff_pct = (price - inav) / inav * 100.0
                up_th = item.get("premium_threshold_pct", 1.0)
                dn_th = item.get("discount_threshold_pct", -1.0)
                if diff_pct >= up_th:
                    alert_key = f"{code}_prem_{up_th}"
                    msg = (
                        f"⚠️ <b>{name} ({code})</b> 溢價幅度達標\n"
                        f"市價：{price}｜參考淨值：{inav}\n"
                        f"折溢價：<b>+{diff_pct:.2f}%</b>（門檻 ≥ +{up_th}%）"
                    )
                elif diff_pct <= dn_th:
                    alert_key = f"{code}_disc_{dn_th}"
                    msg = (
                        f"🎯 <b>{name} ({code})</b> 折價幅度達標\n"
                        f"市價：{price}｜參考淨值：{inav}\n"
                        f"折溢價：<b>{diff_pct:.2f}%</b>（門檻 ≤ {dn_th}%）"
                    )

        if alert_key and msg:
            last_triggered_date = state.get(alert_key)
            today_str = now.strftime("%Y-%m-%d")
            # 同一天同一個警示條件只推播一次，避免重複通知
            if last_triggered_date != today_str:
                alerts.append(msg)
                state[alert_key] = today_str

    if alerts:
        header = f"🕒 <b>台股盤中警示</b>（{now.strftime('%H:%M')}）\n\n"
        send_telegram(header + "\n\n".join(alerts))
        save_state(state)
    else:
        print(f"[{now.strftime('%H:%M:%S')}] 檢查完成，無新觸發警示。")


if __name__ == "__main__":
    main()
