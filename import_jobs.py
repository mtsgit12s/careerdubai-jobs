"""Builds jobs.json and details/<slug>.json: quality Dubai roles from employers' own public job feeds.
Standard library only. Edit the settings below or sources.json to tune it."""
import html, json, re, sys, time, unicodedata, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

MAX_AGE_DAYS = 30        # skip roles first posted longer ago than this
MAX_PER_EMPLOYER = 8     # stops one big employer filling the page
MAX_TOTAL = 150
MIN_SALARY_AED = 20000    # monthly; only applies when the employer publishes a salary

HERE = Path(__file__).parent
OUT = HERE / "jobs.json"
DETAILS = HERE / "details"
COMPANIES = HERE / "companies.json"
LOGO_URL = "https://raw.githubusercontent.com/mtsgit12s/careerdubai-jobs/main/logos/"
# sources.json lists employers' own careers sites only. Never add a recruitment agency.
# As a second check, ads written for an unnamed client are dropped.
AGENCY = re.compile(r"\b(on behalf of (our|my|a) client|(our|my) client,? (is|are|a|an|has|seeks)|client of ours|"
                    r"(we are|is) an? [\w\s-]{0,30}(recruitment|staffing|executive search) (agency|firm|company|consultancy))\b", re.I)
NOW = datetime.now(timezone.utc)

EXCLUDE = re.compile(r"\b(intern(ship)?|junior|jr|trainee|graduate|apprentice|assistant|coordinator|commis|"
    r"chef de partie|demi|waiter|waitress|host|hostess|attendant|supervisor|technician|agent|cashier|driver|"
    r"part[- ]time|temporary|maternity|fixed[- ]term|contract\)|month|abu dhabi|sharjah|ksa|saudi|riyadh|doha|qatar|"
    r"cairo|talent (pool|community)|referrals?|general application|expression of interest)\b", re.I)
EXEC = re.compile(r"\b(chief|ceo|cfo|coo|cto|cio|cmo|chro|president|vp|svp|evp|managing director|general manager)\b", re.I)
DIRECTOR = re.compile(r"\b(director|head of|head)\b|\bpartner$", re.I)
MID = re.compile(r"\b(manager|lead|principal|staff|senior|sr|architect|portfolio)\b", re.I)
# Hotel and restaurant "manager" jobs vary widely, so this sector starts at director / general manager.
DIRECTOR_ONLY_SECTORS = {"Hospitality"}
ASKS_FOR_MONEY = re.compile(r"\b(pay|send|transfer|deposit)\b[^.]{0,40}\b(registration|processing|visa|application|recruitment) fees?\b", re.I)
SKILLED = re.compile(r"\b(engineer|scientist|researcher|counsel|enterprise account|product designer)\b", re.I)


def get(url, body=None):
    for attempt in range(3):
        try:
            headers = {"User-Agent": "CareerDubai-job-import/1.0 (+https://careerdubai.com)", "Accept": "application/json"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, headers=headers)
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.load(r)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))


def when(v):
    if not v:
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000, timezone.utc)
    d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


class Blocks(HTMLParser):
    """Turns an employer's HTML into plain sections, so the site never has to show outside HTML."""
    BREAK = {"p", "div", "br", "ul", "ol", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "section"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.buf, self.bold, self.plain, self.li, self.head, self.skip = [], [], 0, False, 0, False, 0

    def flush(self):
        text = re.sub(r"\s+", " ", "".join(self.buf)).strip()
        bold_only, self.buf, self.plain = not self.plain, [], False
        text = re.sub(r"^[\u2022\u00b7\u25cf\u25aa]\s*", "", text)
        if not re.search(r"\w", text):
            return
        if self.li:
            self.out.append(("li", text))
        elif self.head or (bold_only and len(text) <= 90 and not text.endswith((".", ","))):
            self.out.append(("h", text.rstrip(":").strip()))
        else:
            self.out.append(("p", text))

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"): self.skip += 1
        if tag in self.BREAK: self.flush()
        if tag == "li": self.li += 1
        if tag in ("strong", "b"): self.bold += 1
        if re.fullmatch("h[1-6]", tag): self.head = True

    def handle_endtag(self, tag):
        if tag in ("script", "style"): self.skip = max(0, self.skip - 1)
        if tag in self.BREAK: self.flush()
        if tag == "li": self.li = max(0, self.li - 1)
        if tag in ("strong", "b"): self.bold = max(0, self.bold - 1)
        if re.fullmatch("h[1-6]", tag): self.head = False

    def handle_data(self, data):
        if self.skip: return
        if data.strip() and not self.bold: self.plain = True
        self.buf.append(data)


def sections(markup, first="About the role"):
    p = Blocks(); p.feed(markup or ""); p.close(); p.flush()
    out = [{"heading": first, "blocks": []}]
    for kind, text in p.out:
        blocks = out[-1]["blocks"]
        if kind == "h":
            out.append({"heading": text, "blocks": []})
        elif kind == "li" and blocks and blocks[-1]["type"] == "list":
            blocks[-1]["items"].append(text)
        elif kind == "li":
            blocks.append({"type": "list", "items": [text]})
        else:
            blocks.append({"type": "paragraph", "text": text})
    return [x for x in out if x["blocks"]]


def describe(system, company, jid, ashby):
    """The full description of one role as a list of sections."""
    i = urllib.parse.quote(company)
    if system == "greenhouse":
        return sections(html.unescape(get(f"https://boards-api.greenhouse.io/v1/boards/{i}/jobs/{jid}")["content"]))
    if system == "smartrecruiters":
        ad = get(f"https://api.smartrecruiters.com/v1/companies/{i}/postings/{jid}")["jobAd"]["sections"]
        out = []
        for key, name in (("jobDescription", "About the role"), ("qualifications", "Requirements"),
                          ("additionalInformation", "Additional information"), ("companyDescription", "About the company")):
            out += sections((ad.get(key) or {}).get("text"), name)
        return out
    if system == "lever":
        j = get(f"https://api.lever.co/v0/postings/{i}/{jid}?mode=json")
        out = sections(j.get("description"))
        for part in j.get("lists") or []:
            out += sections(part.get("content"), part.get("text", "").strip(" :") or "Details")
        return out + sections(j.get("additional"), "Additional information")
    if system == "workday":
        return sections(get(workday(company)[1] + jid)["jobPostingInfo"].get("jobDescription"))
    if system == "ashby":
        return sections(ashby.get(jid))
    return []


def slugify(title, employer, jid):
    t = unicodedata.normalize("NFKD", f"{title} {employer}").encode("ascii", "ignore").decode().lower()
    t = re.sub(r"[^a-z0-9]+", "-", t.replace("'", "")).strip("-")[:80].strip("-")
    return f"{t}-dubai-{re.sub('[^a-z0-9]', '', str(jid).lower())[-6:]}"


def write_details(jobs):
    ashby = {}
    for c in {j["_company"] for j in jobs if j["_system"] == "ashby"}:
        for x in get(f"https://api.ashbyhq.com/posting-api/job-board/{urllib.parse.quote(c)}")["jobs"]:
            ashby[x["id"]] = x.get("descriptionHtml")
    DETAILS.mkdir(exist_ok=True)

    def one(j):
        path = DETAILS / f"{j['slug']}.json"
        try:
            found = describe(j["_system"], j["_company"], j["_id"], ashby)
        except Exception as e:
            print(f"  details failed: {j['slug']}: {type(e).__name__}")
            found = json.loads(path.read_text())["sections"] if path.exists() else []
        text = json.dumps(found, ensure_ascii=False)
        if AGENCY.search(text) or ASKS_FOR_MONEY.search(text):
            print(f"  agency or fee ad skipped: {j['slug']}")
            return None
        public = {k: v for k, v in j.items() if not k.startswith("_")}
        path.write_text(json.dumps({**public, "sections": found}, indent=1, ensure_ascii=False) + "\n")
        return bool(found)

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(one, jobs))
    jobs = [j for j, ok in zip(jobs, results) if ok is not None]
    keep = {f"{j['slug']}.json" for j in jobs}
    for f in DETAILS.glob("*.json"):
        if f.name not in keep:
            f.unlink()
    print(f"{sum(map(bool, results))} of {len(jobs)} roles have a full description")
    return jobs


def write_companies(sources, jobs):
    count = {}
    for j in jobs:
        count[j["company_slug"]] = count.get(j["company_slug"], 0) + 1
    out = {}
    for s in sources:
        if count.get(s["slug"]):
            out[s["slug"]] = {"slug": s["slug"], "name": s["name"], "sector": s["sector"], "about": s["about"], "website": s["website"],
                              "logo": LOGO_URL + s["logo"] if s.get("logo") else None, "open_roles": count[s["slug"]]}
    COMPANIES.write_text(json.dumps({"updated": NOW.isoformat(timespec="seconds"), "count": len(out),
        "companies": sorted(out.values(), key=lambda c: c["name"].lower())}, indent=1, ensure_ascii=False) + "\n")


def workday(ident):
    """'tenant.wd1/Site' -> (public site address, data address)"""
    host, site = ident.split("/")
    base = f"https://{host}.myworkdayjobs.com"
    return f"{base}/{site}", f"{base}/wday/cxs/{host.split('.')[0]}/{site}"


def below_minimum(salary):
    if not salary or "AED" not in salary:
        return False
    text = salary.replace(",", "")
    nums = [float(n) * (1000 if k else 1) for n, k in re.findall(r"(\d+(?:\.\d+)?)\s*([kK]?)", text)]
    if not nums:
        return False
    top = max(nums)
    return (top / 12 if top >= 150000 else top) < MIN_SALARY_AED


def rows(s):
    """Yield (id, title, location, department, posted, url, employment type, salary)."""
    i = urllib.parse.quote(s["id"])
    if s["system"] == "greenhouse":
        for j in get(f"https://boards-api.greenhouse.io/v1/boards/{i}/jobs")["jobs"]:
            yield (j["id"], j["title"], (j.get("location") or {}).get("name"), None,
                   j.get("first_published") or j.get("updated_at"), j["absolute_url"], None, None)
    elif s["system"] == "lever":
        for j in get(f"https://api.lever.co/v0/postings/{i}?mode=json"):
            c = j.get("categories") or {}
            sal = j.get("salaryRange") or {}
            text = f"{sal['currency']} {sal['min']:,} - {sal['max']:,}" if sal.get("min") and sal.get("max") and sal.get("currency") else None
            yield (j["id"], j["text"], " / ".join(c.get("allLocations") or [c.get("location") or ""]),
                   c.get("department") or c.get("team"), j.get("createdAt"), j["hostedUrl"], c.get("commitment"), text)
    elif s["system"] == "ashby":
        for j in get(f"https://api.ashbyhq.com/posting-api/job-board/{i}?includeCompensation=true")["jobs"]:
            if j.get("isListed") is False:
                continue
            loc = " / ".join([j.get("location") or ""] + [x.get("location") or "" for x in j.get("secondaryLocations") or []])
            sal = (j.get("compensation") or {}).get("scrapeableCompensationSalarySummary")
            # A multi-city role's pay may be for another city, so only trust AED.
            yield (j["id"], j["title"], loc, j.get("department"), j.get("publishedAt"), j["jobUrl"],
                   j.get("employmentType"), sal if sal and "AED" in sal else None)
    elif s["system"] == "smartrecruiters":
        offset = 0
        while True:
            p = get(f"https://api.smartrecruiters.com/v1/companies/{i}/postings?country=ae&limit=100&offset={offset}")
            for j in p["content"]:
                yield (j["id"], j["name"], (j.get("location") or {}).get("city"), (j.get("department") or {}).get("label"),
                       j.get("releasedDate"), f"https://jobs.smartrecruiters.com/{i}/{j['id']}",
                       (j.get("typeOfEmployment") or {}).get("label"), None)
            offset += 100
            if offset >= p.get("totalFound", 0):
                break
    elif s["system"] == "workday":
        site, api = workday(s["id"])
        offset = 0
        while True:
            p = get(api + "/jobs", {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": "Dubai"})
            total = p.get("total") or total if offset else p.get("total", 0)
            for j in p["jobPostings"]:
                age = re.search(r"(\d+)(\+?) Days? Ago", j.get("postedOn") or "", re.I)
                loc = j.get("locationsText") or ""
                if not j.get("externalPath") or (age and (age[2] or int(age[1]) > MAX_AGE_DAYS)):
                    continue
                if not re.search(r"dubai|\d+ locations", loc, re.I):
                    continue
                time.sleep(1)   # Workday limits fast callers
                d = get(api + j["externalPath"])["jobPostingInfo"]
                loc = " / ".join([d.get("location") or ""] + (d.get("additionalLocations") or []))
                yield (j["externalPath"], j["title"], loc, None, d.get("startDate"), d.get("externalUrl") or site + j["externalPath"],
                       d.get("timeType"), None)
            offset += 20
            if offset >= min(total, 200):
                break
    else:
        raise ValueError("Unknown system: " + s["system"])


def seniority(t):
    if EXEC.search(t): return "Executive / CXO"
    if DIRECTOR.search(t): return "Director"
    if MID.search(t): return "Mid-management"
    if SKILLED.search(t): return "Associate"
    return None


def collect(s):
    try:
        out, seen = [], 0
        for jid, title, loc, dept, posted, url, kind, salary in rows(s):
            title = re.sub(r"\s+", " ", title).strip()
            if not re.search("dubai", loc or "", re.I):
                continue
            seen += 1
            level, date = seniority(title), when(posted)
            if EXCLUDE.search(title) or not level or not date or NOW - date > timedelta(days=MAX_AGE_DAYS):
                continue
            if s["sector"] in DIRECTOR_ONLY_SECTORS and level not in ("Director", "Executive / CXO"):
                continue
            if below_minimum(salary):
                continue
            if kind and re.search("part|intern|temp|contract", kind, re.I):
                continue
            out.append({"id": f"{s['system']}-{s['id']}-{jid}", "slug": slugify(title, s["name"], jid),
                        "_system": s["system"], "_company": s["id"], "_id": str(jid),
                        "title": title, "employer": s["name"], "sector": s["sector"],
                        "company_slug": s["slug"], "logo": LOGO_URL + s["logo"] if s.get("logo") else None,
                        "department": dept, "seniority": level, "employment_type": "Full-time" if re.search("full|permanent", kind or "", re.I) else None, "location": "Dubai", "salary": salary,
                        "posted": date.date().isoformat(), "apply_url": url, "source": "Employer careers site"})
        return s, out, seen, None
    except Exception as e:
        return s, [], 0, f"{type(e).__name__}: {e}"


def main():
    sources = json.loads((HERE / "sources.json").read_text())
    old = json.loads(OUT.read_text())["jobs"] if OUT.exists() else []
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(collect, sources))
    jobs, failed = [], 0
    for s, found, seen, err in results:
        if err:   # keep yesterday's roles if a feed is briefly down (they still age out)
            failed += 1
            cut = (NOW - timedelta(days=MAX_AGE_DAYS)).date().isoformat()
            found = [{**j, "_system": s["system"], "_company": s["id"], "_id": j["id"][len(f"{s['system']}-{s['id']}-"):]}
                     for j in old if j.get("slug") and j["id"].startswith(f"{s['system']}-{s['id']}-") and j["posted"] >= cut]
        print(f"{s['name']:<30} Dubai {seen:>3}  kept {len(found):>3}  {err or ''}")
        jobs += found
    rank = {"Executive / CXO": 0, "Director": 1, "Mid-management": 2, "Associate": 3}
    jobs.sort(key=lambda j: j["posted"], reverse=True)
    jobs.sort(key=lambda j: rank[j["seniority"]])
    final, titles, count = [], set(), {}
    for j in jobs:
        key = (j["employer"], j["title"].lower())
        if key in titles or count.get(j["employer"], 0) >= MAX_PER_EMPLOYER:
            continue
        titles.add(key); count[j["employer"]] = count.get(j["employer"], 0) + 1
        final.append(j)
    final = sorted(final[:MAX_TOTAL], key=lambda j: j["posted"], reverse=True)
    if not final or failed > len(sources) / 2:
        sys.exit("Too few results or too many failed feeds; jobs.json left unchanged.")
    final = write_details(final)
    write_companies(sources, final)
    final = [{k: v for k, v in j.items() if not k.startswith("_")} for j in final]
    OUT.write_text(json.dumps({"updated": NOW.isoformat(timespec="seconds"), "count": len(final), "jobs": final}, indent=1, ensure_ascii=False) + "\n")
    print(f"\n{len(final)} roles from {len(count)} employers; {failed} feeds failed")


if __name__ == "__main__":
    main()
