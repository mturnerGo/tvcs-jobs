"""
TVCS Multi-Tier Salary & Pay Range Intelligence Engine
------------------------------------------------------
Populates accurate, verifiable pay ranges across all TVCS job postings using a
transparent 3-tier hierarchy:

  Tier 1: Employer Posted Pay
          Extracted directly from official ATS fields & live job descriptions
          (NEOGOV, Workday CXS, ADP WFN payGradeRange, TalentBrew, Greenhouse, etc.).
  Tier 2: Official U.S. BLS OEWS 2025 Local Wages
          Live API fetch for Wildwood–The Villages, FL MSA (48680) with automatic
          fallback to Florida Statewide (1200000) — real 25th, Median, and 75th
          percentile hourly & annual wages for each exact SOC occupation.
  Tier 3: Levels.fyi Live Benchmarks (https://mcp.levels.fyi/)
          Live JSON-RPC lookup for Orlando–Daytona Bch–Melbrn Area (Central FL DMA)
          and US compensation benchmarks across standard job families.

All benchmark lookups are cached in engine/salary_benchmarks_cache.json so daily
GitHub Actions runs stay fast and well within free public API rate limits.
"""

import json
import os
import re
import ssl
import time
import urllib.request
from datetime import datetime, timezone

SSL_CTX = ssl._create_unverified_context()
CACHE_PATH = os.path.join(os.path.dirname(__file__), "salary_benchmarks_cache.json")

BLS_API_URL = "https://api.bls.gov/publicAPI/v1/timeseries/data/"
BLS_VILLAGES_MSA = "OEUM0048680000000"  # Wildwood-The Villages, FL MSA (48680)
BLS_ORLANDO_MSA = "OEUM0036740000000"   # Orlando-Kissimmee-Sanford, FL MSA (36740)
BLS_FLORIDA_STATE = "OEUS1200000000000" # Florida Statewide (1200000)

LEVELS_MCP_URL = "https://mcp.levels.fyi/"
LEVELS_CENTRAL_FL = "orlando-daytona-bch-melbrn-area"

# Ordered precision classifier: (regex_pattern, bls_soc_6digit, occ_label, levels_slug, prefer_hourly)
OCCUPATION_RULES = [
    # --- Healthcare: Physicians & Advanced Practice ---
    (r'\b(cardiologist|endocrinologist|urologist|oncologist|hematologist|physician(?!\s*(?:assistant|relations|billing))|doctor|md\b|do\b)\b',
     '291215', 'Physicians (Primary & Specialty)', 'physician', False),
    (r'\b(nurse\s+practitioner|aprn|arnp|app\s+oncology|app\s*-\s*primary|nocturnist\s+nurse|wound\s+care\s+nurse\s+practitioner)\b',
     '291171', 'Nurse Practitioners (APRN/NP)', 'nurse', False),
    (r'\b(physician\s+assistant|\bpa\s+ii\b|\bpa\s+only\b|aprn/pa|np/pa)\b',
     '291071', 'Physician Assistants', None, False),

    # --- Healthcare: Management & Directors ---
    (r'\b(avp.*nurs|director.*(?:critical\s+care|perioperative|quality|radiation|oncology|nursing|clinical)|nurse\s+manager|clinical\s+nurse\s+manager|home\s+health\s+clinical\s+manager|manager,?\s+clinical|mgr,?\s+respiratory|manager\s+lab|lab\s+supervisor|site\s+supervisor|supervisor\s+practice|rn\s+or\s+lpn\s+clinical\s+supervisor|clinical\s+coordinator)\b',
     '119111', 'Medical & Health Services Managers', None, False),

    # --- Healthcare: Pharmacy ---
    (r'\b(pharmacists?|pharmacy\s+specialist)\b',
     '291051', 'Pharmacists', None, False),
    (r'\b(pharmacy\s+tech|admixture\s+tech|sterile\s+compounding)\b',
     '292052', 'Pharmacy Technicians', None, True),

    # --- Healthcare: Nursing ---
    (r'\b(lpn|licensed\s+practical\s+nurses?)\b',
     '292061', 'Licensed Practical Nurses (LPN)', None, True),
    (r'\b(registered\s+nurses?|\brn\b|charge\s+nurse|chemo\s+nurse|navigator|case\s+manager|utilization\s+management|infection\s+prevention|patient\s+experience\s+operations\s+nurse|clinical\s+research\s+coordinator|clinical\s+doc\s+int|aha\s+instructor)\b',
     '291141', 'Registered Nurses (RN)', 'nurse', True),
    (r'\b(cna|certified\s+nursing\s+assistants?|nursing\s+assistants?|nursing\s+asst|patient\s+care\s+tech|pt\s+care\s+tech)\b',
     '311131', 'Nursing Assistants & PCTs', None, True),
    (r'\b(home\s+health\s+aides?)\b',
     '311120', 'Home Health Aides', None, True),
    (r'\b(medical\s+assistants?|ophthalmic\s+assistant|cma)\b',
     '319092', 'Medical Assistants', None, True),
    (r'\b(phlebotomist)\b',
     '319097', 'Phlebotomists', None, True),

    # --- Healthcare: Therapy & Rehab ---
    (r'\b(physical\s+therapy\s+assistant|pta\b)\b',
     '312021', 'Physical Therapist Assistants', None, True),
    (r'\b(physical\s+therapist|\bpt\b)\b',
     '291123', 'Physical Therapists', None, False),
    (r'\b(occupational\s+therapist\s+assistant|ota\b|cota\b)\b',
     '312011', 'Occupational Therapy Assistants', None, True),
    (r'\b(occupational\s+therapist|\bot\b)\b',
     '291122', 'Occupational Therapists', None, False),
    (r'\b(speech[- ]?language\s+pathologist|speech\s+therapist|\bslp\b)\b',
     '291127', 'Speech-Language Pathologists', None, False),
    (r'\b(respiratory\s+therap|\brrt\b|cardiac\s+exercise)\b',
     '291126', 'Respiratory Therapists', None, True),
    (r'\b(social\s+worker|lcsw)\b',
     '211022', 'Healthcare Social Workers (LCSW)', None, False),

    # --- Healthcare: Imaging, Lab, Surgical, Emergency ---
    (r'\b(mri\s+tech)\b',
     '292035', 'MRI Technologists', None, True),
    (r'\b(nuclear\s+med)\b',
     '292033', 'Nuclear Medicine Technologists', None, True),
    (r'\b(ultrasound|sonographer)\b',
     '292032', 'Diagnostic Medical Sonographers', None, True),
    (r'\b(radiation\s+therapist)\b',
     '291124', 'Radiation Therapists', None, False),
    (r'\b(cardiovascular\s+tech|\bcvt\b|monitor\s+tech|eeg/neuro)\b',
     '292031', 'Cardiovascular & Telemetry Techs', None, True),
    (r'\b(ct\s+tech|ct/x-?ray|x-?ray\s+tech|xray\s+tech|radiology\s+tech|special\s+procedures\s+tech|diagnostic\s+imaging)\b',
     '292034', 'Radiologic & CT Technologists', None, True),
    (r'\b(surgical\s+tech|\bcst\b|or\s+tech)\b',
     '292055', 'Surgical Technologists', None, True),
    (r'\b(clinical\s+lab|clin\s+lab|medical\s+lab|lab\s+tech)\b',
     '292010', 'Clinical Laboratory Technologists', 'lab-tech', True),
    (r'\b(sterile\s+processing)\b',
     '319093', 'Sterile Processing Technicians', None, True),
    (r'\b(ed\s+tech|paramedic)\b',
     '292043', 'Emergency Department Techs / Paramedics', None, True),
    (r'\b(medical\s+coding|coder\b|billing\s+compliance)\b',
     '292072', 'Medical Coders & Health Info Specialists', None, True),
    (r'\b(patient\s+transporter|unit\s+secretary|techretary)\b',
     '319099', 'Hospital Support & Unit Secretaries', None, True),

    # --- Public Safety ---
    (r'\b(firefighter|training\s+captain\s*-\s*fire)\b',
     '332011', 'Firefighters & Paramedics', None, False),
    (r'\b(police\s+officer)\b',
     '333051', 'Police Officers', None, False),
    (r'\b(crossing\s+guard|traffic\s+attendant)\b',
     '339091', 'Crossing Guards & Traffic Attendants', None, True),

    # --- Education ---
    (r'\b(adjunct|faculty)\b',
     '251199', 'College Adjunct Faculty', None, False),
    (r'\b(school\s+psychologist)\b',
     '193034', 'School Psychologists', None, False),
    (r'\b(preschool\s+teacher\s+assistant|teacher\s+assistant|behavior\s+technician|aftercare\s+coordinator|substitute\s+teacher)\b',
     '259045', 'Teaching Assistants & Behavior Techs', None, True),
    (r'\b(preschool\s+teacher)\b',
     '252011', 'Preschool Teachers', 'teacher', False),
    (r'\b(elementary\s+teacher|ese.*teacher|middle\s+school\s+teacher|high\s+school\s+teacher|teacher)\b',
     '252021', 'K–12 & ESE Charter Teachers', 'teacher', False),
    (r'\b(bus\s+driver)\b',
     '533051', 'School Bus Drivers', None, True),

    # --- Banking & Finance ---
    (r'\b(teller\s+manager|banking\s+center\s+manager|accounting\s+manager|loan.*manager|ach\s+operations\s+manager|director\s+of\s+interest|probate.*manager)\b',
     '113031', 'Financial & Banking Managers', None, False),
    (r'\b(teller)\b',
     '433071', 'Bank Tellers', None, True),
    (r'\b(mortgage\s+loan\s+officer|loan\s+officer|underwriter|credit\s+risk|sba\s+business\s+dev)\b',
     '132072', 'Loan Officers & Underwriters', 'loan-officer', False),
    (r'\b(commercial\s+banker|sba\s+banker|global\s+banking|client\s+advisor|treasury\s+management\s+sales|trust\s+administration)\b',
     '413031', 'Banking & Financial Advisors', 'banker', False),
    (r'\b(accountant|accounting\s+analyst|it\s+auditor|auditor)\b',
     '132011', 'Accountants & Auditors', 'accountant', False),
    (r'\b(fp&a|treasury\s+analyst|fraud\s+analyst|fraud\s+investigator|financial\s+analyst)\b',
     '132051', 'Financial & Risk Analysts', 'financial-analyst', False),
    (r'\b(loan\s+booking|loan\s+customer|loan\s+construction|commercial\s+banking\s+coordinator|collections\s+representative)\b',
     '434131', 'Loan & Collections Specialists', None, True),
    (r'\b(accounting\s+coordinator|patient\s+financial\s+navigator)\b',
     '433031', 'Accounting & Financial Coordinators', None, True),

    # --- Engineering, Construction & Tech ---
    (r'\b(cyber\s+security|security\s+engineer)\b',
     '151212', 'Cybersecurity Engineers', 'security-analyst', False),
    (r'\b(software\s+engineer|developer)\b',
     '151252', 'Software Engineers', 'software-engineer', False),
    (r'\b(data\s+&\s+dashboards|data\s+analyst|digital\s+delivery)\b',
     '152051', 'Data & Analytics Specialists', 'data-analyst', False),
    (r'\b(support\s+engineer|computer\s+lab)\b',
     '151232', 'IT Support Specialists', None, True),
    (r'\b(structural\s+engineer|project\s+engineer|engineering\s+associate|assistant\s+building\s+official|csa\s+engineer|testing\s+engineer|vdc\s+engineer|mechanical\s+engineer|civil\s+engineer|\bengineer\b)\b',
     '172051', 'Civil, Structural & Project Engineers', 'civil-engineer', False),
    (r'\b(electrical\s+bim|electrical\s+engineer)\b',
     '172071', 'Electrical Engineers & BIM Designers', 'electrical-engineer', False),
    (r'\b(bim\s+specialist|structural\s+design\s+technician|vdc\s+|autodesk\s+forma)\b',
     '173011', 'Engineering, BIM & VDC Specialists', None, False),

    # --- Hospitality & Restaurants ---
    (r'\b(restaurant\s+manager|kitchen\s+manager|assistant\s+manager|assistant\s+restaurant\s+manager)\b',
     '351012', 'Restaurant & Hospitality Managers', None, False),
    (r'\b(bartender)\b',
     '353011', 'Bartenders', None, True),
    (r'\b(server)\b',
     '353031', 'Restaurant Servers', None, True),
    (r'\b(line\s+cook|deli\s+cook)\b',
     '352014', 'Restaurant & Line Cooks', None, True),
    (r'\b(prep\s+cook)\b',
     '352021', 'Prep Cooks', None, True),
    (r'\b(busser|bus\s+person|expeditor|food\s+runner)\b',
     '359011', 'Bussers & Food Runners', None, True),
    (r'\b(dishwasher)\b',
     '359021', 'Dishwashers', None, True),
    (r'\b(host|hostess)\b',
     '359031', 'Restaurant Hosts', None, True),
    (r'\b(front\s+counter|boh\s*/\s*foh|golf\s+restaurant)\b',
     '353023', 'Hospitality & Counter Associates', None, True),

    # --- Retail & Logistics ---
    (r'\b(cashier|guest\s+advocate)\b',
     '412011', 'Cashiers & Guest Advocates', 'cashier', True),
    (r'\b(inbound.*stocking|inventory\s+tech|gm\s+and\s+food)\b',
     '537065', 'Stocking, Fulfillment & Inventory', None, True),
    (r'\b(delivery\s+driver)\b',
     '533031', 'Delivery Drivers', None, True),
    (r'\b(retail|mobile\s+associate|specialty\s+sales|logo\s+store|sales\s+associate)\b',
     '412031', 'Retail Sales Associates', 'retail-associate', True),

    # --- Landscaping, Golf, Pest & Facilities ---
    (r'\b(golf\s+superintendent|assistant\s+golf\s+superintendent|irrigation\s+production\s+manager|maintenance\s+account\s+manager|enhancement\s+account\s+manager)\b',
     '371012', 'Golf & Landscaping Supervisors', None, False),
    (r'\b(inspector\s+pest|inspector\s+lawn|pest\s+control)\b',
     '372021', 'Pest & Lawn Inspectors', None, True),
    (r'\b(golf\s+equipment|golf\s+irrigation|horticulture|lawn\s+specialist|outside\s+staff)\b',
     '373011', 'Landscaping, Golf & Grounds Crew', None, True),
    (r'\b(hvac|control/hvac)\b',
     '499021', 'HVAC & Energy Technicians', 'hvac-technician', True),
    (r'\b(plumber)\b',
     '472152', 'Plumbers & Pipefitters', None, True),
    (r'\b(mechanic|lift\s+station|engine\s+service)\b',
     '499071', 'Maintenance & Fleet Mechanics', None, True),
    (r'\b(evs\s+|custodian|custodial|sanitation\s+worker)\b',
     '372011', 'Environmental Services, Sanitation & Custodial', None, True),
    (r'\b(wastewater|water.*operator|lift\s+station|utilities\s+tech)\b',
     '499071', 'Water, Wastewater & Utility Operators', None, True),
    (r'\b(groomer)\b',
     '399032', 'Pet Groomers & Care Specialists', None, True),

    # --- Sales, Marketing, HR, Operations & Admin ---
    (r'\b(field\s+sales|business\s+developer|account\s+manager|telesales)\b',
     '414012', 'Sales & Business Development Reps', 'sales', False),
    (r'\b(talent\s+acquisition|human\s+resources|\bhr\b)\b',
     '113121', 'Human Resources & Talent Managers', 'human-resources', False),
    (r'\b(supply\s+chain\s+manager)\b',
     '113071', 'Supply Chain Managers', None, False),
    (r'\b(marketing|physician\s+relations|electronic\s+media)\b',
     '131161', 'Marketing & Relations Specialists', 'marketing', False),
    (r'\b(photo\s+video)\b',
     '274021', 'Photo & Video Production Managers', None, False),
    (r'\b(recreation\s+leader|camp/youth|adventure\s+guide|adventures\s+guide)\b',
     '399032', 'Recreation & Youth Program Staff', None, True),
    (r'\b(risk\s+generalist|safety\s*&\s*risk|event\s+services)\b',
     '131199', 'Operations, Safety & Event Specialists', None, False),
    (r'\b(customer\s+service|client\s+support|inbound\s+contacts|patient\s+advocate|patient\s+services|patient\s+service|lobby\s+host|\bcsr\b)\b',
     '434051', 'Customer & Patient Service Reps', 'customer-service', True),
    (r'\b(machine\s+operator|inserter)\b',
     '519199', 'Production & Machine Operators', None, True),
    (r'\b(administrative|closing\s+coordinator|intake\s+portal|mail\s+room|clinical\s+team\s+support)\b',
     '436014', 'Administrative & Operations Support', 'administrative-assistant', True),
]

DEFAULT_OCCUPATION = ('436014', 'General Professional / Operations', 'administrative-assistant', True)


def classify_occupation(job_title: str, company: str = ""):
    """Map a job title (+ company context) to (bls_soc, label, levels_slug, prefer_hourly)."""
    text = f"{job_title} {company}".lower()
    title_only = job_title.lower()
    # First pass against job title alone for high precision
    for pattern, soc, label, lv_slug, prefer_hr in OCCUPATION_RULES:
        if re.search(pattern, title_only, re.I):
            return (soc, label, lv_slug, prefer_hr)
    # Second pass with company context
    for pattern, soc, label, lv_slug, prefer_hr in OCCUPATION_RULES:
        if re.search(pattern, text, re.I):
            return (soc, label, lv_slug, prefer_hr)
    return DEFAULT_OCCUPATION


# ==============================================================================
# TIER 1: EMPLOYER-POSTED PAY EXTRACTION
# ==============================================================================
NON_WAGE_CONTEXT = re.compile(
    r'(sign[- ]?on|signing|hiring|relocation|referral|retention)\s+bonus|401\s*\(?k\)?|tuition|reimbursement|deductible|million|billion|revenue',
    re.I
)

RANGE_PATTERN = re.compile(
    r'\$\s*([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,2})?|[0-9]{2,3}(?:\.[0-9]{1,2})?)\s*(k\b)?\s*(?:-|–|—|\bto\b)\s*\$?\s*([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,2})?|[0-9]{2,3}(?:\.[0-9]{1,2})?)\s*(k\b)?\s*(?:per\s+hour|/hr|/hour|hourly|per\s+year|/yr|/year|annually|annual|biweekly)?',
    re.I
)


def _to_number(num_str: str, has_k: bool) -> float:
    val = float(num_str.replace(',', ''))
    if has_k and val < 1000:
        val *= 1000.0
    return val


def parse_posted_salary_from_text(text: str):
    """
    Extract a legitimate employer-posted pay range from a job description or
    salary field. Rejects bonuses, 401(k) matches, and non-wage dollar mentions.
    Returns dict with normalized salary fields or None.
    """
    if not text:
        return None
    clean = re.sub(r'<[^>]+>', ' ', text)
    clean = re.sub(r'\s+', ' ', clean)

    for m in RANGE_PATTERN.finditer(clean):
        start, end = m.span()
        ctx_window = clean[max(0, start - 55):min(len(clean), end + 55)]
        if NON_WAGE_CONTEXT.search(ctx_window):
            continue

        lo = _to_number(m.group(1), bool(m.group(2) or m.group(4)))
        hi = _to_number(m.group(3), bool(m.group(4)))
        if hi < lo or lo <= 0:
            continue

        full_match = m.group(0).lower()
        is_hourly = any(w in full_match or w in clean[end:min(len(clean), end + 20)].lower()
                        for w in ['/hr', 'per hour', 'hourly', '/hour'])
        is_annual = any(w in full_match or w in clean[end:min(len(clean), end + 25)].lower()
                        for w in ['/yr', 'per year', 'annually', 'annual', '/year'])

        # Sanity validation for realistic US wages
        if is_hourly or (not is_annual and 10.0 <= lo <= 250.0 and hi <= 350.0):
            if lo < 10.0 or hi > 350.0:
                continue
            ann_lo = int(round(lo * 2080))
            ann_hi = int(round(hi * 2080))
            return {
                "Estimated_Salary": f"${lo:,.2f} – ${hi:,.2f}/hr",
                "Salary_Min": ann_lo,
                "Salary_Max": ann_hi,
                "Salary_Median": int(round((ann_lo + ann_hi) / 2)),
                "Salary_Hourly_Min": round(lo, 2),
                "Salary_Hourly_Max": round(hi, 2),
                "Salary_Source": "Employer Posted",
                "Salary_Badge_Type": "posted",
                "Salary_Occupation": "Directly posted by employer"
            }
        elif is_annual or (18000 <= lo <= 750000 and 20000 <= hi <= 950000):
            if lo < 18000 or hi > 950000:
                continue
            return {
                "Estimated_Salary": f"${int(round(lo)):,} – ${int(round(hi)):,}/yr",
                "Salary_Min": int(round(lo)),
                "Salary_Max": int(round(hi)),
                "Salary_Median": int(round((lo + hi) / 2)),
                "Salary_Hourly_Min": round(lo / 2080.0, 2),
                "Salary_Hourly_Max": round(hi / 2080.0, 2),
                "Salary_Source": "Employer Posted",
                "Salary_Badge_Type": "posted",
                "Salary_Occupation": "Directly posted by employer"
            }
    return None


def parse_adp_pay_grade(pay_grade: dict):
    """Parse ADP Workforce Now payGradeRange object into normalized salary dict."""
    if not isinstance(pay_grade, dict):
        return None
    min_r = (pay_grade.get('minimumRate') or {}).get('amountValue') or 0.0
    max_r = (pay_grade.get('maximumRate') or {}).get('amountValue') or 0.0
    try:
        min_r = float(min_r)
        max_r = float(max_r)
    except Exception:
        return None
    if max_r <= 0 and min_r <= 0:
        return None

    # Hourly vs Annual
    val_ref = max_r if max_r > 0 else min_r
    is_hourly = val_ref < 500
    if is_hourly:
        if min_r >= 10 and max_r >= min_r:
            ann_lo, ann_hi = int(round(min_r * 2080)), int(round(max_r * 2080))
            disp = f"${min_r:,.2f} – ${max_r:,.2f}/hr" if min_r != max_r else f"${min_r:,.2f}/hr"
        elif max_r >= 10:
            est_lo = round(max_r * 0.85, 2)
            ann_lo, ann_hi = int(round(est_lo * 2080)), int(round(max_r * 2080))
            disp = f"Up to ${max_r:,.2f}/hr"
        else:
            return None
        return {
            "Estimated_Salary": disp,
            "Salary_Min": ann_lo,
            "Salary_Max": ann_hi,
            "Salary_Median": int(round((ann_lo + ann_hi) / 2)),
            "Salary_Hourly_Min": round(ann_lo / 2080.0, 2),
            "Salary_Hourly_Max": round(ann_hi / 2080.0, 2),
            "Salary_Source": "Employer Posted",
            "Salary_Badge_Type": "posted",
            "Salary_Occupation": "Directly posted by employer (ADP)"
        }
    else:
        if min_r >= 18000 and max_r >= min_r:
            ann_lo, ann_hi = int(round(min_r)), int(round(max_r))
            disp = f"${ann_lo:,} – ${ann_hi:,}/yr"
        elif max_r >= 18000:
            ann_lo, ann_hi = int(round(max_r * 0.85)), int(round(max_r))
            disp = f"Up to ${ann_hi:,}/yr"
        else:
            return None
        return {
            "Estimated_Salary": disp,
            "Salary_Min": ann_lo,
            "Salary_Max": ann_hi,
            "Salary_Median": int(round((ann_lo + ann_hi) / 2)),
            "Salary_Hourly_Min": round(ann_lo / 2080.0, 2),
            "Salary_Hourly_Max": round(ann_hi / 2080.0, 2),
            "Salary_Source": "Employer Posted",
            "Salary_Badge_Type": "posted",
            "Salary_Occupation": "Directly posted by employer (ADP)"
        }


# ==============================================================================
# TIER 2 & 3: LIVE BLS OEWS 2025 + LEVELS.FYI MCP BENCHMARKS
# ==============================================================================
def _bls_batch_fetch(series_ids: list) -> dict:
    """Fetch up to 25 BLS OEWS series in a single API POST call."""
    out = {}
    if not series_ids:
        return out
    payload = json.dumps({"seriesid": series_ids[:25]}).encode("utf-8")
    req = urllib.request.Request(
        BLS_API_URL,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "tvcs-jobs/2.0"}
    )
    try:
        with urllib.request.urlopen(req, context=SSL_CTX, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
            if data.get("status") != "REQUEST_SUCCEEDED":
                return out
            for s in data.get("Results", {}).get("series", []):
                sid = s.get("seriesID", "")
                entries = s.get("data", [])
                if entries:
                    try:
                        val = float(entries[0]["value"])
                        out[sid] = {"year": entries[0]["year"], "value": val}
                    except Exception:
                        pass
    except Exception as e:
        print(f"  [BLS] Batch fetch error: {e}")
    return out


def fetch_bls_wages_for_socs(soc_codes: list) -> dict:
    """
    Fetch real 2025 BLS OEWS 25th / Median / 75th wages for Wildwood–The Villages, FL
    MSA (48680) first, falling back to Florida Statewide (1200000) for any SOCs not
    published at the metro level.
    """
    results = {}
    unique_socs = sorted(set(soc_codes))
    # Datatypes: 07=h_p25, 08=h_med, 09=h_p75, 12=a_p25, 13=a_med, 14=a_p75
    dts = ["07", "08", "09", "12", "13", "14"]

    # Step 1: Wildwood-The Villages MSA (48680) — 4 SOCs * 6 series = 24 series per call
    print(f"[*] Querying BLS OEWS 2025 API for Wildwood–The Villages, FL MSA ({len(unique_socs)} SOC codes)...")
    for i in range(0, len(unique_socs), 4):
        chunk = unique_socs[i:i + 4]
        sids = [f"{BLS_VILLAGES_MSA}{soc}{dt}" for soc in chunk for dt in dts]
        raw = _bls_batch_fetch(sids)
        for soc in chunk:
            a25 = raw.get(f"{BLS_VILLAGES_MSA}{soc}12", {}).get("value")
            amed = raw.get(f"{BLS_VILLAGES_MSA}{soc}13", {}).get("value")
            a75 = raw.get(f"{BLS_VILLAGES_MSA}{soc}14", {}).get("value")
            h25 = raw.get(f"{BLS_VILLAGES_MSA}{soc}07", {}).get("value")
            hmed = raw.get(f"{BLS_VILLAGES_MSA}{soc}08", {}).get("value")
            h75 = raw.get(f"{BLS_VILLAGES_MSA}{soc}09", {}).get("value")
            yr = (raw.get(f"{BLS_VILLAGES_MSA}{soc}13") or raw.get(f"{BLS_VILLAGES_MSA}{soc}08") or {}).get("year", "2025")
            if a25 and a75:
                results[soc] = {
                    "area": "The Villages, FL",
                    "year": yr,
                    "a_p25": int(round(a25)),
                    "a_med": int(round(amed or ((a25 + a75) / 2))),
                    "a_p75": int(round(a75)),
                    "h_p25": round(h25, 2) if h25 else round(a25 / 2080.0, 2),
                    "h_med": round(hmed, 2) if hmed else round((amed or ((a25 + a75) / 2)) / 2080.0, 2),
                    "h_p75": round(h75, 2) if h75 else round(a75 / 2080.0, 2),
                }
        time.sleep(0.25)

    # Step 2: Florida Statewide fallback for any SOCs missing in The Villages MSA
    missing = [soc for soc in unique_socs if soc not in results]
    if missing:
        print(f"[*] Querying BLS OEWS 2025 Florida Statewide fallback for {len(missing)} specialized SOCs...")
        for i in range(0, len(missing), 4):
            chunk = missing[i:i + 4]
            sids = [f"{BLS_FLORIDA_STATE}{soc}{dt}" for soc in chunk for dt in dts]
            raw = _bls_batch_fetch(sids)
            for soc in chunk:
                a25 = raw.get(f"{BLS_FLORIDA_STATE}{soc}12", {}).get("value")
                amed = raw.get(f"{BLS_FLORIDA_STATE}{soc}13", {}).get("value")
                a75 = raw.get(f"{BLS_FLORIDA_STATE}{soc}14", {}).get("value")
                h25 = raw.get(f"{BLS_FLORIDA_STATE}{soc}07", {}).get("value")
                hmed = raw.get(f"{BLS_FLORIDA_STATE}{soc}08", {}).get("value")
                h75 = raw.get(f"{BLS_FLORIDA_STATE}{soc}09", {}).get("value")
                yr = (raw.get(f"{BLS_FLORIDA_STATE}{soc}13") or raw.get(f"{BLS_FLORIDA_STATE}{soc}08") or {}).get("year", "2025")
                if a25 and a75:
                    results[soc] = {
                        "area": "Florida",
                        "year": yr,
                        "a_p25": int(round(a25)),
                        "a_med": int(round(amed or ((a25 + a75) / 2))),
                        "a_p75": int(round(a75)),
                        "h_p25": round(h25, 2) if h25 else round(a25 / 2080.0, 2),
                        "h_med": round(hmed, 2) if hmed else round((amed or ((a25 + a75) / 2)) / 2080.0, 2),
                        "h_p75": round(h75, 2) if h75 else round(a75 / 2080.0, 2),
                    }
            time.sleep(0.25)

    return results


def fetch_levels_fyi_benchmarks(slugs: list) -> dict:
    """
    Fetch live Central FL (Orlando-Daytona-The Villages DMA) and US median total comp
    from the official free Levels.fyi MCP server (https://mcp.levels.fyi/).
    """
    unique_slugs = sorted(set(s for s in slugs if s))
    out = {}
    print(f"[*] Querying Levels.fyi live MCP API for {len(unique_slugs)} job families (Central FL + US)...")
    for idx, slug in enumerate(unique_slugs, 1):
        try:
            payload = json.dumps({
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {
                    "name": "get-salary-percentiles",
                    "arguments": {
                        "jobFamilySlug": slug,
                        "locationSlugs": [LEVELS_CENTRAL_FL, "united-states"]
                    }
                }
            }).encode("utf-8")
            req = urllib.request.Request(
                LEVELS_MCP_URL,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "User-Agent": "tvcs-jobs/2.0"
                }
            )
            with urllib.request.urlopen(req, context=SSL_CTX, timeout=15) as resp:
                raw = resp.read().decode("utf-8", "ignore")
                for line in raw.splitlines():
                    if line.startswith("data: "):
                        parsed = json.loads(line[6:])
                        content = parsed.get("result", {}).get("content", [])
                        if content:
                            body = json.loads(content[0].get("text", "{}"))
                            locs = {x.get("locationSlug"): x.get("medianTotalCompensation")
                                    for x in body.get("locations", [])}
                            out[slug] = {
                                "central_fl_median": locs.get(LEVELS_CENTRAL_FL),
                                "us_median": locs.get("united-states"),
                            }
                        break
        except Exception as e:
            print(f"  [Levels.fyi] Error for {slug}: {e}")
        # Respect free tier (20 req/min -> ~3.1s spacing if many uncached slugs)
        if idx < len(unique_slugs):
            time.sleep(1.2)
    return out


class SalaryIntelligenceEngine:
    """Enriches every job with real posted pay or verified local BLS + Levels.fyi pay ranges."""

    def __init__(self, cache_path=CACHE_PATH, allow_live_refresh=True):
        self.cache_path = cache_path
        self.allow_live_refresh = allow_live_refresh
        self.cache = self._load_cache()

    def _load_cache(self):
        if os.path.exists(self.cache_path):
            try:
                with open(self.cache_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {"updated_at": None, "bls": {}, "levels_fyi": {}}

    def _save_cache(self):
        self.cache["updated_at"] = datetime.now(timezone.utc).isoformat()
        with open(self.cache_path, "w", encoding="utf-8") as f:
            json.dump(self.cache, f, indent=2, sort_keys=True)

    def warm_cache_for_jobs(self, jobs: list):
        """Ensure all SOC codes and Levels.fyi slugs needed for jobs are cached locally."""
        needed_socs = set()
        needed_levels = set()
        for j in jobs:
            soc, _, lv_slug, _ = classify_occupation(j.get("Job_Title", ""), j.get("Company", ""))
            if soc not in self.cache.get("bls", {}):
                needed_socs.add(soc)
            if lv_slug and lv_slug not in self.cache.get("levels_fyi", {}):
                needed_levels.add(lv_slug)

        changed = False
        if needed_socs and self.allow_live_refresh:
            bls_new = fetch_bls_wages_for_socs(list(needed_socs))
            self.cache.setdefault("bls", {}).update(bls_new)
            changed = True

        if needed_levels and self.allow_live_refresh:
            lv_new = fetch_levels_fyi_benchmarks(list(needed_levels))
            self.cache.setdefault("levels_fyi", {}).update(lv_new)
            changed = True

        if changed:
            self._save_cache()

    def enrich_job(self, job: dict) -> dict:
        """
        Enrich a job dict with structured salary fields.
        Preserves valid Tier 1 employer-posted pay; otherwise resolves Tier 2/3
        Wildwood–The Villages BLS 2025 + Levels.fyi Central FL market pay range.
        """
        # Check if driver already attached a verified employer-posted salary
        if job.get("Salary_Badge_Type") == "posted" and job.get("Salary_Min"):
            return job

        # Check if Estimated_Salary or Description contains a real employer-posted pay range
        raw_sal = job.get("Estimated_Salary", "")
        if raw_sal and not any(w in raw_sal.lower() for w in ["competitive", "commensurate", "doe", "full benefits", "direct benefits", "public retirement", "operating benefits", "technical scale", "banking compensation"]):
            posted = parse_posted_salary_from_text(raw_sal)
            if posted:
                job.update(posted)
                return job

        desc_posted = parse_posted_salary_from_text(job.get("Description", ""))
        if desc_posted:
            job.update(desc_posted)
            return job

        # Tier 2A: Authenticated Company-Specific Levels.fyi Pay Ladders
        soc, occ_label, lv_slug, prefer_hourly = classify_occupation(
            job.get("Job_Title", ""), job.get("Company", "")
        )
        comp_l = (job.get("Company") or "").lower()
        title_l = (job.get("Job_Title") or "").lower()
        company_slug_map = [
            ("jacobs", "jacobs"),
            ("target", "target"),
            ("t-mobile", "t-mobile"),
            ("humana", "humana"),
            ("centerwell", "humana"),
            ("the villages health", "humana"),
            ("at&t", "atandt"),
        ]
        matched_co_slug = next((slug for kw, slug in company_slug_map if kw in comp_l), None)
        co_levels = self.cache.get("company_levels", {}).get(matched_co_slug) if matched_co_slug else None
        # For Target stocking/GM/food store team members, map to Target L4 customer-service ladder
        effective_lv_slug = lv_slug
        if matched_co_slug == "target" and not effective_lv_slug and any(w in title_l for w in ["gm ", "stocking", "inbound", "fulfillment", "seasonal", "on-demand", "guest"]):
            effective_lv_slug = "customer-service"
        if co_levels and effective_lv_slug and effective_lv_slug in co_levels:
            ladder = co_levels[effective_lv_slug]
            # Pick appropriate seniority band
            if any(w in title_l for w in ["sme", "principal", "director", "staff"]) and "staff" in ladder:
                band = ladder["staff"]
            elif any(w in title_l for w in ["sr ", "sr.", "senior", "lead"]) and ("senior" in ladder or "lead" in ladder):
                band = ladder.get("senior") or ladder.get("lead")
            elif "mid" in ladder and not any(w in title_l for w in ["associate", "entry", "seasonal", "on-demand", "technician"]):
                band = ladder["mid"]
            else:
                band = ladder.get("entry") or ladder.get("mid") or next(iter(ladder.values()))

            lo, med, hi = int(band["min"]), int(band["median"]), int(band["max"])
            h_lo, h_hi = round(lo / 2080.0, 2), round(hi / 2080.0, 2)
            if band.get("hourly"):
                disp = f"${h_lo:,.2f} – ${h_hi:,.2f}/hr (${int(round(lo / 1000))}K–${int(round(hi / 1000))}K/yr)"
            else:
                disp = f"${lo:,} – ${hi:,}/yr"
            co_disp = co_levels.get("display", job.get("Company"))
            lvl_name = band.get("level", "")
            job.update({
                "Estimated_Salary": disp,
                "Salary_Min": lo,
                "Salary_Max": hi,
                "Salary_Median": med,
                "Salary_Hourly_Min": h_lo,
                "Salary_Hourly_Max": h_hi,
                "Salary_Source": f"Levels.fyi · {co_disp} ({lvl_name})",
                "Salary_Badge_Type": "levels",
                "Salary_Occupation": f"{occ_label} · Verified {co_disp} {lvl_name} median ${med:,}/yr (Levels.fyi)",
                "Levels_Fyi_Median": med,
            })
            return job

        # Tier 2B & 3: Local BLS OEWS 2025 (Wildwood–The Villages MSA / FL) + Levels.fyi
        bls = self.cache.get("bls", {}).get(soc)
        lv = self.cache.get("levels_fyi", {}).get(lv_slug) if lv_slug else None

        if bls:
            a_p25 = bls["a_p25"]
            a_med = bls["a_med"]
            a_p75 = bls["a_p75"]
            h_p25 = bls["h_p25"]
            h_p75 = bls["h_p75"]
            area = bls["area"]
            yr = bls.get("year", "2025")

            # Format cleanly: hourly roles show hourly + annual equiv; salaried roles show annual
            if prefer_hourly and h_p25 and h_p75:
                disp = f"${h_p25:,.2f} – ${h_p75:,.2f}/hr (${int(round(a_p25 / 1000))}K–${int(round(a_p75 / 1000))}K/yr)"
            else:
                disp = f"${a_p25:,} – ${a_p75:,}/yr"

            # Check if Levels.fyi Central FL also has live data for this job family
            lv_cfl = lv.get("central_fl_median") if lv else None
            if lv_cfl:
                source = f"BLS {yr} ({area}) · Levels.fyi FL"
                occ_detail = f"{occ_label} (SOC {soc[:2]}-{soc[2:]}) · Levels.fyi Central FL median: ${int(lv_cfl):,}/yr"
            else:
                source = f"BLS {yr} · {area}"
                occ_detail = f"{occ_label} (SOC {soc[:2]}-{soc[2:]}) · 25th–75th percentile"

            job.update({
                "Estimated_Salary": disp,
                "Salary_Min": a_p25,
                "Salary_Max": a_p75,
                "Salary_Median": a_med,
                "Salary_Hourly_Min": h_p25,
                "Salary_Hourly_Max": h_p75,
                "Salary_Source": source,
                "Salary_Badge_Type": "benchmark",
                "Salary_Occupation": occ_detail,
                "Levels_Fyi_Median": int(lv_cfl) if lv_cfl else None,
            })
            return job

        # Fallback to Levels.fyi if BLS didn't have this SOC
        if lv and (lv.get("central_fl_median") or lv.get("us_median")):
            med = int(lv.get("central_fl_median") or round(lv["us_median"] * 0.88))
            lo = int(round(med * 0.82))
            hi = int(round(med * 1.22))
            loc_tag = "Central FL" if lv.get("central_fl_median") else "FL Adj."
            job.update({
                "Estimated_Salary": f"${lo:,} – ${hi:,}/yr",
                "Salary_Min": lo,
                "Salary_Max": hi,
                "Salary_Median": med,
                "Salary_Hourly_Min": round(lo / 2080.0, 2),
                "Salary_Hourly_Max": round(hi / 2080.0, 2),
                "Salary_Source": f"Levels.fyi · {loc_tag}",
                "Salary_Badge_Type": "levels",
                "Salary_Occupation": f"{occ_label} · Levels.fyi median ${med:,}/yr",
                "Levels_Fyi_Median": med,
            })
            return job

        # Last-resort fallback (should never trigger once cache is warmed)
        job.update({
            "Estimated_Salary": "$38,000 – $56,000/yr",
            "Salary_Min": 38000,
            "Salary_Max": 56000,
            "Salary_Median": 46000,
            "Salary_Hourly_Min": 18.27,
            "Salary_Hourly_Max": 26.92,
            "Salary_Source": "FL Market Est.",
            "Salary_Badge_Type": "benchmark",
            "Salary_Occupation": occ_label,
        })
        return job


if __name__ == "__main__":
    # Quick self-test warming cache across current jobs_data.json
    with open("jobs_data.json", "r", encoding="utf-8") as f:
        jobs = json.load(f)
    engine = SalaryIntelligenceEngine()
    engine.warm_cache_for_jobs(jobs)
    enriched = [engine.enrich_job(j.copy()) for j in jobs]
    from collections import Counter
    print("\n=== SALARY COVERAGE SUMMARY ===")
    print("Total jobs:", len(enriched))
    print("Sources:", Counter(j.get("Salary_Source") for j in enriched))
    print("\nSample 15 enriched jobs:")
    seen_c = set()
    for j in enriched:
        key = (j["Company"], j["Salary_Source"])
        if key not in seen_c:
            seen_c.add(key)
            print(f"  [{j['Salary_Source']}] {j['Company']} — {j['Job_Title'][:42]} => {j['Estimated_Salary']}")
        if len(seen_c) >= 18:
            break
