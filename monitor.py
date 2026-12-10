import datetime
import json
import os
import random
import re
import time
from zoneinfo import ZoneInfo
from playwright.sync_api import sync_playwright
import requests

TZ_TW = ZoneInfo("Asia/Taipei")
STATE_FILE = "state.json"

# 正式盤中模式：週一至週五 09:00 ~ 13:30 執行並推播
TEST_MODE = False
IGNORE_DEDUP_FOR_TEST = False

TWSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://mis.twse.com.tw/stock/fibest.jsp",
}

ETF_CONFIG = {
    "code": "009826",
    "name": "貝萊德世界股票",
    "market": "tse",
    "premium_threshold_pct": 1.0,
    "discount_threshold_pct": -1.0,
    # True：在 09:00 ~ 13:30 每次執行都傳送成交價、預估淨值與折溢價
    # False：僅在折溢價達到上方門檻時才推播
    "report_every_run": True,
}


def is_tw_market_open(now: datetime.datetime) -> bool:
    """確認是否為週一至週五 09:00 ~ 13:30 台灣時間"""
    if now.weekday() >= 5:
        return False
    current_hm = now.hour * 100 + now.minute
    return 900 <= current_hm <= 1330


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
        raise RuntimeError("找不到環境變數 DISCORD_WEBHOOK_URL")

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
        return val if 1.0 <= val <= 500.0 else None
    except (ValueError, TypeError):
        return None


def fetch_twse_quote(market: str, code: str) -> dict | None:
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


def _extract_est_nav_from_text(text: str, code: str) -> float | None:
    """
    優先抓取「預估淨值」：
    表格常見順序為：代號/簡稱 -> 昨收淨值 -> 預估淨值 -> 淨值漲跌幅 -> ...
    因此若代號後方連續出現兩個小數，第二個通常就是「預估淨值」。
    """
    normalized = re.sub(r"\s+", " ", text)

    m_direct = re.search(r"預估淨值[^0-9\-+]{0,20}(\d+\.\d{2,4})", normalized)
    if m_direct:
        val = parse_price(m_direct.group(1))
        if val is not None:
            return val

    for m in re.finditer(rf"\b{re.escape(code)}\b", normalized):
        tail = normalized[m.end() : m.end() + 180]
        nums = re.findall(r"\b(\d+\.\d{2,4})\b", tail)
        valid_nums = [parse_price(n) for n in nums]
        valid_nums = [n for n in valid_nums if n is not None]
        if len(valid_nums) >= 2:
            return valid_nums[1]
        if len(valid_nums) == 1:
            return valid_nums[0]

    return None


def fetch_blackrock_estimated_nav(code: str) -> tuple[float, str]:
    """使用 Playwright 檢查主頁與所有 iframe，擷取「預估淨值」"""
    url = "https://www.blackrock.com/tw/ishares/inav"
    matched_responses: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                locale="zh-TW",
            )
            page = context.new_page()

            def handle_response(resp):
                try:
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if any(k in ctype for k in ("json", "text", "javascript", "xml")):
                        body = resp.text()
                        if code in body:
                            matched_responses.append(body)
                except Exception:
                    pass

            page.on("response", handle_response)
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass

            for _ in range(5):
                for idx, frame in enumerate(page.frames):
                    try:
                        ftext = frame.inner_text("body")
                    except Exception:
                        ftext = ""
                    if ftext and code in ftext:
                        est_nav = _extract_est_nav_from_text(ftext, code)
                        if est_nav is not None:
                            src_tag = "主頁" if frame == page.main_frame else f"Frame#{idx}"
                            return est_nav, f"預估淨值（{src_tag}）"

                for body in matched_responses:
                    est_nav = _extract_est_nav_from_text(body, code)
                    if est_nav is not None:
                        return est_nav, "預估淨值"

                page.wait_for_timeout(3000)

            raise RuntimeError(f"已開啟頁面但未能解析 {code} 預估淨值。")
        finally:
            browser.close()


def extract_deal_price(row: dict) -> tuple[float | None, str]:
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
        print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] 非週一至週五 09:00~13:30 傳送時段，略過。")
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

    est_nav, nav_label = fetch_blackrock_estimated_nav(code)
    premium_pct = (deal_price - est_nav) / est_nav * 100.0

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
            f"預估淨值：**{est_nav:.2f}**｜"
            f"折溢價：**{premium_pct:+.2f}%**"
        )
        embed = {
            "title": f"📊 {name} ({code}) 報價與折溢價",
            "color": 0xE67E22 if premium_pct > 0 else 0x1ABC9C,
            "fields": [
                {"name": price_label, "value": f"**{deal_price:.2f}**", "inline": True},
                {"name": nav_label, "value": f"**{est_nav:.2f}**", "inline": True},
                {"name": "折溢價", "value": f"**{premium_pct:+.2f}%**", "inline": True},
            ],
            "footer": {"text": f"證交所＋預估淨值｜{now.strftime('%Y-%m-%d %H:%M')}"},
        }
        send_discord(content=summary_line, embeds=[embed])
        if state_changed:
            save_state(state)
        print(f"[{now.strftime('%H:%M:%S')}] 已推播 009826：成交價 {deal_price:.2f} / 預估淨值 {est_nav:.2f} / 折溢價 {premium_pct:+.2f}%")
    else:
        print(f"[{now.strftime('%H:%M:%S')}] 未達推播條件，略過。")


if __name__ == "__main__":
    main()
