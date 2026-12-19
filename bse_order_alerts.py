import os
import re
import io
import json
import requests
import yfinance as yf
from datetime import datetime, timezone, timedelta
from pypdf import PdfReader

# --- SECRETS ---
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
SEEN_FILE = "seen_orders.json"

# --- STOCK-BUYING FILTERS ---
MIN_ORDER_CRORES = 5.0          # Ignore tiny orders below ₹5 Cr
MIN_MCAP_IMPACT_PCT = 2.0       # Only alert if Order >= 2% of Market Cap
MAX_MCAP_CRORES = 5000.0        # Focus on Small-Caps under ₹5,000 Cr (0 = no limit)

BSE_API_URL = "https://bseindia.com"
BSE_PDF_BASE = "https://bseindia.com"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://bseindia.com",
    "Origin": "https://bseindia.com",
    "Accept": "application/json, text/plain, */*"
}

def get_ist_today():
    ist = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(ist).strftime("%Y%m%d")

def load_seen():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r") as f:
            return set(json.load(f))
    return set()

def save_seen(seen_ids):
    with open(SEEN_FILE, "w") as f:
        json.dump(list(seen_ids)[-1000:], f, indent=2)

def get_stock_metrics(symbol):
    if not symbol:
        return None
    try:
        ticker = yf.Ticker(f"{symbol}.BO")
        f_info = ticker.fast_info
        info = ticker.info

        mcap_raw = getattr(f_info, "market_cap", None)
        last_price = getattr(f_info, "last_price", None)
        prev_close = getattr(f_info, "previous_close", None)
        year_high = getattr(f_info, "year_high", None)
        pe_ratio = info.get("trailingPE")

        mcap_cr = (mcap_raw / 10_000_000) if mcap_raw else None
        day_chg_pct = ((last_price - prev_close) / prev_close * 100) if (last_price and prev_close) else None
        dist_52w_high = ((last_price - year_high) / year_high * 100) if (last_price and year_high) else None

        return {
            "mcap_cr": mcap_cr,
            "price": last_price,
            "day_chg_pct": day_chg_pct,
            "dist_52w_high": dist_52w_high,
            "pe": pe_ratio
        }
    except Exception:
        return None

def analyze_pdf(session, pdf_url):
    if not pdf_url:
        return "Not attached", 0.0, "Unknown", []
    try:
        resp = session.get(pdf_url, headers=HEADERS, timeout=15)
        resp.raise_for_status()
        reader = PdfReader(io.BytesIO(resp.content))

        full_text = ""
        for page in reader.pages[:4]:
            full_text += (page.extract_text() or "") + "\n"

        clean_text = re.sub(r"\s+", " ", full_text)
        pattern = r"(?:Rs\.?|INR|₹)\s*([\d,]+(?:\.\d+)?)\s*(Crores?|Cr\.?|Lakhs?|Lacs?|Million)?"
        matches = re.findall(pattern, clean_text, re.IGNORECASE)

        extracted_strings = []
        max_crores = 0.0

        for amount_str, unit in matches:
            try:
                val = float(amount_str.replace(",", ""))
            except ValueError:
                continue

            unit_lower = unit.lower()
            if "cr" in unit_lower:
                crores = val
                label = f"₹{val:,.2f} Cr"
            elif "lakh" in unit_lower or "lac" in unit_lower:
                crores = val / 100.0
                label = f"₹{val:,.2f} Lakh"
            elif "million" in unit_lower:
                crores = val / 10.0
                label = f"₹{val:,.2f} Million"
            elif val >= 100000:
                crores = val / 10_000_000.0
                label = f"₹{crores:,.2f} Cr"
            else:
                continue

            if crores > max_crores:
                max_crores = crores
            if label not in extracted_strings:
                extracted_strings.append(label)

        time_match = re.search(
            r"(?:within|period of|duration of|executed in)\s+(\d+\s*(?:months?|years?|days?|weeks?))",
            clean_text,
            re.IGNORECASE
        )
        timeline = time_match.group(1) if time_match else "Check PDF"

        tags = []
        if re.search(r"\b(?:government|ministry|railways|nhai|ntpc|bhel|ongc|defence|psu)\b", clean_text, re.I):
            tags.append("🏛️ Govt/PSU")
        if re.search(r"\b(?:international|export|overseas|foreign)\b", clean_text, re.I):
            tags.append("🌍 Export/Intl")
        if re.search(r"\b(?:related party|promoter group|subsidiary|associate company)\b", clean_text, re.I):
            tags.append("⚠️ Related Party")

        val_summary = ", ".join(extracted_strings[:2]) if extracted_strings else "Check PDF"
        return val_summary, max_crores, timeline, tags

    except Exception as e:
        return f"PDF skipped ({type(e).__name__})", 0.0, "Unknown", []

def send_telegram_alert(item, val_summary, max_crores, timeline, tags, metrics, pdf_url):
    company = item.get("SLONGNAME", "Unknown").strip()
    scrip_cd = str(item.get("SCRIP_CD", "")).strip()
    filed_time = item.get("NEWS_DT", "").strip()
    headline = item.get("HEADLINE", "").strip()

    impact_line = "📊 *Order / MCap:* N/A"
    price_line = ""
    fund_line = ""
    header_badge = "📢 *BSE Order Alert*"

    if metrics and metrics.get("mcap_cr"):
        mcap = metrics["mcap_cr"]
        impact_pct = (max_crores / mcap * 100) if max_crores > 0 else 0
        impact_line = f"📊 *Order / MCap:* `{impact_pct:.2f}%` (MCap: ₹{mcap:,.0f} Cr)"
        if impact_pct >= 5.0:
            header_badge = "🔥 *HIGH-IMPACT ORDER (>5% MCap)*"
        elif impact_pct >= 2.0:
            header_badge = "⚡ *NOTABLE ORDER (>2% MCap)*"

    if metrics and metrics.get("price"):
        chg = metrics.get("day_chg_pct")
        chg_str = f" ({chg:+.2f}% today)" if chg is not None else ""
        price_line = f"📈 *Price:* ₹{metrics['price']:,.2f}{chg_str}\n"

    if metrics:
        pe_str = f"P/E: `{metrics['pe']:.1f}`" if metrics.get("pe") else "P/E: N/A"
        high_str = f"52W High: `{metrics['dist_52w_high']:.1f}%`" if metrics.get("dist_52w_high") is not None else ""
        fund_line = f"📉 *Valuation:* {pe_str} | {high_str}\n"

    tags_line = f"🏷️ *Signals:* {' | '.join(tags)}\n" if tags else ""

    message = (
        f"{header_badge}\n\n"
        f"🏢 *Company:* {company} (`{scrip_cd}`)\n"
        f"💰 *Order Value:* {val_summary}\n"
        f"{impact_line}\n"
        f"{price_line}"
        f"{fund_line}"
        f"⏳ *Timeline:* {timeline}\n"
        f"{tags_line}"
        f"🕒 *Filed:* {filed_time}\n"
        f"📝 *Headline:* {headline}\n"
    )
    if pdf_url:
        message += f"\n📄 [Open Official BSE PDF]({pdf_url})"

    tg_url = f"https://telegram.org{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "Markdown",
        "disable_web_page_preview": True
    }
    requests.post(tg_url, json=payload, timeout=10).raise_for_status()

def run_once():
    today_ist = get_ist_today()
    params = {
        "pageno": 1,
        "strCat": "Company Update",
        "strPrevDate": today_ist,
        "strScrip": "",
        "strSearch": "P",
        "strToDate": today_ist,
        "strType": "C",
        "subcategory": "Award of Order / Receipt of Order"
    }

    seen_ids = load_seen()
    session = requests.Session()
    session.get("https://bseindia.com", headers=HEADERS, timeout=10)

    resp = session.get(BSE_API_URL, headers=HEADERS, params=params, timeout=15)
    resp.raise_for_status()
    announcements = resp.json().get("Table", [])

    for item in reversed(announcements):
        news_id = str(item.get("NEWSID", ""))
        if not news_id or news_id in seen_ids:
            continue

        scrip_cd = str(item.get("SCRIP_CD", "")).strip()
        bse_symbol = str(item.get("FLD_SCRIP_ID", "") or scrip_cd).strip()

        pdf_name = item.get("ATTACHMENTNAME", "")
        pdf_url = f"{BSE_PDF_BASE}{pdf_name}" if pdf_name else ""

        val_summary, max_crores, timeline, tags = analyze_pdf(session, pdf_url)
        metrics = get_stock_metrics(bse_symbol)

        if MIN_ORDER_CRORES > 0 and max_crores > 0 and max_crores < MIN_ORDER_CRORES:
            seen_ids.add(news_id)
            continue

        if metrics and metrics.get("mcap_cr"):
            mcap = metrics["mcap_cr"]
            if MAX_MCAP_CRORES > 0 and mcap > MAX_MCAP_CRORES:
                seen_ids.add(news_id)
                continue
            if MIN_MCAP_IMPACT_PCT > 0 and max_crores > 0:
                impact = (max_crores / mcap) * 100
                if impact < MIN_MCAP_IMPACT_PCT:
                    seen_ids.add(news_id)
                    continue

        send_telegram_alert(item, val_summary, max_crores, timeline, tags, metrics, pdf_url)
        seen_ids.add(news_id)

    save_seen(seen_ids)

if __name__ == "__main__":
    run_once()
