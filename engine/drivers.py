"""
Universal ATS Protocol Drivers
------------------------------
Standardized API fetchers for common applicant tracking systems:
- iCIMS / Jibe REST API
- Workday CXS JSON API (with concurrent detail pay extraction)
- ADP Workforce Now Public API (with payGradeRange + detail pay extraction)
- NEOGOV GovernmentJobs API (with posted public salary extraction)
- ClearCompany REST API
- UltiPro / UKG Pro Public Board (with local Villages/CFB branch geofencing)
- Workstream ATS API
- Dayforce HCM Headless Scraper
- Greenhouse Board JSON API (with description pay extraction)
- Paylocity Job Board Parser
- Schema.org Universal JobPosting Driver
- TalentBrew / Radancy Driver (with live detail pay extraction)
"""

import concurrent.futures
import time
import urllib.request
import urllib.parse
import ssl
import json
import re
from bs4 import BeautifulSoup

from engine.salary_engine import parse_posted_salary_from_text, parse_adp_pay_grade

SSL_CTX = ssl._create_unverified_context()
DEFAULT_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'application/json, text/plain, */*'
}


def fetch_json(url, data=None, headers=None, timeout=12):
    hdrs = DEFAULT_HEADERS.copy()
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs)
    with urllib.request.urlopen(req, context=SSL_CTX, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8', errors='ignore'))


def _apply_posted_salary(job_dict, posted_info):
    if posted_info:
        job_dict.update(posted_info)
    return job_dict


# 1. iCIMS / Jibe Driver (e.g. UF Health)
def driver_icims_jibe(feed):
    jobs = []
    base_url = feed['url']
    params = feed.get('params', {'location': 'The Villages', 'limit': 100})
    company = feed['company']

    for page in range(1, 5):
        query_params = params.copy()
        query_params['page'] = page
        qs = urllib.parse.urlencode(query_params)
        full_url = f"{base_url}?{qs}"
        try:
            data = fetch_json(full_url, timeout=12)
            results = data.get('jobs', [])
            if not results:
                break
            for item in results:
                d = item.get('data', {})
                title = d.get('title')
                if not title:
                    continue
                apply_url = d.get('apply_url') or d.get('url') or base_url
                city = d.get('city', 'The Villages')
                state = d.get('state', 'FL')
                loc_str = f"{city}, {state}" if city else "The Villages, FL"
                emp_type = d.get('employment_type', 'Full-Time')

                # Check native salary fields or description
                posted = None
                sal_min = d.get('salary_min_value')
                sal_max = d.get('salary_max_value')
                if sal_min and sal_max:
                    posted = parse_posted_salary_from_text(f"${sal_min} - ${sal_max}")
                if not posted:
                    posted = parse_posted_salary_from_text(d.get('description', ''))

                job = {
                    "Job_Title": title.strip(),
                    "Company": company,
                    "Estimated_Salary": "",
                    "Location": loc_str,
                    "Job_Link": apply_url,
                    "Description": f"Active verified healthcare requisition with {company}.",
                    "Employment_Type": emp_type
                }
                jobs.append(_apply_posted_salary(job, posted))
            total = data.get('totalCount', 0)
            if len(jobs) >= total or len(results) < params.get('limit', 100):
                break
        except Exception as e:
            print(f"[iCIMS] Error fetching page {page} for {company}: {e}")
            break
    return jobs


# 2. Workday CXS Driver (e.g. CenterWell / The Villages Health, FCS, Target, Massey)
def driver_workday_cxs(feed):
    jobs = []
    base_url = feed.get('base_url')
    if not base_url:
        tenant = feed['tenant']
        site = feed['site']
        base_url = f"https://{tenant}.wd1.myworkdayjobs.com/wday/cxs/{tenant}/{site}"

    jobs_url = f"{base_url}/jobs"
    queries = feed.get('search_queries', [feed.get('search_text', 'The Villages')])
    company = feed['company']
    seen_paths = set()
    pending = []

    for q in queries:
        offset = 0
        limit = 20
        while True:
            payload = json.dumps({
                "appliedFacets": {},
                "limit": limit,
                "offset": offset,
                "searchText": q
            }).encode('utf-8')
            try:
                data = fetch_json(jobs_url, data=payload, headers={
                    'Content-Type': 'application/json',
                    'Accept': 'application/json'
                })
                postings = data.get('jobPostings', [])
                if not postings:
                    break
                for p in postings:
                    ext = p.get('externalPath', '')
                    title = p.get('title', '')
                    if not title or not ext or ext in seen_paths:
                        continue
                    seen_paths.add(ext)
                    loc = p.get('locationsText', 'The Villages, FL')
                    loc_lower = loc.lower()
                    if any(bad in loc_lower for bad in ['bangalore', 'bengaluru', 'india', 'philippines', 'davao']):
                        continue
                    filter_kws = feed.get('filter_keywords')
                    if filter_kws and not any(k in loc_lower for k in filter_kws):
                        continue
                    clean_base = re.sub(r'/wday/cxs/[^/]+/', '/en-US/', base_url)
                    job_url = f"{clean_base}{ext}"

                    pending.append((ext, {
                        "Job_Title": title.strip(),
                        "Company": company,
                        "Estimated_Salary": "",
                        "Location": loc,
                        "Job_Link": job_url,
                        "Description": f"Verified position with {company}.",
                        "Employment_Type": "Full-Time"
                    }))
                total = data.get('total', 0)
                offset += limit
                if offset >= total or len(postings) < limit:
                    break
                time.sleep(0.4)
            except Exception as e:
                print(f"[Workday] Error for {company} (query: {q}): {e}")
                break
        time.sleep(0.6)

    # Concurrently fetch Workday job detail JSONs to pull employer-posted salary ranges
    def _enrich_workday_detail(item):
        ext, job = item
        try:
            det = fetch_json(f"{base_url}{ext}", timeout=8)
            info = det.get('jobPostingInfo', {})
            desc = info.get('jobDescription', '')
            posted = parse_posted_salary_from_text(desc)
            if posted:
                job.update(posted)
            # Capture employment type if available
            time_type = info.get('timeType')
            if time_type:
                job['Employment_Type'] = time_type
        except Exception:
            pass
        return job

    if pending:
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            jobs = list(ex.map(_enrich_workday_detail, pending))

    return jobs


# 3. ADP Workforce Now Driver (e.g. TVCS, The Villages, VCCDD, Concierge Homecare)
def driver_adp_wfn(feed):
    jobs = []
    cid = feed['cid']
    company = feed['company']
    api_url = f"https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1/job-requisitions?cid={cid}&timeStamp=1000"

    try:
        data = fetch_json(api_url)
        reqs = data.get('jobRequisitions', [])
        pending = []
        for r in reqs:
            title = r.get('requisitionTitle', '').strip()
            item_id = r.get('itemID', '')
            if not title or not item_id:
                continue
            apply_link = f"https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid={cid}&jobId={item_id}"
            job = {
                "Job_Title": title,
                "Company": company,
                "Estimated_Salary": "",
                "Location": "The Villages, FL",
                "Job_Link": apply_link,
                "Description": f"Active verified opening with {company}.",
                "Employment_Type": "Full-Time"
            }
            posted = parse_adp_pay_grade(r.get('payGradeRange'))
            if posted:
                job.update(posted)
            pending.append((item_id, job))

        # Fetch detail descriptions for any ADP requisitions without payGradeRange
        def _enrich_adp_detail(item):
            item_id, job = item
            if job.get('Salary_Badge_Type') == 'posted':
                return job
            try:
                det_url = f"https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1/job-requisitions/{item_id}?cid={cid}"
                det = fetch_json(det_url, timeout=8)
                posted = parse_adp_pay_grade(det.get('payGradeRange'))
                if not posted:
                    posted = parse_posted_salary_from_text(det.get('requisitionDescription', ''))
                if posted:
                    job.update(posted)
            except Exception:
                pass
            return job

        if pending:
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                jobs = list(ex.map(_enrich_adp_detail, pending))
    except Exception as e:
        print(f"[ADP] Error for {company}: {e}")
    return jobs


# 4. NEOGOV Driver (e.g. City of Wildwood, Lake-Sumter State College, Sumter County)
def driver_neogov(feed):
    jobs = []
    agency_id = feed['agency']
    company = feed['company']
    url = f"https://www.governmentjobs.com/careers/home/index?agency={agency_id}&sort=PositionTitle&isDescendingSort=false"

    gov_headers = DEFAULT_HEADERS.copy()
    gov_headers['X-Requested-With'] = 'XMLHttpRequest'

    try:
        req = urllib.request.Request(url, headers=gov_headers)
        with urllib.request.urlopen(req, context=SSL_CTX, timeout=12) as resp:
            content = resp.read().decode('utf-8', errors='ignore')
            soup = BeautifulSoup(content, 'html.parser')
            rows = soup.select('li.list-item, tr.job-table-row, li.job-details-list-item')
            seen_links = set()

            for r in rows:
                link_el = r.select_one('a.item-details-link, a.job-details-link, a[href*="/jobs/"]')
                if not link_el:
                    continue
                title = link_el.get_text(strip=True)
                href = link_el.get('href', '')
                if not href.startswith('http'):
                    href = f"https://www.governmentjobs.com{href}"
                if href in seen_links or not title:
                    continue
                seen_links.add(href)

                # Extract exact posted government salary from row text
                row_text = " ".join(r.stripped_strings)
                posted = parse_posted_salary_from_text(row_text)

                job = {
                    "Job_Title": title,
                    "Company": company,
                    "Estimated_Salary": "",
                    "Location": "The Villages / Sumter County, FL",
                    "Job_Link": href,
                    "Description": f"Public sector position with {company}.",
                    "Employment_Type": "Full-Time"
                }
                jobs.append(_apply_posted_salary(job, posted))
    except Exception as e:
        print(f"[NEOGOV] Error for {company}: {e}")
    return jobs


# 5. ClearCompany Driver (e.g. FMK Hospitality Group)
def driver_clearcompany_api(feed):
    jobs = []
    api_uuid = feed['api_uuid']
    apply_base = feed.get('apply_base', 'https://fmkhospitalitygroup.clearcompany.com/careers/jobs')
    company = feed['company']
    api_url = f"https://careers-api.clearcompany.com/v1/{api_uuid}?pageIndex=0&pageSize=100"

    try:
        data = fetch_json(api_url)
        results = data.get('results', [])
        for j in results:
            title = j.get('positionTitle')
            jid = j.get('id')
            if not title or not jid:
                continue
            city = j.get('city')
            state = j.get('state') or 'FL'
            loc_str = f"{city}, {state}" if city else "The Villages, FL"
            apply_url = f"{apply_base}/{jid}/apply"
            posted = parse_posted_salary_from_text(j.get('description', '') or '')

            job = {
                "Job_Title": title.strip(),
                "Company": company,
                "Estimated_Salary": "",
                "Location": loc_str,
                "Job_Link": apply_url,
                "Description": f"Active verified opening with {company}. Hospitality & dining partner in The Villages town squares and country clubs.",
                "Employment_Type": "Full-Time"
            }
            jobs.append(_apply_posted_salary(job, posted))
    except Exception as e:
        print(f"[ClearCompany] Error for {company}: {e}")
    return jobs


# 6. UltiPro / UKG Pro Board Driver (e.g. Seacoast National Bank)
SEACOAST_LOCAL_ALLOW = [
    'villages', 'cfb', 'eastport', 'lake sumter', 'spanish springs',
    'spanish plaines', 'magnolia plaza', 'lake deaton', 'pinellas',
    'brownwood', 'lady lake', 'wildwood', 'leesburg', 'fruitland park',
    'oxford', 'sumter', 'flexible location', 'remote'
]
SEACOAST_BLOCK_LOCS = [
    'woodstock', 'atlanta', 'georgia', ', ga', 'brickell', 'boca raton',
    'ft lauderdale', 'fort lauderdale', 'jacksonville', 'st pete', 'st. petersburg',
    'vero beach', 'stuart', 'naples', 'ft. myers', 'okeechobee', 'bradenton',
    'sarasota', 'boynton beach', 'chiefland', 'williston', 'bronson', 'sebring',
    'melbourne', 'brevard', 'tampa', 'belleair', 'broward', 'south florida',
    'sanford', 'winter park', 'mt dora', 'mount dora', 'downtown orlando',
    'gatlin', 'ocala', 'wedgewood'
]


def driver_ultipro_board(feed):
    jobs = []
    tenant = feed['tenant']
    board = feed['board']
    company = feed['company']
    api_url = f"https://recruiting.ultipro.com/{tenant}/JobBoard/{board}/JobBoardView/LoadSearchResults"
    payload = json.dumps({"opportunitySearch": {"Top": 100, "Skip": 0, "QueryWord": "The Villages"}}).encode('utf-8')

    try:
        data = fetch_json(api_url, data=payload, headers={'Content-Type': 'application/json'})
        opps = data.get('opportunities', [])
        for o in opps:
            title = o.get('Title')
            op_id = o.get('Id')
            if not title or not op_id:
                continue
            job_url = f"https://recruiting.ultipro.com/{tenant}/JobBoard/{board}/OpportunityDetail?opportunityId={op_id}"
            loc = ""
            locations = o.get('Locations', [])
            if locations:
                loc = locations[0].get('LocalizedDescription') or locations[0].get('LocalizedName') or ""

            # Filter out non-Villages branches (GA, South FL, Jacksonville, Tampa, etc.)
            combined_loc = f"{title} {loc}".lower()
            if any(b in combined_loc for b in SEACOAST_BLOCK_LOCS) and 'the villages' not in combined_loc:
                continue
            if loc and not any(a in combined_loc for a in SEACOAST_LOCAL_ALLOW):
                continue

            jobs.append({
                "Job_Title": title.strip(),
                "Company": company,
                "Estimated_Salary": "",
                "Location": loc or "The Villages, FL",
                "Job_Link": job_url,
                "Description": f"Verified banking position with {company}.",
                "Employment_Type": "Full-Time"
            })
    except Exception as e:
        print(f"[UltiPro] Error for {company}: {e}")
    return jobs


# 7. Workstream ATS Driver (e.g. 4 Rivers Smokehouse)
def driver_workstream(feed):
    jobs = []
    slug = feed['slug']
    token = feed['token']
    company = feed['company']
    api_url = f"https://www.workstream.us/j/{token}/{slug}/positions?radius=15&lat=28.7632&lng=-81.9152&page=1"

    try:
        req = urllib.request.Request(api_url, headers=DEFAULT_HEADERS)
        with urllib.request.urlopen(req, context=SSL_CTX, timeout=10) as resp:
            html = resp.read().decode('utf-8', errors='ignore')
            soup = BeautifulSoup(html, 'html.parser')
            for a in soup.find_all('a', href=True):
                h = a['href']
                if '/position/' in h:
                    title = a.get_text(strip=True)
                    if title:
                        jobs.append({
                            "Job_Title": title.strip(),
                            "Company": company,
                            "Estimated_Salary": "",
                            "Location": "Middleton / The Villages, FL",
                            "Job_Link": urllib.parse.urljoin("https://www.workstream.us", h),
                            "Description": f"Active restaurant position with {company}.",
                            "Employment_Type": "Full-Time"
                        })
    except Exception as e:
        print(f"[Workstream] Error for {company}: {e}")
    return jobs


# 8. Dayforce HCM Driver via Playwright (e.g. Down To Earth Landscaping)
def driver_dayforce_playwright(feed):
    jobs = []
    portal_url = feed['portal_url']
    company = feed['company']

    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(portal_url, wait_until="networkidle", timeout=15000)
            page.wait_for_timeout(2000)

            seen_links = set()
            for a in page.locator("a[href*='/CANDIDATEPORTAL/jobs/']").all():
                href = a.get_attribute("href")
                text = a.inner_text().strip()
                if text and text != "Read More" and href not in seen_links:
                    seen_links.add(href)
                    jobs.append({
                        "Job_Title": text.strip(),
                        "Company": company,
                        "Estimated_Salary": "",
                        "Location": "The Villages, FL",
                        "Job_Link": urllib.parse.urljoin("https://jobs.dayforcehcm.com", href),
                        "Description": f"Active landscaping & golf operations position with {company}.",
                        "Employment_Type": "Full-Time"
                    })
            browser.close()
    except Exception as e:
        print(f"[Dayforce] Error for {company}: {e}")
    return jobs


# 9. Greenhouse Board JSON API Driver (e.g. Toojay's Gourmet Deli)
def driver_greenhouse(feed):
    jobs = []
    board = feed['board']
    company = feed['company']
    url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true"

    try:
        data = fetch_json(url)
        results = data.get('jobs', [])
        filter_locations = feed.get('filter_locations', ['villages', 'wildwood', 'lady lake', 'sumter', 'lake county'])

        for item in results:
            loc = item.get('location', {}).get('name', '')
            if filter_locations:
                loc_lower = loc.lower()
                if not any(k in loc_lower for k in filter_locations):
                    continue

            title = item.get('title')
            if not title:
                continue

            posted = parse_posted_salary_from_text(item.get('content', '') or '')
            job = {
                "Job_Title": title.strip(),
                "Company": company,
                "Estimated_Salary": "",
                "Location": loc or "The Villages, FL",
                "Job_Link": item.get('absolute_url') or f"https://boards.greenhouse.io/{board}",
                "Description": f"Active position with {company}.",
                "Employment_Type": "Full-Time"
            }
            jobs.append(_apply_posted_salary(job, posted))
    except Exception as e:
        print(f"[Greenhouse] Error for {company}: {e}")
    return jobs


# 10. Paylocity Job Board Driver (e.g. Oak & Stone, Sonny's BBQ)
def driver_paylocity(feed):
    jobs = []
    url = feed['url']
    company = feed['company']
    filter_locations = feed.get('filter_locations', ['villages', 'wildwood', 'lady lake', 'middleton', 'eastport'])

    try:
        req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
        html = urllib.request.urlopen(req, context=SSL_CTX, timeout=12).read().decode('utf-8', errors='ignore')
        m = re.findall(r'window\.[a-zA-Z0-9_]+\s*=\s*(\{.*?\});', html, re.DOTALL)
        for item in m:
            try:
                data = json.loads(item)
                if 'Jobs' in data:
                    for j in data['Jobs']:
                        title = j.get('JobTitle')
                        if not title:
                            continue
                        job_id = j.get('JobId')
                        loc_dict = j.get('JobLocation') or {}
                        city = loc_dict.get('City', '')
                        state = loc_dict.get('State', 'FL')
                        addr = loc_dict.get('Address', '')
                        full_loc = f"{city}, {state}".strip(", ")

                        if filter_locations:
                            search_target = f"{city} {addr} {loc_dict.get('Name', '')}".lower()
                            if not any(k in search_target for k in filter_locations):
                                continue

                        job_url = f"https://recruiting.paylocity.com/recruiting/jobs/Details/{job_id}" if job_id else url
                        jobs.append({
                            "Job_Title": title.strip(),
                            "Company": company,
                            "Estimated_Salary": "",
                            "Location": full_loc or "The Villages, FL",
                            "Job_Link": job_url,
                            "Description": f"Active position with {company}.",
                            "Employment_Type": "Full-Time"
                        })
            except Exception:
                pass
    except Exception as e:
        print(f"[Paylocity] Error for {company}: {e}")
    return jobs


# 11. Schema.org Universal JobPosting Driver
def driver_schema_org(feed):
    jobs = []
    url = feed['url']
    company = feed['company']
    filter_locations = feed.get('filter_locations', ['the villages', 'villages', 'wildwood', 'lady lake', 'sumter'])

    try:
        req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
        html = urllib.request.urlopen(req, context=SSL_CTX, timeout=12).read().decode('utf-8', errors='ignore')
        soup = BeautifulSoup(html, 'html.parser')
        scripts = soup.find_all('script', type='application/ld+json')

        for s in scripts:
            try:
                raw = s.string or s.text
                if not raw or 'JobPosting' not in raw:
                    continue
                data = json.loads(raw.strip())
                items = data if isinstance(data, list) else (data.get('@graph', [data]) if isinstance(data, dict) else [])
                for it in items:
                    if isinstance(it, dict) and it.get('@type') in ['JobPosting', 'http://schema.org/JobPosting']:
                        title = it.get('title') or it.get('name')
                        if not title:
                            continue
                        loc_str = ""
                        loc = it.get('jobLocation')
                        if isinstance(loc, dict):
                            addr = loc.get('address')
                            if isinstance(addr, dict):
                                loc_str = f"{addr.get('addressLocality', '')} {addr.get('addressRegion', '')}".strip()
                            elif isinstance(addr, str):
                                loc_str = addr

                        if filter_locations and loc_str:
                            if not any(k in loc_str.lower() for k in filter_locations):
                                continue

                        job_url = it.get('url') or url
                        if not job_url.startswith('http'):
                            job_url = urllib.parse.urljoin(url, job_url)

                        posted = parse_posted_salary_from_text(it.get('description', '') or '')
                        job = {
                            "Job_Title": title.strip(),
                            "Company": company,
                            "Estimated_Salary": "",
                            "Location": loc_str or "The Villages, FL",
                            "Job_Link": job_url,
                            "Description": (it.get('description') or f"Active position with {company}.")[:300],
                            "Employment_Type": "Full-Time"
                        }
                        jobs.append(_apply_posted_salary(job, posted))
            except Exception:
                pass
    except Exception as e:
        print(f"[Schema.org] Error for {company}: {e}")
    return jobs


# 12. TalentBrew / Radancy Driver (e.g. AT&T, Chili's)
def driver_talentbrew(feed):
    jobs = []
    base_url = feed['base_url']
    company = feed['company']
    locations = feed.get('search_locations', ['Lady Lake, FL'])
    org_id = feed.get('org_id', '117')
    filter_keywords = feed.get('filter_keywords', ['lady lake', 'leesburg', 'villages', 'wildwood', 'sumter'])

    seen_links = set()
    pending = []
    for loc in locations:
        loc_encoded = urllib.parse.quote(loc)
        url = f"{base_url}/search-jobs/{loc_encoded}/{org_id}/1"
        try:
            req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
            with urllib.request.urlopen(req, context=SSL_CTX, timeout=10) as resp:
                html = resp.read().decode('utf-8', errors='ignore')
                soup = BeautifulSoup(html, 'html.parser')
                for a in soup.find_all('a', href=True):
                    h = a['href']
                    if '/job/' in h and h not in seen_links:
                        parent_li = a.find_parent('li')
                        loc_span = parent_li.find('span', class_='job-location') if parent_li else None
                        loc_text = loc_span.get_text(strip=True) if loc_span else ''
                        if filter_keywords and loc_text:
                            if not any(k in loc_text.lower() for k in filter_keywords):
                                continue
                        title = a.get_text(strip=True)
                        if title:
                            seen_links.add(h)
                            full_url = urllib.parse.urljoin(base_url, h)
                            pending.append({
                                "Job_Title": title,
                                "Company": company,
                                "Estimated_Salary": "",
                                "Location": loc_text or "The Villages / Lady Lake, FL",
                                "Job_Link": full_url,
                                "Description": f"Active telecommunications sales position with {company}.",
                                "Employment_Type": "Full-Time"
                            })
        except Exception as e:
            print(f"[TalentBrew] Error for {company}: {e}")

    # Fetch live job detail page to extract AT&T's employer-posted pay range
    def _enrich_tb_detail(job):
        try:
            req = urllib.request.Request(job['Job_Link'], headers=DEFAULT_HEADERS)
            html = urllib.request.urlopen(req, context=SSL_CTX, timeout=10).read().decode('utf-8', errors='ignore')
            posted = parse_posted_salary_from_text(html)
            if posted:
                job.update(posted)
        except Exception:
            pass
        return job

    if pending:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            jobs = list(ex.map(_enrich_tb_detail, pending))

    return jobs


# 13. Levels.fyi Public Job Board Driver (https://mcp.levels.fyi/ search-jobs)
def driver_levels_fyi_jobs(feed):
    jobs = []
    company = feed['company']
    company_slug = feed['company_slug']
    location_slug = feed.get('location_slug', 'wildwood-usa-1')
    filter_locations = [k.lower() for k in feed.get('filter_locations', ['the villages', 'wildwood', 'lady lake', 'sumter', 'colony branch', 'lake sumter'])]

    try:
        payload = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "search-jobs",
                "arguments": {
                    "companySlugs": [company_slug],
                    "locationSlug": location_slug,
                    "limit": 25
                }
            }
        }).encode('utf-8')
        req = urllib.request.Request(
            "https://mcp.levels.fyi/",
            data=payload,
            headers={
                'Content-Type': 'application/json',
                'Accept': 'application/json, text/event-stream',
                'User-Agent': 'tvcs-jobs/2.0'
            }
        )
        with urllib.request.urlopen(req, context=SSL_CTX, timeout=15) as resp:
            raw = resp.read().decode('utf-8', errors='ignore')
            data = None
            for line in raw.splitlines():
                if line.startswith('data: '):
                    parsed = json.loads(line[6:])
                    content = parsed.get('result', {}).get('content', [])
                    if content:
                        data = json.loads(content[0].get('text', '{}'))
                    break
            if not data:
                return jobs

            for item in data.get('jobs', []):
                title = (item.get('title') or '').strip()
                locs = item.get('locations') or []
                loc_str = ", ".join(locs) if locs else "The Villages, FL"
                # Reject non-FL Wildwood (e.g. Wildwood, MO)
                if ', mo' in loc_str.lower() or 'missouri' in loc_str.lower():
                    continue
                check_blob = f"{title} {loc_str}".lower()
                if filter_locations and not any(k in check_blob for k in filter_locations):
                    continue

                apply_url = item.get('applyUrl') or item.get('url')
                if not title or not apply_url:
                    continue

                job = {
                    "Job_Title": title,
                    "Company": company,
                    "Estimated_Salary": "",
                    "Location": loc_str,
                    "Job_Link": apply_url,
                    "Description": f"Verified active opening with {company} sourced via Levels.fyi.",
                    "Employment_Type": "Part-Time" if "part-time" in title.lower() or "part time" in title.lower() else "Full-Time"
                }

                # Capture exact posted pay range from Levels.fyi job posting if present
                comp = item.get('totalCompensationRange') or item.get('baseSalaryRange')
                if isinstance(comp, dict) and comp.get('min') and comp.get('max'):
                    lo, hi = int(round(comp['min'])), int(round(comp['max']))
                    if 18000 <= lo <= hi <= 950000:
                        disp = f"${lo:,} – ${hi:,}/yr" if lo != hi else f"${lo:,}/yr"
                        job.update({
                            "Estimated_Salary": disp,
                            "Salary_Min": lo,
                            "Salary_Max": hi,
                            "Salary_Median": int(round((lo + hi) / 2)),
                            "Salary_Hourly_Min": round(lo / 2080.0, 2),
                            "Salary_Hourly_Max": round(hi / 2080.0, 2),
                            "Salary_Source": "Employer Posted · Levels.fyi",
                            "Salary_Badge_Type": "posted",
                            "Salary_Occupation": "Employer-posted range via Levels.fyi"
                        })
                jobs.append(job)
    except Exception as e:
        print(f"[Levels.fyi Jobs] Error for {company}: {e}")
    return jobs


# 14. DirectEmployers / Jobsyn Solr API Driver (e.g. Jacobs/CH2M., Inc.)
def driver_jobsyn(feed):
    jobs = []
    company = feed['company']
    domain = feed['domain']
    buid = feed['buid']
    location = feed.get('location', 'The Villages, FL')
    radius = feed.get('radius', 15)
    seen_guids = set()

    for page in range(1, 5):
        qs = urllib.parse.urlencode({
            'page': page,
            'num_items': 25,
            'location': location,
            'radius': radius,
            'buids': buid
        })
        api_url = f"https://prod-search-api.jobsyn.org/api/v1/solr/search?{qs}"
        hdrs = {
            'User-Agent': DEFAULT_HEADERS['User-Agent'],
            'Accept': 'application/json',
            'x-origin': domain,
            'Origin': f'https://{domain}',
            'Referer': f'https://{domain}/'
        }
        try:
            data = fetch_json(api_url, headers=hdrs, timeout=12)
            items = data.get('jobs', [])
            if not items:
                break
            for it in items:
                guid = it.get('guid')
                title = (it.get('title_exact') or '').strip()
                slug = it.get('title_slug') or ''
                city = (it.get('city_exact') or 'The Villages').strip()
                state = (it.get('state_short') or 'FL').strip()
                if not guid or not title or not slug or guid in seen_guids:
                    continue
                if state.upper() != 'FL':
                    continue
                seen_guids.add(guid)
                loc_slug = f"{re.sub(r'[^a-z0-9]+', '-', city.lower()).strip('-')}-{state.lower()}"
                job_url = f"https://{domain}/{loc_slug}/{slug}/{guid}/job/"
                desc = it.get('description') or ''
                posted = parse_posted_salary_from_text(desc)

                job = {
                    "Job_Title": title,
                    "Company": company,
                    "Estimated_Salary": "",
                    "Location": f"{city}, {state}",
                    "Job_Link": job_url,
                    "Description": f"Verified active opening with {company} in {city}, {state}.",
                    "Employment_Type": "Part-Time" if "part-time" in title.lower() or "part time" in title.lower() else "Full-Time"
                }
                jobs.append(_apply_posted_salary(job, posted))
            total = data.get('pagination', {}).get('total', 0)
            if len(seen_guids) >= total or len(items) < 10:
                break
        except Exception as e:
            print(f"[Jobsyn] Error for {company} (page {page}): {e}")
            break
    return jobs


PROTOCOL_DISPATCHER = {
    'icims_jibe': driver_icims_jibe,
    'workday_cxs': driver_workday_cxs,
    'adp_wfn': driver_adp_wfn,
    'neogov': driver_neogov,
    'clearcompany_api': driver_clearcompany_api,
    'ultipro_board': driver_ultipro_board,
    'workstream': driver_workstream,
    'dayforce_playwright': driver_dayforce_playwright,
    'greenhouse': driver_greenhouse,
    'paylocity': driver_paylocity,
    'schema_org': driver_schema_org,
    'talentbrew': driver_talentbrew,
    'levels_fyi_jobs': driver_levels_fyi_jobs,
    'jobsyn': driver_jobsyn
}


def execute_driver(feed):
    protocol = feed.get('protocol')
    driver = PROTOCOL_DISPATCHER.get(protocol)
    if not driver:
        print(f"Warning: Unknown protocol '{protocol}' for feed '{feed.get('id')}'")
        return []
    return driver(feed)
