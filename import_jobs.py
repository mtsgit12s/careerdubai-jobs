"""Builds jobs.json and details/<slug>.json: quality Dubai roles from employers' own public job feeds.
Rule 1: every listed role is checked on the employer's side on every run, and removed once it is closed.
Rule 2: after a day with fewer than MIN_NEW_PER_DAY new roles, the employers in watchlist.json are checked
        and any with a suitable Dubai role is added to sources.json.
Standard library only. Edit the settings below or sources.json to tune it."""
import email.utils, html, json, re, sys, threading, time, unicodedata, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

MAX_PER_EMPLOYER = 30    # stops one big employer filling the page; never removes a role already listed
FRESH_DAYS = 7             # a role posted this recently is added even when its employer is at the limit above
MIN_NEW_PER_DAY = 10      # fewer new roles than this in a day: look for new employers
MIN_SALARY_AED = 20000    # monthly; only applies when the employer publishes a salary

HERE = Path(__file__).parent
OUT = HERE / "jobs.json"
DETAILS = HERE / "details"
COMPANIES = HERE / "companies.json"
SOURCES = HERE / "sources.json"
WATCHLIST = HERE / "watchlist.json"
HISTORY = HERE / "history.json"
LOGO_URL = "https://raw.githubusercontent.com/mtsgit12s/careerdubai-jobs/main/logos/"
# sources.json lists employers' own careers sites only. Never add a recruitment agency.
# As a second check, ads written for an unnamed client are dropped.
AGENCY = re.compile(r"\b(on behalf of (our|my|a) client|(our|my) client,? (is|are|a|an|has|seeks)|client of ours|"
                    r"(we are|is) an? [\w\s-]{0,30}(recruitment|staffing|executive search) (agency|firm|company|consultancy))\b", re.I)
NOW = datetime.now(timezone.utc)
TODAY = NOW.astimezone(timezone(timedelta(hours=4))).date()   # Dubai

EXCLUDE = re.compile(r"\b(intern(ship)?|junior|jr|trainee|graduate|apprentice|assistant|coordinator|commis|"
    r"chef de partie|demi|waiter|waitress|host|hostess|attendant|supervisor|technician|agent|cashier|driver|"
    r"part[- ]time|temporary|maternity|fixed[- ]term|contract\)|month|abu dhabi|sharjah|ksa|saudi|riyadh|doha|qatar|"
    r"cairo|store manager|boutique manager|nurse|nursing|technologist|team leader|line manager|sales (executive|representative)|service sales representative|graduare|\(contract\)|engineer program(me)?|assitant|therapist|teller|ambassador|superintendent|canberra|australia|suriname|canada|india\b|egypt|jordan|walk[- ]in|talent (pool|community)|referrals?|general application|expression of interest)\b", re.I)
EXEC = re.compile(r"\b(chief|ceo|cfo|coo|cto|cio|cmo|chro|president|vp|svp|evp|managing director|general manager)\b", re.I)
DIRECTOR = re.compile(r"\b(director|head of|head)\b|^(\w+ )?partner$(?<!talent partner)(?<!business partner)", re.I)
MID = re.compile(r"\b(manager|lead|principal|staff|senior|sr|architect|portfolio)\b", re.I)
# Hotel and restaurant "manager" jobs vary widely, so this sector starts at director / general manager.
DIRECTOR_ONLY_SECTORS = {"Hospitality"}
ASKS_FOR_MONEY = re.compile(r"\b(pay|send|transfer|deposit)\b[^.]{0,40}\b(registration|processing|visa|application|recruitment) fees?\b", re.I)
SKILLED = re.compile(r"\b(engineer|scientist|researcher|counsel|enterprise account|product designer|data protection officer)\b", re.I)


# Filled from history.json in main(): the first date seen for each role, so a re-dated advert keeps its true date.
FIRST = {}
CACHE = {}
SLOW = threading.Lock()   # Workday limits fast callers, so its employers are read one request at a time


class Closed(Exception):
    """The employer's side says this role is no longer open."""


def get(url, body=None, parse=json.load):
    if "myworkdayjobs.com" in url:
        with SLOW:
            time.sleep(1.5)
    for attempt in range(3):
        try:
            headers = {"User-Agent": "CareerDubai-job-import/1.0 (+https://careerdubai.com)", "Accept": "application/json" if parse is json.load else "*/*"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, headers=headers)
            with urllib.request.urlopen(req, timeout=40) as r:
                return parse(r)
        except Exception as e:
            if attempt == 2 or getattr(e, "code", None) in (400, 404, 410):
                raise
            time.sleep((25 if getattr(e, "code", None) == 429 else 3) * (attempt + 1))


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


def teamtailor(company):
    """Every open role on a Teamtailor careers site, keyed by the number in its address."""
    out, offset = {}, 0
    tt = "{https://teamtailor.com/locations}"
    while True:
        root = get(f"https://{company}.teamtailor.com/jobs.rss?per_page=100&offset={offset}", parse=lambda r: ET.fromstring(r.read()))
        items = root.findall("./channel/item")
        for x in items:
            url = x.findtext("link") or ""
            jid = re.search(r"/jobs/(\d+)", url)
            if jid:
                out[jid[1]] = {"title": x.findtext("title") or "", "url": url, "html": x.findtext("description"),
                               "department": x.findtext(tt + "department"), "remote": x.findtext("remoteStatus"),
                               "posted": email.utils.parsedate_to_datetime(x.findtext("pubDate")).isoformat(),
                               "cities": [c.text for c in x.iter(tt + "city") if c.text] or [c.text for c in x.iter(tt + "name") if c.text]}
        offset += 100
        if len(items) < 100 or offset >= 1000:
            return out


def recruitee(company):
    """Every open role on a Recruitee careers site."""
    return {str(o["id"]): o for o in get(f"https://{company}.recruitee.com/api/offers/")["offers"]}


class Element(HTMLParser):
    """Collects the HTML inside the first element that has itemprop="description"."""
    VOID = {"br", "img", "hr", "input", "meta", "link", "wbr", "source", "col"}

    def __init__(self, name="itemprop", value="description"):
        super().__init__(convert_charrefs=False)
        self.name, self.value = name, value
        self.depth, self.done, self.out = 0, False, []

    def handle_starttag(self, tag, attrs):
        if self.depth:
            self.out.append(self.get_starttag_text())
            self.depth += tag not in self.VOID
        elif not self.done and self.value in (dict(attrs).get(self.name) or "").split():
            self.depth = 1

    def handle_startendtag(self, tag, attrs):
        if self.depth: self.out.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        if self.depth and tag not in self.VOID:
            self.depth -= 1
            if self.depth: self.out.append(f"</{tag}>")
            else: self.done = True

    def handle_data(self, data):
        if self.depth: self.out.append(data)

    def handle_entityref(self, name): self.handle_data(f"&{name};")
    def handle_charref(self, name): self.handle_data(f"&#{name};")


def sap_url(host, path):
    return f"https://{host}{urllib.parse.quote(path, safe='/%&()+,=:@!$*;~')}"


def sap_page(host, path):
    """One role on an SAP SuccessFactors careers site, read from its public page."""
    if (host, path) in CACHE:
        return CACHE[host, path]
    time.sleep(1)
    final, page = get(sap_url(host, path), parse=lambda r: (r.geturl(), r.read().decode("utf8", "ignore")))
    text = re.sub(r"<[^>]+>", " ", page)
    if "/errorpage" in final or re.search(r"no longer accept(s|ing) applications|position has been filled|job (is|has been) no longer available", text, re.I):
        raise Closed("closed on the employer's careers site")
    meta = dict(re.findall(r'<meta itemprop="(\w+)" content="([^"]*)"', page))
    title = html.unescape((re.search(r"<title>(.*?)</title>", page, re.S) or ["", ""])[1]).split(" Job Details")[0]
    el = Element(); el.feed(page)
    if len(re.sub(r"<[^>]+>|&\w+;|\s", "", "".join(el.out))) < 200:   # some sites split the advert into several blocks
        el = Element("class", "jobDisplay"); el.feed(re.sub(r"<(script|style|button)\b.*?</\1>", "", page, flags=re.S))
    date = meta.get("datePosted")
    CACHE[host, path] = out = {"title": re.sub(r"\s+Job$", "", title.strip()), "html": "".join(el.out), "address": html.unescape(meta.get("streetAddress", "")),
        "posted": datetime.strptime(date, "%a %b %d %H:%M:%S %Z %Y").replace(tzinfo=timezone.utc).isoformat() if date else None}
    return out


def oracle(ident):
    """'host/Site' -> (public address of a role, data address, site)"""
    host, site = ident.split("/")
    return f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/", f"https://{host}/hcmRestApi/resources/latest/", site


def oracle_job(ident, jid):
    """One role on an Oracle careers site. An empty answer means the employer has closed it."""
    if (ident, jid) not in CACHE:
        _, api, site = oracle(ident)
        items = get(f"{api}recruitingCEJobRequisitionDetails?expand=all&onlyData=true&finder=ById;Id=%22{jid}%22,siteNumber={site}")["items"]
        if not items:
            raise Closed("no longer listed on oracle")
        CACHE[ident, jid] = items[0]
    return CACHE[ident, jid]


def boards(jobs):
    """Employers whose system gives all open roles in one list: {(system, company): {id: description}}."""
    out = {}
    for system, company in {(j["_system"], j["_company"]) for j in jobs}:
        try:
            if system == "ashby":
                found = {x["id"]: x.get("descriptionHtml") for x in
                         get(f"https://api.ashbyhq.com/posting-api/job-board/{urllib.parse.quote(company)}")["jobs"] if x.get("isListed") is not False}
            elif system == "teamtailor":
                found = {k: v["html"] for k, v in teamtailor(company).items()}
            elif system == "recruitee":
                found = {k: (v.get("description") or "") + (v.get("requirements") or "") for k, v in recruitee(company).items()}
            else:
                continue
            out[system, company] = found
        except Exception as e:
            print(f"  board not reachable: {system} {company}: {type(e).__name__}")
    return out


def describe(system, company, jid, board):
    """The full description of one role as a list of sections. Raises Closed if the employer has closed it."""
    try:
        return _describe(system, company, jid, board)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410) or (system == "smartrecruiters" and e.code == 400):
            raise Closed(f"not found on {system}")
        raise


def _describe(system, company, jid, board):
    i = urllib.parse.quote(company)
    if system == "greenhouse":
        return sections(html.unescape(get(f"https://boards-api.greenhouse.io/v1/boards/{i}/jobs/{jid}")["content"]))
    if system == "smartrecruiters":
        posting = get(f"https://api.smartrecruiters.com/v1/companies/{i}/postings/{jid}")
        if posting.get("active") is False:   # closed roles stay readable here, only this flag changes
            raise Closed("no longer active on smartrecruiters")
        ad = posting["jobAd"]["sections"]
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
    if system == "sap":
        junk = re.compile(r"(apply now|job description:?|job title:.*|posting start date:.*|requisition id:.*|start apply with linkedin|please wait.*|information at a glance)$", re.I)
        out = []
        for sec in sections(sap_page(company, jid)["html"]):
            blocks = [{**b, "items": [i for i in b["items"] if not junk.match(i.strip())]} if "items" in b else b for b in sec["blocks"]]
            blocks = [b for b in blocks if (b.get("items") if "items" in b else not junk.match(b["text"].strip()))]
            if blocks:
                out.append({**sec, "blocks": blocks})
        return out
    if system == "oracle":
        j = oracle_job(company, jid)
        out = []
        for key, name in (("ExternalDescriptionStr", "About the role"), ("ExternalResponsibilitiesStr", "Responsibilities"),
                          ("ExternalQualificationsStr", "Requirements"), ("CorporateDescriptionStr", "About the company")):
            out += sections(j.get(key), name)
        return out
    if system in ("ashby", "teamtailor", "recruitee"):
        if board is None:
            raise ConnectionError("board not reachable")
        if jid not in board:
            raise Closed(f"no longer listed on {system}")
        return sections(board[jid])
    return []


def slugify(title, employer, jid):
    t = unicodedata.normalize("NFKD", f"{title} {employer}").encode("ascii", "ignore").decode().lower()
    t = re.sub(r"[^a-z0-9]+", "-", t.replace("'", "")).strip("-")[:80].strip("-")
    return f"{t}-dubai-{re.sub('[^a-z0-9]', '', str(jid).lower())[-6:]}"


def write_details(jobs, listed=()):
    """Rule 1. Opens every role on the employer's side, saves its description and drops it if it is closed.
    Returns (roles to list, {id: reason} for the closed ones)."""
    board = boards(jobs)
    DETAILS.mkdir(exist_ok=True)
    closed = {}

    def one(j):
        path = DETAILS / f"{j['slug']}.json"
        try:
            found = describe(j["_system"], j["_company"], j["_id"], board.get((j["_system"], j["_company"])))
            j["checked"] = NOW.isoformat(timespec="seconds")
        except Closed as e:
            closed[j["id"]] = str(e)
            print(f"  closed, removed: {j['slug']}: {e}")
            return None
        except Exception as e:   # could not ask the employer's side: keep it, only the employer closing it removes it
            print(f"  not confirmed this time: {j['slug']}: {type(e).__name__}")
            found = json.loads(path.read_text())["sections"] if path.exists() else []
        text = json.dumps(found, ensure_ascii=False)
        if AGENCY.search(text) or ASKS_FOR_MONEY.search(text):
            print(f"  agency or fee ad skipped: {j['slug']}")
            return None
        if not found and j["id"] not in listed:
            print(f"  no description, skipped: {j['slug']}")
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
    return jobs, closed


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
                if not j.get("externalPath"):
                    continue
                if not re.search(r"dubai|\d+ locations", loc, re.I):
                    continue
                d = get(api + j["externalPath"])["jobPostingInfo"]
                loc = " / ".join([d.get("location") or ""] + (d.get("additionalLocations") or []))
                yield (j["externalPath"], j["title"], loc, None, d.get("startDate"), d.get("externalUrl") or site + j["externalPath"],
                       d.get("timeType"), None)
            offset += 20
            if offset >= min(total, 200):
                break
    elif s["system"] == "sap":
        # The site's own sitemap lists every open role; only suitable Dubai ones are opened.
        links = get(f"https://{s['id']}/sitemap.xml", parse=lambda r: re.findall(r"<loc>(.*?)</loc>", r.read().decode("utf8", "ignore")))
        for link in links:
            path = html.unescape(link).split(s["id"], 1)[-1]
            words = urllib.parse.unquote(path).replace("-", " ").replace("_", " ")
            if "/job/" not in path or not re.search("dubai", words, re.I) or EXCLUDE.search(words) or not seniority(words.split("/job/")[1].split("/")[0].strip()):
                continue
            try:
                j = sap_page(s["id"], path)
            except Closed:
                continue
            if j["address"] and not re.search(r"\b(AE|ARE|United Arab Emirates|Dubai)\b", j["address"], re.I):
                continue
            if re.search(r"\bSR\b", j["address"]):   # Suriname entries filed under Dubai
                continue
            yield path, j["title"], "Dubai", None, j["posted"], sap_url(s["id"], path), None, None
    elif s["system"] == "oracle":
        page, api, site = oracle(s["id"])
        def ask(offset, extra):
            finder = f"findReqs;siteNumber={site},facetsList=NONE,limit=100,offset={offset},sortBy=POSTING_DATES_DESC{extra}"
            return get(f"{api}recruitingCEJobRequisitions?onlyData=true&expand=requisitionList.secondaryLocations&finder={finder}")["items"][0]
        first = ask(0, "")
        extra = ",keyword=Dubai" if first["TotalJobsCount"] > 600 else ""
        p, offset = ask(0, extra) if extra else first, 0
        while True:
            for j in p["requisitionList"]:
                loc = " / ".join([j.get("PrimaryLocation") or ""] + [x.get("Name") or "" for x in j.get("secondaryLocations") or []])
                if s.get("all_dubai"):
                    loc = "Dubai"
                elif loc.strip() == "United Arab Emirates" and seniority(j["Title"]) and not EXCLUDE.search(j["Title"]):
                    # Only the country is given: accept it when the title or advert itself names Dubai as the place of work
                    d = oracle_job(s["id"], str(j["Id"]))
                    text = re.sub(r"<[^>]+>|&nbsp;", " ", (d.get("ShortDescriptionStr") or "") + " " + (d.get("ExternalDescriptionStr") or ""))
                    if re.search(r"dubai", j["Title"], re.I) or re.search(r"(location|based in|office in|team in)\s*[:\-\u2013]?\s*dubai", text, re.I):
                        loc = "Dubai"
                yield str(j["Id"]), j["Title"], loc, None, j["PostedDate"], page + str(j["Id"]), None, None
            offset += 100
            if offset >= min(p["TotalJobsCount"], 600):
                break
            p = ask(offset, extra)
    elif s["system"] == "teamtailor":
        for jid, j in teamtailor(s["id"]).items():
            yield jid, j["title"], " / ".join(j["cities"]), j["department"], j["posted"], j["url"], None, None
    elif s["system"] == "recruitee":
        for jid, j in recruitee(s["id"]).items():
            if j.get("remote") and len(j.get("locations") or []) != 1:
                continue   # the same remote ad copied across many cities is not a Dubai job
            loc = " / ".join(x.get("city") or "" for x in j.get("locations") or []) or j.get("location")
            yield (jid, j["title"], loc, j.get("department"), (j.get("published_at") or "").replace(" UTC", "+00:00"),
                   j["careers_url"], (j.get("employment_type_code") or "").replace("_", " "), None)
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
            if title.isupper():
                title = title.title()
            if not re.search("dubai", loc or "", re.I):
                continue
            seen += 1
            level, date, key = seniority(title), when(posted), f"{s['system']}-{s['id']}-{jid}"
            if date and FIRST.get(key):
                date = min(date, when(FIRST[key]))
            if EXCLUDE.search(title) or not level:
                continue
            if s["sector"] in DIRECTOR_ONLY_SECTORS and level not in ("Director", "Executive / CXO"):
                continue
            if below_minimum(salary):
                continue
            if kind and re.search("part|intern|temp|contract", kind, re.I):
                continue
            out.append({"id": key, "slug": slugify(title, s["name"], jid),
                        "_system": s["system"], "_company": s["id"], "_id": str(jid),
                        "title": title, "employer": s["name"], "sector": s["sector"],
                        "company_slug": s["slug"], "logo": LOGO_URL + s["logo"] if s.get("logo") else None,
                        "department": dept, "seniority": level, "employment_type": "Full-time" if re.search("full|permanent", kind or "", re.I) else None, "location": "Dubai", "salary": salary,
                        "posted": date.date().isoformat() if date else None, "apply_url": url, "source": "Employer careers site"})
        return s, out, seen, None
    except Exception as e:
        return s, [], 0, f"{type(e).__name__}: {e}"


def save(path, data):
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")


def fetch_logo(s):
    """Saves the square icon from the employer's own website as its logo. Without one the site shows initials."""
    try:
        page = get(s["website"], parse=lambda r: (r.geturl(), r.read(600000).decode("utf8", "ignore")))
        for tag in re.findall(r"<link[^>]+apple-touch-icon[^>]*>", page[1], re.I):
            href = re.search(r"href=[\"']?([^\"' >]+)", tag, re.I)
            data = get(urllib.parse.urljoin(page[0], html.unescape(href[1])), parse=lambda r: r.read(500000))
            if data[:8] == b"\x89PNG\r\n\x1a\n" and int.from_bytes(data[16:20], "big") >= 120:
                (HERE / "logos" / f"{s['slug']}.png").write_bytes(data)
                return f"{s['slug']}.png"
    except Exception as e:
        print(f"  no logo for {s['name']}: {type(e).__name__}")
    return None


def fresh(j):
    return bool(j["posted"]) and j["posted"] >= (TODAY - timedelta(days=FRESH_DAYS)).isoformat()


def new_employers(sources, history):
    """Rule 2. Once a day, if the day before brought too few new roles, checks the watchlist and
    returns collect() results for the employers that now have a suitable Dubai role."""
    day = history["days"].setdefault(TODAY.isoformat(), {"new": [], "closed": {}, "employers_added": []})
    before = history["days"].get((TODAY - timedelta(days=1)).isoformat())
    if day.get("searched") or not before or len(before["new"]) >= MIN_NEW_PER_DAY or not WATCHLIST.exists():
        return []
    watch = json.loads(WATCHLIST.read_text())
    print(f"Only {len(before['new'])} new roles yesterday: checking {len(watch)} more employers")
    with ThreadPoolExecutor(6) as pool:
        found = [r for r in pool.map(collect, watch) if r[1]]
    for s, jobs, *_ in found:
        s["logo"] = s.get("logo") or fetch_logo(s)
        for j in jobs:
            j["logo"] = LOGO_URL + s["logo"] if s["logo"] else None
        s["added"] = TODAY.isoformat()
        print(f"  new employer: {s['name']} ({len(jobs)} suitable roles)")
    day["searched"] = True
    day["employers_added"] = [s["name"] for s, *_ in found]
    if found:
        sources += [s for s, *_ in found]
        slugs = {s["slug"] for s, *_ in found}
        save(SOURCES, sources)
        save(WATCHLIST, [s for s in watch if s["slug"] not in slugs])
    return found


def main():
    sources = json.loads(SOURCES.read_text())
    old = json.loads(OUT.read_text())["jobs"] if OUT.exists() else []
    history = json.loads(HISTORY.read_text()) if HISTORY.exists() else {"days": {}}
    FIRST.update(history.get("first") or {j["id"]: j["posted"] for j in old})
    with ThreadPoolExecutor(10) as pool:
        results = list(pool.map(collect, sources))
    if sum(1 for r in results if r[3]) <= len(sources) / 2:
        results += new_employers(sources, history)
    checked = {j["id"]: j.get("checked") for j in old}
    jobs, failed = [], 0
    for s, found, seen, err in results:
        failed += bool(err)
        print(f"{s['name']:<30} Dubai {seen:>3}  kept {len(found):>3}  {err or ''}")
        jobs += found
    for s in sources:   # employers added without a logo get one from their own website, tried once
        if not s.get("logo") and not s.get("logo_tried") and any(j["company_slug"] == s["slug"] for j in jobs):
            s["logo"], s["logo_tried"] = fetch_logo(s), True
            for j in jobs:
                if s["logo"] and j["company_slug"] == s["slug"]:
                    j["logo"] = LOGO_URL + s["logo"]
            save(SOURCES, sources)
    # A listed role stays until the employer closes it, even if it is missing from the list just read
    listed, found = {j["id"] for j in old}, {j["id"] for j in jobs}
    for j in old:
        s = next((s for s in sources if j["id"].startswith(f"{s['system']}-{s['id']}-")), None)
        if s and j.get("slug") and j["id"] not in found:
            jobs.append({**j, "_system": s["system"], "_company": s["id"], "_id": j["id"][len(f"{s['system']}-{s['id']}-"):]})
    rank = {"Executive / CXO": 0, "Director": 1, "Mid-management": 2, "Associate": 3}
    jobs.sort(key=lambda j: j["posted"] or "", reverse=True)
    jobs.sort(key=lambda j: (j["id"] not in listed, rank[j["seniority"]]))
    final, titles, count = [], set(), {}
    for j in jobs:
        key = (j["employer"], j["title"].lower())
        if j["id"] not in listed and (key in titles or count.get(j["employer"], 0) >= MAX_PER_EMPLOYER and not fresh(j)):
            continue
        titles.add(key); count[j["employer"]] = count.get(j["employer"], 0) + 1
        final.append(j)
    final = sorted(final, key=lambda j: j["posted"] or "", reverse=True)
    if not final or failed > len(sources) / 2:
        sys.exit("Too few results or too many failed feeds; jobs.json left unchanged.")
    for j in final:
        j.setdefault("checked", checked.get(j["id"]))
    final, closed = write_details(final, listed)
    write_companies(sources, final)
    final = [{k: v for k, v in j.items() if not k.startswith("_")} for j in final]
    OUT.write_text(json.dumps({"updated": NOW.isoformat(timespec="seconds"), "count": len(final), "jobs": final}, indent=1, ensure_ascii=False) + "\n")
    # Daily record: what came in and what was closed. "first" stops a role counting as new twice.
    day = history["days"].setdefault(TODAY.isoformat(), {"new": [], "closed": {}, "employers_added": []})
    ids, before = {j["id"] for j in final}, {j["id"] for j in old}
    seen = set(FIRST)
    day["new"] += sorted(ids - seen - before)
    day["closed"].update({i: closed.get(i, "agency or fee ad, or employer removed from sources.json") for i in sorted(before - ids)})
    day["listed"] = len(final)
    history["first"] = dict(sorted({**{j["id"]: j["posted"] for j in final}, **FIRST}.items()))
    history.pop("undated", None), history.pop("baselined", None)
    history["days"] = dict(sorted(history["days"].items())[-60:])
    save(HISTORY, history)
    print(f"Today so far: {len(day['new'])} new, {len(day['closed'])} removed")
    print(f"\n{len(final)} roles from {len(count)} employers; {failed} feeds failed")


if __name__ == "__main__":
    main()
