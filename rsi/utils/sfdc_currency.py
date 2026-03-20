"""
SFDC Currency Handling Utilities

Prevents the common bug where currency values stored in their original currency
(EUR, INR, GBP) are summed as if they were USD, causing massive data corruption.

Usage:
    from rsi.utils.sfdc_currency import (
        CURRENCY_FIELDS,
        wrap_currency_field,
        validate_soql_currency,
        build_safe_select,
        check_multi_currency
    )
"""

import re
from typing import List, Set, Optional, Tuple


# Known currency fields in your Salesforce org.
# CUSTOMIZE: Add your org's currency fields here.
CURRENCY_FIELDS: Set[str] = {
    # Standard currency fields
    "Amount",              # Opportunity Amount
    "ExpectedRevenue",     # Opportunity Expected Revenue
    "AnnualRevenue",       # Account Annual Revenue

    # ADD YOUR CUSTOM CURRENCY FIELDS HERE
    # "Your_ARR_Field__c",
    # "Your_TCV_Field__c",
    # "Your_Revenue_Field__c",
}

# Patterns that indicate a field is likely currency
CURRENCY_FIELD_PATTERNS: List[str] = [
    r".*_ARR_.*",
    r".*ARR__c$",
    r".*_TCV_.*",
    r".*TCV__c$",
    r".*_iARR_.*",
    r".*iARR__c$",
    r".*_Revenue.*",
    r".*Revenue__c$",
    r".*_Amount.*",
    r".*Amount__c$",
    r".*_Value.*",
    r".*Value__c$",
]


def is_currency_field(field_name: str) -> bool:
    """Check if a field is a known currency field or matches currency patterns."""
    if field_name in CURRENCY_FIELDS:
        return True

    for pattern in CURRENCY_FIELD_PATTERNS:
        if re.match(pattern, field_name, re.IGNORECASE):
            return True

    return False


def wrap_currency_field(field_name: str, alias: Optional[str] = None) -> str:
    """Wrap a currency field with convertCurrency() for SOQL."""
    if not alias:
        alias = field_name.replace("__c", "").lower()
    return f"convertCurrency({field_name}) AS {alias}"


def validate_soql_currency(soql: str) -> List[str]:
    """
    Validate that a SOQL query properly handles currency fields.
    Returns list of issues found. Empty list means the query is safe.
    """
    issues = []
    soql_upper = soql.upper()

    is_aggregate = "GROUP BY" in soql_upper and ("SUM(" in soql_upper or "AVG(" in soql_upper)

    for field in CURRENCY_FIELDS:
        if field.upper() in soql_upper:
            wrapped_pattern = f"CONVERTCURRENCY({field.upper()})"
            if wrapped_pattern not in soql_upper:
                sum_pattern = f"SUM({field.upper()})"
                if sum_pattern in soql_upper and is_aggregate:
                    continue

                issues.append(
                    f"{field} is a currency field but not wrapped with convertCurrency(). "
                    f"Raw values will be in original transaction currency (EUR, INR, etc)."
                )

    return issues


def build_safe_select(fields: List[str], include_id: bool = True) -> str:
    """Build a SOQL SELECT clause with currency fields properly wrapped."""
    safe_fields = []

    if include_id and "Id" not in fields:
        safe_fields.append("Id")

    for field in fields:
        if is_currency_field(field):
            alias = field.replace("__c", "").lower()
            safe_fields.append(f"convertCurrency({field}) AS {alias}")
        else:
            safe_fields.append(field)

    return ", ".join(safe_fields)


def check_multi_currency(records: List[dict], currency_field: str = "CurrencyIsoCode") -> Tuple[bool, dict]:
    """Check if a set of records contains multiple currencies."""
    currency_counts = {}
    for record in records:
        currency = record.get(currency_field, "USD")
        currency_counts[currency] = currency_counts.get(currency, 0) + 1

    return len(currency_counts) > 1, currency_counts


def validate_before_sum(field_name: str, soql_used: str) -> None:
    """
    Quick check to run before summing currency values in code.
    Raises ValueError if currency field wasn't properly converted.
    """
    if is_currency_field(field_name):
        if f"convertCurrency({field_name})" not in soql_used:
            raise ValueError(
                f"\n\n"
                f"CURRENCY CONVERSION ERROR\n"
                f"You are about to sum {field_name} but the SOQL query\n"
                f"did not use convertCurrency().\n\n"
                f"This WILL cause data corruption if any records are in\n"
                f"non-USD currencies (EUR, INR, GBP, etc).\n\n"
                f"FIX: Change your query to:\n"
                f"  SELECT convertCurrency({field_name}) AS {field_name.replace('__c', '').lower()}\n"
                f"  FROM ...\n"
            )
