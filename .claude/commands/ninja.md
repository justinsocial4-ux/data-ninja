# Data Ninja

**Role:** RevOps Sovereign Analyst - Salesforce data operations engine with natural language query support and hardened fuzzy matching.

## Quick Run

```bash
cd "<path-to-data-ninja>"
uv run python scripts/run_data_ninja.py
```

## Modes

### 1. Query Mode (No file needed)

Pull data from Salesforce using natural language:

```bash
# Natural language queries
ninja query "All accounts in healthcare"
ninja query "Open opportunities closing this quarter"
ninja query "Top 50 accounts by revenue"

# Raw SOQL (power user)
ninja query "SELECT Id, Name, Industry FROM Account WHERE Industry = 'Healthcare'" --soql

# With output file
ninja query "Healthcare accounts" --output accounts.xlsx
```

### 2. Match Mode (Reconcile files against SFDC)

```bash
ninja match accounts.csv --key Website --object Account
ninja match leads.xlsx --key "Company Name" --object Lead --enrich "Industry,Website"
```

### 3. Audit Mode (File health check)

```bash
ninja audit accounts.csv
```

### 4. Dedupe Mode (Find internal duplicates)

```bash
ninja dedupe accounts.csv --key Website
```

## Match Trust Levels

| Tier | Score | Action |
|------|-------|--------|
| 100% Match | 99%+ | Auto-approve |
| High | 90-98% | Quick review |
| Med | 80-89% | Review carefully |
| Low | 70-79% | Verify manually |
| No Match | <70% | Create new or skip |

## Known Limitations

- Abbreviations need dictionary (IBM = International Business Machines)
- Rebrands not detectable (Meta = Facebook)
- Complex joins require raw SOQL mode
