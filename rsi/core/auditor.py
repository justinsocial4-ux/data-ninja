import pandas as pd
from typing import Dict, Any

class DataAuditor:
    """
    The 'Scanner' weapon. Profiles data quality to prevent
    garbage-in-garbage-out scenarios.
    """
    
    def profile_dataframe(self, df: pd.DataFrame) -> Dict[str, Any]:
        """Generates a comprehensive health report for the dataset."""
        report = {
            "total_rows": len(df),
            "columns": {}
        }
        
        for col in df.columns:
            stats = {
                "filled_percent": 0.0,
                "unique_count": 0,
                "top_value": None,
                "issues": []
            }
            
            # 1. Basic Stats
            non_null = df[col].dropna()
            stats["filled_percent"] = round((len(non_null) / len(df)) * 100, 1)
            stats["unique_count"] = non_null.nunique()
            
            if not non_null.empty:
                stats["top_value"] = non_null.mode()[0]
            
            # 2. Pattern Validation (Heuristics)
            col_lower = col.lower()
            if "email" in col_lower:
                invalid_emails = non_null[~non_null.astype(str).str.contains(r"^[^@]+@[^@]+\.[^@]+$", na=False)]
                if not invalid_emails.empty:
                    stats["issues"].append(f"{len(invalid_emails)} rows have invalid email format.")
            
            if "phone" in col_lower:
                # check for very short numbers
                short_phones = non_null[non_null.astype(str).str.len() < 7]
                if not short_phones.empty:
                    stats["issues"].append(f"{len(short_phones)} rows have suspicious phone numbers (<7 chars).")

            report["columns"][col] = stats
            
        return report

    def generate_report_display(self, profile: Dict[str, Any]) -> str:
        """Returns a human-readable string of the profile."""
        lines = []
        lines.append(f"📊 DATA HEALTH REPORT (Rows: {profile['total_rows']})")
        lines.append("-" * 60)
        
        for col, stats in profile["columns"].items():
            lines.append(f"📌 {col}")
            lines.append(f"   - Filled: {stats['filled_percent']}% | Unique: {stats['unique_count']}")
            if stats['top_value']:
                lines.append(f"   - Top Value: '{stats['top_value']}'")
            
            if stats['issues']:
                for issue in stats['issues']:
                    lines.append(f"   ⚠️  {issue}")
            lines.append("")
            
        return "\n".join(lines)
