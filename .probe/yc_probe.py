import html, json, re, sys
sys.path.insert(0, ".")
from radar.http import fetch
st, raw, hd = fetch("https://www.ycombinator.com/internships", headers={"Accept": "text/html"})
page = raw.decode("utf-8", "replace")
for m in re.finditer(r"algolia", page, re.I):
    s = page[max(0, m.start()-200): m.end()+200]
    s = re.sub(r"([A-Za-z0-9+/=_-]{24,})", lambda x: x.group(1)[:6] + "...", s)   # don't print long tokens
    print("CTX:", s.replace("\n", " "))
d = json.loads(html.unescape(re.search(r'data-page="([^"]+)"', page).group(1)))
print("season:", d["props"].get("season"))
for j in d["props"]["jobPostings"]:
    print(" -", j["companyName"], "|", j["title"], "|", j["type"], "|", j["location"], "|", j["createdAt"], "|", j["lastActive"])
