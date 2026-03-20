# Data Ninja - Salesforce Agent

## Salesforce Connection

This project connects to Salesforce through the **Salesforce CLI (`sf`)**. No API keys are stored in code.

**How it works:**
1. The user authenticates once via `sf org login web` (opens browser, OAuth flow)
2. The CLI stores a session token locally (~/.sf/)
3. `rsi/core/adapters.py` calls `sf org display --json` to get the access token and instance URL
4. All SOQL queries go through the CLI or direct REST API calls using that token

**To verify the connection is live:**
```bash
sf org display --json
```
This should return `instanceUrl` and `accessToken`. If it fails, the user needs to re-authenticate.

**If the user has multiple orgs**, pass an alias:
```bash
sf org login web --alias my-prod-org
```
Then Data Ninja uses the default org, or the user can specify one.

## Data Operations Routing

When handling ANY data task, route to the right tool automatically. Never ask the user which tool to use.

| Task | Tool | How |
|------|------|-----|
| Natural language SFDC query | Data Ninja query mode | `uv run python scripts/run_data_ninja.py query "..."` |
| Raw SOQL query | Data Ninja query mode | `uv run python scripts/run_data_ninja.py query "SELECT ..." --soql` |
| Match CSV/Excel against SFDC | Data Ninja match mode | `uv run python scripts/run_data_ninja.py match file.csv --key Website --object Account` |
| File health check | Data Ninja audit mode | `uv run python scripts/run_data_ninja.py audit file.csv` |
| Find duplicates in a file | Data Ninja dedupe mode | `uv run python scripts/run_data_ninja.py dedupe file.csv --key Website` |
| SQL-style query on local CSV/Excel | `duckdb -c "..."` | Fastest for joins, aggregations, GROUP BY |
| Quick column filter on CSV | `csvcut` / `csvgrep` (csvkit) | One-liners, proper quoting |
| JSON parsing | `jq` | Standard for nested structures |

## Currency Safety (CRITICAL)

If the org uses multi-currency, ALL currency fields MUST be wrapped with `convertCurrency()` in SOQL.

```sql
-- WRONG: raw values in mixed currencies (EUR, INR, GBP summed as if USD)
SELECT SUM(Amount) FROM Opportunity

-- RIGHT: converted to corporate currency
SELECT SUM(convertCurrency(Amount)) FROM Opportunity
```

Known currency fields are defined in `rsi/utils/sfdc_currency.py`. If a query touches money fields, check that file first.

## Field Mappings

The user's org-specific field mappings live in two places:
- `Knowledge/SFDC_SOQL_REFERENCE.md` - human-readable reference with fiscal year rules, common patterns
- `Knowledge/glossary.json` - machine-readable field mappings used by the glossary hook
- `rsi/core/data_ninja.py` - `OBJECT_AUTO_FIELDS` dict defines default fields per object

When writing SOQL, ALWAYS check these files for the correct API field names. Do not guess field names. If a field isn't listed, use `sf sobject describe --sobject <Object> --json` to look it up.

## Hard Rules

- NEVER use `cut`, `awk`, or `grep` to parse CSVs. Quoted fields with commas will break.
- NEVER write a Python script when a CLI one-liner works.
- NEVER hardcode SOQL LIMIT unless the user asks for a sample. Use pagination for full pulls.
- NEVER guess Salesforce field names. Look them up.
- Before summing any currency field, verify it was queried with `convertCurrency()`.
