# Data Ninja - RevOps Salesforce Agent for Claude Code

A sovereign RevOps tool that connects Claude Code to your Salesforce org. Query SFDC with natural language, match external datasets against your CRM, deduplicate files, and run data health audits -- all from the command line.

## What It Does

| Mode | Description | Example |
|------|-------------|---------|
| **Query** | Pull data from Salesforce using natural language or raw SOQL | `ninja query "All open opportunities closing this quarter"` |
| **Match** | Fuzzy-match a CSV/Excel file against SFDC records | `ninja match accounts.csv --key Website --object Account` |
| **Audit** | Health check a data file (nulls, types, distributions) | `ninja audit accounts.csv` |
| **Dedupe** | Find internal duplicates within a file | `ninja dedupe accounts.csv --key Website` |

## How It Works

```
You (natural language) --> Ollama (local LLM) --> SOQL --> Salesforce CLI --> Results
```

- **Salesforce CLI (`sf`)** handles authentication. No API keys stored in code.
- **Ollama** runs a local LLM (qwen2.5:7b) to translate natural language into SOQL.
- **Evolution Memory** (SQLite) learns from your approved matches so repeat data gets 100% accuracy.
- **Currency Safety** auto-wraps currency fields with `convertCurrency()` to prevent multi-currency data corruption.

---

## Prerequisites

1. **Salesforce CLI** (v2+)
   ```bash
   npm install -g @salesforce/cli
   sf org login web   # Authenticate to your org
   ```

2. **Python 3.10+** with [uv](https://docs.astral.sh/uv/)
   ```bash
   # Install uv if you don't have it
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

3. **Ollama** (for natural language queries)
   ```bash
   # Install Ollama: https://ollama.ai
   ollama pull qwen2.5:7b   # Primary model (best for JSON extraction)
   ```
   Ollama is optional. Without it, the tool falls back to regex parsing.

4. **Claude Code** (optional, for the slash command integration)
   ```bash
   # Install: https://docs.anthropic.com/en/docs/claude-code
   ```

---

## Quick Start

```bash
# 1. Clone this repo
git clone <your-repo-url> data-ninja
cd data-ninja

# 2. Install Python dependencies
uv sync
# OR: pip install -r requirements.txt

# 3. Verify Salesforce CLI is authenticated
sf org display --json
# Should show your org's instanceUrl and accessToken

# 4. Run interactive mode
uv run python scripts/run_data_ninja.py

# 5. Or use batch commands directly
uv run python scripts/run_data_ninja.py query "All accounts in healthcare"
uv run python scripts/run_data_ninja.py match my-data.csv --key Website --object Account
```

### Make it a global command (optional)

```bash
# Add to your PATH
chmod +x ninja
ln -sf "$(pwd)/ninja" /usr/local/bin/ninja

# Now run from anywhere:
ninja query "Top 50 accounts by revenue"
ninja match leads.csv --key Email --object Lead
```

---

## Customizing for Your Org

### Step 1: Configure Your Field Mappings

Edit `rsi/core/data_ninja.py` and update `OBJECT_AUTO_FIELDS` with your org's custom fields:

```python
OBJECT_AUTO_FIELDS = {
    "Account": [
        # Standard fields (keep these)
        "Id", "Name", "Website", "Industry", "Owner.Name",
        "RecordType.Name", "AnnualRevenue",

        # ADD YOUR CUSTOM FIELDS HERE
        # "Your_Custom_Field__c",
        # "Another_Field__c",
    ],
    "Opportunity": [
        "Id", "Name", "Account.Name", "StageName", "Amount",
        "CloseDate", "Owner.Name", "Type", "Probability",
        # ADD YOUR CUSTOM FIELDS HERE
    ],
    # Add more objects as needed
}
```

### Step 2: Configure Currency Fields

If your org uses multi-currency, edit `rsi/utils/sfdc_currency.py`:

```python
CURRENCY_FIELDS = {
    "Amount",           # Standard Opportunity Amount
    "AnnualRevenue",    # Standard Account field
    # ADD YOUR CUSTOM CURRENCY FIELDS HERE
    # "Your_ARR_Field__c",
    # "Your_TCV_Field__c",
}
```

### Step 3: Add Your SOQL Reference (Optional)

Edit `Knowledge/SFDC_SOQL_REFERENCE.md` with your org's field mappings, fiscal year rules, and common query patterns. This file is injected into context when Claude handles SFDC queries.

### Step 4: Configure the Glossary Hook (Optional)

The glossary hook auto-injects field mappings when Claude detects Salesforce-related prompts. Edit `.claude/scripts/sfdc-glossary-hook.sh` to customize trigger keywords and field mappings for your org.

---

## Usage Examples

### Natural Language Queries
```bash
ninja query "All accounts in healthcare"
ninja query "Open opportunities closing this quarter"
ninja query "Top 50 accounts by revenue"
ninja query "Contacts at Acme Corp"
```

### Raw SOQL
```bash
ninja query "SELECT Id, Name, Industry FROM Account WHERE Industry = 'Healthcare'" --soql
```

### Match External Data Against SFDC
```bash
# Match a list of companies against Accounts by website
ninja match companies.csv --key Website --object Account

# Match leads by email
ninja match event-attendees.xlsx --key Email --object Lead --enrich "Title,Phone"

# Match with a specific strategy
ninja match partners.csv --key "Company Name" --object Account --strategy TEXT
```

### Evolution Memory (Learned Matches)
```bash
# See what the system has learned
ninja evolution stats
ninja evolution list --object Account

# Remove a bad match
ninja evolution forget "wrong company name"

# View match history
ninja evolution audit
```

---

## Match Confidence Tiers

| Tier | Score | What It Means |
|------|-------|---------------|
| 100% Match | 99%+ | Exact match after normalization. Auto-approve. |
| High | 90-98% | Very likely correct. Quick review. |
| Med | 80-89% | Probably correct. Review carefully. |
| Low | 70-79% | Could be right. Verify manually. |
| No Match | <70% | No good match found. Create new or skip. |

The system uses multiple strategies depending on your match key:
- **WEBSITE**: Root domain matching, subdomain handling, typo tolerance
- **EMAIL**: Full email comparison with domain correlation
- **TEXT**: Company name normalization (strips Inc/LLC/Corp), fuzzy matching, edit distance
- **PHONE**: Digit normalization, last-10 matching
- **ID**: Exact 18-character Salesforce ID matching

---

## Matching Intelligence

### Hardened Fuzzy Matching
- **Length ratio guard**: "Apple" won't match "Applebees"
- **Token overlap guard**: "GE" won't match "GM"
- **Edit distance**: "Mircosoft" matches "Microsoft" (typo tolerance)
- **60% containment ratio**: Separates real subsidiaries from coincidental matches
- **Company name cleanup**: Strips legal suffixes (Inc, LLC, Corp, GmbH, Ltd)

### Evolution Memory
When you approve a match, the system remembers it. Next time the same source value appears, it's an instant 100% match. This means:
- First run: fuzzy matching, human review
- Second run: instant recognition, no review needed

---

## Claude Code Integration

### Slash Command

Copy `.claude/commands/ninja.md` to your Claude Code project. Then use `/ninja` in Claude Code to get inline help.

### SFDC Glossary Hook

The hook in `.claude/scripts/sfdc-glossary-hook.sh` fires when you mention Salesforce keywords in Claude Code. It injects relevant field mappings into context so Claude generates correct SOQL.

To enable it, add to your `.claude/settings.json`:

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "bash .claude/scripts/sfdc-glossary-hook.sh \"$PROMPT\" 2>/dev/null || true",
            "timeout": 3000,
            "continueOnError": true
          }
        ]
      }
    ]
  }
}
```

---

## Project Structure

```
data-ninja/
├── README.md                          # This file
├── ninja                              # CLI launcher script
├── requirements.txt                   # Python dependencies
├── pyproject.toml                     # uv/pip project config
│
├── scripts/
│   └── run_data_ninja.py              # CLI entry point (interactive + batch)
│
├── rsi/
│   ├── core/
│   │   ├── data_ninja.py              # Main engine (query, match, audit, dedupe)
│   │   ├── adapters.py                # Salesforce CLI wrapper (auth, SOQL, REST API)
│   │   ├── intent_parser.py           # Natural language -> SOQL (Ollama + regex fallback)
│   │   ├── evolution.py               # Match memory (SQLite, audit trail)
│   │   ├── sfdc_client.py             # Alternative SFDC client (simple_salesforce)
│   │   └── ...                        # Supporting modules
│   └── utils/
│       └── sfdc_currency.py           # Multi-currency safety utilities
│
├── Knowledge/
│   └── SFDC_SOQL_REFERENCE.md         # Your org's field mappings (customize this)
│
├── .claude/
│   ├── commands/ninja.md              # Slash command for Claude Code
│   └── scripts/sfdc-glossary-hook.sh  # Auto-inject SFDC context hook
│
└── data/
    ├── db/                            # SQLite databases (evolution memory, staging)
    └── outputs/                       # Query results, match files
```

---

## Troubleshooting

**"Salesforce CLI not found or not authenticated"**
- Install: `npm install -g @salesforce/cli`
- Authenticate: `sf org login web`
- Verify: `sf org display --json`

**"No models available, using regex fallback"**
- Install Ollama: https://ollama.ai
- Pull a model: `ollama pull qwen2.5:7b`
- Check it's running: `ollama list`

**Queries returning wrong data**
- Check your currency fields are wrapped with `convertCurrency()`
- Verify field API names match your org (run `sf sobject describe --sobject Account --json`)
- Update `OBJECT_AUTO_FIELDS` and `CURRENCY_FIELDS` for your org

**Match quality is low**
- Try a different match strategy: `--strategy WEBSITE` or `--strategy TEXT`
- Check evolution memory for stale mappings: `ninja evolution stats`
- Clear bad mappings: `ninja evolution forget "bad value"`
