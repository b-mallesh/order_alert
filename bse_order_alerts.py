import os, io, re, json
from datetime import datetime, timezone, timedelta
from curl_cffi import requests
from pypdf import PdfReader

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
SEEN_FILE = "seen_orders.json"

MIN_ORDER_CRORES = 1.0
MIN_MCAP_IMPACT_PCT = 0.5
MAX_MCAP_CRORES = 10000.0

API_HOST = ".".join(["api", "bseindia", "com"])
WEB_HOST = ".".join(["www", "bseindia", "com"])
TG_HOST = ".".join(["api", "telegram", "org"])
SCR_HOST = ".".join(["www", "screener", "in"])

ANN_URL = f"https://{API_HOST}/BseIndiaAPI/api/AnnSubCategoryGetData/w"
PDF_BASE = f"https://{WEB_HOST}/xml-data/corpfiling/AttachLive/"
REFERER = f"https://{WEB_HOST}/corporates/ann"

NOISE = ["gst", "goods and service tax", "income tax", "cit (appeal)", "demand order", "penalty", "show cause", "tribunal", "assessment order", "customs", "excise"]

def get_ist_now():
    return datetime.now(timezone(timedelta(hours=5, minutes=30)))

def load_seen():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r") as f:
            return set(json.load(f))
    return set()

def save_seen(seen_ids):
    with open(SEEN_FILE, "w") as f:
        json.dump(list(seen_ids)[-1000:], f, indent=2)

def is_noise(text):
    t = text.lower()
    return any(k in t for k in NOISE)

def analyze_pdf(session, pdf_file):
    if not pdf_file:
        return "No PDF", 0.0, "Check PDF", [], False
    try:
        resp = session.get(f"{PDF_BASE}{pdf_file}", timeout=15)
        reader = PdfReader(io.BytesIO(resp.content))
        text = re.sub(r"\s+", " ", " ".join((p.extract_text() or "") for p in reader.pages[:4]))
        if is_noise(text):
            return "", 0.0, "", [], True

        matches = re.findall(r"(?:Rs\.?|INR|₹)\s*([\d,]+(?:\.\d+)?)\s*(Crores?|Cr\.?|Lakhs?|Lacs?|Million)?", text, re.I)
        amounts, max_cr = [], 0.0
        for amt, unit in matches:
            try:
                val = float(amt.replace(",", ""))
            except ValueError:
                continue
            u = unit.lower()
            if "cr" in u:
                cr, lbl = val, f"₹{val:,.2f} Cr"
            elif "lakh" in u or "lac" in u:
                cr, lbl = val / 100.0, f"₹{val:,.2f} Lakh"
            elif "million" in u:
                cr, lbl = val / 10.0, f"₹{val:,.2f} Million"
            elif val >= 100000:
                cr, lbl = val / 10_000_000.0, f"₹{val / 10_000_000.0:,.2f} Cr"
            else:
                continue
            max_cr = max(max_cr, cr)
            if lbl not in amounts:
                amounts.append(lbl)

        tm = re.search(r"(?:within|period of|duration of|executed in)\s+(\d+\s*(?:months?|years?|days?|weeks?))", text, re.I)
        timeline = tm.group(1) if tm else "Check PDF"
        tags = []
        if re.search(r"\b(?:government|ministry|railways|nhai|ntpc|bhel|ongc|defence|psu|thdc)\b", text, re.I): tags.append("🏛️ Govt/PSU")
        if re.search(r"\b(?:international|export|overseas|foreign)\b", text, re.I): tags.append("🌍 Export")
        if re.search(r"\b(?:related party|promoter group|subsidiary)\b", text, re.I): tags.append("⚠️ Related Party")
        return (", ".join(amounts[:2]) if amounts else "Check PDF"), max_cr, timeline, tags, False
    except Exception:
        return "Check PDF", 0.0, "Check PDF", [], False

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
    url = f"https://{TG_HOST}/bot{BOT_TOKEN}/sendMessage"
    requests.post(url, json={"chat_id": CHAT_ID, "text": msg, "parse_mode": "Markdown", "disable_web_page_preview": True}, timeout=10).raise_for_status()

def send_alert(o):
    pdf = f"{PDF_BASE}{o['pdf']}"
    scr = f"https://{SCR_HOST}/company/{o['scrip']}/"
    badge = "🔥 *HIGH-IMPACT (>5% MCap)*" if o["impact"] >= 5 else ("⚡ *NOTABLE (>2% MCap)*" if o["impact"] >= 2 else "📢 *BSE Order Alert*")
    imp = f"📊 *Order/MCap:* `{o['impact']:.2f}%` (MCap: ₹{o['mcap']:,.0f} Cr)" if o["mcap"] else "📊 *Order/MCap:* N/A"
    prc = f"📈 *Price:* ₹{o['price']:,.2f} ({o['chg']:+.2f}%)\n" if (o["price"] is not None and o["chg"] is not None) else ""
    tgs = f"🏷️ *Signals:* {' | '.join(o['tags'])}\n" if o["tags"] else ""
    post_tg(f"{badge}\n\n🏢 *Company:* {o['name']} (`{o['scrip']}`)\n💰 *Order:* {o['val']}\n{imp}\n{prc}⏳ *Timeline:* {o['time']}\n{tgs}🕒 *Filed:* {o['dt']}\n📝 *Headline:* {o['head']}\n\n📄 [BSE PDF]({pdf}) | 🔍 [Screener]({scr})")

def send_digest(orders, dt_lbl):
    if not orders:
        post_tg(f"📅 *Weekend BSE Order Summary ({dt_lbl})*\n\nNo new qualifying orders filed today.")
        return
    lines = [f"📅 *Weekend BSE Order Summary ({dt_lbl})* ({len(orders)} orders)\n"]
    for i, o in enumerate(orders, 1):
        imp = f"`{o['impact']:.2f}%` MCap" if o["mcap"] else "MCap N/A"
        lines.append(f"*{i}. {o['name']}* (`{o['scrip']}`) — {o['val']} ({imp})\n   📄 [PDF]({PDF_BASE}{o['pdf']}) | 🔍 [Screener](https://{SCR_HOST}/company/{o['scrip']}/)")
    msg = "\n".join(lines)
    for i in range(0, len(msg), 3800):
        post_tg(msg[i:i+3800])

def run():
    now = get_ist_now()
    today = now.strftime("%Y%m%d")
    weekend = now.weekday() in (5, 6)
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
        head = item.get("HEADLINE", "").strip()
        if is_noise(head):
            seen.add(nid)
            continue
        scrip = str(item.get("SCRIP_CD", "")).strip()
        pdf = item.get("ATTACHMENTNAME", "")
        val, max_cr, tm, tags, bad_pdf = analyze_pdf(s, pdf)
        if bad_pdf:
            seen.add(nid)
            continue
        m = get_metrics(s, scrip)
        mcap = m["mcap"] if m else None
        imp = (max_cr / mcap * 100) if (mcap and max_cr > 0) else 0.0

        if MIN_ORDER_CRORES > 0 and max_cr > 0 and max_cr < MIN_ORDER_CRORES:
            seen.add(nid); continue
        if mcap and ((MAX_MCAP_CRORES > 0 and mcap > MAX_MCAP_CRORES) or (MIN_MCAP_IMPACT_PCT > 0 and max_cr > 0 and imp < MIN_MCAP_IMPACT_PCT)):
            seen.add(nid); continue

        orders.append({"name": item.get("SLONGNAME", "").strip(), "scrip": scrip, "head": head, "dt": item.get("NEWS_DT", "").strip(), "pdf": pdf, "val": val, "time": tm, "tags": tags, "mcap": mcap, "impact": imp, "price": m["price"] if m else None, "chg": m["chg"] if m else None})
        seen.add(nid)

    if weekend:
        send_digest(orders, now.strftime("%d-%b-%Y"))
    else:
        for o in orders:
            send_alert(o)
    save_seen(seen)
    print(f"Done. Qualifying orders: {len(orders)}")

if __name__ == "__main__":
    run()
