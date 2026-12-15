import html, json, re, sys
sys.path.insert(0, ".")
from radar.http import fetch
for url in ["https://www.ycombinator.com/internships", "https://www.ycombinator.com/jobs"]:
    st, raw, hd = fetch(url, headers={"Accept": "text/html"})
    page = raw.decode("utf-8", "replace")
    print("==", url, st, len(page))
    m = re.search(r'data-page="([^"]+)"', page)
    print("data-page:", bool(m))
    for s in re.findall(r'<script[^>]*src="([^"]+)"', page)[:20]:
        print("script", s)
    for k in ["algolia", "algolianet", "x-algolia", "graphql", "/api/", "jobPostings", "jobs.json"]:
        print(k, page.count(k))
    if m:
        d = json.loads(html.unescape(m.group(1)))
        print("component", d.get("component"), "url", d.get("url"))
        props = d.get("props", {})
        for k, v in props.items():
            print(" prop", k, type(v).__name__, (len(v) if isinstance(v, (list, dict, str)) else v))
        def find_lists(n, path=""):
            if isinstance(n, dict):
                for k, v in n.items(): find_lists(v, path + "." + k)
            elif isinstance(n, list) and n and isinstance(n[0], dict) and ("title" in n[0] or "jobs" in n[0]):
                print(" LIST", path, len(n)); print("  first:", json.dumps(n[0])[:1500])
                for x in n[1:3]: print("  next:", json.dumps(x)[:400])
        find_lists(props)
