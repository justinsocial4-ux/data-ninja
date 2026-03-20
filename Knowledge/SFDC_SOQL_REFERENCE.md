# SFDC SOQL Reference - Customize for Your Org

This file is loaded into Claude's context when handling Salesforce queries.
Fill it in with your org's specific field mappings, fiscal year rules, and common patterns.

## Date Translation Protocol

Define your fiscal year start so Claude translates date phrases correctly.

```
# CUSTOMIZE: Set your fiscal year start month
# Example: If your FY starts February 1st:
# "this year" -> THIS_FISCAL_YEAR
# "last quarter" -> LAST_FISCAL_QUARTER

Fiscal Year Start: [MONTH]
```

**Rule:** When the user says "this year" or "last quarter", always use FISCAL date literals
unless they explicitly say "calendar."

## Field Mappings

Add your org's most-used fields here. This prevents Claude from guessing field names.

| Field API Name (SOQL) | Label | Type | Object |
|---|---|---|---|
| `Id` | Record ID | String | All |
| `Name` | Name | String | All |
| `Industry` | Industry | Picklist | Account |
| `AnnualRevenue` | Annual Revenue | Currency | Account |
| `Amount` | Amount | Currency | Opportunity |
| `StageName` | Stage | Picklist | Opportunity |
| `CloseDate` | Close Date | Date | Opportunity |
| `Owner.Name` | Owner Name | String | All |
<!-- ADD YOUR CUSTOM FIELDS BELOW -->
<!-- | `Your_Field__c` | Your Label | Type | Object | -->

## Currency Protocol

If your org uses multi-currency, Claude must wrap currency fields with `convertCurrency()`.

**Currency Fields in Your Org:**
- `Amount` (Opportunity)
- `AnnualRevenue` (Account)
<!-- ADD YOUR CUSTOM CURRENCY FIELDS -->
<!-- - `Your_ARR_Field__c` (Opportunity) -->

**Decision Logic:**
1. If field type is Currency: MUST wrap with `convertCurrency(...)`
2. If field type is Double or String: query RAW (no conversion)

**Example:**
```sql
-- WRONG (raw currency values in mixed currencies):
SELECT SUM(Amount) FROM Opportunity

-- RIGHT (converted to corporate currency):
SELECT SUM(convertCurrency(Amount)) FROM Opportunity
```

## Common Query Patterns

Add your team's most-used queries here for quick reference.

```sql
-- Open pipeline
SELECT Id, Name, Amount, StageName, CloseDate
FROM Opportunity
WHERE IsClosed = false

-- Accounts by industry
SELECT Id, Name, Industry, AnnualRevenue
FROM Account
WHERE Industry = 'Healthcare'
ORDER BY AnnualRevenue DESC

-- Contacts at a specific account
SELECT Id, Name, Email, Title
FROM Contact
WHERE Account.Name = 'Acme Corp'
```
