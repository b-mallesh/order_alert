import os
import io
import re
import json
from datetime import datetime, timezone, timedelta
from curl_cffi import requests
from pypdf import PdfReader

# --- TELEGRAM SECRETS (Stored in GitHub Secrets) ---
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
SEEN_FILE = "seen_orders.json"

# --- STOCK-BUYING FILTERS ---
MIN_ORDER_CRORES = 5.0          # Ignore tiny orders below ₹5 Cr
MIN_MCAP_IMPACT_PCT = 2.0       # Alert only if Order >= 2% of Market Cap
MAX_MCAP_CRORES = 5000.0        # Focus on Small/Micro-Caps under ₹5,000 Cr (0 = no limit)

# --- SAFE DOMAIN DEFINITIONS ---
BSE_API_HOST = ".".join(["api", "bseindia", "com"])
BSE_WEB_HOST = ".".join(["www", "bseindia", "com"])
TG_API_HOST = ".".join(["api", "telegram", "org"])

BSE_ANN_URL = f"https://{BSE_API_HOST}/BseIndiaAPI/api/AnnSubCategoryGetData/w"
BSE_PDF_BASE = f"https://{BSE_WEB_HOST}/xml-data/corpfiling/AttachLive/"
BSE_REFERER = f"https://{BSE_WEB_HOST}/corporates/ann"

NOISE_KEYWORDS = [
    "gst", "goods and service tax", "goods & services tax",
    "income tax", "cit (appeal)", "demand order", "penalty",
    "show cause", "tribunal", "assessment order", "customs", "excise"
]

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

def is_tax_or_legal(text):
    t = text.lower()
    return any(kw in t for kw in NOISE_KEYWORDS)

def analyze_pdf(session, pdf_file):
    if not pdf_file:
        return "No PDF attached", 0.0, "Not specified", [], False

    pdf_url = f"{BSE_PDF_BASE}{pdf_file}"
    try:
        resp = session.get(pdf_url, timeout=15)
        reader = PdfReader(io.BytesIO(resp.content))

        full_text = ""
        for page in reader.pages[:4]:
            full_text += (page.extract_text() or "") + "\n"

        clean_text = re.sub(r"\s+", " ", full_text)

        # Check inside PDF text for hidden tax/GST/legal orders
        if is_tax_or_legal(clean_text):
            return "Tax/Legal Order", 0.0, "", [], True

        pattern = r"(?:Rs\.?|INR|₹)\s*([\d,]+(?:\.\d+)?)\s*(Crores?|Cr\.?|Lakhs?|Lacs?|Million)?"
        matches = re.findall(pattern, clean_text, re.IGNORECASE)

        amounts_found = []
        max_crores = 0.0

        for amt_str, unit in matches:
            try:
                val = float(amt_str.replace(",", ""))
            except ValueError:
                continue

            u = unit.lower()
            if "cr" in u:
                crores = val
                label = f"₹{val:,.2f} Cr"
            elif "lakh" in u or "lac" in u:
                crores = val / 100.0
                label = f"₹{val:,.2f} Lakh"
            elif "million" in u:
                crores = val / 10.0
                label = f"₹{val:,.2f} Million"
            elif val >= 100000:
                crores = val / 10_000_000.0
                label = f"₹{crores:,.2f} Cr"
            else:
                continue

            if crores > max_crores:
                max_crores = crores
            if label not in amounts_found:
                amounts_found.append(label)

        time_match = re.search(
            r"(?:within|period of|duration of|executed in)\s+(\d+\s*(?:months?|years?|days?|weeks?))",
            clean_text,
            re.IGNORECASE
        )
        timeline = time_match.group(1) if time_match else "Check PDF"

        tags = []
        if re.search(r"\b(?:government|ministry|railways|nhai|ntpc|bhel|ongc|defence|psu|thdc)\b", clean_text, re.I):
            tags.append("🏛️ Govt/PSU")
        if re.search(r"\b(?:international|export|overseas|foreign)\b", clean_text, re.I):
            tags.append("🌍 Export/Intl")
        if re.search(r"\b(?:related party|promoter group|subsidiary|associate company)\b", clean_text, re.I):
            tags.append("⚠️ Related Party")

        summary = ", ".join(amounts_found[:2]) if amounts_found else "Check PDF"
        return summary, max_crores, timeline, tags, False

    except Exception as e:
        return f"PDF parse skipped ({type(e).__name__})", 0.0, "Unknown", [], False

def get_bse_metrics(session, scrip_cd):
    headers = {
        "Referer": f"https://{BSE_WEB_HOST}/",
        "Origin": f"https://{BSE_WEB_HOST}",
        "Accept": "application/json, text/plain, */*"
    }
    try:
        t_url = f"https://{BSE_API_HOST}/BseIndiaAPI/api/StockTrading/w?flag=&quotetype=EQ&scripcode={scrip_cd}"
        h_url = f"https://{BSE_API_HOST}/BseIndiaAPI/api/getScripHeaderData/w?Debtflag=&scripcode={scrip_cd}&seriesid="

        r1 = session.get(t_url, headers=headers, timeout=10).json()
        r2 = session.get(h_url, headers=headers, timeout=10).json()

        mcap_str = str(r1.get("MktCapFull", "")).replace(",", "").strip()
        mcap_cr = float(mcap_str) if mcap_str else None

        curr = r2.get("CurrRate", {})
        ltp_str = str(curr.get("LTP", "")).replace(",", "").strip()
        chg_str = str(curr.get("PcChg", "")).replace(",", "").strip()

        price = float(ltp_str) if ltp_str else None
        chg_pct = float(chg_str) if chg_str else None

        return {"mcap_cr": mcap_cr, "price": price, "chg_pct": chg_pct}
    except Exception:
        return None

def send_telegram_alert(item, val_summary, max_cr, timeline, tags, metrics, pdf_file):
    company = item.get("SLONGNAME", "Unknown").strip()
    scrip_cd = str(item.get("SCRIP_CD", "")).strip()
    headline = item.get("HEADLINE", "").strip()
    filed_time = item.get("NEWS_DT", "").strip()
    pdf_url = f"{BSE_PDF_BASE}{pdf_file}" if pdf_file else ""

    badge = "📢 *BSE Order Alert*"
    impact_line = "📊 *Order / MCap:* N/A"
    price_line = ""

    if metrics and metrics.get("mcap_cr"):
        mcap = metrics["mcap_cr"]
        impact_pct = (max_cr / mcap * 100) if max_cr > 0 else 0
        impact_line = f"📊 *Order / MCap:* `{impact_pct:.2f}%` (MCap: ₹{mcap:,.2f} Cr)"
        if impact_pct >= 5.0:
            badge = "🔥 *HIGH-IMPACT ORDER (>5% MCap)*"
        elif impact_pct >= 2.0:
            badge = "⚡ *NOTABLE ORDER (>2% MCap)*"

    if metrics and metrics.get("price") is not None:
        chg = metrics.get("chg_pct")
        chg_str = f" ({chg:+.2f}% today)" if chg is not None else ""
        price_line = f"📈 *Stock Price:* ₹{metrics['price']:,.2f}{chg_str}\n"

    tags_line = f"🏷️ *Signals:* {' | '.join(tags)}\n" if tags else ""
    screener_host = ".".join(["www", "screener", "in"])
    screener_url = f"https://{screener_host}/company/{scrip_cd}/"

    message = (
        f"{badge}\n\n"
        f"🏢 *Company:* {company} (`{scrip_cd}`)\n"
        f"💰 *Order Value:* {val_summary}\n"
        f"{impact_line}\n"
        f"{price_line}"
        f"⏳ *Timeline:* {timeline}\n"
        f"{tags_line}"
        f"🕒 *Filed:* {filed_time}\n"
        f"📝 *Headline:* {headline}\n\n"
        f"📄 [Official BSE PDF]({pdf_url}) | 🔍 [Check Fundamentals on Screener]({screener_url})"
    )

    tg_url = f"https://{TG_API_HOST}/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "Markdown",
        "disable_web_page_preview": True
    }
    requests.post(tg_url, json=payload, timeout=10).raise_for_status()

def run_once():
    today_ist = get_ist_today()
    headers = {
        "Referer": BSE_REFERER,
        "Origin": f"https://{BSE_WEB_HOST}",
        "Accept": "application/json, text/plain, */*"
    }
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
    session = requests.Session(impersonate="chrome")
    session.get(BSE_REFERER, timeout=10)

    resp = session.get(BSE_ANN_URL, headers=headers, params=params, timeout=15)
    resp.raise_for_status()
    announcements = resp.json().get("Table", [])

    sent_count = 0
    for item in reversed(announcements):
        news_id = str(item.get("NEWSID", ""))
        if not news_id or news_id in seen_ids:
            continue

        headline = item.get("HEADLINE", "")
        if is_tax_or_legal(headline):
            seen_ids.add(news_id)
            continue

        scrip_cd = str(item.get("SCRIP_CD", "")).strip()
        pdf_file = item.get("ATTACHMENTNAME", "")

        val_summary, max_cr, timeline, tags, is_noise = analyze_pdf(session, pdf_file)
        if is_noise:
            seen_ids.add(news_id)
            continue

        metrics = get_bse_metrics(session, scrip_cd)

        # Apply Stock-Buying Filters
        if MIN_ORDER_CRORES > 0 and max_cr > 0 and max_cr < MIN_ORDER_CRORES:
            seen_ids.add(news_id)
            continue

        if metrics and metrics.get("mcap_cr"):
            mcap = metrics["mcap_cr"]
            if MAX_MCAP_CRORES > 0 and mcap > MAX_MCAP_CRORES:
                seen_ids.add(news_id)
                continue
            if MIN_MCAP_IMPACT_PCT > 0 and max_cr > 0:
                impact = (max_cr / mcap) * 100
                if impact < MIN_MCAP_IMPACT_PCT:
                    seen_ids.add(news_id)
                    continue

        send_telegram_alert(item, val_summary, max_cr, timeline, tags, metrics, pdf_file)
        seen_ids.add(news_id)
        sent_count += 1

    save_seen(seen_ids)
    print(f"Done. Checked {len(announcements)} filings, sent {sent_count} alerts.")

if __name__ == "__main__":
    run_once()
