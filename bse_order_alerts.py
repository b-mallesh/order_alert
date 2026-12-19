import requests

url = "https://bseindia.com"
headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://bseindia.com",
    "Origin": "https://bseindia.com",
    "Accept": "application/json, text/plain, */*"
}
params = {
    "pageno": 1,
    "strCat": "Company Update",
    "strPrevDate": "20261218",
    "strScrip": "",
    "strSearch": "P",
    "strToDate": "20261218",
    "strType": "C",
    "subcategory": "Award of Order / Receipt of Order"
}

session = requests.Session()
session.get("https://bseindia.com", headers=headers, timeout=10)
resp = session.get(url, headers=headers, params=params, timeout=15)
print("Status Code:", resp.status_code)

data = resp.json().get("Table", [])
print(f"Found {len(data)} orders on 18-Dec-2026:")
for item in data[:5]:
    print("-", item.get("SLONGNAME"), "|", item.get("HEADLINE"))
