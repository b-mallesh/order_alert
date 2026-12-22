import os, io, re, json
from datetime import datetime, timezone, timedelta
from curl_cffi import requests
from pypdf import PdfReader

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
SEEN_FILE = "seen_orders.json"

API_HOST = ".".join(["api", "bseindia", "com"])
WEB_HOST = ".".join(["www", "bseindia", "com"])
TG_HOST = ".".join(["api", "telegram", "org"])
SCR_HOST = ".".join(["www", "screener", "in"])

ANN_URL = f"https://{API_HOST}/BseIndiaAPI/api/AnnSubCategoryGetData/w"
PDF_BASE = f"https://{WEB_HOST}/xml-data/corpfiling/AttachLive/"
REFERER = f"https://{WEB_HOST}/corporates/ann"

def get_ist_now():
    return datetime.now(timezone(timedelta(hours=5, minutes=30)))

def load_seen():
    if os.path.exists(SEEN_FILE):
        try:
            with open(SEEN_FILE, "r") as f:
                return set(json.load(f))
        except Exception:
            return set()
    return set()

def save_seen(seen_ids):
    with open(SEEN_FILE, "w") as f:
        json.dump(list(seen_ids)[-1000:], f, indent=2)

def analyze_pdf(session, pdf_file):
    if not pdf_file:
        return "No PDF", "Check PDF", []
    try:
        resp = session.get(f"{PDF_BASE}{pdf_file}", timeout=15)
        reader = PdfReader(io.BytesIO(resp.content))
        text = re.sub(r"\s+", " ", " ".join((p.extract_text() or "") for p in reader.pages[:4]))

        amounts = []
        for amt, unit in re.findall(r"(?:Rs\.?|INR|₹)\s*([\d,]+(?:\.\d+)?)\s*(Crores?|Cr\.?|Lakhs?|Lacs?|Million)?", text, re.I):
            try:
                val = float(amt.replace(",", ""))
            except ValueError:
                continue
            u = unit.lower()
            if "cr" in u: lbl = f"₹{val:,.2f} Cr"
            elif "lakh" in u or "lac" in u: lbl = f"₹{val:,.2f} Lakh"
            elif "million" in u: lbl = f"₹{val:,.2f} Million"
            elif val >= 100000: lbl = f"₹{val / 10_000_000.0:,.2f} Cr"
            else: continue
            if lbl not in amounts: amounts.append(lbl)

        for cur, amt, unit in re.findall(r"(\$|USD|EUR|€)\s*([\d,]+(?:\.\d+)?)\s*(Million|Mn|Billion|Bn)?", text, re.I):
            try:
                val = float(amt.replace(",", ""))
            except ValueError:
                continue
            if unit or val >= 10000:
                lbl = f"{cur}{val:,.2f} {unit}".strip()
                if lbl not in amounts: amounts.append(lbl)

        tm = re.search(r"(?:within|period of|duration of|executed in)\s+(\d+\s*(?:months?|years?|days?|weeks?))", text, re.I)
        timeline = tm.group(1) if tm else "Check PDF"
        tags = []
        if re.search(r"\b(?:government|ministry|railways|nhai|ntpc|bhel|ongc|defence|psu|thdc)\b", text, re.I): tags.append("🏛️ Govt/PSU")
        if re.search(r"\b(?:international|export|overseas|foreign|switzerland|usa|europe)\b", text, re.I): tags.append("🌍 Export/Intl")
        if re.search(r"\b(?:related party|promoter group|subsidiary)\b", text, re.I): tags.append("⚠️ Related Party")
        if re.search(r"\b(?:gst|income tax|cit \(appeal\)|demand order|penalty|show cause|tribunal)\b", text, re.I): tags.append("⚖️ Tax/Regulatory Order")
        return (", ".join(amounts[:2]) if amounts else "Check PDF"), timeline, tags
    except Exception:
        return "Check PDF", "Check PDF", []

def get_metrics(session, scrip):
    h = {"Referer": f"https://{WEB_HOST}/", "Origin": f"https://{WEB_HOST}", "Accept": "application/json, text/plain, */*"}
    try:
        r1 = session.get(f"https://{API_HOST}/BseIndiaAPI/api/StockTrading/w?flag=&quotetype=EQ&scripcode={scrip}", headers=h, timeout=10).json()
        r2 = session.get(f"https://{API_HOST}/BseIndiaAPI/api/getScripHeaderData/w?Debtflag=&scripcode={scrip}&seriesid=", headers=h, timeout=10).json()
        mcap = float(str(r1.get("MktCapFull", "")).replace(",", "").strip() or 0) or None
        curr = r2.get("CurrRate", {})
        ltp = str(curr.get("LTP", "")).replace(",", "").strip()
        chg = str(curr.get("PcChg", "")).replace(",", "").strip()
        return {"mcap": mcap, "price": float(ltp) if ltp else None, "chg": float(chg) if chg else None}
    except Exception:
        return None

def post_tg(msg):
    if not BOT_TOKEN or not CHAT_ID:
        raise ValueError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
    url = f"https://{TG_HOST}/bot{BOT_TOKEN}/sendMessage"
    r = requests.post(url, json={"chat_id": CHAT_ID, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": True}, timeout=10)
    if not r.ok:
        raise RuntimeError(f"Telegram Error {r.status_code}: {r.text}")

def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def send_alert(o):
    pdf = f"{PDF_BASE}{o['pdf']}"
    scr = f"https://{SCR_HOST}/company/{o['scrip']}/"
    mcap_line = f"📊 <b>Market Cap:</b> ₹{o['mcap']:,.0f} Cr\n" if o["mcap"] else ""
    prc_line = f"📈 <b>Price:</b> ₹{o['price']:,.2f} ({o['chg']:+.2f}%)\n" if (o["price"] is not None and o["chg"] is not None) else ""
    tgs_line = f"🏷️ <b>Tags:</b> {esc(' | '.join(o['tags']))}\n" if o["tags"] else ""
    msg = (
        f"🚨 <b>BSE Award of Order Alert</b>\n\n"
        f"🏢 <b>Company:</b> {esc(o['name'])} (<code>{esc(o['scrip'])}</code>)\n"
        f"💰 <b>Value Mentioned:</b> {esc(o['val'])}\n"
        f"{mcap_line}{prc_line}"
        f"⏳ <b>Timeline:</b> {esc(o['time'])}\n"
        f"{tgs_line}"
        f"🕒 <b>Filed:</b> {esc(o['dt'])}\n"
        f"📝 <b>Headline:</b> {esc(o['head'])}\n\n"
        f"📄 <a href='{pdf}'>BSE PDF</a> | 🔍 <a href='{scr}'>Screener</a>"
    )
    post_tg(msg)

def send_digest(orders, title):
    if not orders:
        post_tg(f"📅 <b>{title}</b>\n\nNo new Award of Order filings in this window.")
        return
    lines = [f"📅 <b>{title}</b> ({len(orders)} new filings)\n"]
    for i, o in enumerate(orders, 1):
        mcap_str = f" | MCap: ₹{o['mcap']:,.0f} Cr" if o["mcap"] else ""
        lines.append(
            f"<b>{i}. {esc(o['name'])}</b> (<code>{esc(o['scrip'])}</code>) — {esc(o['val'])}{mcap_str}\n"
            f"   🕒 {esc(o['dt'])}\n"
            f"   📝 {esc(o['head'])}\n"
            f"   📄 <a href='{PDF_BASE}{o['pdf']}'>PDF</a> | 🔍 <a href='https://{SCR_HOST}/company/{o['scrip']}/'>Screener</a>"
        )
    msg = "\n".join(lines)
    for i in range(0, len(msg), 3800):
        post_tg(msg[i:i+3800])

def get_run_mode(now):
    # Check explicit mode from workflow input, otherwise auto-detect by IST time
    explicit_mode = os.environ.get("RUN_MODE", "").strip().lower()
    if explicit_mode in ("live", "morning_digest", "night_digest"):
        return explicit_mode
    
    # Auto-detect based on IST clock (gives 15-min buffer for cron delays)
    mins = now.hour * 60 + now.minute
    if now.weekday() < 5 and (8 * 60 + 20) <= mins <= (8 * 60 + 50):
        return "morning_digest"
    if mins >= (23 * 60):
        return "night_digest"
    return "live"

def run():
    now = get_ist_now()
    today = now.strftime("%Y%m%d")
    mode = get_run_mode(now)
    dt_lbl = now.strftime("%d-%b-%Y %I:%M %p IST")

    h = {"Referer": REFERER, "Origin": f"https://{WEB_HOST}", "Accept": "application/json, text/plain, */*"}
    p = {"pageno": 1, "strCat": "Company Update", "strPrevDate": today, "strScrip": "", "strSearch": "P", "strToDate": today, "strType": "C", "subcategory": "Award of Order / Receipt of Order"}

    seen = load_seen()
    s = requests.Session(impersonate="chrome")
    s.get(REFERER, timeout=10)
    rows = s.get(ANN_URL, headers=h, params=p, timeout=15).json().get("Table", [])

    orders = []
    for item in reversed(rows):
        nid = str(item.get("NEWSID", ""))
        if not nid or nid in seen:
            continue
        scrip = str(item.get("SCRIP_CD", "")).strip()
        pdf = item.get("ATTACHMENTNAME", "")
        val, tm, tags = analyze_pdf(s, pdf)
        m = get_metrics(s, scrip)
        orders.append({
            "name": item.get("SLONGNAME", "").strip(),
            "scrip": scrip,
            "head": item.get("HEADLINE", "").strip(),
            "dt": item.get("NEWS_DT", "").strip(),
            "pdf": pdf,
            "val": val,
            "time": tm,
            "tags": tags,
            "mcap": m["mcap"] if m else None,
            "price": m["price"] if m else None,
            "chg": m["chg"] if m else None
        })
        seen.add(nid)

    if mode == "morning_digest":
        send_digest(orders, f"Morning BSE Order Summary (12:00 AM – 8:30 AM | {now.strftime('%d-%b-%Y')})")
    elif mode == "night_digest":
        send_digest(orders, f"Nightly BSE Order Summary ({dt_lbl})")
    else:
        for o in orders:
            send_alert(o)

    save_seen(seen)
    print(f"Mode: {mode} | Done. New alerts processed: {len(orders)}")

if __name__ == "__main__":
    run()
