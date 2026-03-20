#!/bin/bash
# SFDC Semantic Glossary Hook
# Injects relevant field mappings into context for Salesforce-related queries.
#
# HOW TO USE:
# 1. Create a glossary.json file (see template below)
# 2. Add this hook to your .claude/settings.json UserPromptSubmit hooks
# 3. When you mention Salesforce keywords, field mappings auto-inject into context
#
# GLOSSARY.JSON TEMPLATE (save to Knowledge/glossary.json):
# {
#   "entries": [
#     {
#       "term": "open pipeline",
#       "object": "Opportunity",
#       "field_api_name": "Amount",
#       "field_type": "Currency",
#       "filter": "IsClosed = false",
#       "synonyms": ["active deals", "current funnel"],
#       "description": "Sum of open opportunity amounts"
#     }
#   ]
# }

set -euo pipefail

PROMPT="${PROMPT:-$1}"
PROMPT_LOWER=$(echo "$PROMPT" | tr '[:upper:]' '[:lower:]')

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AI_CLI_ROOT="${AI_CLI_ROOT:-$(dirname "$(dirname "$SCRIPT_DIR")")}"
GLOSSARY_FILE="$AI_CLI_ROOT/Knowledge/glossary.json"

# Exit silently if no glossary
if [ ! -f "$GLOSSARY_FILE" ]; then
    exit 0
fi

# Check primary keywords
check_primary_keywords() {
    local keywords=("sfdc" "salesforce" "soql" "apex")
    for kw in "${keywords[@]}"; do
        if [[ "$PROMPT_LOWER" == *"$kw"* ]]; then
            return 0
        fi
    done
    return 1
}

# Check for object + action verb combination
check_object_action() {
    local objects=("account" "opportunity" "lead" "contact" "case")
    local verbs=("query" "show" "get" "find" "list" "pull" "fetch" "sum" "total" "aggregate")

    for obj in "${objects[@]}"; do
        if [[ "$PROMPT_LOWER" == *"$obj"* ]]; then
            # Filter out false positives
            if [[ "$PROMPT_LOWER" == *"bank account"* ]] || \
               [[ "$PROMPT_LOWER" == *"user account"* ]] || \
               [[ "$PROMPT_LOWER" == *"account for"* ]]; then
                continue
            fi
            for verb in "${verbs[@]}"; do
                if [[ "$PROMPT_LOWER" == *"$verb"* ]]; then
                    return 0
                fi
            done
        fi
    done
    return 1
}

# Main trigger check
should_trigger() {
    check_primary_keywords || check_object_action
}

if ! should_trigger; then
    exit 0
fi

# === TRIGGER FIRED ===

# Extract relevant terms from glossary
extract_relevant_entries() {
    if command -v jq &>/dev/null; then
        jq -r --arg prompt "$PROMPT_LOWER" '
            .entries[] |
            select(
                (.term | ascii_downcase | inside($prompt)) or
                (.synonyms[]? | ascii_downcase | inside($prompt)) or
                (.object | ascii_downcase | inside($prompt))
            ) |
            "  " + .term + ": " + .object + "." + .field_api_name +
            (if .field_type == "Currency" then " [CURRENCY]" else "" end) +
            (if .filter then " WHERE " + .filter else "" end) +
            (if .description then " -- " + .description else "" end)
        ' "$GLOSSARY_FILE" 2>/dev/null | sort -u | head -10
    fi
}

# Check for currency fields
check_currency_fields() {
    if command -v jq &>/dev/null; then
        jq -r --arg prompt "$PROMPT_LOWER" '
            [.entries[] |
            select(
                (.term | ascii_downcase | inside($prompt)) or
                (.synonyms[]? | ascii_downcase | inside($prompt))
            ) |
            select(.field_type == "Currency") |
            .field_api_name] | unique | .[]
        ' "$GLOSSARY_FILE" 2>/dev/null
    fi
}

MATCHED_ENTRIES=$(extract_relevant_entries)
CURRENCY_FIELDS=$(check_currency_fields)

echo "[SFDC GLOSSARY] Salesforce context detected."

if [ -n "$MATCHED_ENTRIES" ]; then
    echo ""
    echo "Field mappings:"
    echo "$MATCHED_ENTRIES"
    echo ""
    echo "Use these exact API names in SOQL. Do not guess field names."
fi

if [ -n "$CURRENCY_FIELDS" ]; then
    echo ""
    echo "CURRENCY FIELDS DETECTED - wrap with convertCurrency() in SOQL:"
    echo "$CURRENCY_FIELDS" | while read -r field; do
        [ -n "$field" ] && echo "  $field"
    done
fi
