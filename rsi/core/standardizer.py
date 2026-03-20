from typing import Dict, Any, List

class RevOpsStandardizer:
    """
    Standardizes messy RevOps data (States, Countries, Job Titles) 
    to ensure routing and territory assignment work perfectly.
    """
    
    # Industry Standard Mappings
    US_STATES = {
        "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
        "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
        "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
        "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
        "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO",
        "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ",
        "new mexico": "NM", "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH",
        "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
        "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
        "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
        "calif": "CA", "cali": "CA", "tex": "TX", "fla": "FL", "mass": "MA", "penn": "PA", "wash": "WA"
    }

    COUNTRIES = {
        "united states": "United States", "usa": "United States", "u.s.a.": "United States", "us": "United States",
        "united kingdom": "United Kingdom", "uk": "United Kingdom", "u.k.": "United Kingdom", "great britain": "United Kingdom",
        "canada": "Canada", "germany": "Germany", "france": "France", "japan": "Japan"
    }

    def standardize_record(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """Apply normalization rules to a single record."""
        clean_record = record.copy()
        
        for key, val in clean_record.items():
            if not isinstance(val, str):
                continue
            
            k_lower = key.lower()
            v_lower = val.lower().strip()
            
            # 1. State Normalization
            if "state" in k_lower or "province" in k_lower:
                if v_lower in self.US_STATES:
                    clean_record[key] = self.US_STATES[v_lower]
                elif len(val) > 2 and v_lower.replace(".", "") in self.US_STATES:
                    clean_record[key] = self.US_STATES[v_lower.replace(".", "")]

            # 2. Country Normalization
            elif "country" in k_lower:
                if v_lower in self.COUNTRIES:
                    clean_record[key] = self.COUNTRIES[v_lower]
            
            # 3. Clean whitespace/junk
            else:
                clean_record[key] = val.strip()
                
        return clean_record

    def standardize_batch(self, data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [self.standardize_record(r) for r in data]
