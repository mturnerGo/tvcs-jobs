"""
TVCS Strict Whitelist Matcher
-----------------------------
Cross-references every employer against the official 785 certified TVCS businesses
in employers_data.json (sourced from tvcs.org/qualifying-businesses/).
Only verified TVCS Category I–IV employers return matched=True.
"""

import json
import re


class WhitelistMatcher:
    def __init__(self, employers_file='employers_data.json'):
        self.exact_map = {}
        self.clean_map = {}
        # Maps feed/brand aliases -> (exact_key_in_employers_data, clean_display_name)
        self.alias_map = {
            "uf health": ("UF Health (The Villages Hospital)", "UF Health (The Villages Hospital)"),
            "the villages hospital": ("UF Health (The Villages Hospital)", "UF Health (The Villages Hospital)"),
            "centerwell": ("CenterWell The Villages", "CenterWell / The Villages Health"),
            "the villages health": ("CenterWell formerly The Villages Health", "CenterWell / The Villages Health"),
            "humana": ("CenterWell The Villages", "CenterWell / The Villages Health"),
            "tvcs": ("The Villages Charter School, Inc.", "The Villages Charter School, Inc."),
            "the villages charter school": ("The Villages Charter School, Inc.", "The Villages Charter School, Inc."),
            "the villages operating": ("The Villages of Lake-Sumter, Inc", "The Villages Operating Entities (Lake-Sumter)"),
            "the villages of lake-sumter": ("The Villages of Lake-Sumter, Inc", "The Villages Operating Entities (Lake-Sumter)"),
            "vccdd": ("Village Center Community Dev. District", "Village Center Community Dev. District"),
            "village center community": ("Village Center Community Dev. District", "Village Center Community Dev. District"),
            "sumter county": ("Sumter County Board of Commissioners", "Sumter County Board of Commissioners"),
            "seacoast": ("Seacoastl Bank", "Seacoast National Bank"),
            "citizens first": ("Seacoastl Bank", "Seacoast National Bank"),
            "jacobs": ("Jacobs/CH2M., Inc.", "Jacobs/CH2M., Inc."),
            "4 rivers": ("4 Rivers Smokehouse", "4 Rivers Smokehouse"),
            "city fire": ("City Fire American Oven & Bar", "City Fire American Oven & Bar"),
            "fmk": ("Bluefin Grill and Bar", "Bluefin Grill and Bar (FMK Hospitality)"),
            "down to earth": ("Down To Earth Landscaping", "Down To Earth Landscaping"),
            "dte": ("Down To Earth Landscaping", "Down To Earth Landscaping"),
            "florida cancer": ("Florida Cancer Specialists", "Florida Cancer Specialists"),
            "toojay": ("Toojay's - Lake Sumter Landing", "Toojay's - Lake Sumter Landing"),
            "oak & stone": ("Oak & Stone", "Oak & Stone"),
            "massey": ("Massey Services/GreenUP Landscape Svcs", "Massey Services/GreenUP Landscape Svcs"),
            "concierge homecare": ("Concierge Homecare", "Concierge Homecare"),
            "at&t": ("AT&T Lake Sumter Landing", "AT&T Lake Sumter Landing"),
            "target": ("Target - Rolling Acres Plaza", "Target - Rolling Acres Plaza"),
            "advent health": ("Advent Health (Middleton Location)", "Advent Health (Middleton Location)"),
            "adventhealth": ("Advent Health (Middleton Location)", "Advent Health (Middleton Location)"),
            "lake eye": ("Lake Eye Associates", "Lake Eye Associates"),
            "us eye": ("Lake Eye Associates", "Lake Eye Associates"),
            "bank of america": ("Bank of America Pinellas Plaza", "Bank of America Pinellas Plaza"),
            "cvs": ("CVS - Avenida Central", "CVS - Avenida Central / CR466"),
            "petco": ("Petco", "Petco"),
            "t-mobile": ("T-Mobile", "T-Mobile"),
            "quest diagnostics": ("Quest Diagnostics-Grand Traverse", "Quest Diagnostics-Grand Traverse"),
        }
        self.tier_map = {
            'CATEGORY I': 1,
            'CATEGORY II': 2,
            'CATEGORY III': 3,
            'CATEGORY IV': 4
        }
        self.load_employers(employers_file)

    def clean_name(self, name):
        if not name:
            return ""
        s = name.lower()
        s = re.sub(r'[\,\.\-\_\(\)\/]', ' ', s)
        s = re.sub(r'\b(inc|llc|corp|ltd|co|pa|group|holdings|services)\b', '', s)
        return re.sub(r'\s+', ' ', s).strip()

    def load_employers(self, file_path):
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                employers = json.load(f)
                for emp in employers:
                    c_name = emp['Company']
                    self.exact_map[c_name.lower()] = emp
                    cleaned = self.clean_name(c_name)
                    if cleaned:
                        self.clean_map[cleaned] = emp
        except Exception as e:
            print(f"Warning: Could not load {file_path}: {e}")

    def match(self, raw_company_name):
        """Strictly matches a raw company name against the official 785 TVCS directory."""
        if not raw_company_name:
            return self._unmatched(raw_company_name)

        raw_lower = raw_company_name.lower().strip()

        # 1. Exact match in official TVCS directory
        if raw_lower in self.exact_map:
            emp = self.exact_map[raw_lower]
            return self._format_result(emp, emp['Company'])

        # 2. Verified alias match -> must resolve to an official TVCS directory record
        for alias, (emp_key, display_name) in self.alias_map.items():
            if alias in raw_lower:
                emp = self.exact_map.get(emp_key.lower()) or self.clean_map.get(self.clean_name(emp_key))
                if emp:
                    return self._format_result(emp, display_name)

        # 3. Clean token match
        cleaned_raw = self.clean_name(raw_company_name)
        if cleaned_raw in self.clean_map:
            emp = self.clean_map[cleaned_raw]
            return self._format_result(emp, emp['Company'])

        # 4. Safe substring match (min 6 chars to avoid false positives)
        for clean_key, emp in self.clean_map.items():
            if len(clean_key) >= 6 and len(cleaned_raw) >= 6 and (clean_key in cleaned_raw or cleaned_raw in clean_key):
                return self._format_result(emp, emp['Company'])

        return self._unmatched(raw_company_name)

    def _format_result(self, emp, display_name):
        cat = emp.get('Category', 'CATEGORY III')
        tier = self.tier_map.get(cat, 3)
        priority_label = emp.get('Priority_Label') or f"{cat.title()} (Partner)"
        plaza = emp.get('Plaza') or emp.get('Plaza_Location') or 'The Villages Commercial Area'
        phone = emp.get('Phone') or ''

        return {
            "matched": True,
            "official_company": emp['Company'],
            "canonical_company": display_name,
            "Category": cat,
            "Priority_Tier": tier,
            "Priority_Label": priority_label,
            "Plaza_Location": plaza,
            "Phone": phone,
            "TVCS_Qualifying": True
        }

    def _unmatched(self, raw_company_name):
        return {
            "matched": False,
            "official_company": None,
            "canonical_company": raw_company_name or "",
            "Category": "UNVERIFIED",
            "Priority_Tier": 99,
            "Priority_Label": "Not in Official TVCS Directory",
            "Plaza_Location": "",
            "Phone": "",
            "TVCS_Qualifying": False
        }


if __name__ == '__main__':
    m = WhitelistMatcher()
    for test in [
        "UF Health (The Villages Hospital)", "The Villages Health / CenterWell",
        "The Villages Charter School", "The Villages Operating Entities",
        "Village Center Community Dev. District", "Sumter County BOCC",
        "Seacoast National Bank", "Jacobs/CH2M., Inc.", "Down To Earth Landscaping",
        "Florida Cancer Specialists", "Toojay's - Lake Sumter Landing",
        "Concierge Homecare", "Massey Services/GreenUP Landscape Svcs",
        "AT&T Lake Sumter Landing", "Target - Rolling Acres Plaza",
        "Advent Health (Middleton Location)", "Lake Eye Associates",
        "Bank of America Pinellas Plaza", "CVS Health", "Petco",
        "City of Wildwood", "Lake-Sumter State College"
    ]:
        r = m.match(test)
        print(f"  {test:40s} => matched={str(r['matched']):5s} | {r['Category']:12s} | T{r['Priority_Tier']} | {r['canonical_company']}")
