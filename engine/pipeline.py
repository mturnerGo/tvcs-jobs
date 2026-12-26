"""
TVCS Scalable Master Pipeline
-----------------------------
Executes all declarative feeds from company_feeds.json, protects against
transient feed outages, strips out-of-area non-local postings, enriches every
job with WhitelistMatcher + SalaryIntelligenceEngine (Employer Posted ->
BLS OEWS 2025 Wildwood–The Villages MSA -> Levels.fyi Central FL), deduplicates,
and syncs to jobs_data.json and tvcs_jobs.db.
"""

import json
import sqlite3
import argparse
import concurrent.futures
import os
import sys

# Ensure root directory is on python path
sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(__file__))))

from engine.drivers import execute_driver
from engine.whitelist_matcher import WhitelistMatcher
from engine.salary_engine import SalaryIntelligenceEngine

NON_LOCAL_BLOCKLIST = [
    'bengaluru', 'bangalore', 'karnataka', 'noida', 'uttar pradesh',
    'davao city', 'philippines', 'india', 'eden prairie, minnesota',
    'morgantown, west virginia', 'woodstock, ga', 'atlanta commercial ga'
]


def is_junk_non_local(job: dict) -> bool:
    blob = f"{job.get('Job_Title', '')} {job.get('Location', '')}".lower()
    return any(term in blob for term in NON_LOCAL_BLOCKLIST)


def run_pipeline(dry_run=False):
    print("=" * 70)
    print("  TVCS UNIFIED JOB INGESTION PIPELINE")
    print(f"  Mode: {'DRY RUN (Validation Only)' if dry_run else 'PRODUCTION SYNC'}")
    print("=" * 70)

    # 1. Load feeds configuration
    with open('engine/company_feeds.json', 'r', encoding='utf-8') as f:
        config = json.load(f)

    feeds = config.get('feeds', [])
    print(f"[*] Loaded {len(feeds)} declarative company feeds from company_feeds.json")

    # 2. Initialize Whitelist Matcher & Salary Intelligence Engine
    matcher = WhitelistMatcher('employers_data.json')
    salary_engine = SalaryIntelligenceEngine()
    print(f"[*] Whitelist Matcher initialized with {len(matcher.exact_map)} certified employers")

    # Load previous jobs_data.json for outage protection + autonomous feed preservation
    previous_jobs = []
    try:
        with open('jobs_data.json', 'r', encoding='utf-8') as f:
            previous_jobs = json.load(f)
    except Exception as e:
        print(f"Note: existing jobs read error: {e}")

    # 3. Execute declarative feeds concurrently
    raw_jobs = []
    feed_counts = {}
    succeeded_companies = set()

    print("\n[*] Ingesting declarative ATS feeds...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        future_to_feed = {executor.submit(execute_driver, f): f for f in feeds}
        for future in concurrent.futures.as_completed(future_to_feed):
            feed = future_to_feed[future]
            feed_id = feed['id']
            company = feed['company']
            try:
                jobs = future.result()
                raw_jobs.extend(jobs)
                feed_counts[company] = len(jobs)
                if len(jobs) > 0:
                    succeeded_companies.add(company)
                    # Also track canonical company name for outage protection
                    succeeded_companies.add(matcher.match(company)['canonical_company'])
                print(f"  [+] {company}: {len(jobs)} jobs")
            except Exception as e:
                print(f"  [!] Failed {company} ({feed_id}): {e}")

    # 4. Outage Protection & Non-Feed Preservation
    # Keep previously verified jobs if a feed returned 0 (transient network outage)
    # or if the company comes from an autonomous discovery crawl — excluding junk non-local jobs.
    preserved_count = 0
    for j in previous_jobs:
        if is_junk_non_local(j):
            continue
        prev_comp = j.get('Company', '')
        if prev_comp not in succeeded_companies:
            # Clear stale hardcoded placeholder salaries so SalaryIntelligenceEngine re-enriches cleanly
            j_copy = j.copy()
            if j_copy.get('Salary_Badge_Type') != 'posted':
                j_copy['Estimated_Salary'] = ''
                j_copy.pop('Salary_Badge_Type', None)
            raw_jobs.append(j_copy)
            preserved_count += 1

    print(f"\n[*] Total raw jobs collected: {len(raw_jobs)} (preserved {preserved_count} from non-feed/outage cache)")

    # 5. Warm BLS OEWS 2025 + Levels.fyi benchmark cache for all collected jobs
    salary_engine.warm_cache_for_jobs(raw_jobs)

    # 6. Enrich with Whitelist Matcher + Salary Intelligence Engine & Deduplicate
    enriched_jobs = []
    seen_links = set()
    seen_keys = set()

    for job in raw_jobs:
        if is_junk_non_local(job):
            continue
        title = job.get('Job_Title', '').strip()
        comp = job.get('Company', '').strip()
        link = job.get('Job_Link', '').strip()
        if not title or not link:
            continue

        loc = (job.get('Location') or '').strip().lower()
        key = f"{title.lower()}___{comp.lower()}___{loc}"
        if link in seen_links or key in seen_keys:
            continue

        seen_links.add(link)
        seen_keys.add(key)

        # Match with whitelist
        match_info = matcher.match(comp)

        record = {
            "Job_Title": title,
            "Company": match_info['canonical_company'],
            "Estimated_Salary": job.get('Estimated_Salary', ''),
            "Location": job.get('Location', 'The Villages, FL'),
            "Plaza_Location": match_info['Plaza_Location'],
            "Phone": match_info['Phone'],
            "Category": match_info['Category'],
            "Priority_Tier": match_info['Priority_Tier'],
            "Priority_Label": match_info['Priority_Label'],
            "Job_Link": link,
            "Description": job.get('Description', f"Active position with {comp}."),
            "Employment_Type": job.get('Employment_Type', 'Full-Time'),
            "TVCS_Qualifying": True
        }

        # Preserve Tier 1 employer-posted salary metadata if already parsed by driver
        for sal_key in (
            'Salary_Min', 'Salary_Max', 'Salary_Median',
            'Salary_Hourly_Min', 'Salary_Hourly_Max',
            'Salary_Source', 'Salary_Badge_Type', 'Salary_Occupation', 'Levels_Fyi_Median'
        ):
            if sal_key in job and job[sal_key] is not None:
                record[sal_key] = job[sal_key]

        # Run Multi-Tier Salary Enrichment
        record = salary_engine.enrich_job(record)
        enriched_jobs.append(record)

    # Sort: Tier 1 first, then Tier 2, 3, 4, then Company name, then Title
    enriched_jobs.sort(key=lambda x: (x['Priority_Tier'], x['Company'], x['Job_Title']))

    # Print summary breakdown
    category_counts = {}
    salary_source_counts = {}
    for j in enriched_jobs:
        c = j['Category']
        category_counts[c] = category_counts.get(c, 0) + 1
        src = j.get('Salary_Source', 'Unknown')
        salary_source_counts[src] = salary_source_counts.get(src, 0) + 1

    print("\n" + "=" * 70)
    print("  HARVEST & ENRICHMENT REPORT")
    print("=" * 70)
    print(f"Total Unique Validated Jobs: {len(enriched_jobs)}")
    for cat in ['CATEGORY I', 'CATEGORY II', 'CATEGORY III', 'CATEGORY IV']:
        print(f"  * {cat}: {category_counts.get(cat, 0)} jobs")
    print(f"Total Companies with Active Jobs: {len(set(j['Company'] for j in enriched_jobs))}")
    print("\nSalary Data Source Breakdown:")
    for src, cnt in sorted(salary_source_counts.items(), key=lambda x: -x[1]):
        print(f"  * {src}: {cnt} jobs")

    if dry_run:
        print("\n[DRY RUN] No files were modified. Run without --dry-run to apply to production.")
        return enriched_jobs

    # 7. Apply to production files
    with open('jobs_data.json', 'w', encoding='utf-8') as f:
        json.dump(enriched_jobs, f, indent=2)
    print("\n[✓] Successfully updated 'jobs_data.json'")

    # Update Active_Jobs_Count in employers_data.json
    try:
        with open('employers_data.json', 'r', encoding='utf-8') as f:
            employers = json.load(f)
        comp_counts = {}
        for j in enriched_jobs:
            comp_counts[j['Company']] = comp_counts.get(j['Company'], 0) + 1
        for emp in employers:
            emp['Active_Jobs_Count'] = comp_counts.get(emp['Company'], 0)
        with open('employers_data.json', 'w', encoding='utf-8') as f:
            json.dump(employers, f, indent=2)
        print("[✓] Synchronized Active_Jobs_Count in 'employers_data.json'")
    except Exception as e:
        print(f"Note: employers_data.json sync skipped: {e}")

    # Sync to SQLite
    conn = sqlite3.connect('tvcs_jobs.db')
    cursor = conn.cursor()
    cursor.execute("DELETE FROM job_postings WHERE source = 'Unified Pipeline'")
    for j in enriched_jobs:
        cursor.execute('''
            INSERT OR REPLACE INTO job_postings 
            (source, category, company, job_title, estimated_salary, location, plaza_location, phone, job_link, full_time, first_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        ''', (
            'Unified Pipeline',
            j['Category'],
            j['Company'],
            j['Job_Title'],
            j['Estimated_Salary'],
            j['Location'],
            j['Plaza_Location'],
            j['Phone'],
            j['Job_Link'],
            1 if j['Employment_Type'] == 'Full-Time' else 0
        ))
    conn.commit()
    conn.close()
    print("[✓] Successfully synchronized 'tvcs_jobs.db'")
    print("=" * 70)

    return enriched_jobs


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="TVCS Scalable Master Pipeline")
    parser.add_argument('--dry-run', action='store_true', help="Validate pipeline without writing to disk")
    args = parser.parse_args()
    run_pipeline(dry_run=args.dry_run)
