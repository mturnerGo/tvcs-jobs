"""
TVCS Scalable Master Pipeline
-----------------------------
Executes all strictly verified TVCS Category I-IV employer ATS feeds from
company_feeds.json (ZERO stale unverified carryover — every listing is live
from official ATS endpoints), enforces strict WhitelistMatcher verification
against the 785 certified TVCS businesses, enriches every job with
SalaryIntelligenceEngine (Employer Posted -> Levels.fyi Company Ladders ->
BLS OEWS 2025 Wildwood–The Villages MSA), deduplicates, and syncs to
jobs_data.json, employers_data.json, and tvcs_jobs.db.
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
    'morgantown, west virginia', 'woodstock, ga', 'atlanta commercial ga',
    'wildwood, mo', 'missouri', 'irving, tx', '/job/irving/'
]


def is_junk_non_local(job: dict) -> bool:
    blob = f"{job.get('Job_Title', '')} {job.get('Location', '')} {job.get('Job_Link', '')}".lower()
    return any(term in blob for term in NON_LOCAL_BLOCKLIST)


def run_pipeline(dry_run=False):
    print("=" * 70)
    print("  TVCS UNIFIED LIVE JOB INGESTION PIPELINE (ZERO STALE CACHE)")
    print(f"  Mode: {'DRY RUN (Validation Only)' if dry_run else 'PRODUCTION SYNC'}")
    print("=" * 70)

    # 1. Load feeds configuration
    with open('engine/company_feeds.json', 'r', encoding='utf-8') as f:
        config = json.load(f)

    feeds = config.get('feeds', [])
    print(f"[*] Loaded {len(feeds)} verified TVCS employer ATS feeds from company_feeds.json")

    # 2. Initialize Strict Whitelist Matcher & Salary Intelligence Engine
    matcher = WhitelistMatcher('employers_data.json')
    salary_engine = SalaryIntelligenceEngine()
    print(f"[*] Strict Whitelist Matcher initialized with {len(matcher.exact_map)} official TVCS employers")

    # 3. Execute live declarative feeds concurrently (zero stale carryover!)
    raw_jobs = []
    print("\n[*] Ingesting LIVE ATS feeds...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        future_to_feed = {executor.submit(execute_driver, f): f for f in feeds}
        for future in concurrent.futures.as_completed(future_to_feed):
            feed = future_to_feed[future]
            feed_id = feed['id']
            company = feed['company']
            try:
                jobs = future.result()
                raw_jobs.extend(jobs)
                print(f"  [+] {company}: {len(jobs)} live jobs")
            except Exception as e:
                print(f"  [!] Failed {company} ({feed_id}): {e}")

    print(f"\n[*] Total live raw jobs collected: {len(raw_jobs)}")

    # 4. Warm BLS OEWS 2025 + Levels.fyi benchmark cache for all collected jobs
    salary_engine.warm_cache_for_jobs(raw_jobs)

    # 5. Strictly verify against official 785 TVCS directory + enrich salaries + deduplicate
    enriched_jobs = []
    seen_links = set()
    seen_keys = set()
    rejected_unverified = 0
    official_counts = {}

    for job in raw_jobs:
        if is_junk_non_local(job):
            continue
        title = job.get('Job_Title', '').strip()
        comp = job.get('Company', '').strip()
        link = job.get('Job_Link', '').strip()
        if not title or not link:
            continue

        # Strict official TVCS employer check
        match_info = matcher.match(comp)
        if not match_info['matched']:
            rejected_unverified += 1
            continue

        loc = (job.get('Location') or '').strip().lower()
        key = f"{title.lower()}___{match_info['canonical_company'].lower()}___{loc}"
        if link in seen_links or key in seen_keys:
            continue

        seen_links.add(link)
        seen_keys.add(key)

        record = {
            "Job_Title": title,
            "Company": match_info['canonical_company'],
            "Official_Company": match_info['official_company'],
            "Estimated_Salary": job.get('Estimated_Salary', ''),
            "Location": job.get('Location', 'The Villages, FL'),
            "Plaza_Location": match_info['Plaza_Location'],
            "Phone": match_info['Phone'],
            "Category": match_info['Category'],
            "Priority_Tier": match_info['Priority_Tier'],
            "Priority_Label": match_info['Priority_Label'],
            "Job_Link": link,
            "Description": job.get('Description', f"Active verified position with {match_info['canonical_company']}."),
            "Employment_Type": job.get('Employment_Type', 'Full-Time'),
            "TVCS_Qualifying": True
        }

        for sal_key in (
            'Salary_Min', 'Salary_Max', 'Salary_Median',
            'Salary_Hourly_Min', 'Salary_Hourly_Max',
            'Salary_Source', 'Salary_Badge_Type', 'Salary_Occupation', 'Levels_Fyi_Median'
        ):
            if sal_key in job and job[sal_key] is not None:
                record[sal_key] = job[sal_key]

        record = salary_engine.enrich_job(record)
        enriched_jobs.append(record)

        off_co = match_info['official_company']
        official_counts[off_co] = official_counts.get(off_co, 0) + 1

    # Sort: Tier 1 first, then Tier 2, 3, 4, then Company name, then Title
    enriched_jobs.sort(key=lambda x: (x['Priority_Tier'], x['Company'], x['Job_Title']))

    # Print summary breakdown
    category_counts = {}
    salary_source_counts = {}
    company_counts = {}
    for j in enriched_jobs:
        c = j['Category']
        category_counts[c] = category_counts.get(c, 0) + 1
        src = j.get('Salary_Source', 'Unknown')
        salary_source_counts[src] = salary_source_counts.get(src, 0) + 1
        company_counts[j['Company']] = company_counts.get(j['Company'], 0) + 1

    print("\n" + "=" * 70)
    print("  LIVE VERIFIED HARVEST & ENRICHMENT REPORT")
    print("=" * 70)
    print(f"Total Unique LIVE Verified Jobs: {len(enriched_jobs)} (rejected {rejected_unverified} unverified)")
    for cat in ['CATEGORY I', 'CATEGORY II', 'CATEGORY III', 'CATEGORY IV']:
        print(f"  * {cat}: {category_counts.get(cat, 0)} jobs")
    print(f"Total Certified Companies with Active Live Jobs: {len(company_counts)}")
    for co, cnt in sorted(company_counts.items(), key=lambda x: -x[1]):
        print(f"    - {co}: {cnt}")
    print("\nSalary Data Source Breakdown:")
    for src, cnt in sorted(salary_source_counts.items(), key=lambda x: -x[1]):
        print(f"  * {src}: {cnt} jobs")

    if dry_run:
        print("\n[DRY RUN] No files were modified. Run without --dry-run to apply to production.")
        return enriched_jobs

    # 6. Write production files
    with open('jobs_data.json', 'w', encoding='utf-8') as f:
        json.dump(enriched_jobs, f, indent=2)
    print("\n[✓] Successfully updated 'jobs_data.json'")

    # Update Active_Jobs_Count in employers_data.json accurately by official company key
    try:
        with open('employers_data.json', 'r', encoding='utf-8') as f:
            employers = json.load(f)
        for emp in employers:
            emp['Active_Jobs_Count'] = official_counts.get(emp['Company'], 0)
        with open('employers_data.json', 'w', encoding='utf-8') as f:
            json.dump(employers, f, indent=2)
        print("[✓] Synchronized exact live Active_Jobs_Count in 'employers_data.json'")
    except Exception as e:
        print(f"Note: employers_data.json sync skipped: {e}")

    # Sync to SQLite (replace entire live set so expired rows are purged!)
    conn = sqlite3.connect('tvcs_jobs.db')
    cursor = conn.cursor()
    cursor.execute("DELETE FROM job_postings")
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
    print("[✓] Successfully synchronized 'tvcs_jobs.db' (purged all stale records)")
    print("=" * 70)

    return enriched_jobs


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="TVCS Scalable Master Pipeline")
    parser.add_argument('--dry-run', action='store_true', help="Validate pipeline without writing to disk")
    args = parser.parse_args()
    run_pipeline(dry_run=args.dry_run)
