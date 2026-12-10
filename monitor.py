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
# TEST_MODE = True -> 忽略 09:00~13:35 與週末限制，現在執行就會抓資料並推播到 Discord
# IGNORE_DEDUP_FOR_TEST = True -> 測試期間每次執行都允許推播
TEST_MODE = True
IGNORE_DEDUP_FOR_TEST = True

TWSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://mis.twse.com.tw/stock/fibest.jsp",
}

BLK_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.blackrock.com/tw/ishares/inav",
}

ETF_CONFIG = {
    "code": "009826",
    "name": "貝萊德世界股票",
    "market": "tse",
    "premium_threshold_pct": 1.0,
    "discount_threshold_pct": -1.0,
    "report_every_run": True,
}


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
        # 009826 淨值合理區間保護（避免抓到年份、代號或百分比）
        return val if 1.0 <= val <= 500.0 else None
    except (ValueError, TypeError):
        return None


def fetch_twse_quote(market: str, code: str) -> dict | None:
    """透過證交所 MIS 抓取指定標的報價"""
    url = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
    params = {
        "ex_ch": f"{market}_{code}.tw",
        "json": "1",
        "delay": "0",
    }

    time.sleep(random.uniform(1.0, 2.0))
    resp = requests.get(url, params=params, headers=TWSE_HEADERS, timeout=15)
    resp.raise_for_status()
    data = resp.json()

    for row in data.get("msgArray", []):
        if row.get("c") == code:
            return row
    return None


def _extract_inav_from_html(html: str, code: str) -> float | None:
    """從貝萊德網頁內容中擷取即時預估淨值（iNAV）"""
    # 1. 若有 JSON 欄位包含 iNAV / intradayNav / indicativeNav 等字樣
    json_patterns = [
        rf'"{code}"[^}}]{{0,300}}?"(?:inav|intradayNav|indicativeNav|nav)"\s*:\s*"?(\d+\.\d{{2,4}})"?',
        r'"(?:inav|intradayNav|indicativeNav)"\s*:\s*"?(\d+\.\d{2,4})"?',
    ]
    for pat in json_patterns:
        m = re.search(pat, html, flags=re.IGNORECASE)
        if m:
            val = parse_price(m.group(1))
            if val is not None:
                return val

    # 2. 去除 HTML tag 後，在「即時預估淨值」或「iNAV」附近找數值
    clean_text = re.sub(r"<script[^>]*>.*?</script>", " ", html, flags=re.S | re.I)
    clean_text = re.sub(r"<style[^>]*>.*?</style>", " ", clean_text, flags=re.S | re.I)
    clean_text = re.sub(r"<[^>]+>", " ", clean_text)
    clean_text = re.sub(r"\s+", " ", clean_text)

    text_patterns = [
        rf"{code}[^\d]{{0,40}}(?:即時預估淨值|iNAV|淨值)[^\d]{{0,20}}(\d+\.\d{{2,4}})",
        r"(?:即時預估淨值|iNAV)[^\d]{0,25}(\d+\.\d{2,4})",
    ]
    for pat in text_patterns:
        m = re.search(pat, clean_text, flags=re.IGNORECASE)
        if m:
            val = parse_price(m.group(1))
            if val is not None:
                return val

    return None


def fetch_blackrock_realtime_nav(code: str) -> tuple[float, str]:
    """
    從貝萊德網站抓取即時淨值（不使用昨收淨值）。
    若無法取得，直接丟出例外提醒。
    """
    urls = [
        ("貝萊德 iNAV 頁", "https://www.blackrock.com/tw/ishares/inav"),
        ("貝萊德 009826 產品頁", "https://www.blackrock.com/tw/products/351824/"),
    ]
    errors: list[str] = []

    for label, url in urls:
        try:
            resp = requests.get(url, headers=BLK_HEADERS, timeout=15)
            resp.raise_for_status()
            nav = _extract_inav_from_html(resp.text, code)
            if nav is not None:
                return nav, f"淨值（{label}）"
            errors.append(f"{label} 回應成功但未解析出淨值數字（可能為前端動態渲染或版面調整）")
        except Exception as e:
            errors.append(f"{label} 請求失敗：{e}")

    raise RuntimeError(
        "無法從貝萊德網站取得即時淨值（已停用昨收淨值備援）：\n" + "\n".join(errors)
    )


def extract_deal_price(row: dict) -> tuple[float | None, str]:
    """優先取證交所成交價 z；無成交時退回最佳買價/賣價"""
    deal = parse_price(row.get("z"))
    if deal is not None:
        return deal, "成交價"

    best_bids = [p for p in (row.get("b") or "").split("_") if parse_price(p)]
    if best_bids:
        return parse_price(best_bids[0]), "最佳買價（無成交）"

    best_asks = [p for p in (row.get("a") or "").split("_") if parse_price(p)]
    if best_asks:
        return parse_price(best_asks[0]), "最佳賣價（無成交）"

    return None, "無價格"


def main() -> None:
    now = datetime.datetime.now(TZ_TW)
    if not TEST_MODE and not is_tw_market_open(now):
        print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] 非盤中監測時段，略過。")
        return

    code = ETF_CONFIG["code"]
    name = ETF_CONFIG["name"]
    market = ETF_CONFIG["market"]

    row = fetch_twse_quote(market, code)
    if not row:
        raise RuntimeError(f"證交所 MIS 查無 {code} ({name}) 報價")

    deal_price, price_label = extract_deal_price(row)
    if deal_price is None:
        raise RuntimeError(f"無法取得 {code} ({name}) 成交價／委買委賣價")

    nav, nav_label = fetch_blackrock_realtime_nav(code)
    premium_pct = (deal_price - nav) / nav * 100.0

    up_th = ETF_CONFIG.get("premium_threshold_pct")
    dn_th = ETF_CONFIG.get("discount_threshold_pct")
    report_every_run = bool(ETF_CONFIG.get("report_every_run", False))

    triggered_type = None
    if up_th is not None and premium_pct >= float(up_th):
        triggered_type = "premium"
    elif dn_th is not None and premium_pct <= float(dn_th):
        triggered_type = "discount"

    state = load_state()
    today_str = now.strftime("%Y-%m-%d")
    alert_key = f"{code}_{triggered_type}_{today_str}" if triggered_type else None

    should_send = report_every_run or TEST_MODE
    state_changed = False
    if triggered_type and (IGNORE_DEDUP_FOR_TEST or state.get(alert_key) != today_str):
        should_send = True
        if not IGNORE_DEDUP_FOR_TEST:
            state[alert_key] = today_str
            state_changed = True

    if should_send:
        summary_line = (
            f"**{name} ({code})**｜"
            f"成交價：**{deal_price:.2f}**｜"
            f"淨值：**{nav:.2f}**｜"
            f"折溢價：**{premium_pct:+.2f}%**"
        )
        embed = {
            "title": f"📊 {name} ({code}) 報價與折溢價",
            "color": 0xE67E22 if premium_pct > 0 else 0x1ABC9C,
            "fields": [
                {"name": price_label, "value": f"**{deal_price:.2f}**", "inline": True},
                {"name": nav_label, "value": f"**{nav:.2f}**", "inline": True},
                {"name": "折溢價", "value": f"**{premium_pct:+.2f}%**", "inline": True},
            ],
            "footer": {"text": f"證交所＋貝萊德｜{now.strftime('%Y-%m-%d %H:%M')}"},
        }
        send_discord(content=summary_line, embeds=[embed])
        if state_changed:
            save_state(state)
        print(f"[{now.strftime('%H:%M:%S')}] 已推播 009826：{deal_price:.2f} / {nav:.2f} / {premium_pct:+.2f}%")
    else:
        print(f"[{now.strftime('%H:%M:%S')}] 未達推播條件，略過。")


if __name__ == "__main__":
    main()
