"""Monitor official CFP sources and AOM fallback; never overwrite verified dates blindly."""
import json, re, pathlib, urllib.request, concurrent.futures, datetime, html
ROOT = pathlib.Path(__file__).parent
FALLBACK = "https://cto.aom.org/research/cfp"
def fetch(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent":"SBT-CFP-Monitor/1.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read(2000000).decode("utf-8", errors="replace")
        return html.unescape(re.sub(r"<[^>]+>", " ", raw)), None
    except Exception as e:
        return "", str(e)
def main():
    source = (ROOT/"index.html").read_text()
    block = source.split("const CALLS = [",1)[1].split("\n];",1)[0]
    calls = [json.loads(l.strip().rstrip(",")) for l in block.splitlines() if l.strip().startswith('{"id"')]
    urls = sorted({c["url"] for c in calls if c.get("url","").startswith("https://")})
    # Limit publisher requests to one per host at a time.
    from urllib.parse import urlsplit
    groups = {}
    for u in urls: groups.setdefault(urlsplit(u).netloc, []).append(u)
    def group(us):
        return [(u,fetch(u)) for u in us]
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = dict(item for batch in pool.map(group,groups.values()) for item in batch)
    fallback, error = fetch(FALLBACK)
    report = []
    seen = set()
    for c in calls:
        key = (c["journal"].casefold(), re.sub(r"\W+"," ",c["title"].casefold()).strip())
        if key in seen: continue
        seen.add(key)
        body, err = results.get(c["url"], ("","not checked"))
        title = re.sub(r"\s+"," ",c["title"]).casefold()
        official = title in re.sub(r"\s+"," ",body).casefold()
        alt = title in re.sub(r"\s+"," ",fallback).casefold()
        report.append({"id":c["id"],"title":c["title"],"journal":c["journal"],"official":c["url"],"official_error":err,"title_found":official,"fallback":FALLBACK if alt else None,"status":"source matched; review dates" if official or alt else "retain existing record; manual review","stored_deadline":c.get("close")})
    (ROOT/"source-review.json").write_text(json.dumps({"checked":datetime.datetime.now(datetime.timezone.utc).isoformat(),"fallback_error":error,"records":report},indent=2,ensure_ascii=False))
if __name__ == "__main__": main()
