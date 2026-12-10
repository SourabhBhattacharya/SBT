"""Discover journal CFPs, check deadline evidence, and update the embedded catalogue."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import unicodedata
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
AOM = "https://cto.aom.org/research/cfp"
AMA = "https://www.ama.org/listing-types/calls-journals/"
JOM = "https://www.jom-hub.com/special-issues"
POMS = "https://www.poms.org/journal/announcements"
MISQ = "https://misq.umn.edu/pages/special_issues"
SCIENCE_DIRECT = "https://www.sciencedirect.com/journal/{}/about/call-for-papers"
SOURCES = [
    ("aom", AOM, "", False),
    ("ama", AMA, "", False),
    ("ama", AMA + "page/2/", "", False),
    ("jom", JOM, "Journal of Operations Management", True),
    ("poms", POMS, "Production and Operations Management", True),
    ("publisher", MISQ, "MIS Quarterly", True),
    *[
        ("publisher", SCIENCE_DIRECT.format(slug), journal, True)
        for slug, journal in [
            ("international-journal-of-production-economics", "International Journal of Production Economics"),
            ("european-journal-of-operational-research", "European Journal of Operational Research"),
            ("journal-of-business-research", "Journal of Business Research"),
            ("technovation", "Technovation"),
        ]
    ],
]
IST = timezone(timedelta(hours=5, minutes=30))
MONTHS = ("jan feb mar apr may jun jul aug sep oct nov dec").split()
MONTH = (
    r"Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
    r"Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
)
DATES = re.compile(
    rf"\b(?:\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{MONTH})\.?\s*,?\s+\d{{4}}|"
    rf"(?:{MONTH})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?\s*,?\s+\d{{4}})\b", re.I
)
SUBMISSION = re.compile(
    r"\b(?:deadline|(?:abstracts?|[\w ]{0,16}papers?|manuscripts?)\s+(?:due|by)|"
    r"(?:submit|submission closes?)\s+(?:on|by)|(?:submission|submissions)\s+close)\b", re.I
)
NON_SUBMISSION = re.compile(
    r"\b(?:feedback|decisions?|notification|review|revisions?|re-?submission|publication|acceptance|"
    r"workshops?|registration|proposal)\b", re.I
)


def normalize(value):
    value = unicodedata.normalize("NFKC", value).casefold().replace("&", " and ")
    return " ".join(re.findall(r"[^\W_]+", value))


def title_key(value):
    value = normalize(value)
    value = re.sub(r"^(?:(?:call for papers|special issue)(?: on| for)? )+", "", value)
    return re.sub(r"\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\s+20\d\d issue$", "", value)


def dates(value):
    for match in DATES.finditer(value):
        raw = match.group()
        try:
            if "-" in raw:
                parsed = date.fromisoformat(raw)
            else:
                month = re.search(MONTH, raw, re.I)[0].lower()[:3]
                day, year = map(int, re.findall(r"\d+", raw))
                parsed = date(year, MONTHS.index(month) + 1, day)
        except ValueError:
            continue
        yield match, parsed.isoformat()


def stage(text):
    if re.search(r"\babstracts?\b", text, re.I):
        return "abstract"
    if re.search(r"\b(?:full|first full)\s+(?:papers?|submissions?|manuscripts?)\b", text, re.I):
        return "full"
    return "submission"


def explicit_deadlines(text):
    """Dates must follow a submission label in the same clause."""
    found = []
    for clause in re.split(r"[;\n]|(?<=\d{4})\s*\.\s+", text):
        for match, day in dates(clause):
            prefix = clause[:match.start()].strip()
            if not prefix or len(prefix) > 115 or not SUBMISSION.search(prefix):
                continue
            if NON_SUBMISSION.search(prefix) or re.search(r"\b(?:optional|extend(?:ed|s)? from)\b", prefix, re.I):
                continue
            if any(dates(prefix)):
                continue
            found.append((stage(prefix), day))
    return tuple(dict.fromkeys(found))


def web_url(base, href):
    url = urljoin(base, href).replace(" ", "%20")
    parts = urlsplit(url)
    if parts.scheme in {"https", "http"} and parts.hostname and not parts.username and not parts.password:
        return url
    return ""


class Element:
    def __init__(self, tag, attrs=()):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []

    def nodes(self, *tags, cls=None):
        for child in self.children:
            if isinstance(child, Element):
                if (not tags or child.tag in tags) and (cls is None or cls in child.attrs.get("class", "").split()):
                    yield child
                yield from child.nodes(*tags, cls=cls)

    def text(self):
        words = []
        for child in self.children:
            if isinstance(child, str):
                words.append(child)
            elif child.tag not in {"script", "style", "noscript", "svg", "template"}:
                value = child.text()
                words.append(f"\n{value}\n" if child.tag in {"br", "p", "li", "tr", "div", "h2", "h3", "h4"} else value)
        return re.sub(r"[^\S\n]+", " ", " ".join(words)).strip()

    def link(self, base):
        anchor = self if self.tag == "a" else next(self.nodes("a"), None)
        return web_url(base, anchor.attrs["href"]) if anchor and anchor.attrs.get("href") else ""


class Document(HTMLParser):
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self, markup):
        super().__init__()
        self.root = Element("document")
        self.stack = [self.root]
        self.feed(markup)
        self.close()

    def handle_starttag(self, tag, attrs):
        child = Element(tag, attrs)
        self.stack[-1].children.append(child)
        if tag not in self.VOID:
            self.stack.append(child)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


@dataclass(frozen=True)
class Evidence:
    journal: str
    title: str
    url: str
    source: str
    official: bool
    deadlines: tuple
    editors: str = ""


def aom_calls(root, url):
    for row in root.nodes("tr"):
        cells = list(row.nodes("td"))
        if len(cells) != 4:
            continue
        journal, title = cells[1].text(), cells[2].text()
        lines = [s.strip() for s in cells[0].text().splitlines() if s.strip()]
        if not lines or not journal or not title or not cells[2].link(url):
            continue
        evidence = []
        for i, line in enumerate(lines):
            match = list(dates(line))
            if len(match) != 1 or match[0][0].start():
                continue
            label = line[match[0][0].end():].lstrip(": ")
            if not label and i + 1 < len(lines) and not list(dates(lines[i + 1])):
                label = lines[i + 1]
            if NON_SUBMISSION.search(label) or re.search(r"\boptional\b", label, re.I):
                continue
            # Parallel tracks have different conditions. Send those rows to review.
            if re.search(r"\btrack\b", label, re.I):
                evidence = []
                break
            evidence.append((stage(label), match[0][1]))
        yield Evidence(journal, title, cells[2].link(url), url, False, tuple(evidence), cells[3].text())


def parse_source(kind, url, journal, official, root, journals):
    if kind == "aom":
        yield from aom_calls(root, url)
    elif kind == "ama":
        for item in root.nodes(cls="elmar-archive-listing-intro"):
            heading = next(item.nodes("h3"), None)
            excerpt = next(item.nodes(cls="elmar-archive-listing-excerpt"), None)
            if not heading or not excerpt:
                continue
            summary = excerpt.text()
            match = re.search(r"special issue (?:of|in) (?:the )?(.+?)[;.]", summary, re.I)
            if match and normalize(match[1]) in journals and heading.link(url):
                yield Evidence(match[1], heading.text(), heading.link(url), url, False, explicit_deadlines(summary))
    elif kind == "jom":
        active = False
        title = link = ""
        for node in root.nodes("h1", "h2", "h3", "p"):
            text = node.text()
            if text.casefold() == "special issues actively collecting submissions":
                active = True
            elif re.match(r"^(?:SIs in Review|Call for Special Issue Proposals)", text, re.I):
                active = False
            elif active and node.tag == "p":
                if node.link(url):
                    title, link = text, node.link(url)
                elif text.startswith("(Submissions open") and title:
                    # The heading and schedule are consecutive paragraphs on JOM's hub.
                    deadline_text = re.sub(r"Ju\s+ne", "June", text)
                    yield Evidence(journal, title, link, url, official, explicit_deadlines(deadline_text))
                    title = link = ""
    elif kind == "poms":
        for item in root.nodes(cls="poms-special-issues"):
            title = next(item.nodes(cls="views-field-title"), None)
            if title and item.link(url):
                yield Evidence(journal, title.text(), item.link(url), url, official, explicit_deadlines(item.text()))
    else:
        # Publisher index cards that explicitly provide a deadline. Other call links
        # are inspected on their own source page before publication.
        for heading in root.nodes("h2", "h3", "h4"):
            title = heading.text()
            link = heading.link(url)
            if link and link != url and title and (
                "/special-issue/" in link or "call_for_papers" in link or "call-for-papers/" in link
            ):
                yield Evidence(journal, title, link, url, official, ())


def fetch(url):
    request = Request(url, headers={"User-Agent": "SBT-CFP-Monitor/2.0"})
    try:
        with urlopen(request, timeout=12) as response:
            if response.headers.get_content_type() not in {"text/html", "application/xhtml+xml"}:
                return None, "unsupported content type"
            markup = response.read(3_000_001)
            if len(markup) > 3_000_000:
                return None, "response too large"
            return Document(markup.decode(response.headers.get_content_charset() or "utf-8", errors="replace")).root, None
    except (OSError, ValueError, LookupError) as error:
        return None, getattr(error, "code", None) or str(error)


def fetch_sources(urls, loader):
    # Serial requests to a host avoid bursting traffic to the same publisher.
    groups = {}
    for url in dict.fromkeys(urls):
        groups.setdefault(urlsplit(url).hostname, []).append(url)
    def fetch_group(group):
        return [(url, loader(url)) for url in group]
    with ThreadPoolExecutor(max_workers=8) as workers:
        return dict(pair for group in workers.map(fetch_group, groups.values()) for pair in group)


def array_lines(html, name):
    match = re.search(rf"^const {name}\s*=\s*\[\n(.*?)^\];", html, re.M | re.S)
    if not match:
        raise ValueError(f"{name} array not found")
    return match


def records(html, name):
    return [json.loads(line.strip().rstrip(",")) for line in array_lines(html, name)[1].splitlines() if line.strip()]


def match_key(journal, title, aliases):
    name = normalize(journal)
    return aliases.get(name, name), title_key(title)


def similar_title(left, right):
    shorter, longer = sorted((left, right), key=len)
    if len(shorter.split()) >= 3 and longer.startswith(shorter + " "):
        return True
    left_words, right_words = set(left.split()), set(right.split())
    return min(len(left_words), len(right_words)) >= 3 and len(left_words & right_words) / len(left_words | right_words) >= .8


def resolve(evidence, today):
    """A complete single source must agree with every other explicit stage."""
    usable = [item for item in evidence if item.deadlines]
    if not usable:
        return None, "no explicit submission deadline"
    stages = {}
    for item in usable:
        for kind, day in item.deadlines:
            stages.setdefault(kind, set()).add(day)
    if any(len(values) > 1 for values in stages.values()):
        return None, "conflicting dates"
    if "submission" in stages and len(stages) > 1:
        generic = stages.pop("submission")
        if not any(values == generic for values in stages.values()):
            return None, "ambiguous submission stage"
    dated = {kind: next(iter(days)) for kind, days in stages.items()}
    abstract, full = dated.get("abstract"), dated.get("full")
    if abstract and full and abstract >= full:
        return None, "invalid milestone order"
    source = next((item for item in sorted(usable, key=lambda x: not x.official)
                   if set(dated.values()).issubset(day for _, day in item.deadlines)), None)
    if not source:
        return None, "milestones split across sources"
    close = full or abstract or dated["submission"]
    if close < today:
        return None, "closed"
    if date.fromisoformat(close) > date.fromisoformat(today) + timedelta(days=1100):
        return None, "deadline outside monitoring window"
    return (source, close, abstract if full else None, "Full paper deadline" if full else
            ("Abstract deadline" if abstract else "Submission deadline")), "verified"


def encoded(record):
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e")


def run(html, today, loader=fetch):
    journal_rows = records(html, "JOURNALS")
    catalogue = {normalize(row[0]): row for row in journal_rows}
    aliases = {re.sub(r" (?:us|uk)$", "", name): name for name in catalogue if name.endswith((" us", " uk"))}
    # Ambiguous names (for example two regional HRM journals) require exact attribution.
    for name in tuple(aliases):
        if name + " us" in catalogue and name + " uk" in catalogue:
            del aliases[name]
    aliases["management information systems quarterly"] = normalize("MIS Quarterly")
    calls = records(html, "CALLS")
    known = {}
    by_journal = {}
    duplicates = []
    for item in calls:
        key = match_key(item["journal"], item["title"], aliases)
        if key in known:
            duplicates.append([known[key]["id"], item["id"]])
        known.setdefault(key, item)
        by_journal.setdefault(key[0], []).append(item)

    loaded = fetch_sources([source[1] for source in SOURCES], loader)
    observed = {}
    health = {}
    for kind, url, journal, official in SOURCES:
        root, error = loaded[url]
        found = list(parse_source(kind, url, journal, official, root, catalogue)) if root else []
        health[url] = {"error": error, "candidates": len(found)}
        for item in found:
            key = match_key(item.journal, item.title, aliases)
            if key[0] not in catalogue:
                continue
            if key not in known:
                matches = [c for c in by_journal.get(key[0], []) if similar_title(title_key(c["title"]), key[1])]
                if len(matches) == 1:
                    key = match_key(matches[0]["journal"], matches[0]["title"], aliases)
            observed.setdefault(key, []).append(item)

    # Check individual publisher pages for discovered calls and rotate through
    # other active journal and conference links. Public alternative sources
    # stay independently usable during direct-source outages.
    active = sorted((c for c in calls if c.get("tbc") or c["close"] >= today), key=lambda c: c["id"])
    conferences = sorted((c for c in records(html, "CONFS") if c["close"] >= today), key=lambda c: c["id"])
    def rotation(items, limit):
        if not items:
            return []
        offset = date.fromisoformat(today).toordinal() * limit % len(items)
        return (items + items)[offset:offset + min(limit, len(items))]
    sampled = rotation(active, 16)
    sampled_conferences = rotation(conferences, 6)

    detail_jobs = []
    for key, evidence in observed.items():
        item = next((e for e in evidence if e.url and e.url != e.source), None)
        if item and (not item.deadlines or max(day for _, day in item.deadlines) >= today):
            detail_jobs.append((key, item))
    for call in sampled:
        key = match_key(call["journal"], call["title"], aliases)
        if key not in observed and web_url("", call["url"]):
            detail_jobs.append((key, Evidence(call["journal"], call["title"], call["url"], call["url"], False, ())))
    detail_jobs = detail_jobs[:45]
    detail_urls = [e.url for _, e in detail_jobs] + [
        c["url"] for c in sampled_conferences if web_url("", c["url"])
    ]
    details = fetch_sources([url for url in detail_urls if url not in loaded], loader) | loaded
    for key, candidate in detail_jobs:
        observed.setdefault(key, [])
        root, error = details[candidate.url]
        found = ()
        if root:
            content = next(root.nodes("main"), root)
            headings = [title_key(node.text()) for node in root.nodes("title", "h1", "h2")]
            if any(key[1] == title or similar_title(key[1], title) for title in headings):
                found = explicit_deadlines(content.text())
        if not observed[key] and not found:
            observed[key].append(candidate)
        if found:
            # Direct pages linked by an alternative listing still need corroboration
            # before outranking an official source.
            observed.setdefault(key, []).append(Evidence(candidate.journal, candidate.title, candidate.url,
                                                         candidate.url, candidate.official, found, candidate.editors))
        health.setdefault(candidate.url, {"error": error, "candidates": int(bool(found))})

    changed = {}
    review = []
    for key, evidence in sorted(observed.items()):
        existing = known.get(key)
        resolved, status = resolve(evidence, today)
        if resolved:
            source, close, step, close_label = resolved
            alternate = source.source if not source.official and source.source != source.url else ""
            if existing and not existing.get("discovered"):
                stored = {existing["close"], (existing.get("step") or {}).get("date")}
                status = "verified" if close in stored and (not step or step in stored) and not existing.get("tbc") else "curated date needs review"
                if status == "verified" and alternate and existing.get("sourceUrl") != alternate:
                    changed[existing["id"]] = {**existing, "sourceUrl": alternate}
            else:
                same_date = [c for c in by_journal.get(key[0], [])
                             if close in {c["close"], (c.get("step") or {}).get("date")}
                             and set(key[1].split()) & {word for word in title_key(c["title"]).split() if len(word) >= 5}
                             and c is not existing]
                if same_date and not existing:
                    review.append({"journal": source.journal, "title": source.title, "status": "possible duplicate",
                                   "deadline": close, "source": source.source, "matching_ids": [c["id"] for c in same_date]})
                    continue
                name, rating, field, publisher, ft, abbr, *_ = catalogue[key[0]]
                identifier = "auto-" + sha256("\n".join(key).encode()).hexdigest()[:16]
                record = {
                    "id": existing["id"] if existing else identifier,
                    "abbr": abbr or name, "journal": name, "abdc": rating, "ft50": ft, "for": field,
                    "area": "Journal special issue", "publisher": publisher, "title": existing["title"] if existing else source.title,
                    "editors": source.editors, "open": None, "close": close, "closeExp": False,
                    "url": source.url, "note": "", "kw": "", "closeLbl": close_label,
                    "sourceUrl": source.source if source.source != source.url else "", "discovered": True,
                }
                if step:
                    record["step"] = {"label": "Extended abstract deadline", "date": step}
                if record != existing:
                    changed[record["id"]] = record
        review.append({
            "journal": evidence[0].journal, "title": evidence[0].title, "status": status,
            "stored_deadline": existing["close"] if existing else None,
            "evidence": [{"url": e.source, "call": e.url, "deadlines": e.deadlines} for e in evidence],
        })

    conference_review = []
    for call in sampled_conferences:
        root, error = details.get(call["url"], (None, "unsupported URL"))
        content = next(root.nodes("main"), root).text() if root else ""
        matched = any(normalize(label) in normalize(content) for label in (call["name"], call["full"]))
        found = explicit_deadlines(content) if matched else ()
        conference_review.append({"id": call["id"], "url": call["url"], "error": error,
                                  "stored_deadline": call["close"], "evidence": found,
                                  "status": "verified" if call["close"] in {day for _, day in found} else "retain curated record"})

    if changed:
        block = array_lines(html, "CALLS")
        lines = []
        for line in block[1].splitlines(keepends=True):
            item = json.loads(line.strip().rstrip(","))
            replacement = changed.pop(item["id"], None)
            lines.append(" " + encoded(replacement) + ",\n" if replacement else line)
        lines.extend(" " + encoded(item) + ",\n" for item in changed.values())
        html = html[:block.start(1)] + "".join(lines) + html[block.end(1):]
    available = any(data["candidates"] for url, data in health.items() if url in loaded)
    if available:
        html = re.sub(r'(?<=const AUTOMATED_CHECK = ")[\d-]*(?=";)', today, html, count=1)
    return html, {"checked": today, "discovery_available": available, "sources": health,
                  "duplicate_records": duplicates, "records": review, "conference_checks": conference_review}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=date.fromisoformat, default=datetime.now(IST).date())
    parser.add_argument("--report", type=Path, default=Path("source-review.json"))
    args = parser.parse_args()
    index = ROOT / "index.html"
    before = index.read_text(encoding="utf-8")
    after, report = run(before, args.as_of.isoformat())
    args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if before != after:
        index.write_text(after, encoding="utf-8")
    verified = sum(item["status"] == "verified" for item in report["records"])
    print(f"{verified} verified journal calls, {len(report['duplicate_records'])} existing duplicate pairs. Report: {args.report}")
    return 0 if report["discovery_available"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
