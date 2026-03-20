import os
import re
import pandas as pd
import sqlite3
import json
from typing import List, Dict, Any, Literal, Optional, Tuple
from urllib.parse import urlparse, unquote
from datetime import datetime
from collections import defaultdict
from pydantic import BaseModel, Field
from rapidfuzz import process, fuzz
from rapidfuzz.distance import Levenshtein
from cleanco import basename as cleanco_basename

# Optional tldextract for root domain extraction (falls back to basic parsing)
try:
    import tldextract
    HAS_TLDEXTRACT = True
except ImportError:
    HAS_TLDEXTRACT = False

from rsi.core.adapters import SalesforceCLIAdapter, SalesforceAdapterError
from rsi.core.intent_parser import Intent
from rsi.core.mission_control import MissionBrief
from rsi.core.evolution import EvolutionEngine
from rsi.core.standardizer import RevOpsStandardizer
from rsi.core.auditor import DataAuditor
from rsi.utils.sfdc_currency import (
    is_currency_field,
    validate_soql_currency,
    build_safe_select,
    CURRENCY_FIELDS,
)
from tqdm import tqdm


class DomainInfo(BaseModel):
    """Structured domain information for intelligent matching."""
    raw: str                          # Original input
    full_domain: str                  # Normalized full domain (api.google.com)
    root_domain: str                  # Registrable domain only (google.com)
    subdomain: str = ""               # Subdomain part (api, www, etc.)
    tld: str = ""                     # TLD (.com, .co.uk)
    is_valid: bool = True             # Whether parsing succeeded


# Website Matching Confidence Tiers
WEBSITE_SCORING = {
    "exact_normalized": 100.0,        # google.com == google.com (after full normalization)
    "root_domain_match": 95.0,        # api.google.com matches google.com
    "subdomain_variant": 92.0,        # support.company.com matches sales.company.com
    "typo_1_char": 88.0,              # amazone.com → amazon.com (1 edit distance)
    "typo_2_char": 82.0,              # amzon.com → amazon.com (2 edit distance, risky)
    "email_correlation": 85.0,        # sales@acme.com → acme.com (cross-signal)
}

class IngestionResult(BaseModel):
    file_name: str
    rows_count: int
    headers: List[str]
    file_type: Literal["csv", "xlsx"]
    suggested_keys: List[str] = Field(default_factory=list)

class MatchResult(BaseModel):
    source_record: Dict[str, Any]
    match_candidate: Dict[str, Any]
    score: float
    confidence_tier: Literal["No Match", "Low", "Med", "High", "100% Match"]
    match_count: int = 1
    evolution_match: bool = False
    match_type: Literal[
        "exact", "normalized", "fuzzy", "memory", "edit_distance",
        "substring", "collapsed_substring", "no_match",
        # Website-specific match types
        "exact_normalized", "root_domain_match", "typo_1_char", "typo_2_char", "email_correlation"
    ] = "exact"

class StagingRecord(BaseModel):
    source_data: Dict[str, Any]
    match_candidate: Dict[str, Any]
    score: float
    confidence_tier: Literal["No Match", "Low", "Med", "High", "100% Match"]
    match_count: int = 1
    evolution_match: bool = False
    match_type: str = "exact"  # What strategy matched this record
    action: Literal["SKIP", "MERGE", "CREATE", "UPDATE"] = "SKIP"
    status: Literal["PENDING", "PROCESSED", "ERROR"] = "PENDING"
    created_at: datetime = Field(default_factory=datetime.now)

class DataNinja:
    # Auto-include fields by object type
    # These fields are ALWAYS pulled when querying the specified object
    # Auto-include fields by object type
    # These fields are ALWAYS pulled when querying the specified object.
    # CUSTOMIZE: Add your org's custom fields below.
    OBJECT_AUTO_FIELDS = {
        "Account": [
            # Standard fields
            "Id",
            "Name",
            "Website",
            "Industry",
            "RecordType.Name",
            "Owner.Name",
            "AnnualRevenue",
            "BillingCity",
            "BillingState",
            "BillingCountry",
            "NumberOfEmployees",
            # ADD YOUR CUSTOM ACCOUNT FIELDS HERE
            # "Your_Region__c",
            # "Your_ARR_Field__c",
            # "Your_Segment__c",
        ],
        "Opportunity": [
            "Id",
            "Name",
            "Account.Name",
            "Account.Website",
            "Owner.Name",
            "RecordType.Name",
            "StageName",
            "Amount",
            "Probability",
            "CloseDate",
            "CreatedDate",
            "Type",
            "LeadSource",
            "ForecastCategory",
            "IsClosed",
            "IsWon",
            # ADD YOUR CUSTOM OPPORTUNITY FIELDS HERE
        ],
        "Contact": [
            "Id",
            "Name",
            "FirstName",
            "LastName",
            "Email",
            "Phone",
            "Title",
            "Department",
            "Account.Name",
            "Owner.Name",
            "MailingCity",
            "MailingState",
            "MailingCountry",
            # ADD YOUR CUSTOM CONTACT FIELDS HERE
        ],
        "Lead": [
            "Id",
            "Name",
            "FirstName",
            "LastName",
            "Email",
            "Phone",
            "Company",
            "Title",
            "Industry",
            "Status",
            "Rating",
            "LeadSource",
            "Owner.Name",
            "City",
            "State",
            "Country",
            "IsConverted",
            # ADD YOUR CUSTOM LEAD FIELDS HERE
        ],
    }

    def __init__(self, db_path: str = "data/db/staging.db", sf_adapter: Optional[Any] = None):
        self.priority_keys = ["Tax ID", "DUNS Number", "Email", "Website", "Company Name", "Name"]
        self.db_path = db_path
        self._sf_available = True

        if sf_adapter:
            self.sf = sf_adapter
        else:
            try:
                self.sf = SalesforceCLIAdapter()
            except Exception as e:
                logger.warning(f"⚠️ Salesforce CLI not available: {e}")
                logger.warning("   Running in OFFLINE mode. File processing works, but SF queries disabled.")
                self.sf = None
                self._sf_available = False

        self.evolution = EvolutionEngine()
        self.standardizer = RevOpsStandardizer()
        self.auditor = DataAuditor()
        self._init_db()

    def _require_sf(self, operation: str = "This operation"):
        """Guard method to check if Salesforce connection is available."""
        if not self._sf_available or self.sf is None:
            raise SalesforceAdapterError(
                f"❌ {operation} requires Salesforce CLI.\n"
                "   👉 Install: npm install -g @salesforce/cli\n"
                "   👉 Authenticate: sf org login web"
            )

    def _wrap_currency_fields_for_soql(self, fields: List[str]) -> Tuple[List[str], List[str]]:
        """
        Wrap currency fields with convertCurrency() for multi-currency safety.

        Returns:
            Tuple of (wrapped_fields_list, currency_fields_detected)

        Example:
            Input: ["Id", "Name", "Amount", "StageName"]
            Output: (
                ["Id", "Name", "convertCurrency(Amount) Amount", "StageName"],
                ["Amount"]
            )
        """
        wrapped_fields = []
        currency_detected = []

        for field in fields:
            if is_currency_field(field):
                # Wrap with convertCurrency() and alias back to original name
                wrapped_fields.append(f"convertCurrency({field}) {field}")
                currency_detected.append(field)
            else:
                wrapped_fields.append(field)

        return wrapped_fields, currency_detected

    def audit_file(self, file_path: str) -> str:
        """Run a health check on the file."""
        df = pd.read_excel(file_path) if file_path.endswith('.xlsx') else pd.read_csv(file_path)
        profile = self.auditor.profile_dataframe(df)
        return self.auditor.generate_report_display(profile)

    def dedupe_source(self, source_data: List[Dict[str, Any]], match_key: str, strategy_override: str = None) -> List[Dict[str, Any]]:
        """
        Identify duplicates WITHIN the source file using intelligent normalization.

        For WEBSITE fields: uses root domain normalization to catch:
            - www.google.com and google.com as duplicates
            - api.github.com and github.com as potential duplicates

        Returns a list of records with 'Duplicate_Group' and 'Is_Duplicate' flags.
        """
        print("⚔️  Running Internal Deduplication (Source vs Source)...")

        # Detect data type for smart normalization
        sample_val = source_data[0].get(match_key, "") if source_data else ""
        data_type = strategy_override or self._detect_type(sample_val, match_key)

        # Assign temp IDs
        for i, row in enumerate(source_data):
            if "temp_id" not in row:
                row["temp_id"] = str(i)

        # Build normalized key map based on data type
        key_map = defaultdict(list)

        for row in source_data:
            raw_val = str(row.get(match_key, ""))
            if not raw_val:
                continue

            if data_type == "WEBSITE":
                # Use root domain for website deduplication
                info = self._normalize_domain_deep(raw_val)
                norm_key = info.root_domain if info.is_valid and info.root_domain else info.full_domain
            elif data_type == "TEXT":
                # Use company name normalization
                norm_key = self._normalize_company(raw_val)
            elif data_type == "PHONE":
                # Use last 10 digits
                norm_key = self._normalize_phone(raw_val)[-10:]
            elif data_type == "EMAIL":
                # Use full email lowercase
                norm_key = raw_val.lower().strip()
            else:
                norm_key = raw_val.lower().strip()

            if norm_key:
                key_map[norm_key].append(row)

        # Flag duplicates
        deduped_view = []

        for key, rows in key_map.items():
            if len(rows) > 1:
                group_id = f"GRP_{key[:15]}_{len(rows)}"
                for r in rows:
                    r["Duplicate_Group"] = group_id
                    r["Is_Duplicate"] = True
            else:
                rows[0]["Duplicate_Group"] = ""
                rows[0]["Is_Duplicate"] = False
            deduped_view.extend(rows)

        # Count stats
        dupe_count = sum(1 for r in deduped_view if r.get("Is_Duplicate"))
        print(f"   📊 Found {dupe_count} potential duplicates across {len(key_map)} unique {data_type} values")

        return deduped_view

    def _init_db(self):

        """Initialize SQLite database for staging."""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS staging_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_data TEXT,
                match_candidate TEXT,
                score REAL,
                confidence_tier TEXT,
                match_count INTEGER DEFAULT 1,
                evolution_match INTEGER DEFAULT 0,
                action TEXT,
                status TEXT,
                created_at TIMESTAMP
            )
        ''')
        conn.commit()
        conn.close()

    def save_staging_records(self, records: List[StagingRecord]):
        """Persist staging records to SQLite."""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        data_to_insert = []
        for r in records:
            data_to_insert.append((
                json.dumps(r.source_data),
                json.dumps(r.match_candidate),
                r.score,
                r.confidence_tier,
                r.match_count,
                1 if r.evolution_match else 0,
                r.action,
                r.status,
                r.created_at
            ))
            
        cursor.executemany('''
            INSERT INTO staging_records 
            (source_data, match_candidate, score, confidence_tier, match_count, evolution_match, action, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', data_to_insert)
        
        conn.commit()
        conn.close()

    def load_staging_records(self) -> List[StagingRecord]:
        """Load all staging records from SQLite."""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        cursor.execute('SELECT source_data, match_candidate, score, confidence_tier, match_count, evolution_match, action, status, created_at FROM staging_records')
        rows = cursor.fetchall()
        conn.close()
        
        records = []
        for row in rows:
            records.append(StagingRecord(
                source_data=json.loads(row[0]),
                match_candidate=json.loads(row[1]),
                score=row[2],
                confidence_tier=row[3],
                match_count=row[4],
                evolution_match=bool(row[5]),
                action=row[6],
                status=row[7],
                created_at=row[8]
            ))
            
        return records


    def _flatten_dict(self, d: Dict[str, Any], parent_key: str = '', sep: str = '_') -> Dict[str, Any]:
        """Recursively flattens a nested dictionary."""
        items = []
        for k, v in d.items():
            new_key = f"{parent_key}{sep}{k}" if parent_key else k
            if isinstance(v, dict):
                items.extend(self._flatten_dict(v, new_key, sep=sep).items())
            else:
                items.append((new_key, v))
        return dict(items)

    def generate_staging_file(self, records: List[StagingRecord], source_filename: str):
        """Generates the Excel staging file for user review."""
        flattened_data = []
        
        # Ensure output directory exists
        output_dir = "data/outputs"
        if not os.path.exists(output_dir):
            os.makedirs(output_dir)
        
        # Mapping for display labels
        tier_map = {
            "100% Match": "100% Match",
            "High": "High (90-99%)",
            "Med": "Med (80-89%)",
            "Low": "Low (60-79%)",
            "No Match": "No Match (<60%)"
        }

        for r in records:
            # 1. Format Score
            score_display = int(r.score) # 95.0 -> 95
            
            # 2. Format Tier
            tier_display = tier_map.get(r.confidence_tier, r.confidence_tier)
            if r.evolution_match:
                tier_display = f"🧠 {tier_display} (From Memory)"

            # Human-readable match type labels
            match_type_labels = {
                "exact": "Exact (Raw String)",
                "normalized": "Name (Normalized)",
                "fuzzy": "Name (Fuzzy)",
                "memory": "Evolution Memory",
                "edit_distance": "Name (Typo Correction)",
                "substring": "Name (Substring)",
                "collapsed_substring": "Name (Collapsed)",
                "exact_normalized": "Website (Exact)",
                "root_domain_match": "Website (Root Domain)",
                "typo_1_char": "Website (1-char Typo)",
                "typo_2_char": "Website (2-char Typo)",
                "email_correlation": "Website (Email Cross-Signal)",
                "no_match": "No Match"
            }
            match_type_display = match_type_labels.get(r.match_type, r.match_type)

            row = {
                "Action": r.action,
                "Confidence Tier": tier_display,
                "Match Type": match_type_display,
                "Match Score": score_display,
                "Duplicate Count": r.match_count,
                "Match Status": r.status
            }
            
            # 3. Flatten Source Data
            for k, v in r.source_data.items():
                row[f"Source_{k}"] = v
                
            # 4. Flatten and Clean Match Candidate (SF Data)
            if r.match_candidate:
                flat_candidate = self._flatten_dict(r.match_candidate, parent_key="SF")
                for k, v in flat_candidate.items():
                    # Filter out technical 'attributes' metadata
                    if "attributes" not in k:
                        row[k] = v
            
            flattened_data.append(row)
            
        df = pd.DataFrame(flattened_data)
        
        # Reorder columns: Action, Tier, Type, Score, then Source cols, then SF cols
        base_cols = ["Action", "Confidence Tier", "Match Type", "Match Score", "Duplicate Count", "Match Status"]
        source_cols = [c for c in df.columns if c.startswith("Source_")]
        sf_cols = [c for c in df.columns if c.startswith("SF_")]
        # Remaining (if any, though flattening covers all)
        other_cols = [c for c in df.columns if c not in base_cols + source_cols + sf_cols]
        
        df = df[base_cols + source_cols + sf_cols + other_cols]
        
        # 5. File Naming
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        clean_name = os.path.splitext(os.path.basename(source_filename))[0]
        output_path = f"data/outputs/{clean_name}_Review_{timestamp}.xlsx"
        
        writer = pd.ExcelWriter(output_path, engine='xlsxwriter')
        df.to_excel(writer, sheet_name='Staging', index=False)
        workbook = writer.book
        worksheet = writer.sheets['Staging']
        
        # Validation & Formatting
        action_validation = {'validate': 'list', 'source': ['SKIP', 'MERGE', 'CREATE', 'UPDATE']}
        worksheet.data_validation(1, 0, len(df), 0, action_validation)
        
        # Color coding for Tiers
        tier_format_high = workbook.add_format({'bg_color': '#C6EFCE', 'font_color': '#006100'}) # Green
        tier_format_med = workbook.add_format({'bg_color': '#FFEB9C', 'font_color': '#9C6500'})  # Yellow
        tier_format_low = workbook.add_format({'bg_color': '#FFC7CE', 'font_color': '#9C0006'})  # Red
        tier_format_evolved = workbook.add_format({'bg_color': '#D9EAD3', 'bold': True}) # Light Green for Memory
        
        # Apply conditional formatting based on the *text* ranges we defined
        worksheet.conditional_format(1, 1, len(df), 1, {'type': 'text', 'criteria': 'containing', 'value': 'High', 'format': tier_format_high})
        worksheet.conditional_format(1, 1, len(df), 1, {'type': 'text', 'criteria': 'containing', 'value': '100%', 'format': tier_format_high})
        worksheet.conditional_format(1, 1, len(df), 1, {'type': 'text', 'criteria': 'containing', 'value': 'Med', 'format': tier_format_med})
        worksheet.conditional_format(1, 1, len(df), 1, {'type': 'text', 'criteria': 'containing', 'value': 'Low', 'format': tier_format_low})
        worksheet.conditional_format(1, 1, len(df), 1, {'type': 'text', 'criteria': 'containing', 'value': 'No Match', 'format': tier_format_low})
        worksheet.conditional_format(1, 1, len(df), 1, {'type': 'text', 'criteria': 'containing', 'value': 'Memory', 'format': tier_format_evolved})
        
        writer.close()
        return output_path

    def parse_reviewed_file(self, file_path: str) -> List[StagingRecord]:
        """Parses the reviewed Excel file and extracts records with explicit Actions."""
        df = pd.read_excel(file_path)
        
        # Filter for non-SKIP actions
        active_df = df[df["Action"] != "SKIP"].copy()
        
        records = []
        for _, row in active_df.iterrows():
            source_data = {}
            sf_candidate = {}
            
            for col in df.columns:
                if col.startswith("Source_"):
                    source_data[col.replace("Source_", "")] = row[col]
                elif col.startswith("SF_"):
                    sf_candidate[col.replace("SF_", "")] = row[col]
            
            records.append(StagingRecord(
                source_data=source_data,
                match_candidate=sf_candidate,
                score=row["Match Score"],
                confidence_tier=str(row["Confidence Tier"]).replace("🧠 ", "").split(" (")[0], 
                match_count=row.get("Duplicate Count", 1),
                evolution_match="Memory" in str(row["Confidence Tier"]),
                action=row["Action"],
                status=row["Match Status"]
            ))
            
        return records


    async def execute_actions(self, records: List[StagingRecord], target_object: str, match_key: str) -> Dict[str, Any]:
        """Executes the approved actions against Salesforce and updates Evolution Memory."""
        stats = {"MERGE": 0, "CREATE": 0, "UPDATE": 0, "ERROR": 0}
        
        for r in records:
            try:
                success = False
                target_id = r.match_candidate.get("Id") or r.match_candidate.get("id")

                if r.action == "MERGE":
                    if not target_id:
                        raise ValueError("Missing SF ID for MERGE")
                    # If we are merging source data into SF, it's effectively an update
                    if self.sf.update(target_object, target_id, r.source_data):
                        stats["MERGE"] += 1
                        r.status = "PROCESSED"
                        success = True
                elif r.action == "CREATE":

                    new_id = self.sf.create(target_object, r.source_data)
                    if new_id:
                        stats["CREATE"] += 1
                        r.status = "PROCESSED"
                        target_id = new_id
                        success = True
                elif r.action == "UPDATE":
                    if not target_id:
                        raise ValueError("Missing SF ID for UPDATE")
                    if self.sf.update(target_object, target_id, r.source_data):
                        stats["UPDATE"] += 1
                        r.status = "PROCESSED"
                        success = True
                
                # EVOLUTION: If successful, remember the mapping for the future
                if success and target_id:
                    source_val = r.source_data.get(match_key)
                    if source_val:
                        self.evolution.remember(source_val, target_id, match_key, target_object)

            except Exception as e:
                print(f"❌ Execution Error: {e}")
                stats["ERROR"] += 1
                r.status = "ERROR"
                
        return stats


    def list_sheets(self, file_path: str) -> Dict[str, int]:
        """Returns a dict of {sheet_name: row_count} for Excel files."""
        if not os.path.exists(file_path):
            raise FileNotFoundError(
                f"❌ File not found: {file_path}\n"
                "   👉 Check the path is correct and the file exists."
            )
        
        ext = os.path.splitext(file_path)[1].lower()
        if ext not in ['.xlsx', '.xls']:
            return {}
            
        xl = pd.ExcelFile(file_path)
        stats = {}
        for sheet in xl.sheet_names:
            # efficient peek? No, read_excel is safest to get len
            # We'll just parse the sheet object metadata if possible, but pandas abstract it.
            # Reading all might be slow for huge files, but for <100MB it's fine.
            # Optimization: Just return names.
            stats[sheet] = 0 # Placeholder if we don't want to read all
        return stats

    def ingest_file(self, file_path: str, sheet_name: Optional[str] = None) -> IngestionResult:
        if not os.path.exists(file_path):
            raise FileNotFoundError(
                f"❌ File not found: {file_path}\n"
                "   👉 Check the path is correct and the file exists."
            )
        file_ext = os.path.splitext(file_path)[1].lower()
        file_name = os.path.basename(file_path)
        
        if file_ext == ".csv": 
            df = pd.read_csv(file_path)
        elif file_ext in [".xlsx", ".xls"]: 
            # If no sheet specified, default to first (pandas default)
            # BUT, we should trust the caller to have checked list_sheets if needed.
            df = pd.read_excel(file_path, sheet_name=sheet_name or 0)
        else: 
            raise ValueError(
                f"❌ Unsupported file type: {file_ext}\n"
                "   👉 Data Ninja supports .csv, .xlsx, and .xls files."
            )
            
        headers = df.columns.tolist()
        rows_count = len(df)
        suggested_keys = self._scan_headers(headers)
        return IngestionResult(
            file_name=f"{file_name} ({sheet_name})" if sheet_name else file_name,
            rows_count=rows_count, 
            headers=headers, 
            file_type="csv" if file_ext == ".csv" else "xlsx", 
            suggested_keys=suggested_keys
        )

    def _scan_headers(self, headers: List[str]) -> List[str]:
        suggested = []
        for key in self.priority_keys:
            for header in headers:
                if key.lower() in header.lower():
                    suggested.append(header)
                    break
        return suggested

    def _normalize_phone(self, phone: str) -> str:
        """Strip non-numeric characters."""
        return ''.join(filter(str.isdigit, str(phone)))

    def _normalize_domain_deep(self, url: str) -> DomainInfo:
        """
        Bulletproof URL normalization with structured output.

        Handles:
        - Protocol stripping (http, https, ftp, etc.)
        - Authentication removal (user:pass@)
        - Port removal (:8080)
        - Path/query/fragment removal
        - URL decoding (%20 → space)
        - Whitespace cleanup (including internal)
        - www/www2/etc. stripping
        - Trailing dot removal (FQDN)
        - Root domain extraction

        Returns DomainInfo with full_domain, root_domain, subdomain, tld.
        """
        raw = str(url) if url else ""

        if not raw or raw.lower() in ('nan', 'none', 'null', ''):
            return DomainInfo(raw=raw, full_domain="", root_domain="", is_valid=False)

        # 1. URL decode first (handles %20, %2F, etc.)
        normalized = unquote(raw)

        # 2. Lowercase
        normalized = normalized.lower()

        # 3. Strip all whitespace (including internal)
        normalized = re.sub(r'\s+', '', normalized)

        # 4. Remove protocol (http://, https://, ftp://, etc.)
        normalized = re.sub(r'^[a-z]+://', '', normalized)

        # 5. Remove authentication (user:pass@) or handle email-as-website input
        if '@' in normalized:
            at_idx = normalized.find('@')
            slash_idx = normalized.find('/')
            before_at = normalized[:at_idx]
            after_at = normalized[at_idx + 1:]

            # Scenario A: URL with authentication (user:pass@domain.com/path)
            # - Has colon in before_at portion OR has dots (user.name@domain.com/path)
            # - Has a slash after the @ (path component)
            if ':' in before_at or (slash_idx > at_idx):
                normalized = after_at

            # Scenario B: Pure email used as website input (contact@company.com)
            # - Single @, no protocol stripped earlier, no path
            # - Extract just the domain part for matching
            elif normalized.count('@') == 1 and '.' in after_at:
                # This looks like someone put an email in the website field
                # Extract domain: contact@company.com -> company.com
                normalized = after_at

        # 6. Remove port (:8080, :443, etc.)
        normalized = re.sub(r':\d+', '', normalized)

        # 7. Remove path, query string, fragment
        # Parse to extract just the netloc (domain)
        if '/' in normalized:
            normalized = normalized.split('/')[0]
        if '?' in normalized:
            normalized = normalized.split('?')[0]
        if '#' in normalized:
            normalized = normalized.split('#')[0]

        # 8. Remove trailing dot (FQDN format: google.com.)
        normalized = normalized.rstrip('.')

        # 9. Strip www, www2, www3, etc.
        normalized = re.sub(r'^www\d*\.', '', normalized)

        # 10. Final cleanup - remove any remaining invalid chars
        # Valid domain chars: a-z, 0-9, hyphen, dot
        normalized = re.sub(r'[^a-z0-9.\-]', '', normalized)

        # Validate: must have at least one dot and reasonable length
        if '.' not in normalized or len(normalized) < 4:
            return DomainInfo(raw=raw, full_domain=normalized, root_domain=normalized, is_valid=False)

        # 11. Extract root domain (registrable domain)
        root, subdomain, tld = self._extract_root_domain(normalized)

        return DomainInfo(
            raw=raw,
            full_domain=normalized,
            root_domain=root,
            subdomain=subdomain,
            tld=tld,
            is_valid=bool(root)
        )

    def _extract_root_domain(self, domain: str) -> Tuple[str, str, str]:
        """
        Extract the root/registrable domain from a full domain.

        Examples:
            api.github.com → (github.com, api, com)
            www.google.co.uk → (google.co.uk, www, co.uk)
            mail.internal.company.org → (company.org, mail.internal, org)

        Uses tldextract if available, falls back to basic parsing.
        """
        if not domain:
            return ("", "", "")

        if HAS_TLDEXTRACT:
            # Use tldextract for accurate parsing (handles .co.uk, .com.au, etc.)
            extracted = tldextract.extract(domain)
            root = f"{extracted.domain}.{extracted.suffix}" if extracted.suffix else extracted.domain
            return (root, extracted.subdomain, extracted.suffix)

        # Fallback: Basic parsing (works for simple TLDs like .com, .org, .net)
        # Known multi-part TLDs (common ones)
        multi_tlds = {
            'co.uk', 'co.nz', 'co.jp', 'co.in', 'co.za', 'co.kr',
            'com.au', 'com.br', 'com.mx', 'com.sg', 'com.hk',
            'org.uk', 'org.au', 'net.au', 'gov.uk', 'ac.uk',
            'edu.au', 'ne.jp', 'or.jp', 'go.jp'
        }

        parts = domain.split('.')

        if len(parts) < 2:
            return (domain, "", "")

        # Check for multi-part TLD
        if len(parts) >= 3:
            potential_multi = f"{parts[-2]}.{parts[-1]}"
            if potential_multi in multi_tlds:
                root = f"{parts[-3]}.{parts[-2]}.{parts[-1]}"
                subdomain = '.'.join(parts[:-3]) if len(parts) > 3 else ""
                return (root, subdomain, potential_multi)

        # Standard single TLD
        root = f"{parts[-2]}.{parts[-1]}"
        subdomain = '.'.join(parts[:-2]) if len(parts) > 2 else ""
        tld = parts[-1]

        return (root, subdomain, tld)

    def _normalize_domain(self, url: str) -> str:
        """
        Legacy method - now wraps _normalize_domain_deep for backwards compatibility.
        Returns just the full normalized domain string.
        """
        info = self._normalize_domain_deep(url)
        return info.full_domain

    def _domain_typo_score(self, src_root: str, tgt_root: str) -> Tuple[float, str]:
        """
        Calculate typo tolerance score between two root domains.

        Only allows typos on the domain NAME part (not the TLD).
        Strict guardrails to prevent false positives.

        Returns (score, match_type) tuple.
        """
        if not src_root or not tgt_root:
            return (0.0, "no_match")

        # Split into name and TLD
        src_parts = src_root.rsplit('.', 1)
        tgt_parts = tgt_root.rsplit('.', 1)

        if len(src_parts) < 2 or len(tgt_parts) < 2:
            return (0.0, "no_match")

        src_name, src_tld = src_parts
        tgt_name, tgt_tld = tgt_parts

        # TLDs MUST match exactly (no typo tolerance on .com vs .org)
        if src_tld != tgt_tld:
            return (0.0, "no_match")

        # Calculate edit distance on domain name only
        edit_dist = Levenshtein.distance(src_name, tgt_name)
        max_len = max(len(src_name), len(tgt_name))
        min_len = min(len(src_name), len(tgt_name))

        # Guardrails:
        # 1. Minimum length requirement (short domains = high false positive risk)
        if min_len < 4:
            return (0.0, "no_match")

        # 2. Length ratio check (prevents "go" matching "google")
        if max_len > 0 and min_len / max_len < 0.7:
            return (0.0, "no_match")

        # 3. Edit distance thresholds based on name length
        if edit_dist == 1:
            # 1-char typo: amazone.com → amazon.com
            return (WEBSITE_SCORING["typo_1_char"], "typo_1_char")
        elif edit_dist == 2 and max_len >= 6:
            # 2-char typo only for longer domains (amzon.com → amazon.com)
            return (WEBSITE_SCORING["typo_2_char"], "typo_2_char")

        return (0.0, "no_match")

    def _extract_email_domain(self, email: str) -> str:
        """Extract and normalize domain from email address."""
        if not email or '@' not in str(email):
            return ""

        email = str(email).lower().strip()
        parts = email.split('@')

        if len(parts) != 2:
            return ""

        domain = parts[1]
        # Normalize the domain part
        info = self._normalize_domain_deep(domain)
        return info.root_domain if info.is_valid else ""

    def _build_email_domain_index(self, data: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
        """
        Build an index of email domains → records for cross-signal matching.
        Enables matching email "contact@acme.com" to website "acme.com".
        """
        email_domain_map = defaultdict(list)

        # Look for email-like fields
        email_patterns = ['email', 'e-mail', 'mail', 'contact']

        for record in data:
            for key, value in record.items():
                key_lower = key.lower()
                # Check if this field looks like an email field
                if any(pattern in key_lower for pattern in email_patterns) or '@' in str(value):
                    domain = self._extract_email_domain(str(value))
                    if domain:
                        email_domain_map[domain].append(record)

        return email_domain_map

    def _normalize_company(self, name: str) -> str:
        """
        Normalize company name for matching.
        Uses cleanco for legal suffix stripping + custom preprocessing.
        Returns normalized string for index building and comparison.
        """
        if not name or not isinstance(name, str):
            return ""

        n = name.strip()

        # 1. Strip leading articles
        n_lower = n.lower()
        for article in ["the ", "a ", "an "]:
            if n_lower.startswith(article):
                n = n[len(article):]
                n_lower = n.lower()
                break

        # 2. Use cleanco to strip legal suffixes (Inc, LLC, Ltd, GmbH, etc.)
        try:
            n = cleanco_basename(n)
        except Exception:
            pass  # If cleanco fails, continue with original

        # 3. Normalize punctuation → space (preserves word boundaries)
        n = re.sub(r'[,.\-\'\"&()]', ' ', n)

        # 4. Collapse multiple spaces and lowercase
        n = re.sub(r'\s+', ' ', n).strip().lower()

        return n

    def _is_word_boundary_containment(self, shorter: str, longer: str) -> bool:
        """
        Check if shorter is contained in longer at a word boundary.
        'google' in 'google cloud' → True (starts at word boundary)
        'apple' in 'applebees' → False (not at word boundary)
        """
        if len(shorter.split()) == 1:
            # Single word: check if it matches any complete word or starts longer with space
            return longer.startswith(shorter + ' ') or shorter in longer.split()
        # Multi-word: check if shorter appears at start
        return longer.startswith(shorter + ' ') or longer.startswith(shorter)

    def _hardened_fuzzy_score(self, norm_src: str, norm_tgt: str) -> tuple:
        """
        Multi-signal fuzzy matching with false positive guards.

        Returns (score, match_type) tuple.

        Signals (in order):
        1. Word boundary substring containment → 88-98%
        2. Edit distance for short strings (typos) → 90-100%
        3. Space-collapsed containment (60% ratio) → 85-95%
        4. Fuzzy with guards → 70%+ or 0 (NoMatch)
        """
        # 1. WORD BOUNDARY SUBSTRING CONTAINMENT
        shorter, longer = (norm_src, norm_tgt) if len(norm_src) <= len(norm_tgt) else (norm_tgt, norm_src)

        if self._is_word_boundary_containment(shorter, longer):
            containment_ratio = len(shorter) / len(longer)
            if containment_ratio >= 0.4:
                return round(88 + (containment_ratio * 10), 1), 'substring'

        # 2. EDIT DISTANCE for short strings (typo handling)
        if max(len(norm_src), len(norm_tgt)) <= 12:
            edit_dist = Levenshtein.distance(norm_src, norm_tgt)
            if edit_dist <= 2 and max(len(norm_src), len(norm_tgt)) >= 4:
                return round(100 - (edit_dist * 5), 1), 'edit_distance'

        # 3. SPACE-COLLAPSED CONTAINMENT CHECK
        # Handles "JP Morgan" vs "JPMorgan Chase" (spacing differences)
        collapsed_src = norm_src.replace(' ', '')
        collapsed_tgt = norm_tgt.replace(' ', '')

        shorter_c = collapsed_src if len(collapsed_src) <= len(collapsed_tgt) else collapsed_tgt
        longer_c = collapsed_tgt if len(collapsed_src) <= len(collapsed_tgt) else collapsed_src

        if shorter_c and longer_c.startswith(shorter_c):
            length_diff = len(longer_c) - len(shorter_c)
            edit_dist_c = Levenshtein.distance(shorter_c, longer_c)
            containment_ratio = len(shorter_c) / len(longer_c)

            # Pure suffix addition with >= 60% containment ratio
            if edit_dist_c == length_diff and containment_ratio >= 0.60:
                return round(85 + (containment_ratio * 10), 1), 'collapsed_substring'

        # 4. FUZZY SCORING with FALSE POSITIVE GUARDS
        token_score = fuzz.token_set_ratio(norm_src, norm_tgt)
        wratio_score = fuzz.WRatio(norm_src, norm_tgt)
        base_score = max(token_score, wratio_score)

        # Calculate guard signals
        len_ratio = min(len(norm_src), len(norm_tgt)) / max(len(norm_src), len(norm_tgt)) if max(len(norm_src), len(norm_tgt)) > 0 else 1

        src_tokens = set(norm_src.split())
        tgt_tokens = set(norm_tgt.split())
        overlap = src_tokens & tgt_tokens
        union = src_tokens | tgt_tokens
        token_overlap = len(overlap) / len(union) if union else 0

        # Apply penalties based on suspicious signals
        if token_overlap == 0:
            base_score *= 0.55  # Heavy penalty - no shared words
        elif token_overlap < 0.3:
            if len_ratio < 0.6:
                base_score *= 0.6  # Both signals bad
            else:
                base_score *= 0.75  # Just token overlap bad
        elif len_ratio < 0.5:
            base_score *= 0.8  # Just length ratio bad

        # Floor at 70% - anything below is noise
        if base_score < 70:
            return 0.0, 'no_match'

        return round(base_score, 1), 'fuzzy'

    def _detect_type(self, sample_val: str, key_name: str) -> str:

        """Heuristic to determine data type."""
        key_lower = key_name.lower()
        val_str = str(sample_val)
        
        if "web" in key_lower or "url" in key_lower or "http" in val_str:
            return "WEBSITE"
        if "email" in key_lower or "@" in val_str:
            return "EMAIL"
        if "phone" in key_lower or "mobile" in key_lower:
            return "PHONE"
        if "id" in key_lower and len(val_str) > 10 and any(c.isdigit() for c in val_str):
            return "ID"
        return "TEXT"
        
    def _resolve_best_match(self, candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Resolves multiple candidates to a single best match using heuristics.
        Strategy: Recency (LastModifiedDate) > Completeness (Field Count) > First Found
        """
        if not candidates:
            return {}
        if len(candidates) == 1:
            return candidates[0]
            
        # Tie-breaker: LastModifiedDate
        try:
            # Sort by LastModifiedDate descending (newest first)
            # Handle potential missing dates or bad formats gracefully
            return sorted(
                candidates, 
                key=lambda x: str(x.get("LastModifiedDate", "")), 
                reverse=True
            )[0]
        except Exception:
            # Fallback: Just return the first one
            return candidates[0]

    def match_records(self, source_data: List[Dict[str, Any]], target_data: List[Dict[str, Any]], match_key: str, target_object: str, strategy_override: str = None) -> List[MatchResult]:
        results = []
        
        # 1. Detect Strategy
        if strategy_override:
            data_type = strategy_override
            print(f"🧠 Match Intelligence: User enforced strategy '{data_type}'.")
        else:
            sample_val = source_data[0].get(match_key, "") if source_data else ""
            data_type = self._detect_type(sample_val, match_key)
            print(f"🧠 Match Intelligence: Detected '{match_key}' as {data_type}. Applying optimized strategy.")

        # 2. Build Indexes
        # Primary Index (ID Lookup)
        id_map = {r["Id"]: r for r in target_data if "Id" in r}
        
        # Match Key Index (Handling Duplicates via Lists)
        target_map = defaultdict(list)
        for r in target_data:
            if match_key in r:
                key = str(r[match_key]).lower()
                target_map[key].append(r)
        
        # secondary indexes
        domain_map = defaultdict(list)
        phone_map = defaultdict(list)
        # Performance: Blocking Map for Fuzzy Matching (First Char -> List of Keys)
        blocking_map = defaultdict(list)
        
        for key in target_map.keys():
            if key:
                blocking_map[key[0]].append(key)

        # NORMALIZED INDEX for company name matching (TEXT type)
        # Maps normalized company name → list of records
        normalized_map = defaultdict(list)
        normalized_blocking_map = defaultdict(list)
        if data_type == "TEXT":
            for r in target_data:
                if match_key in r:
                    norm_key = self._normalize_company(str(r[match_key]))
                    if norm_key:
                        normalized_map[norm_key].append(r)
            for norm_key in normalized_map.keys():
                if norm_key:
                    normalized_blocking_map[norm_key[0]].append(norm_key)
            print(f"📊 Built normalized index: {len(normalized_map)} unique normalized names")

        # Enhanced website indexes for intelligent matching
        root_domain_map = defaultdict(list)  # root domain → records (for subdomain matching)
        email_domain_index = defaultdict(list)  # email domains in target data

        if data_type == "WEBSITE":
            for r in target_data:
                if match_key in r:
                    info = self._normalize_domain_deep(str(r[match_key]))
                    if info.is_valid:
                        # Index by full normalized domain
                        domain_map[info.full_domain].append(r)
                        # Index by root domain (for subdomain matching)
                        if info.root_domain:
                            root_domain_map[info.root_domain].append(r)

            # Also build email domain index for cross-signal matching
            email_domain_index = self._build_email_domain_index(target_data)

            print(f"📊 Website Index: {len(domain_map)} full domains, {len(root_domain_map)} root domains, {len(email_domain_index)} email domains")

        elif data_type == "PHONE":
             for r in target_data:
                if match_key in r:
                    # Right-to-Left Strategy: Index by last 10 digits
                    # This handles +1 prefixes, country codes, etc. by focusing on the subscriber+area part
                    norm = self._normalize_phone(str(r[match_key]))
                    key = norm[-10:]
                    phone_map[key].append(r)

        for source_rec in tqdm(source_data, desc="🔍 Matching records", unit="rec"):
            if match_key not in source_rec:
                results.append(MatchResult(source_record=source_rec, match_candidate={}, score=0.0, confidence_tier="No Match", match_type="exact"))
                continue
                
            source_val = str(source_rec[match_key])
            source_lower = source_val.lower().strip()
            
            # --- 🚀 EVOLUTION ENGINE: CHECK MEMORY FIRST ---
            past_id = self.evolution.recall(source_val, match_key, target_object)
            if past_id and past_id in id_map:
                results.append(MatchResult(
                    source_record=source_rec,
                    match_candidate=id_map[past_id],
                    score=100.0,
                    confidence_tier="100% Match",
                    evolution_match=True,
                    match_type="memory"
                ))
                continue

            # --- STRATEGY: EXACT ---
            if source_lower in target_map:
                candidates = target_map[source_lower]
                best_match = self._resolve_best_match(candidates)
                results.append(MatchResult(
                    source_record=source_rec,
                    match_candidate=best_match,
                    score=100.0,
                    confidence_tier="100% Match",
                    match_count=len(candidates),
                    match_type="exact"
                ))
                continue

            # --- STRATEGY: NORMALIZED EXACT (for TEXT type) ---
            # Handles "Acme, Inc." vs "Acme Inc" and "The Coca-Cola Company" vs "Coca Cola"
            if data_type == "TEXT":
                source_normalized = self._normalize_company(source_val)
                if source_normalized and source_normalized in normalized_map:
                    candidates = normalized_map[source_normalized]
                    best_match = self._resolve_best_match(candidates)
                    results.append(MatchResult(
                        source_record=source_rec,
                        match_candidate=best_match,
                        score=98.0,  # 2% penalty for needing normalization
                        confidence_tier="High",
                        match_count=len(candidates),
                        match_type="normalized"
                    ))
                    continue


            # --- STRATEGY: TYPE SPECIFIC ---
            candidates = []
            score = 0.0
            match_type = "normalized"

            if data_type == "WEBSITE":
                # Enhanced website matching with tiered intelligence
                src_info = self._normalize_domain_deep(source_val)

                if src_info.is_valid:
                    # Tier 1: Exact normalized full domain match (100%)
                    if src_info.full_domain in domain_map:
                        candidates = domain_map[src_info.full_domain]
                        score = WEBSITE_SCORING["exact_normalized"]
                        match_type = "exact_normalized"

                    # Tier 2: Root domain match - different subdomain (95%)
                    elif src_info.root_domain and src_info.root_domain in root_domain_map:
                        candidates = root_domain_map[src_info.root_domain]
                        score = WEBSITE_SCORING["root_domain_match"]
                        match_type = "root_domain_match"

                    # Tier 3: Typo tolerance on root domain (88%/82%)
                    else:
                        best_typo_score = 0.0
                        best_typo_candidates = []
                        best_typo_type = "no_match"

                        for tgt_root in root_domain_map.keys():
                            typo_score, typo_type = self._domain_typo_score(src_info.root_domain, tgt_root)
                            if typo_score > best_typo_score:
                                best_typo_score = typo_score
                                best_typo_candidates = root_domain_map[tgt_root]
                                best_typo_type = typo_type

                        if best_typo_score > 0:
                            candidates = best_typo_candidates
                            score = best_typo_score
                            match_type = best_typo_type

                    # Tier 4: Email domain correlation - cross-signal (85%)
                    if not candidates and src_info.root_domain and src_info.root_domain in email_domain_index:
                        candidates = email_domain_index[src_info.root_domain]
                        score = WEBSITE_SCORING["email_correlation"]
                        match_type = "email_correlation"
            
            elif data_type == "PHONE":
                src_phone = self._normalize_phone(source_val)
                lookup_key = src_phone[-10:]
                if lookup_key and lookup_key in phone_map:
                    candidates = phone_map[lookup_key]
                    score = 95.0

            
            elif data_type == "EMAIL":
                if "@" in source_val:
                    parts = source_val.lower().split("@", 1)
                    src_local, src_domain = parts[0], parts[1]
                    # Look for candidates with same local part
                    for target_key, target_cands in target_map.items():
                        if "@" in target_key:
                            t_parts = target_key.lower().split("@", 1)
                            tgt_local, tgt_domain = t_parts[0], t_parts[1]
                            
                            if src_local == tgt_local:
                                # Calculate score based on domain similarity
                                d_score = fuzz.ratio(src_domain, tgt_domain)
                                if d_score >= 80:
                                    candidates = target_cands
                                    score = d_score
                                break # Found the local part, stop searching keys
                
                # If we found a candidate via email logic, skip general fuzzy fallback
                if candidates:
                    pass

            if candidates:
                best_match = self._resolve_best_match(candidates)
                results.append(MatchResult(
                    source_record=source_rec,
                    match_candidate=best_match,
                    score=score,
                    confidence_tier="100% Match" if score >= 99 else ("High" if score >= 90 else "Med" if score >= 80 else "Low"),
                    match_count=len(candidates),
                    match_type=match_type
                ))
                continue

            # --- STRATEGY: HARDENED FUZZY FALLBACK ---
            # Uses multi-signal matching with false positive guards
            match_type = "fuzzy"
            if score == 0.0 and data_type != "EMAIL":
                # Performance Optimization: Blocking by first character
                if data_type == "TEXT":
                    source_for_fuzzy = self._normalize_company(source_val)
                    first_char = source_for_fuzzy[0] if source_for_fuzzy else ""
                    candidate_pool = normalized_blocking_map.get(first_char, [])
                    use_normalized_lookup = True
                else:
                    source_for_fuzzy = source_lower
                    first_char = source_lower[0] if source_lower else ""
                    candidate_pool = blocking_map.get(first_char, [])
                    use_normalized_lookup = False

                # For TEXT type, use hardened multi-signal matching
                if data_type == "TEXT" and candidate_pool:
                    best_score = 0.0
                    best_match_key = None
                    best_match_type = "no_match"

                    # Evaluate each candidate with hardened scoring
                    for candidate_key in candidate_pool:
                        h_score, h_type = self._hardened_fuzzy_score(source_for_fuzzy, candidate_key)
                        if h_score > best_score:
                            best_score = h_score
                            best_match_key = candidate_key
                            best_match_type = h_type

                    if best_score > score:
                        score = best_score
                        match_type = best_match_type
                        if use_normalized_lookup:
                            candidates = normalized_map.get(best_match_key, [])
                        else:
                            candidates = target_map.get(best_match_key, [])

                # For non-TEXT types, use standard fuzzy (IDs need strict matching)
                elif data_type != "TEXT" and candidate_pool:
                    scorer = fuzz.Ratio if data_type == "ID" else fuzz.WRatio
                    match = process.extractOne(source_for_fuzzy, candidate_pool, scorer=scorer)

                    if match:
                        best_match_key, f_score, _ = match

                        # Website sanity check - STRICT TLD enforcement
                        if data_type == "WEBSITE" and f_score >= 70:
                            cands = target_map[best_match_key]
                            cand = cands[0]
                            src_info = self._normalize_domain_deep(source_val)
                            tgt_info = self._normalize_domain_deep(str(cand[match_key]))

                            # TLD MUST match exactly (google.com != google.org)
                            if src_info.tld != tgt_info.tld:
                                f_score = 0  # Kill the match - different TLDs are different sites
                            # Even with same TLD, domains must match after normalization
                            elif src_info.full_domain != tgt_info.full_domain and src_info.root_domain != tgt_info.root_domain:
                                f_score -= 30  # Heavy penalty for different domains

                        if f_score > score and f_score >= 70:  # Raised floor from 60 to 70
                            score = f_score
                            candidates = target_map.get(best_match_key, [])

            # Final Tiering (removed 60-79% "Low" band)
            if score >= 99.0:
                tier = "100% Match"
            elif score >= 90.0:
                tier = "High"
            elif score >= 80.0:
                tier = "Med"
            elif score >= 70.0:
                tier = "Low"
            else:
                tier = "No Match"

            best_match = self._resolve_best_match(candidates) if candidates else {}

            results.append(MatchResult(
                source_record=source_rec,
                match_candidate=best_match,
                score=score,
                confidence_tier=tier,
                match_count=len(candidates),
                match_type=match_type if candidates else "exact"
            ))
            
        return results

    def build_safe_currency_query(self, fields: List[str], sobject: str, where_clause: str = "") -> str:
        """
        Build a SOQL query with currency fields automatically wrapped.

        Use this for ad-hoc queries to ensure multi-currency safety.

        Args:
            fields: List of field API names to select
            sobject: Salesforce object name (e.g., "Opportunity")
            where_clause: Optional WHERE clause (without the WHERE keyword)

        Returns:
            Safe SOQL query string with convertCurrency() on currency fields

        Example:
            >>> ninja.build_safe_currency_query(
            ...     ["Id", "Name", "Amount"],
            ...     "Opportunity",
            ...     "StageName = 'Closed Won'"
            ... )
            "SELECT Id, Name, convertCurrency(Amount) Amount FROM Opportunity WHERE StageName = 'Closed Won'"
        """
        wrapped_fields, currency_detected = self._wrap_currency_fields_for_soql(fields)

        if currency_detected:
            print(f"💰 Currency fields wrapped: {currency_detected}")

        query = f"SELECT {', '.join(wrapped_fields)} FROM {sobject}"

        if where_clause:
            query += f" WHERE {where_clause}"

        return query

    def validate_query_currency_safety(self, soql: str) -> List[str]:
        """
        Validate that a SOQL query properly handles currency fields.

        Args:
            soql: The SOQL query string to validate

        Returns:
            List of validation issues. Empty list means query is safe.

        Example:
            >>> issues = ninja.validate_query_currency_safety(
            ...     "SELECT Amount FROM Opportunity"
            ... )
            >>> if issues:
            ...     print("WARNING:", issues)
        """
        return validate_soql_currency(soql)

    def get_valid_objects(self) -> List[str]:
        """Fetch all valid SObject names via adapter."""
        return self.sf.get_all_objects()

    def get_field_labels(self, sobject: str) -> Dict[str, str]:
        """Fetch field labels for intent translation."""
        if hasattr(self.sf, "get_field_labels"):
            return self.sf.get_field_labels(sobject)
        return {}

    def plan_mission(self, intent: Intent, source_headers: List[str], source_data: List[Dict[str, Any]] = None, strategy_override: str = None) -> str:
        """
        Generates a human-readable mission plan using MissionBrief.
        Analyzes source data to propose a specific matching strategy.
        """
        # 1. Resolve Source Mapping
        source_map = {f: f for f in intent.match_fields}

        # 2. Analyze Data Type & Strategy
        strategy_notes = []
        if source_data and intent.match_fields:
            key = intent.match_fields[0]
            
            if strategy_override:
                dtype = strategy_override
            else:
                sample_val = source_data[0].get(key, "")
                dtype = self._detect_type(sample_val, key)
            
            if dtype == "WEBSITE":
                strategy_notes.append(f"Detected {dtype} data. \n   👉 Strategy: Domain Extraction (stripping http/www/paths).")
                strategy_notes.append("   ⚖️  Rubric:")
                strategy_notes.append("      [100%] Exact character match.")
                strategy_notes.append("      [High] Domain match (e.g. 'google.com' == 'www.google.com'). Protocol ignored.")
                strategy_notes.append("      [Med ] Fuzzy match > 80% but domains differ (Penalty applied).")
                strategy_notes.append("      [Low ] Weak textual similarity.")
                
            elif dtype == "PHONE":
                strategy_notes.append(f"Detected {dtype} data. \n   👉 Strategy: Numeric Normalization (Digits Only).")
                strategy_notes.append("   ⚖️  Rubric:")
                strategy_notes.append("      [100%] Exact sequence match (e.g. '555-1234' == '5551234').")
                strategy_notes.append("      [High] Last 10 digits match (ignoring country code).")
                strategy_notes.append("      [Low ] Partial substring match.")
                
            elif dtype == "ID":
                strategy_notes.append(f"Detected {dtype} data. \n   👉 Strategy: Strict Identity Match.")
                strategy_notes.append("   ⚖️  Rubric:")
                strategy_notes.append("      [100%] Exact match.")
                strategy_notes.append("      [High] Case-insensitive match.")
                strategy_notes.append("      [No Match] Any character difference (Fuzzy matching disabled for safety).")
                
            elif dtype == "EMAIL":
                strategy_notes.append(f"Detected {dtype} data. \n   👉 Strategy: Email Structure Analysis.")
                strategy_notes.append("   ⚖️  Rubric:")
                strategy_notes.append("      [100%] Exact match.")
                strategy_notes.append("      [High] Case-insensitive match.")
                strategy_notes.append("      [Med ] User matches, Domain typo.")
                
            else:
                strategy_notes.append(f"Detected {dtype} data. \n   👉 Strategy: Standard Text Matching.")
                strategy_notes.append("   🌊 Waterfall Logic:")
                strategy_notes.append("      1. 🧠 Memory Check: Check 'Evolution Engine' for past human approvals.")
                strategy_notes.append("      2. 🎯 Exact Match: Case-insensitive string comparison.")
                strategy_notes.append("      3. ⚡️ Optimization: 'First-Letter Blocking' to handle large datasets.")
                strategy_notes.append("      4. 〰️ Fuzzy Fallback: WRatio > 60% (if Block allows).")

        labels = {}
        if hasattr(self.sf, "get_field_labels"):
            labels = self.sf.get_field_labels(intent.target_object)

        # 4. Generate Brief
        brief = MissionBrief(intent, labels, source_map)
        display = brief.generate_display()
        
        # Inject Strategy
        if strategy_notes:
            display += "\n🧠 Match Logic:\n   " + "\n   ".join(strategy_notes)
            
        return display

    async def prepare_mission(self, source_data: List[Dict[str, Any]], intent: Intent, strategy_override: str = None) -> List[StagingRecord]:
        """Orchestrates the data pull and matching based on intent."""
        self._require_sf("Mission preparation")

        # 1. Schema Validation & Auto-Correction
        print(f"🔍 Validating Schema for {intent.target_object}...")
        self.validate_intent_schema(intent)

        # 2. RevOps Standardization
        print("🧹 Standardizing Source Data (States, Countries, Titles)...")
        source_data = self.standardizer.standardize_batch(source_data)

        # 3. Build SOQL
        # Ensure we always have Id and LastModifiedDate for matching/tie-breaking
        required_fields = ["Id", "LastModifiedDate"]

        # Auto-include object-specific fields (e.g., Ultimate Parent for Account)
        auto_fields = self.OBJECT_AUTO_FIELDS.get(intent.target_object, [])
        if auto_fields:
            print(f"📋 Auto-including {len(auto_fields)} standard fields for {intent.target_object}")

        # Handle cases where match/enrich fields might be labels or slightly off
        fields = list(set(required_fields + intent.match_fields + intent.enrich_fields + auto_fields))

        # 🚨 CURRENCY SAFETY: Wrap currency fields with convertCurrency()
        # This prevents the multi-currency bug where INR/EUR values get summed as USD
        wrapped_fields, currency_fields_detected = self._wrap_currency_fields_for_soql(fields)

        if currency_fields_detected:
            print(f"💰 Currency fields detected: {currency_fields_detected}")
            print(f"   ⚠️  Auto-wrapping with convertCurrency() for multi-currency safety")

        soql = f"SELECT {', '.join(wrapped_fields)} FROM {intent.target_object}"
        
        # 4. Fetch Live Data
        print(f"📡 Querying Salesforce: {soql}")
        # Use query_all to handle >50k records (Bulk API switch)
        target_data = self.sf.query_all(soql)
        print(f"✅ Fetched {len(target_data)} records.")

        # 5. Resolve Match Key
        intent_match_key = intent.match_fields[0]
        source_keys = list(source_data[0].keys())
        
        final_source_key = intent_match_key
        if intent_match_key not in source_keys:
            print(f"⚠️  Match key '{intent_match_key}' not found in source. Attempting auto-map...")
            best_col, score, _ = process.extractOne(intent_match_key, source_keys)
            if score > 70:
                print(f"👉  Mapped '{intent_match_key}' -> '{best_col}'")
                final_source_key = best_col
            else:
                raise KeyError(
                    f"❌ Could not find column '{intent_match_key}' in source file.\n"
                    f"   📋 Available columns: {source_keys}\n"
                    "   👉 Verify your match field exists in the source file."
                )

        # 6. Match
        if final_source_key != intent_match_key:
            remapped_source = []
            for row in source_data:
                new_row = row.copy()
                new_row[intent_match_key] = row[final_source_key]
                remapped_source.append(new_row)
            source_for_matching = remapped_source
        else:
            source_for_matching = source_data

        matches = self.match_records(source_for_matching, target_data, intent_match_key, intent.target_object, strategy_override)

        # 7. Convert to Staging Records + Predictive Actions
        staging = []
        for m in matches:
            # PREDICTIVE LOGIC: 
            # If 100% or High match, pre-set to MERGE. User can still override in Excel.
            predicted_action = "SKIP"
            if m.confidence_tier in ["100% Match", "High"]:
                predicted_action = "MERGE"
                
            staging.append(StagingRecord(
                source_data=m.source_record,
                match_candidate=m.match_candidate,
                score=m.score,
                confidence_tier=m.confidence_tier,
                match_count=m.match_count,
                evolution_match=m.evolution_match,
                match_type=m.match_type,
                action=predicted_action,
                status="PENDING"
            ))
        
        return staging


    def validate_intent_schema(self, intent: Intent):
        """
        Verifies fields against Salesforce metadata.
        Auto-corrects minor casing or label vs api name issues.
        """
        if not hasattr(self.sf, "describe"):
            return
            
        fields_meta = self.sf.describe(intent.target_object)
        if not fields_meta:
            print(f"⚠️  Could not fetch metadata for {intent.target_object}. Skipping validation.")
            return
            
        valid_api_names = {f["name"].lower(): f["name"] for f in fields_meta}
        valid_labels = {f["label"].lower(): f["name"] for f in fields_meta}
        
        # Hardcoded RevOps Synonyms (The "Name" Rule)
        synonyms = {
            "account": "Name",
            "company": "Name",
            "company name": "Name",
            "account name": "Name",
            "organization": "Name",
            "email address": "Email",
            "phone number": "Phone"
        }
        
        def check_and_fix(field_list):
            new_list = []
            for f in field_list:
                f_lower = f.lower()
                
                # 0. Synonym Check (Priority 1)
                if f_lower in synonyms:
                    corrected = synonyms[f_lower]
                    # Only apply if it's valid for this object
                    if corrected.lower() in valid_api_names:
                        print(f"   🔧 Auto-corrected: '{f}' -> '{corrected}' (RevOps Synonym)")
                        new_list.append(corrected)
                        continue

                # 1. Exact API Match (case-insensitive)
                if f_lower in valid_api_names:
                    new_list.append(valid_api_names[f_lower])
                # 2. Label Match
                elif f_lower in valid_labels:
                    corrected = valid_labels[f_lower]
                    print(f"   🔧 Auto-corrected: '{f}' (Label) -> '{corrected}' (API Name)")
                    new_list.append(corrected)
                # 3. Fuzzy Match Fallback
                else:
                    match = process.extractOne(f_lower, list(valid_api_names.keys()))
                    if match:
                        best_match, score, _ = match
                        if score > 85:
                            corrected = valid_api_names[best_match]
                            print(f"   🔧 Auto-corrected: '{f}' -> '{corrected}' (Fuzzy Match)")
                            new_list.append(corrected)
                        else:
                            print(f"   ❌ Field '{f}' not found on {intent.target_object}. Removing from mission.")
                    else:
                        print(f"   ❌ Field '{f}' not found on {intent.target_object}. Removing from mission.")

            return new_list

        intent.match_fields = check_and_fix(intent.match_fields)
        intent.enrich_fields = check_and_fix(intent.enrich_fields)

        if not intent.match_fields:
            raise ValueError(
                f"❌ Mission Aborted: No valid match fields found for {intent.target_object}\n"
                "   👉 The fields you specified don't exist on this Salesforce object.\n"
                "   👉 Try using standard fields like 'Name', 'Website', or 'Email'."
            )

    def query_natural(self, command: str, output_path: str = None) -> pd.DataFrame:
        """
        Execute a natural language query against Salesforce.
        No source file needed - pure data pull mode.

        Args:
            command: Natural language query (e.g., "All AMER Accounts with ARR over 100k")
            output_path: Optional path for CSV/Excel output

        Returns:
            DataFrame with query results
        """
        from rsi.core.intent_parser import IntentParser, QueryIntent

        self._require_sf("Query mode")

        # 1. Parse natural language into QueryIntent
        print(f"🧠 Parsing: \"{command}\"")
        parser = IntentParser()
        valid_objects = self.get_valid_objects()

        # Get field labels for better parsing
        field_labels = {}
        for obj in ["Account", "Opportunity", "Contact", "Lead"]:
            if obj in valid_objects:
                try:
                    field_labels.update(self.get_field_labels(obj))
                except Exception:
                    pass

        intent = parser.parse_query_command(command, valid_objects, field_labels)

        print(f"📋 Parsed Intent:")
        print(f"   Object: {intent.target_object}")
        print(f"   Where: {intent.where_clause or '(none)'}")
        print(f"   Order: {intent.order_by or '(none)'}")
        print(f"   Limit: {intent.limit or 'unlimited'}")
        print(f"   Reasoning: {intent.reasoning}")

        # 2. Build field list
        # Start with user-specified fields
        fields = list(intent.select_fields) if intent.select_fields else []

        # Always include Id and Name
        required_fields = ["Id", "Name"]
        for f in required_fields:
            if f not in fields:
                fields.append(f)

        # Add object-specific auto-fields
        auto_fields = self.OBJECT_AUTO_FIELDS.get(intent.target_object, [])
        if auto_fields:
            print(f"📋 Auto-including {len(auto_fields)} standard {intent.target_object} fields")
            for f in auto_fields:
                if f not in fields:
                    fields.append(f)

        # 3. Wrap currency fields
        wrapped_fields, currency_detected = self._wrap_currency_fields_for_soql(fields)
        if currency_detected:
            print(f"💰 Currency fields wrapped: {currency_detected}")

        # 4. Build SOQL
        soql = f"SELECT {', '.join(wrapped_fields)} FROM {intent.target_object}"

        if intent.where_clause:
            soql += f" WHERE {intent.where_clause}"

        if intent.order_by:
            soql += f" ORDER BY {intent.order_by}"

        if intent.limit > 0:
            soql += f" LIMIT {intent.limit}"

        print(f"\n📡 SOQL: {soql[:200]}{'...' if len(soql) > 200 else ''}")

        # 5. Execute query
        print("🔍 Executing query...")
        try:
            records = self.sf.query_all(soql)
        except Exception as e:
            raise RuntimeError(f"❌ Query failed: {e}")

        print(f"✅ Retrieved {len(records)} records")

        if not records:
            return pd.DataFrame()

        # 6. Flatten nested records (Owner.Name, RecordType.Name, etc.)
        flattened = []
        for rec in records:
            flat_rec = self._flatten_dict(rec)
            # Remove Salesforce metadata
            flat_rec = {k: v for k, v in flat_rec.items() if 'attributes' not in k}
            flattened.append(flat_rec)

        df = pd.DataFrame(flattened)

        # 7. Export if output path specified
        if output_path:
            output_dir = os.path.dirname(output_path)
            if output_dir and not os.path.exists(output_dir):
                os.makedirs(output_dir)

            if output_path.endswith('.xlsx'):
                df.to_excel(output_path, index=False, engine='xlsxwriter')
            else:
                df.to_csv(output_path, index=False)

            print(f"📂 Saved to: {output_path}")

        return df

    def query_soql(self, soql: str, output_path: str = None) -> pd.DataFrame:
        """
        Execute a raw SOQL query (power user mode).

        Args:
            soql: Raw SOQL query string
            output_path: Optional path for CSV/Excel output

        Returns:
            DataFrame with query results
        """
        self._require_sf("SOQL query mode")

        # Validate currency safety
        issues = self.validate_query_currency_safety(soql)
        if issues:
            print(f"⚠️  Currency Safety Warnings:")
            for issue in issues:
                print(f"   - {issue}")

        print(f"📡 Executing: {soql[:200]}{'...' if len(soql) > 200 else ''}")

        records = self.sf.query_all(soql)
        print(f"✅ Retrieved {len(records)} records")

        if not records:
            return pd.DataFrame()

        # Flatten nested records
        flattened = []
        for rec in records:
            flat_rec = self._flatten_dict(rec)
            flat_rec = {k: v for k, v in flat_rec.items() if 'attributes' not in k}
            flattened.append(flat_rec)

        df = pd.DataFrame(flattened)

        if output_path:
            output_dir = os.path.dirname(output_path)
            if output_dir and not os.path.exists(output_dir):
                os.makedirs(output_dir)

            if output_path.endswith('.xlsx'):
                df.to_excel(output_path, index=False, engine='xlsxwriter')
            else:
                df.to_csv(output_path, index=False)

            print(f"📂 Saved to: {output_path}")

        return df