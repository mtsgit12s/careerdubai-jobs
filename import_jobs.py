"""Builds jobs.json: quality Dubai roles from employers' own public job feeds.
Standard library only. Edit the settings below or sources.json to tune it."""
import json, re, sys, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

MAX_AGE_DAYS = 30        # skip roles first posted longer ago than this
MAX_PER_EMPLOYER = 8     # stops one big employer filling the page
MAX_TOTAL = 80

HERE = Path(__file__).parent
OUT = HERE / "jobs.json"
NOW = datetime.now(timezone.utc)

EXCLUDE = re.compile(r"\b(intern(ship)?|junior|jr|trainee|graduate|apprentice|assistant|coordinator|commis|"
    r"chef de partie|demi|waiter|waitress|host|hostess|attendant|supervisor|technician|agent|cashier|driver|"
    r"part[- ]time|temporary|maternity|fixed[- ]term|contract\)|month|abu dhabi|sharjah|ksa|saudi|riyadh|doha|qatar|"
    r"cairo|talent (pool|community)|general application|expression of interest)\b", re.I)
EXEC = re.compile(r"\b(chief|ceo|cfo|coo|cto|cio|cmo|chro|president|vp|svp|evp|managing director|general manager)\b", re.I)
DIRECTOR = re.compile(r"\b(director|head of|head)\b|\bpartner$", re.I)
MID = re.compile(r"\b(manager|lead|principal|staff|senior|sr|architect|portfolio)\b", re.I)
SKILLED = re.compile(r"\b(engineer|scientist|researcher|counsel|enterprise account|product designer)\b", re.I)


def get(url):
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "CareerDubai-job-import/1.0 (+https://careerdubai.com)"})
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
            if kind and re.search("part|intern|temp|contract", kind, re.I):
                continue
            out.append({"id": f"{s['system']}-{s['id']}-{jid}", "title": title, "employer": s["name"], "sector": s["sector"],
                        "department": dept, "seniority": level, "location": "Dubai", "salary": salary,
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
            found = [j for j in old if j["id"].startswith(f"{s['system']}-{s['id']}-") and j["posted"] >= cut]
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
    OUT.write_text(json.dumps({"updated": NOW.isoformat(timespec="seconds"), "count": len(final), "jobs": final}, indent=1, ensure_ascii=False) + "\n")
    print(f"\n{len(final)} roles from {len(count)} employers; {failed} feeds failed")


if __name__ == "__main__":
    main()
