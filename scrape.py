"""TAA job board scraper.

Reads employers.csv (Triangle Apartment Association members, both management companies and vendors),
pulls open jobs from each company's own hiring system, keeps the ones in the Triangle, and writes
data/jobs.json for the page. data/report.json says how each company went.

Run: python scrape.py
"""
import csv
import json
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import requests

from places import Placer, key

ROOT = Path(__file__).resolve().parent
EMPLOYERS = ROOT / "employers.csv"
OUT_DIR = ROOT / "data" / "jobs"
LEGACY = ROOT / "data" / "jobs.json"  # the old single NC file, read once so "first seen" dates carry over
TODAY = date.today().isoformat()

S = requests.Session()
S.headers.update({
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept": "application/json, text/html;q=0.9",
    "Accept-Language": "en-US,en;q=0.9",
})
TIMEOUT = 30
HTML = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}  # some sites send JSON unless asked for HTML


def call(method, url, tries=6, **kw):
    """GET/POST with polite retries when a site says 'too many requests'."""
    for i in range(tries):
        r = S.request(method, url, timeout=TIMEOUT, **kw)
        if r.status_code not in (429, 503) or i == tries - 1:
            r.raise_for_status()
            return r
        wait = int(r.headers.get("Retry-After", 0) or 0) or 15 * (i + 1)
        time.sleep(min(wait, 90))

NOT_FOR_BOARD = re.compile(r"(?!)")  # every kind of job is welcome on this board

CATEGORIES = [  # first match wins
    ("maintenance", r"mainten|technician|\btech\b|make.?ready|hvac|service (tech|manager)|engineer|painter|electric|plumb"),
    ("groundskeeping", r"ground|porter|housekeep|custodi|janitor|landscap|cleaner"),
    ("leasing", r"leas|sales|marketing"),
    ("management", r"property manager|community manager|assistant manager|business manager|portfolio|regional|director|supervisor"),
    ("office", r"admin|accounting|bookkeep|receptionist|office|resident services|compliance"),
]


def categorize(title):
    t = title.lower()
    for name, pat in CATEGORIES:
        if re.search(pat, t):
            return name
    return "other"


def job(title, url, city, state, posted=None, pay=None, extra=""):
    """Raw job. Where it is gets worked out later by places.Placer."""
    return {
        "title": (title or "").strip(),
        "url": url,
        "_loc": city or "",
        "_st": state or "",
        "_extra": extra or "",
        "posted_at": (posted or "")[:10] or None,
        "pay_range": pay,
    }


def strip_html(h, limit=4000):
    import html as _h
    return re.sub(r"\s+", " ", _h.unescape(re.sub(r"<[^>]+>", " ", h or "")))[:limit]


def us_loc(text):
    """Pull (city, state code) out of location text like "Raleigh, NC", "Cincinnati, Ohio, USA",
    "Milwaukee-Wisconsin-United States of America" or "CAM29: Site, 1 Main St, Landover, MD, 20785 USA"."""
    from places import norm_state, US_CODES
    text = text or ""
    m = re.search(r"\bUSA?\s*-\s*([A-Z]{2})\s*-\s*([A-Za-z][A-Za-z .'-]*?)(?:\s+-\s+|$)", text)  # "Client Site - USA - FL - Tampa - ..."
    if m and m.group(1) in US_CODES:
        return m.group(2).strip(), m.group(1)
    hits = [m for m in re.finditer(r"([A-Za-z][A-Za-z .'-]*?),\s*([A-Z]{2})\b(?:,?\s*\d{5}(?:-\d{4})?)?", text)
            if m.group(2) in US_CODES]
    if hits:
        return hits[-1].group(1).strip(), hits[-1].group(2)
    parts = [p.strip() for p in re.split(r"\s*[,|]\s*|\s+-\s+|(?<=[a-z])-(?=[A-Z])", text) if p.strip()]
    for i, p in enumerate(parts):
        st = norm_state(p) if len(p) > 2 and p.lower() not in ("usa", "us") else ""
        if st and norm_state(p) and len(p.split()) <= 3 and i > 0:
            return parts[i - 1], st
    return None


def fmt_pay(lo, hi, per=None):
    if not lo and not hi:
        return None
    f = lambda v: f"${float(str(v).replace(',', '').replace('$', '')):,.2f}".replace(".00", "")
    num = lambda v: float(str(v).replace(",", "").replace("$", ""))
    s = f"{f(lo)} - {f(hi)}" if lo and hi and num(lo) != num(hi) else f(lo or hi)
    return f"{s}/{per.lower()}" if per else s


# ---------- adapters: one per hiring system ----------

def greenhouse(url):
    token = urlparse(url).path.strip("/").split("/")[0]
    r = S.get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs", params={"content": "true"}, timeout=TIMEOUT)
    r.raise_for_status()
    for j in r.json()["jobs"]:
        loc = (j.get("location") or {}).get("name", "")
        city, _, st = loc.partition(",")
        offices = " ; ".join(f"{o.get('name','')} {o.get('location') or ''}" for o in j.get("offices") or [])
        # updated_at changes whenever a posting is edited, so only trust first_published
        yield job(j["title"], j["absolute_url"], loc if not st else city, st.strip(), j.get("first_published"),
                  extra=offices + " " + strip_html(j.get("content")))


def posted_on(s):
    """Workday's "Posted Today" / "Posted 3 Days Ago" -> a date."""
    from datetime import timedelta
    s = (s or "").lower()
    if "today" in s:
        return TODAY
    if "yesterday" in s:
        return (date.today() - timedelta(days=1)).isoformat()
    m = re.search(r"(\d+)\+? days? ago", s)
    return (date.today() - timedelta(days=int(m.group(1)))).isoformat() if m and "+" not in s else None


def workday(url, details=True, passes=("carolinas", "usa")):
    """Workday boards. Workday only lets one visitor read so fast, so this reads in two passes:
    1. North Carolina and South Carolina first (the board's state filter), opening postings that only
       name a property so we can place them, the same as before the board went national;
    2. then the rest of the US, reading only the job lists (no opening each posting), and stopping
       quietly if Workday says we're going too fast. Jobs from pass 1 are never lost to pass 2.
    details=False skips opening postings in pass 1 too (used for big non-apartment companies)."""
    u = urlparse(url)
    tenant = u.netloc.split(".")[0]
    parts = [p for p in u.path.split("/") if p and not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", p)]
    site = parts[0]
    api = f"https://{u.netloc}/wday/cxs/{tenant}/{site}/jobs"
    page = f"https://{u.netloc}/{site}"
    S.get(page, timeout=TIMEOUT)  # load the careers page first, like a browser would
    headers = {"Content-Type": "application/json", "Origin": f"https://{u.netloc}", "Referer": page}
    try:
        first = call("POST", api, headers=headers,
                     json={"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""}).json()
    except Exception:
        first = {}
    carolinas, usa = {}, {}

    def scan(facets):
        for f in facets or []:
            vals = f.get("values") or []
            if vals and vals[0].get("facetParameter"):  # nested group of facets
                scan(vals)
                continue
            param = f.get("facetParameter", "")
            ids = [v["id"] for v in vals if re.search(
                r"north carolina|south carolina|^(us-)?(nc|sc)\b|\b(nc|sc)$|united states of america - (north|south) carolina",
                (v.get("descriptor") or ""), re.I)]
            if ids and re.search(r"state|region|province|location", param, re.I):
                carolinas.setdefault(param, []).extend(ids)
            if re.search(r"country", param, re.I):
                us = [v["id"] for v in vals if re.fullmatch(r"united states( of america)?|usa?", (v.get("descriptor") or "").strip(), re.I)]
                if us and len(us) < len(vals):
                    usa[param] = us

    scan(first.get("facets"))
    if carolinas:
        k = sorted(carolinas, key=lambda p: ("state" not in p.lower() and "region" not in p.lower(), p))[0]
        carolinas = {k: carolinas[k]}
    seen = set()

    def read(applied, open_postings, tries):
        offset, total = 0, None
        while True:
            d = call("POST", api, tries=tries, headers=headers,
                     json={"appliedFacets": applied, "limit": 20, "offset": offset, "searchText": ""}).json()
            posts = d.get("jobPostings", [])
            for j in posts:
                if not j.get("externalPath") or j["externalPath"] in seen:
                    continue
                seen.add(j["externalPath"])
                loc = j.get("locationsText", "")  # e.g. "Raleigh, NC", "2 Locations" or just a property name
                link = f"https://{u.netloc}/{site}{j['externalPath']}"
                posted = posted_on(j.get("postedOn"))
                m = re.match(r"(?:[A-Z]{2}\s*-\s*)?([^,]+),\s*([A-Z]{2})\b", loc)
                if m:
                    yield job(j["title"], link, m.group(1), m.group(2), posted)
                    continue
                got = us_loc(loc) if not re.match(r"\d+ Locations", loc) else None
                if got:
                    yield job(j["title"], link, got[0], got[1], posted, extra=loc)
                    continue
                if not open_postings or NOT_FOR_BOARD.search(j.get("title") or ""):
                    yield job(j["title"], link, loc, "", posted)
                    continue
                # No "City, ST": open the posting to see every location and the text.
                try:
                    info = call("GET", f"https://{u.netloc}/wday/cxs/{tenant}/{site}{j['externalPath']}",
                                headers=headers).json().get("jobPostingInfo", {})
                    time.sleep(1)
                except Exception:
                    info = {}
                locs = [info.get("location")] + list(info.get("additionalLocations") or [])
                locs = [l for l in locs if l] or [loc]
                text = strip_html(info.get("jobDescription"))
                for l in locs:
                    m = re.match(r"(?:[A-Z]{2}\s*-\s*)?([^,]+),\s*([A-Z]{2})\b", l)
                    got = (m.group(1), m.group(2)) if m else us_loc(l) or (l, "")
                    yield job(j["title"], link, got[0], got[1], posted, extra=text if len(locs) == 1 else "")
            offset += 20
            total = total or d.get("total", 0)  # Workday only reports the total on page 1
            if not posts or offset >= total or offset > 2000:
                break
            time.sleep(3)

    if carolinas and "carolinas" in passes:
        yield from read(carolinas, details, 3)
    if carolinas:  # this board only needs the Triangle
        return
    try:
        yield from read(usa, details and not carolinas, 2)
    except requests.HTTPError as ex:
        if not carolinas:
            raise
        print(f"NOTE  {tenant}: stopped the rest-of-US pass ({ex.response.status_code if ex.response is not None else ex})",
              file=sys.stderr)


def ultipro(url):
    u = urlparse(url)
    m = re.search(r"/([A-Z0-9]+)/JobBoard/([0-9a-f-]+)", u.path, re.I)
    tenant, board = m.group(1), m.group(2)
    base = f"https://{u.netloc}/{tenant}/JobBoard/{board}"
    skip = 0
    while True:
        body = {"opportunitySearch": {"Top": 50, "Skip": skip, "QueryString": "", "OrderBy": [
            {"Value": "postedDateDesc", "PropertyName": "PostedDate", "Ascending": False}], "Filters": []},
            "matchCriteria": {"PreferredJobs": [], "Educations": [], "LicenseAndCertifications": [],
                              "Skills": [], "hasNoLicenses": False, "SkippedSkills": []}}
        r = S.post(f"{base}/JobBoardView/LoadSearchResults", json=body, timeout=TIMEOUT)
        r.raise_for_status()
        d = r.json()
        opps = d.get("opportunities", [])
        for j in opps:
            locs = j.get("Locations") or [{}]
            for loc in locs:
                a = loc.get("Address") or {}
                st = (a.get("State") or {}).get("Code", "")
                extra = " ".join(str(v) for v in [loc.get("LocalizedDescription"), a.get("Line1"), a.get("City"), st, a.get("PostalCode")] if v)
                yield job(j["Title"], f"{base}/OpportunityDetail?opportunityId={j['Id']}",
                          a.get("City") or loc.get("LocalizedDescription"), st, j.get("PostedDate"), extra=extra)
        skip += 50
        if not opps or skip >= d.get("totalCount", 0):
            break


def adp(url):
    q = parse_qs(urlparse(url).query)
    cid, ccid = q["cid"][0], q.get("ccId", [""])[0]
    api = "https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1/job-requisitions"
    skip = 0
    while True:
        r = S.get(api, params={"cid": cid, "ccId": ccid, "lang": "en_US", "locale": "en_US",
                               "$top": 50, "$skip": skip}, timeout=TIMEOUT)
        r.raise_for_status()
        d = r.json()
        reqs = d.get("jobRequisitions", [])
        for j in reqs:
            for loc in j.get("requisitionLocations") or [{}]:
                a = loc.get("address", {}) or {}
                st = (a.get("countrySubdivisionLevel1") or {}).get("codeValue", "")
                name = (loc.get("nameCode") or {}).get("shortName") or ""
                city = a.get("cityName") or name
                extra = " ".join(str(v) for v in [name, a.get("lineOne"), a.get("cityName"), st, a.get("postalCode")] if v)
                link = (f"https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html"
                        f"?cid={cid}&ccId={ccid}&lang=en_US&selectedMenuKey=CareerCenter&jobId={j['itemID']}")
                yield job(j["requisitionTitle"], link, city, st, j.get("postDate"), extra=extra)
        skip += 50
        if len(reqs) < 50:
            break


def ukgready(url):
    u = urlparse(url)
    company = re.search(r"/ta/([^./]+)\.careers", u.path).group(1)
    api = f"https://{u.netloc}/ta/rest/ui/recruitment/companies/%7C{company}/job-requisitions"
    offset = 0
    while True:
        r = S.get(api, params={"offset": offset, "size": 50, "sort": "desc", "lang": "en-US"}, timeout=TIMEOUT)
        r.raise_for_status()
        reqs = r.json().get("job_requisitions", [])
        for j in reqs:
            loc = j.get("location") or {}
            pay = fmt_pay(j.get("base_pay_from"), j.get("base_pay_to"), j.get("base_pay_frequency"))
            extra = " ".join(str(v) for v in [loc.get("name"), loc.get("address_line_1"), loc.get("city"), loc.get("state"), loc.get("zip")] if v)
            yield job(j["job_title"], f"https://{u.netloc}/ta/{company}.careers?ShowJob={j['id']}",
                      loc.get("city") or loc.get("name"), loc.get("state"), None, pay, extra=extra)
        offset += 50
        if len(reqs) < 50:
            break


def paylocity(url):
    r = S.get(url, timeout=TIMEOUT)
    r.raise_for_status()
    m = re.search(r"window\.pageData\s*=\s*(\{.*?\});\s*</script>", r.text, re.S)
    if not m:
        raise ValueError("pageData not found")
    for j in json.loads(m.group(1)).get("Jobs", []):
        loc = j.get("JobLocation") or {}
        extra = " ".join(str(v) for v in [j.get("LocationName"), loc.get("Name"), loc.get("Address"), loc.get("City"),
                                          loc.get("State"), loc.get("Zip")] if v)
        name = loc.get("Name") or j.get("LocationName") or ""
        m = re.match(r"(.+?)[ ,]+([A-Z]{2})$", name.strip())  # "Phoenix AZ"
        yield job(j["JobTitle"], f"https://recruiting.paylocity.com/Recruiting/Jobs/Details/{j['JobId']}",
                  loc.get("City") or (m.group(1) if m else name), loc.get("State") or (m.group(2) if m else ""),
                  j.get("PublishedDate"), extra=extra)


def workable(url):
    account = urlparse(url).path.strip("/").split("/")[0]
    api = f"https://apply.workable.com/api/v3/accounts/{account}/jobs"
    token = None
    while True:
        body = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
        if token:
            body["token"] = token
        r = S.post(api, json=body, timeout=TIMEOUT)
        r.raise_for_status()
        d = r.json()
        for j in d.get("results", []):
            loc = j.get("location") or {}
            yield job(j["title"], f"https://apply.workable.com/{account}/j/{j['shortcode']}/",
                      loc.get("city"), loc.get("region"), j.get("published"))
        token = d.get("nextPage")
        if not token:
            break


def bamboohr(url):
    host = urlparse(url).netloc
    r = S.get(f"https://{host}/careers/list", timeout=TIMEOUT)
    r.raise_for_status()
    for j in r.json().get("result", []):
        loc = j.get("location") or {}
        yield job(j["jobOpeningName"], f"https://{host}/careers/{j['id']}", loc.get("city"), loc.get("state"))


def breezy(url):
    host = urlparse(url).netloc
    r = S.get(f"https://{host}/json", timeout=TIMEOUT)
    r.raise_for_status()
    for j in r.json():
        loc = j.get("location") or {}
        st = (loc.get("state") or {}).get("id", "") if isinstance(loc.get("state"), dict) else loc.get("state")
        yield job(j["name"], j["url"], loc.get("city"), st, j.get("published_date"))


def radancy(url):
    """Radancy/TMP career sites, e.g. jobs.greystar.com. Pulls the United States country facet."""
    u = urlparse(url)
    base = f"https://{u.netloc}"
    page = S.get(f"{base}/search-jobs", headers=HTML, timeout=TIMEOUT).text
    org = re.search(r"/job/[^\"]+?/(\d+)/\d+\"", page).group(1)
    for _ in (1,):  # every job; ones outside the US are dropped when they're placed
        cur, pages = 1, 1
        while cur <= pages and cur <= 80:
            params = {"ActiveFacetID": 0, "CurrentPage": cur, "RecordsPerPage": 100, "Distance": 50,
                      "RadiusUnitType": 0, "Keywords": "", "Location": "", "ShowRadius": "False",
                      "IsPagination": "True" if cur > 1 else "False", "CustomFacetName": "", "FacetTerm": "",
                      "FacetType": 0, "SearchResultsModuleName": "Search Results", "SearchFiltersModuleName": "Search Filters",
                      "SortCriteria": 0, "SortDirection": 0, "SearchType": 5, "OrganizationIds": org}
            html = call("GET", f"{base}/search-jobs/results", params=params,
                        headers={"X-Requested-With": "XMLHttpRequest"}).json().get("results", "")
            m = re.search(r'data-total-pages="(\d+)"', html)
            pages = int(m.group(1)) if m else 1
            for li in re.findall(r"<li[^>]*>\s*<a[^>]+href=\"(/job/[^\"]+)\"(.*?)</a>", html, re.S):
                href, body = li
                title = strip_html((re.search(r'<h2[^>]*>(.*?)</h2>', body, re.S) or [None, ""])[1])
                prop = strip_html((re.search(r'location-name property">(.*?)</span>', body, re.S) or [None, ""])[1]).strip()
                locs = strip_html((re.search(r'location-name">(.*?)</span>', body, re.S) or [None, ""])[1])
                for loc in [l.strip() for l in locs.split("|") if l.strip()]:
                    city, _, st = loc.rpartition(",")
                    raw = f"{prop} - {city}" if prop and city else (city or loc)
                    yield job(title, base + href, raw, st.strip())
            cur += 1
            time.sleep(1)


def icims(url):
    """iCIMS job boards (careers-xxx.icims.com). United States jobs (location filter 12781 = USA)."""
    u = urlparse(url)
    base = f"https://{u.netloc}"
    pr = 0
    while pr < 150:
        r = call("GET", f"{base}/jobs/search", headers=HTML, params={"ss": 1, "searchLocation": "12781--", "pr": pr, "in_iframe": 1})
        rows = re.split(r'<div class="row"', r.text)[1:]
        found = 0
        for row in rows:
            m = re.search(r'<a href="([^"]+/jobs/\d+/[^"]*)"[^>]*>.*?<h3[^>]*>(.*?)</h3>', row, re.S)
            if not m:
                continue
            found += 1
            link = re.sub(r"[?&]in_iframe=1", "", m.group(1).replace("&amp;", "&"))
            title = strip_html(m.group(2)).strip()
            header = strip_html((re.search(r'class="col-xs-6 header left">(.*?)</div>', row, re.S) or [None, ""])[1])
            locs = re.findall(r"[A-Z]{2}-[A-Z]{2}-[^|]+", header)
            field = lambda name: strip_html((re.search(r'(?:%s)(?:</span>)?\s*</dt>\s*<dd[^>]*>(.*?)</dd>' % name, row, re.S)
                                             or [None, ""])[1]).strip()
            prop = field("Property|Property Name|Community|Community Name")
            pay = field("Compensation Range|Pay Range|Salary Range|Pay Rate") or None
            posted = re.search(r'Posted Date</dt>\s*<dd[^>]*><span title="(\d+)/(\d+)/(\d{4})', row)
            posted = f"{posted.group(3)}-{int(posted.group(1)):02d}-{int(posted.group(2)):02d}" if posted else None
            if not locs:  # some boards only fill in a Location field, e.g. "ARS of Myrtle Beach (Florence, SC)"
                where = field("Location|Job Locations?") or header.split(":")[-1]
                got = us_loc(where)
                if got:
                    yield job(title, link, got[0], got[1], posted, pay, extra=where)
                    continue
                locs = [where]
            for loc in [l.strip() for l in locs if l.strip()] or [""]:
                parts = loc.split("-", 2)  # US-NC-Charlotte
                st, city = (parts[1], parts[2]) if len(parts) == 3 else ("", loc)
                yield job(title, link, f"{prop} - {city}" if prop and city else city, st, posted, pay, extra=prop)
        if not found or "Next page of results" not in r.text:
            break
        pr += 1
        time.sleep(1)


def dayforce(url):
    """Dayforce job boards: jobs.dayforcehcm.com/en-US/<client>/<board>."""
    parts = [p for p in urlparse(url).path.split("/") if p]
    if re.fullmatch(r"[a-z]{2}-[A-Z]{2}", parts[0]):
        parts = parts[1:]
    ns, board = parts[0], parts[1]
    base = "https://jobs.dayforcehcm.com"
    S.get(f"{base}/en-US/{ns}/{board}", timeout=TIMEOUT)
    token = S.get(f"{base}/api/auth/csrf", timeout=TIMEOUT).json()["csrfToken"]
    start, total = 0, None
    while total is None or start < total:
        d = call("POST", f"{base}/api/geo/{ns}/jobposting/search",
                 headers={"Content-Type": "application/json", "x-csrf-token": token},
                 json={"clientNamespace": ns, "jobBoardCode": board, "cultureCode": "en-US",
                       "distanceUnit": 0, "paginationStart": start}).json()
        posts = d.get("jobPostings") or []
        total = d.get("maxCount", 0)
        for j in posts:
            link = f"{base}/en-US/{ns}/{board}/jobs/{j['jobPostingId']}"
            for loc in j.get("postingLocations") or [{}]:
                addr = loc.get("formattedAddress") or ""
                prop = addr.split(",")[0] if addr.count(",") >= 3 else ""
                city = loc.get("cityName") or ""
                yield job(j["jobTitle"], link, f"{prop} - {city}" if prop and city else city,
                          loc.get("stateCode"), j.get("postingStartTimestampUTC"), extra=addr)
        if not posts:
            break
        start += len(posts)
        time.sleep(1)


def hirebridge(url):
    """Hirebridge career centers: recruit.hirebridge.com/v3/CareerCenter/v2?cid=1234."""
    cid = parse_qs(urlparse(url).query)["cid"][0]
    r = call("GET", "https://hbapi.hirebridge.com/careercenter/v2/GetJobListings",
             params={"cid": cid, "language": "en", "nodesc": 1, "startrow": 1, "endrow": 5000})
    data = r.json()
    if isinstance(data, str):
        data = json.loads(data)
    for j in data:
        posted = j.get("publicdate") or ""
        m = re.match(r"(\d+)/(\d+)/(\d{4})", posted)
        posted = f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}" if m else None
        loc = j.get("location") or {}
        extra = json.dumps(loc) if isinstance(loc, dict) else str(loc)
        yield job(j.get("jobtitle"), j.get("url"), j.get("jobloccity") or j.get("joblocname"),
                  j.get("joblocstate"), posted, extra=extra)


def jibe(url):
    """iCIMS Jibe career sites (e.g. careers.willowbridgepc.com) with /api/jobs."""
    u = urlparse(url)
    base = f"https://{u.netloc}"
    for _ in (1,):  # every job; ones outside the US are dropped when they're placed
        page = 1
        while page <= 80:
            d = call("GET", f"{base}/api/jobs", params={"page": page, "limit": 100}).json()
            jobs_ = d.get("jobs") or []
            for item in jobs_:
                j = item.get("data") or item
                link = f"{base}/jobs/{j.get('slug') or j.get('req_id')}"
                for loc in [j] + list(j.get("additional_locations") or []):
                    yield job(j.get("title"), link, loc.get("city") or loc.get("location_name"),
                              loc.get("state"), j.get("posted_date"), extra=loc.get("postal_code") or "")
            if len(jobs_) < 100:
                break
            page += 1
            time.sleep(1)


def isolvedhire(url):
    """isolved Hire boards: <company>.isolvedhire.com/jobs/."""
    host = urlparse(url).netloc
    page = call("GET", f"https://{host}/jobs/", headers=HTML).text
    m = re.search(r'domain_id["\s:=]+(\d+)|/core/jobs/(\d+)|domainId=(\d+)', page)
    dom = next(g for g in m.groups() if g)
    d = call("GET", f"https://{host}/core/jobs/{dom}", params={"getParams": json.dumps({"isInternal": 0})}).json()
    for j in (d.get("data") or {}).get("jobs") or []:
        pay = fmt_pay(j.get("minSalary"), j.get("maxSalary"), "hour" if "hour" in (j.get("payTypeFrame") or "") else None)
        prop = j.get("classification") or ""
        city = j.get("city") or ""
        yield job(j.get("title"), j.get("jobUrl"), f"{prop} - {city}" if prop and city else city,
                  j.get("abbreviation"), None, pay, extra=j.get("jobLocation") or "")


def jobvite(url):
    """Jobvite boards: jobs.jobvite.com/<company>/jobs."""
    company = [p for p in urlparse(url).path.split("/") if p][0]
    seen, p = set(), 0
    while p < 30:
        html = call("GET", f"https://jobs.jobvite.com/{company}/jobs", headers=HTML, params={"p": p} if p else None).text
        rows = re.findall(r'<a href="(/%s/job/[^"]+)">(.*?)</a>\s*</td>\s*<td class="jv-job-list-location">(.*?)</td>' % re.escape(company), html, re.S)
        rows += re.findall(r'<a href="(/%s/job/[^"]+)">\s*<div class="jv-featured-job-title">(.*?)</div>\s*'
                           r'<div class="jv-featured-job-location">(.*?)</div>' % re.escape(company), html, re.S)
        new = [r for r in rows if r[0] not in seen]
        for href, title, loc in new:
            seen.add(href)
            loc = strip_html(loc).strip()
            city, _, st = loc.rpartition(",")
            yield job(strip_html(title).strip(), f"https://jobs.jobvite.com{href}", city or loc, st.strip())
        if not new or "jv-pagination-next" not in html:
            break
        p += 1
        time.sleep(1)


def mimg(url):
    """Monarch (MIMG) site, which lists its Jobvite jobs as JSON."""
    host = urlparse(url).netloc
    for j in call("GET", f"https://{host}/api/job/getAllJobs").json():
        yield job(j.get("title"), f"https://{host}/jobs?eid={j.get('eId')}", j.get("locationCity"),
                  j.get("locationState"), None, extra=j.get("locationPostalCode") or "")


def paycor(url):
    """Paycor Recruiting (Newton) boards: recruitingbypaycor.com/career/CareerHome.action?clientId=..."""
    html = call("GET", url.split("&parentUrl")[0], headers=HTML).text
    for href, title, desc in re.findall(
            r'gnewtonCareerGroupJobTitleClass">\s*<a href="([^"]+)"[^>]*>(.*?)</a>\s*</div>\s*'
            r'<div class="gnewtonCareerGroupJobDescriptionClass">(.*?)</div>', html, re.S):
        desc = strip_html(desc).strip()  # "Argento on the Broad, 14 Argento Way, Arden, NC"
        parts = [p.strip() for p in desc.split(",")]
        st = parts[-1] if parts and re.fullmatch(r"[A-Z]{2}", parts[-1]) else ""
        city = parts[-2] if st and len(parts) >= 2 else ""
        prop = parts[0] if len(parts) >= 4 else ""
        yield job(strip_html(title).strip(), href.replace("&amp;", "&"),
                  f"{prop} - {city}" if prop and city else (city or desc), st, extra=desc)


def jazzhr(url):
    """JazzHR boards: <company>.applytojob.com/apply."""
    host = urlparse(url).netloc
    html = call("GET", f"https://{host}/apply", headers=HTML).text
    for href, title, loc in re.findall(
            r"""<h3 class=['"]list-group-item-heading['"]>\s*<a href=['"]([^'"]+)['"]>(.*?)</a>.*?fa-map-marker['"]></i>(.*?)</li>""", html, re.S):
        loc = strip_html(loc).strip()
        city, _, st = loc.rpartition(",")
        yield job(strip_html(title).strip(), href, city or loc, st.strip())


def rippling(url):
    """Rippling ATS boards: ats.rippling.com/<board>/jobs (data is in the page's __NEXT_DATA__)."""
    slug = [p for p in urlparse(url).path.split("/") if p][0]
    page, pages = 0, 1
    while page < pages and page < 30:
        html = call("GET", f"https://ats.rippling.com/{slug}/jobs", headers=HTML, params={"page": page} if page else None).text
        m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
        if not m:
            break
        nd = json.loads(m.group(1))
        data = None
        for q in nd.get("props", {}).get("pageProps", {}).get("dehydratedState", {}).get("queries", []):
            dd = (q.get("state") or {}).get("data")
            if isinstance(dd, dict) and "items" in dd:
                data = dd
                break
        if not data:
            break
        pages = data.get("totalPages") or 1
        for j in data["items"]:
            for loc in j.get("locations") or [{}]:
                yield job(j.get("name"), j.get("url"), loc.get("city") or loc.get("name"), loc.get("stateCode"))
        page += 1


def oasis(url):
    """Oasis Recruit boards: <company>.oasisrecruit.com."""
    host = urlparse(url).netloc
    html = call("GET", f"https://{host}/", headers=HTML).text
    seen = set()
    for href, title, loc in re.findall(
            r'<a class="mobile-apply-link" href="(/job/\d+/[^"]*)">\s*<h2>(.*?)</h2>.*?<div class="job-location">(.*?)</div>', html, re.S):
        if href in seen:
            continue
        seen.add(href)
        loc = strip_html(loc).strip()
        city, _, st = loc.rpartition(",")
        yield job(strip_html(title).strip(), f"https://{host}{href}", city or loc, st.strip())


def duda_gallery(url):
    """Job lists built as a photo gallery on Duda sites (e.g. Capital Square Living)."""
    u = urlparse(url)
    html = call("GET", url, headers=HTML).text
    seen = set()
    for title, loc, href in re.findall(
            r'<h3[^>]*class="caption-title[^"]*"[^>]*>(.*?)</h3>\s*<div[^>]*class="caption-text[^"]*"[^>]*>(.*?)</div>\s*'
            r'<a[^>]*href="([^"]+)"', html, re.S):
        if href in seen:
            continue
        seen.add(href)
        loc = strip_html(loc).strip()  # "Abbington Place - Greensboro, NC 27407"
        m = re.search(r"([^,-]+),\s*([A-Z]{2})\b", loc)
        prop = loc.split(" - ")[0].strip() if " - " in loc else ""
        city, st = (m.group(1).strip(), m.group(2)) if m else (loc, "")
        link = href if href.startswith("http") else f"https://{u.netloc}{href.replace(' ', '%20')}"
        yield job(strip_html(title).strip(), link, f"{prop} - {city}" if prop else city, st, extra=loc)


def oracle(url):
    """Oracle Recruiting Cloud (Candidate Experience) sites, e.g. Camden."""
    u = urlparse(url)
    site = re.search(r"/sites/([^/]+)", u.path).group(1)
    api = f"https://{u.netloc}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    # Global employers: use the United States location filter when there is one.
    nc_filter = ""
    try:
        facets = call("GET", api, params={"onlyData": "true", "expand": "locationsFacet",
                                          "finder": f"findReqs;siteNumber={site},facetsList=LOCATIONS,limit=1,offset=0"}).json()
        for f in (facets.get("items") or [{}])[0].get("locationsFacet") or []:
            if re.fullmatch(r"United States( of America)?", (f.get("Name") or "").strip()):
                nc_filter = f",selectedLocationsFacet={f['Id']}"
    except Exception:
        pass
    offset = 0
    while offset < 6000:
        d = call("GET", api,
                 params={"onlyData": "true", "expand": "requisitionList.secondaryLocations",
                         "finder": f"findReqs;siteNumber={site}{nc_filter},limit=200,offset={offset}"}).json()
        item = (d.get("items") or [{}])[0]
        reqs = item.get("requisitionList") or []
        for r in reqs:
            title = r.get("Title") or ""
            prop = title.split("|", 1)[1].strip() if "|" in title else ""
            link = f"https://{u.netloc}/hcmUI/CandidateExperience/en/sites/{site}/job/{r.get('Id')}"
            locs = [r.get("PrimaryLocation") or ""] + [s.get("Name") or "" for s in r.get("secondaryLocations") or []]
            for loc in [l for l in locs if l]:
                parts = [p.strip() for p in loc.split(",")]  # "Raleigh, NC, United States"
                city, st = (parts[0], parts[1]) if len(parts) >= 2 else (loc, "")
                yield job(title.split("|")[0].strip(), link, f"{prop} - {city}" if prop else city, st,
                          r.get("PostedDate"))
        offset += 200
        if len(reqs) < 200:
            break


def lever(url):
    """Lever boards: jobs.lever.co/<company>."""
    acct = [p for p in urlparse(url).path.split("/") if p][0]
    for j in call("GET", f"https://api.lever.co/v0/postings/{acct}", params={"mode": "json"}).json():
        cats = j.get("categories") or {}
        posted = datetime.fromtimestamp(j["createdAt"] / 1000, timezone.utc).date().isoformat() if j.get("createdAt") else None
        for loc in cats.get("allLocations") or [cats.get("location") or ""]:
            got = us_loc(loc) or (loc, "")
            yield job(j.get("text"), j.get("hostedUrl"), got[0], got[1], posted)


def phenom(url):
    """Phenom career sites (e.g. jobs.republicservices.com/us/en). Reads its search widget, United States only."""
    r = call("GET", url, headers=HTML)
    u = urlparse(r.url)
    base = f"https://{u.netloc}"
    parts = [p for p in u.path.split("/") if p][:2]
    country, lang_ = parts if len(parts) == 2 and len(parts[1]) == 2 else ("us", "en")
    lp = f"/{country}/{lang_}"
    html = r.text
    csrf = (re.search(r'"csrfToken"\s*:\s*"([^"]+)"', html) or [None, ""])[1]
    headers = {"Content-Type": "application/json", "Origin": base, "Referer": r.url}
    if csrf:
        headers["x-csrf-token"] = csrf

    def page(frm, picked):
        body = {"lang": f"{lang_}_{country}", "deviceType": "desktop", "country": country, "pageName": "search-results",
                "ddoKey": "refineSearch", "sortBy": "", "subsearch": "", "from": frm, "jobs": True, "counts": True,
                "all_fields": ["country", "state", "city", "category"], "size": 100, "clearAll": False,
                "jdsource": "facets", "isSliderEnable": False, "pageId": "page20", "siteType": "external",
                "keywords": "", "global": True, "selected_fields": picked, "locationData": {}}
        d = call("POST", f"{base}/widgets", json=body, headers=headers).json().get("refineSearch") or {}
        return (d.get("data") or {}).get("jobs") or [], d.get("totalHits") or 0

    picked = {}
    for name in ("United States of America", "United States", "USA"):
        jobs_, total = page(0, {"country": [name]})
        if jobs_:
            picked = {"country": [name]}
            break
    else:
        jobs_, total = page(0, {})
    frm = 0
    while jobs_ and frm < 6000:
        for j in jobs_:
            jid = j.get("jobId") or j.get("reqId") or j.get("jobSeqNo")
            link = f"{base}{lp}/job/{jid}" if jid else j.get("applyUrl")
            locs = j.get("multi_location") or []
            if len(locs) <= 1:
                yield job(j.get("title"), link, j.get("city") or "", j.get("state") or "", j.get("postedDate"),
                          extra=f"{j.get('location') or ''} {j.get('postalCode') or ''}")
            else:
                for loc in locs:
                    got = us_loc(str(loc)) or (str(loc).split(",")[0], "")
                    yield job(j.get("title"), link, got[0], got[1], j.get("postedDate"))
        frm += len(jobs_)
        if frm >= total:
            break
        time.sleep(1)
        jobs_, total = page(frm, picked)


def paradox(url):
    """Paradox career sites (careers.<company>.com/jobs), which put each page of jobs in window.__PRELOAD_STATE__."""
    u = urlparse(url)
    base = f"https://{u.netloc}"
    seen = set()
    for pg in range(1, 300):
        for attempt in range(3):  # the site sometimes sends an empty page; wait and try again
            html = call("GET", f"{base}/jobs" + (f"/page/{pg}" if pg > 1 else ""), headers=HTML).text
            m = re.search(r"window\.__PRELOAD_STATE__\s*=\s*", html)
            if m:
                break
            time.sleep(10)
        if not m:
            break
        data = (json.JSONDecoder().raw_decode(html, m.end())[0] or {}).get("jobSearch") or {}
        hrefs = dict((ref, href) for href, ref in re.findall(r'href="(/[^"]*/job/([A-Za-z0-9-]+))"', html))
        new = 0
        for j in data.get("jobs") or []:
            ref = j.get("reference") or j.get("uniqueID")
            if ref in seen:
                continue
            seen.add(ref)
            new += 1
            slug = re.sub(r"[^a-z0-9]+", "-", (j.get("title") or "").lower()).strip("-")
            link = base + hrefs.get(ref, f"/{slug}/job/{ref}")
            for loc in j.get("locations") or [{}]:
                if (loc.get("countryAbbr") or "US") != "US":
                    continue
                yield job(j.get("title"), link, loc.get("city") or "", loc.get("stateAbbr") or loc.get("state") or "",
                          (j.get("postedDate") or j.get("datePosted") or "")[:10] or None,
                          extra=f"{loc.get('locationName') or ''} {loc.get('zipCode') or ''}")
        if not new or len(seen) >= (data.get("totalJob") or 0):
            break
        time.sleep(1)


def webflow_jobs(url):
    """Job lists built as a Webflow collection whose links spell out the job, e.g. Public Storage:
    /jobs/customer-service-self-storage-manager-location-aiea-hi-united-states-jobs-category-customer-service-744000166521110"""
    u = urlparse(url)
    base = f"https://{u.netloc}"
    seen, page_url = set(), url
    for _ in range(60):
        html = call("GET", page_url, headers=HTML).text
        new = 0
        for href in dict.fromkeys(re.findall(r'href="(/jobs/[a-z0-9-]+)"', html)):
            if href in seen:
                continue
            seen.add(href)
            m = re.match(r"/jobs/(.+?)-location-(.+)-([a-z]{2})-united-states-jobs-category-.*?-?(\d{6,})$", href)
            if not m:
                continue
            new += 1
            title = " ".join(w.capitalize() for w in m.group(1).split("-"))
            city = " ".join(w.capitalize() for w in m.group(2).split("-"))
            yield job(title, base + href, city, m.group(3).upper())
        nxt = re.search(r'href="(\?[A-Za-z0-9]+_page=\d+)"[^>]*(?:aria-label="Next|class="[^"]*w-pagination-next)', html) \
            or re.search(r'class="[^"]*w-pagination-next[^"]*"[^>]*href="(\?[A-Za-z0-9]+_page=\d+)"', html)
        if not new or not nxt:
            break
        page_url = url.split("?")[0] + nxt.group(1).replace("&amp;", "&")
        time.sleep(1)


# ---------- sites that only show jobs after their page runs JavaScript ----------
# These open the page in a headless browser (Playwright), the same as a person would.

DEBUG = {}


def _browser_page(p):
    b = p.chromium.launch()
    pg = b.new_page(user_agent=S.headers["User-Agent"], viewport={"width": 1280, "height": 900})
    return b, pg


def paycom(url):
    """Paycom career pages (www.paycomonline.net/v4/ats/web.php/portal/<key>/career-page)."""
    from playwright.sync_api import sync_playwright
    cards = {}
    with sync_playwright() as p:
        b, pg = _browser_page(p)
        try:
            pg.goto(url, wait_until="networkidle", timeout=90000)
            pg.wait_for_selector('a[href*="/jobs/"]', timeout=30000)
            n = 1
            while n <= 60:
                for href, text in pg.eval_on_selector_all(
                        'a[href*="/jobs/"]', "els => els.map(a => [a.href, a.innerText])"):
                    cards.setdefault(href, text)
                nxt = pg.get_by_role("button", name=str(n + 1), exact=True)
                if nxt.count() == 0:
                    break
                first = pg.eval_on_selector('a[href*="/jobs/"]', "a => a.href")
                nxt.first.click()
                try:
                    pg.wait_for_function(
                        "f => { const a = document.querySelector('a[href*=\"/jobs/\"]'); return a && a.href !== f; }",
                        arg=first, timeout=20000)
                except Exception:
                    pg.wait_for_timeout(2500)
                n += 1
        finally:
            b.close()
    for href, text in cards.items():
        lines = [l.strip() for l in text.split("\n") if l.strip()]
        if not lines:
            continue
        title = re.sub(r"\s*\(\d+\)\s*$", "", lines[0])
        loc = next((l for l in lines[1:] if re.search(r",\s*[A-Z]{2}\b", l)), "")
        m = re.search(r"^(.*?)\s+-\s+([^,]+),\s*([A-Z]{2})\b", loc)  # "Nova Lake Norman - Mooresville, NC 28117"
        if m:
            yield job(title, href, f"{m.group(1)} - {m.group(2)}", m.group(3), extra=loc)
        else:
            m = re.search(r"([^,]+),\s*([A-Z]{2})\b", loc)
            yield job(title, href, m.group(1) if m else loc, m.group(2) if m else "", extra=loc)


def _job_lists(obj, out):
    """Find lists of job-like dicts anywhere in some JSON."""
    if isinstance(obj, list):
        if obj and all(isinstance(x, dict) for x in obj[:5]):
            out.append(obj)
        for x in obj:
            _job_lists(x, out)
    elif isinstance(obj, dict):
        for v in obj.values():
            _job_lists(v, out)


def _pick(d, *names):
    low = {k.lower(): v for k, v in d.items()}
    for n in names:
        if low.get(n) not in (None, ""):
            return low[n]
    return None


def asset_living(url):
    """Asset Living's careers page, which loads its job list (Paradox links) with JavaScript."""
    from playwright.sync_api import sync_playwright
    bodies = []
    with sync_playwright() as p:
        b, pg = _browser_page(p)

        def grab(r):
            if "asset-jobs-api" in r.url or ("jobs" in r.url and "json" in (r.headers.get("content-type") or "")):
                try:
                    bodies.append(r.json())
                except Exception:
                    pass
        seen_urls = []
        pg.on("response", grab)
        pg.on("request", lambda r: seen_urls.append(r.url) if r.resource_type in ("xhr", "fetch") else None)
        try:
            pg.goto(url, wait_until="domcontentloaded", timeout=90000)
            for _ in range(60):  # its job server can take a minute to wake up
                if bodies:
                    break
                pg.wait_for_timeout(2000)
            pg.wait_for_timeout(2000)
        finally:
            b.close()
        DEBUG["asset_living_requests"] = [u for u in seen_urls if "google" not in u][:15]
    lists = []
    for body in bodies:
        _job_lists(body, lists)
    items = max(lists, key=len) if lists else []
    DEBUG["asset_living_keys"] = sorted(items[0].keys()) if items else [f"{len(bodies)} json responses, no job list"]
    for it in items:
        flat = {}
        for k, v in it.items():
            if isinstance(v, dict):
                for k2, v2 in v.items():
                    flat[f"{k2}"] = v2
            flat[k] = v
        title = _pick(flat, "title", "jobtitle", "job_title", "name", "position", "positiontitle")
        city = _pick(flat, "city", "jobcity", "locationcity", "location_city")
        st = _pick(flat, "state", "statecode", "state_code", "jobstate", "region", "locationstate")
        link = _pick(flat, "url", "applyurl", "apply_url", "joburl", "job_url", "link", "applylink")
        if not link:
            jid = _pick(flat, "job_id", "jobid", "id", "requisitionid")
            link = f"https://olivia.paradox.ai/co/AssetLiving4/Job?job_id={jid}&posting_type=1" if jid else url
        loc = _pick(flat, "location", "locationname", "address", "fulladdress") or ""
        if isinstance(loc, (dict, list)):
            loc = json.dumps(loc)
        if title:
            yield job(str(title), str(link), str(city or loc), str(st or ""),
                      extra=" ".join(str(v) for v in flat.values() if isinstance(v, (str, int)))[:1500])


def bgsf(url):
    """BGSF (property management staffing) job board: jobs.bgsf.com."""
    seen = set()
    for pg in range(1, 15):
        html = call("GET", "https://jobs.bgsf.com/JobSearch", headers=HTML, params={"take": 100, "pg": pg}).text
        cards = re.findall(r'<a href="(/JobBoard/JobDetails/\d+)">(.*?)</a>(.*?)(?=<a href="/JobBoard/JobDetails/|$)', html, re.S)
        new = 0
        for href, title, rest in cards:
            if href in seen:
                continue
            seen.add(href)
            new += 1
            loc = strip_html((re.search(r"Location:</label>(.*?)</div>", rest, re.S) or [None, ""])[1]).strip()
            pay = strip_html((re.search(r"Pay Range:</label>(.*?)</div>", rest, re.S) or [None, ""])[1]).strip() or None
            city, _, st = loc.rpartition(",")
            yield job(strip_html(title).strip(), f"https://jobs.bgsf.com{href}", city or loc, st.strip(), None, pay)
        if not new:
            break
        time.sleep(1)


def smartrecruiters(url):
    """SmartRecruiters boards (careers.smartrecruiters.com/<Company>), through their public job feed."""
    co = [p for p in urlparse(url).path.split("/") if p][0]
    off = 0
    while off < 5000:
        d = call("GET", f"https://api.smartrecruiters.com/v1/companies/{co}/postings",
                 params={"limit": 100, "offset": off, "country": "us"}).json()
        for j in d.get("content") or []:
            loc = j.get("location") or {}
            yield job(j.get("name"), f"https://jobs.smartrecruiters.com/{co}/{j['id']}", loc.get("city"),
                      loc.get("region"), j.get("releasedDate"), extra=loc.get("postalCode") or "")
        off += 100
        if off >= d.get("totalFound", 0):
            break


def teamtailor(url):
    """Teamtailor boards, through their RSS feed (<company>.teamtailor.com/jobs.rss)."""
    import html as _h
    from email.utils import parsedate_to_datetime
    x = call("GET", f"https://{urlparse(url).netloc}/jobs.rss", headers={"Accept": "*/*"}).text
    get = lambda tag, it: _h.unescape((re.search(rf"<{tag}[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{tag}>", it, re.S) or [0, ""])[1]).strip()
    for it in re.findall(r"<item>(.*?)</item>", x, re.S):
        posted = get("pubDate", it)
        posted = parsedate_to_datetime(posted).date().isoformat() if posted else None
        for lo in re.findall(r"<tt:location>(.*?)</tt:location>", it, re.S) or [""]:
            zip_ = get("tt:zip", lo)
            yield job(get("title", it), get("link", it), get("tt:city", lo) or get("tt:name", lo), "",
                      posted, extra=f"{get('tt:address', lo)} {zip_} {get('tt:name', lo)}")


def careerplug(url):
    """CareerPlug boards (<company>.careerplug.com/jobs)."""
    host = urlparse(url).netloc
    seen = set()
    for pg in range(1, 80):
        html = call("GET", f"https://{host}/jobs", headers=HTML, params={"page": pg}).text
        new = 0
        for label, jid in re.findall(r'<a aria-label="([^"]+)" href="/jobs/(\d+)', html):
            m = re.match(r"(.+) in ([^,]+), ([A-Z]{2})$", strip_html(label).strip())
            if jid in seen or not m:
                continue
            seen.add(jid)
            new += 1
            d = re.search(rf'/jobs/{jid}".{{0,900}}?Post Date:</span>\s*(\d\d)-(\d\d)-(\d\d)', html, re.S)
            yield job(m.group(1), f"https://{host}/jobs/{jid}", m.group(2), m.group(3),
                      f"20{d.group(3)}-{d.group(1)}-{d.group(2)}" if d else None)
        if not new:
            break


def successfactors(url):
    """SAP SuccessFactors career sites (e.g. jobs.davey.com): the NC search results."""
    base = f"https://{urlparse(url).netloc}"
    start = 0
    while start < 1000:
        html = call("GET", f"{base}/search/", headers=HTML, params={"q": "", "locationsearch": "North Carolina", "startrow": start}).text
        rows = re.findall(r'<a[^>]+href="(/job/[^"]+)"[^>]*class="jobTitle-link"[^>]*>(.*?)</a>(.*?)(?=class="jobTitle-link"|$)', html, re.S) \
            or re.findall(r'class="jobTitle-link"[^>]*href="(/job/[^"]+)"[^>]*>(.*?)</a>(.*?)(?=class="jobTitle-link"|$)', html, re.S)
        done = set()
        for href, title, rest in rows:
            if href in done:
                continue
            done.add(href)
            loc = strip_html((re.search(r'class="jobLocation"[^>]*>(.*?)</span>', rest, re.S) or [0, ""])[1]).strip()
            got = us_loc(loc)
            yield job(strip_html(title).strip(), base + href, got[0] if got else loc, got[1] if got else "", extra=loc)
        if len(done) < 10:
            break
        start += 25


def haley(url):
    """Haley Marketing staffing boards (jobs.intersolutions.com): links spell out title, city and state."""
    base = f"https://{urlparse(url).netloc}"
    html = call("GET", url, headers=HTML).text
    for href in dict.fromkeys(re.findall(r'href="((?:https?://[^"/]+)?/jb/[^"]+)"', html)):
        m = re.search(r"/jb/(.+?)-Jobs-in-(.+?)-(North-Carolina|[A-Z][a-z]+(?:-[A-Z][a-z]+)?)/(\d+)", href)
        if m:
            yield job(m.group(1).replace("-", " "), href if href.startswith("http") else base + href,
                      m.group(2).replace("-", " "), m.group(3).replace("-", " "))


ADAPTERS = {
    "smartrecruiters": smartrecruiters, "teamtailor": teamtailor, "careerplug": careerplug,
    "successfactors": successfactors, "haley": haley, "applicantpro": isolvedhire,
    "greenhouse": greenhouse, "workday": workday, "ultipro": ultipro, "adp": adp,
    "ukgready": ukgready, "paylocity": paylocity, "workable": workable,
    "bamboohr": bamboohr, "breezy": breezy, "radancy": radancy, "icims": icims,
    "dayforce": dayforce, "hirebridge": hirebridge, "jibe": jibe, "isolvedhire": isolvedhire,
    "jobvite": jobvite, "mimg": mimg, "paycor": paycor, "jazzhr": jazzhr, "rippling": rippling,
    "oasis": oasis, "duda_gallery": duda_gallery, "oracle": oracle, "paycom": paycom,
    "asset_living": asset_living, "bgsf": bgsf, "lever": lever, "phenom": phenom, "paradox": paradox,
    "webflow_jobs": webflow_jobs,
}


# ---------- main ----------

TRIANGLE = {"Wake", "Durham", "Orange", "Chatham", "Johnston", "Franklin", "Granville", "Harnett", "Lee", "Person"}
TRIANGLE_CITIES = {"Mebane", "Rocky Mount", "Wilson"}  # people commute, and TAA has members there
OUT = ROOT / "data" / "jobs.json"
# fields saved for each job
KEEP = ("title", "url", "posted_at", "pay_range", "employer", "side", "city", "county", "property", "first_seen", "last_ok")
LIMIT_SECONDS = 600
DEADLINE = 25 * 60
SKIP = re.compile(r"general (interest|application)|talent (community|network|pool)|future opportunit", re.I)  # not real openings


def fetch(e):
    fn = ADAPTERS.get(e["system"])
    if not fn:
        return e, [], "no reader for this site yet", 0
    t, raw = time.time(), []
    try:
        for item in fn(e["source_url"]):
            raw.append(item)
            if time.time() - t > LIMIT_SECONDS:
                break
        return e, raw, "ok", time.time() - t
    except Exception as ex:  # one broken site shouldn't stop the run
        return e, raw, f"error: {type(ex).__name__}: {ex}"[:200], time.time() - t


def main():
    from concurrent.futures import ThreadPoolExecutor, wait
    from places import norm_state
    prev = json.loads(OUT.read_text()) if OUT.exists() else {}
    prev_jobs = [j for j in prev.get("jobs", []) if j.get("title")]
    old = {j["url"] + "|" + j["title"]: j for j in prev_jobs}
    rows = list(csv.DictReader(EMPLOYERS.open(encoding="utf-8")))
    live = [e for e in rows if e["enabled"] == "yes"]
    only = set(sys.argv[1:])
    placer = Placer(geocode=True)
    workday_ = [e for e in live if e["system"] == "workday"]
    if workday_:  # start at a different company each run, so if Workday slows us down it isn't always the same ones that wait
        k = (datetime.now(timezone.utc).timetuple().tm_yday * 2 + (datetime.now(timezone.utc).hour > 15)) * 7 % len(workday_)
        workday_ = workday_[k:] + workday_[:k]
    groups = [workday_] + [[e] for e in live if e["system"] != "workday"]  # Workday: one board at a time
    # A site that hangs can't hold up the rest: after DEADLINE we go on with whatever has finished.
    by = {}

    def work(g):
        for e in g:
            by[e["employer"]] = fetch(e)
            print(f"read {e['employer']}: {by[e['employer']][2][:80]} ({by[e['employer']][3]:.0f}s)", flush=True)

    pool = ThreadPoolExecutor(10)
    futures = [pool.submit(work, g) for g in groups]
    wait(futures, timeout=DEADLINE)
    by = dict(by)
    for e in live:
        by.setdefault(e["employer"], (e, [], "error: took too long", DEADLINE))
    jobs, report = [], []
    for e in live:
        _, raw, status, secs = by[e["employer"]]
        states = {norm_state(j["_st"]) for j in raw} - {""}
        found, nc, seen = [], 0, set()
        for j in raw:
            j["employer"] = e["employer"]
            if not j["title"] or SKIP.search(j["title"]):
                continue
            m = re.search(r"\(([A-Za-z .'-]+), (?:North Carolina|NC)\)", j["title"])
            if m:  # the title names the real town; the location field is sometimes just the head office
                j["_loc"], j["_st"] = m.group(1), "NC"
            if not placer.place(j, states) or j.get("state") != "NC":
                continue
            nc += 1
            if j.get("county") not in TRIANGLE and j.get("city") not in TRIANGLE_CITIES:
                continue
            k = (j["title"], j.get("city"), j["url"])
            if k in seen:
                continue
            seen.add(k)
            j["side"] = e["side"]
            j["first_seen"] = old.get(j["url"] + "|" + j["title"], {}).get("first_seen", TODAY)
            j["last_ok"] = TODAY
            found.append(j)
        if status != "ok":  # keep what we had last time, so one bad day doesn't empty the board
            have = {(j["url"], j["title"]) for j in found}
            found += [j for j in prev_jobs if j["employer"] == e["employer"] and (j["url"], j["title"]) not in have
                      and (date.today() - date.fromisoformat(j.get("last_ok") or TODAY)).days <= 4]  # then drop them as too old
        jobs += found
        report.append({"employer": e["employer"], "side": e["side"], "system": e["system"], "status": status,
                       "triangle": len(found), "nc": nc, "all_jobs_seen": len(raw), "seconds": round(secs),
                       "sample": [f"{j['title']} | {j.get('city')}" for j in found[:3]] or
                                 [f"{j['title']} | {j.get('city')}, {j.get('state')}" for j in raw[:2]]})
        print(f"{status[:60]:8} {e['employer']}: {len(found)} Triangle / {nc} NC / {len(raw)} seen")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps({
        "generated_at": now, "tracking_since": prev.get("tracking_since") or TODAY,
        "counts": {s: sum(j["side"] == s for j in jobs) for s in ("multifamily", "vendor")},
        "jobs": [{f: j.get(f) for f in KEEP if j.get(f) not in (None, "")} for j in jobs],
        "companies": [{"name": e["employer"], "side": e["side"], "page": e["careers_page"], "live": e["enabled"] == "yes"}
                      for e in rows if e["careers_page"]],
    }, separators=(",", ":")))
    (ROOT / "data" / "report.json").write_text(json.dumps({"generated_at": now, "employers": report,
                                                          "placed_by_guess": placer.checks[:300]}, indent=1))
    placer.save()
    print(f"Wrote {len(jobs)} Triangle jobs from {len({j['employer'] for j in jobs})} companies")


if __name__ == "__main__":
    import os
    main()
    sys.stdout.flush()
    os._exit(0)  # don't wait for a hung site
