import subprocess
import json
import logging
import httpx
from typing import List, Dict, Any, Optional

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

class SalesforceAdapterError(Exception):
    """Base exception for Salesforce adapter issues."""
    pass

class SalesforceCLIAdapter:
    """
    Sovereign wrapper for the 'sf' CLI.
    Prioritizes local execution and security by wrapping the system's authenticated session.
    """
    
    def __init__(self, alias: Optional[str] = None):
        self.alias = alias
        self._verify_cli()
        self.session = None

    def _verify_cli(self):
        """Ensure sf CLI is installed and authenticated."""
        try:
            cmd = ["sf", "org", "display", "--json"]
            if self.alias:
                cmd.extend(["-o", self.alias])
            
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            data = json.loads(result.stdout)
            if data.get("status") != 0:
                raise SalesforceAdapterError("sf CLI reported non-zero status.")
            
            # Cache session details for direct API calls
            self.session = {
                "access_token": data['result']['accessToken'],
                "instance_url": data['result']['instanceUrl']
            }
            logger.info(f"Salesforce CLI verified. Connected to: {data['result'].get('instanceUrl')}")
        except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError) as e:
            raise SalesforceAdapterError(f"Salesforce CLI not found or not authenticated: {str(e)}")

    def query(self, soql: str) -> List[Dict[str, Any]]:
        """Execute a SOQL query and return list of records (single batch)."""
        try:
            cmd = ["sf", "data", "query", "--query", soql, "--json"]
            if self.alias:
                cmd.extend(["-o", self.alias])
            
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            data = json.loads(result.stdout)
            
            return data.get("result", {}).get("records", [])
        except subprocess.CalledProcessError as e:
            error_msg = e.stderr if e.stderr else str(e)
            raise SalesforceAdapterError(f"SOQL Query Failed: {error_msg}")
        except json.JSONDecodeError:
            raise SalesforceAdapterError("Failed to parse Salesforce CLI JSON output.")

    def query_all(self, soql: str) -> List[Dict[str, Any]]:
        """
        Execute a SOQL query and fetch ALL records using pagination (REST API).
        Bypasses CLI limits by using direct HTTP calls for nextRecordsUrl.
        """
        all_records = []
        try:
            # Initial Query via CLI
            logger.info(f"Starting query: {soql}")
            cmd = ["sf", "data", "query", "--query", soql, "--json"]
            if self.alias:
                cmd.extend(["-o", self.alias])
            
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            data = json.loads(result.stdout)
            result_data = data.get("result", {})
            records = result_data.get("records", [])
            all_records.extend(records)
            
            total_size = result_data.get("totalSize", 0)
            logger.info(f"   Fetched initial batch {len(records)}/{total_size}")
            
            # Check if pagination is needed
            next_url = result_data.get("nextRecordsUrl")
            
            if next_url:
                logger.info("   Pagination detected. Entering large data extraction loop...")
                if not self.session:
                    self._verify_cli() # Ensure we have token
                
                headers = {"Authorization": f"Bearer {self.session['access_token']}"}
                
                while next_url:
                    if next_url.startswith("http"):
                        full_url = next_url
                    else:
                        full_url = f"{self.session['instance_url']}{next_url}"
                        
                    logger.info(f"   Requesting page: {full_url}")
                    
                    # Direct API Call
                    res = httpx.get(full_url, headers=headers, timeout=30.0)
                    res.raise_for_status()
                    
                    page_data = res.json()
                    page_records = page_data.get("records", [])
                    all_records.extend(page_records)
                    
                    next_url = page_data.get("nextRecordsUrl")
                    logger.info(f"   Fetched {len(all_records)}/{total_size} records...")

            return all_records

        except Exception as e:
             raise SalesforceAdapterError(f"Query All Failed: {str(e)}")

    def query_bulk(self, soql: str) -> List[Dict[str, Any]]:
        """Execute a Bulk API 2.0 query for unlimited records."""
        # Deprecated for query_all in favor of REST pagination, but kept for fallback if needed.
        try:
            cmd = ["sf", "data", "query", "--query", soql, "--bulk", "--wait", "10", "--json"]
            if self.alias:
                cmd.extend(["-o", self.alias])
            
            logger.info("   Executing Bulk Query (this may take a moment)...")
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            data = json.loads(result.stdout)
            return data.get("result", {}).get("records", [])
        except subprocess.CalledProcessError as e:
            error_msg = e.stderr if e.stderr else str(e)
            raise SalesforceAdapterError(f"Bulk Query Failed: {error_msg}")
        except Exception as e:
            raise SalesforceAdapterError(f"Bulk Query Failed: {str(e)}")

    def update(self, sobject: str, record_id: str, data: Dict[str, Any]) -> bool:
        """Update a record using sf data update."""
        try:
            # Flatten data into key=value pairs for the CLI
            values = [f"{k}={v}" for k, v in data.items()]
            cmd = ["sf", "data", "update", "record", "--sobject", sobject, "--record-id", record_id, "--values", " ".join(values), "--json"]
            if self.alias:
                cmd.extend(["-o", self.alias])
            
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            return json.loads(result.stdout).get("status") == 0
        except Exception as e:
            logger.error(f"Update failed for {sobject} {record_id}: {str(e)}")
            return False

    def create(self, sobject: str, data: Dict[str, Any]) -> Optional[str]:
        """Create a record and return the new ID."""
        try:
            values = [f"{k}={v}" for k, v in data.items()]
            cmd = ["sf", "data", "create", "record", "--sobject", sobject, "--values", " ".join(values), "--json"]
            if self.alias:
                cmd.extend(["-o", self.alias])
            
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            resp = json.loads(result.stdout)
            if resp.get("status") == 0:
                return resp.get("result", {}).get("id")
            return None
        except Exception as e:
            logger.error(f"Creation failed for {sobject}: {str(e)}")
            return None

    def merge(self, sobject: str, master_id: str, victim_ids: List[str]) -> bool:
        """Merge records into a master record."""
        try:
            # sf data merge record --master-record-id 001... --victim-record-ids 001... --sobject Account
            cmd = ["sf", "data", "merge", "record", "--sobject", sobject, "--master-record-id", master_id, "--victim-record-ids", ",".join(victim_ids), "--json"]
            if self.alias:
                cmd.extend(["-o", self.alias])
            
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            return json.loads(result.stdout).get("status") == 0
        except Exception as e:
            logger.error(f"Merge failed for {sobject} {master_id}: {str(e)}")
            return False


    def get_field_labels(self, sobject: str) -> Dict[str, str]:
        """
        Fetch field labels for a given SObject.
        Returns a dict mapping API Name -> Label.
        """
        fields = self.describe(sobject)
        return {f["name"]: f["label"] for f in fields}

    def describe(self, sobject: str) -> List[Dict[str, Any]]:
        """Fetch full metadata for a given SObject fields."""
        try:
            cmd = ["sf", "sobject", "describe", "--sobject", sobject, "--json"]
            if self.alias:
                cmd.extend(["-o", self.alias])
            
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            data = json.loads(result.stdout)
            
            return data.get("result", {}).get("fields", [])
        except Exception as e:
            logger.error(f"Describe failed for {sobject}: {str(e)}")
            return []


    def get_all_objects(self) -> List[str]:
        """Fetch all valid SObject names from the org."""
        try:
            cmd = ["sf", "sobject", "list", "--json"]
            if self.alias:
                cmd.extend(["-o", self.alias])
            
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            data = json.loads(result.stdout)
            return data.get("result", [])
        except Exception as e:
            logger.error(f"Failed to list SObjects: {str(e)}")
            return ["Account", "Contact", "Lead", "Opportunity"] # Minimal fallbacks