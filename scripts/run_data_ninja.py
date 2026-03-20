import pandas as pd
import os
import sys
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
import asyncio
import argparse
import questionary
from rsi.core.data_ninja import DataNinja
from rsi.core.intent_parser import IntentParser, Intent
from rsi.core.evolution import EvolutionEngine


# =============================================================================
# BATCH MODE FUNCTIONS (No prompts, direct execution)
# =============================================================================

def batch_query(args):
    """Run natural language query in batch mode."""
    ninja = DataNinja()

    # Determine output path
    if args.output:
        output_path = args.output
    else:
        timestamp = pd.Timestamp.now().strftime("%Y%m%d_%H%M%S")
        output_path = f"data/outputs/Query_Results_{timestamp}.csv"

    if args.soql:
        # Raw SOQL mode
        print(f"📡 Raw SOQL Mode")
        df = ninja.query_soql(args.query, output_path)
    else:
        # Natural language mode
        print(f"🧠 Natural Language Query Mode")
        df = ninja.query_natural(args.query, output_path)

    # Print preview
    if not df.empty:
        print(f"\n📊 Preview (first 5 rows):")
        print(df.head().to_string())

    return 0


def batch_audit(args):
    """Run audit in batch mode."""
    ninja = DataNinja()
    print(f"📊 Auditing: {args.file}")
    report = ninja.audit_file(args.file)
    print(report)
    return 0


def batch_dedupe(args):
    """Run deduplication in batch mode."""
    ninja = DataNinja()
    print(f"🧹 Deduping: {args.file} on key '{args.key}'")

    # Load data
    source_data = load_data(args.file, args.sheet)

    # Run dedupe
    deduped_data = ninja.dedupe_source(source_data, args.key)

    # Save output
    df = pd.DataFrame(deduped_data)
    out_name = args.output or f"data/outputs/Dedupe_{os.path.basename(args.file)}"
    df.to_csv(out_name, index=False)

    dupe_count = sum(1 for r in deduped_data if r.get("Is_Duplicate"))
    print(f"✅ Found {dupe_count} duplicates")
    print(f"📂 Output: {out_name}")
    return 0


def batch_evolution(args):
    """Manage evolution memory (list, forget, stats, audit log)."""
    evo = EvolutionEngine()

    if args.action == "list":
        mappings = evo.list_mappings(object_type=args.object, search=args.search, limit=args.limit)
        if not mappings:
            print("No mappings found.")
            return 0
        print(f"\n{'Source Value':<40} {'Target ID':<20} {'Key':<15} {'Object':<12} {'Verified'}")
        print("-" * 100)
        for m in mappings:
            verified = "Y" if m.get("verified_exists") else "N"
            print(f"{str(m['source_val'])[:40]:<40} {m['target_id']:<20} {m['match_key']:<15} {m['object_type']:<12} {verified}")
        print(f"\nTotal: {len(mappings)} mappings")
        return 0

    elif args.action == "forget":
        if not args.value:
            print("Usage: ninja evolution forget <source_value>")
            return 1
        count = evo.forget(args.value, object_type=args.object, reason="cli_forget")
        print(f"Removed {count} mapping(s) for '{args.value}'")
        return 0

    elif args.action == "stats":
        stats = evo.get_stats()
        print(f"\nEvolution Memory Stats:")
        print(f"   Total mappings: {stats['total_mappings']}")
        print(f"   Verified:       {stats['verified']}")
        print(f"   Stale:          {stats['stale']}")
        print(f"   Audit entries:  {stats['audit_entries']}")
        if stats['by_object']:
            print(f"\n   By Object:")
            for obj, count in stats['by_object'].items():
                print(f"      {obj}: {count}")
        return 0

    elif args.action == "audit":
        entries = evo.get_audit_log(limit=args.limit, action=args.filter_action)
        if not entries:
            print("No audit entries found.")
            return 0
        print(f"\n{'Timestamp':<22} {'Action':<15} {'Source':<30} {'Target':<20} {'Reason'}")
        print("-" * 100)
        for e in entries:
            ts = str(e.get('timestamp', ''))[:19]
            src = str(e.get('source_val', ''))[:30]
            tid = str(e.get('target_id', ''))[:20]
            print(f"{ts:<22} {e['action']:<15} {src:<30} {tid:<20} {e.get('reason', '')}")
        print(f"\nShowing {len(entries)} entries")
        return 0


async def batch_match(args):
    """Run match in batch mode."""
    ninja = DataNinja()
    print(f"⚔️  Matching: {args.file}")
    print(f"   Key: {args.key} → {args.object}")

    # Load data
    source_data = load_data(args.file, args.sheet)
    ingest_result = ninja.ingest_file(args.file, sheet_name=args.sheet)
    print(f"✅ Loaded {ingest_result.rows_count} records")

    # Build intent directly (skip NLP parsing in batch mode)
    intent = Intent(
        action="match",
        target_object=args.object,
        match_fields=[args.key],
        enrich_fields=args.enrich.split(",") if args.enrich else [],
        reasoning=f"Batch match on {args.key}"
    )

    # Validate schema
    try:
        ninja.validate_intent_schema(intent)
    except Exception as e:
        print(f"⚠️  Schema warning: {e}")

    # Execute match
    staging_records = await ninja.prepare_mission(source_data, intent, args.strategy)

    # Stats
    stats = {"100% Match": 0, "High": 0, "Med": 0, "Low": 0, "No Match": 0}
    for r in staging_records:
        stats[r.confidence_tier] += 1

    print("\n📊 RESULTS:")
    for tier, count in stats.items():
        if count > 0:
            print(f"   {tier}: {count}")

    # Generate output
    output_path = ninja.generate_staging_file(staging_records, ingest_result.file_name)
    print(f"\n✅ Output: {output_path}")
    return 0


def build_parser():
    """Build the argument parser with subcommands."""
    parser = argparse.ArgumentParser(
        prog="ninja",
        description="🥷 Data Ninja - RevOps Sovereign Analyst",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  ninja                                    # Interactive mode
  ninja audit accounts.csv                 # Quick health check
  ninja dedupe accounts.csv --key Website  # Find internal duplicates
  ninja match accounts.csv --key Website --object Account  # Match to Salesforce
  ninja query "All AMER Accounts with ARR over 100k"       # Natural language query
  ninja query "SELECT Id, Name FROM Account" --soql        # Raw SOQL query
  ninja evolution stats                    # Memory summary
  ninja evolution list --object Account    # View stored mappings
  ninja evolution forget "acme corp"       # Remove bad mapping
  ninja evolution audit                    # View match history
        """
    )

    subparsers = parser.add_subparsers(dest="command", help="Operation mode")

    # QUERY subcommand (NEW)
    query_parser = subparsers.add_parser("query", help="Query Salesforce (natural language or SOQL)")
    query_parser.add_argument("query", help="Natural language query or SOQL (with --soql flag)")
    query_parser.add_argument("--soql", action="store_true", help="Treat query as raw SOQL")
    query_parser.add_argument("--output", "-o", help="Output file path (.csv or .xlsx)")

    # AUDIT subcommand
    audit_parser = subparsers.add_parser("audit", help="Run data health check")
    audit_parser.add_argument("file", help="Path to CSV or Excel file")

    # DEDUPE subcommand
    dedupe_parser = subparsers.add_parser("dedupe", help="Find internal duplicates")
    dedupe_parser.add_argument("file", help="Path to CSV or Excel file")
    dedupe_parser.add_argument("--key", "-k", required=True, help="Column to dedupe on")
    dedupe_parser.add_argument("--sheet", "-s", help="Sheet name for Excel files")
    dedupe_parser.add_argument("--output", "-o", help="Output file path")

    # MATCH subcommand
    match_parser = subparsers.add_parser("match", help="Match records against Salesforce")
    match_parser.add_argument("file", help="Path to CSV or Excel file")
    match_parser.add_argument("--key", "-k", required=True, help="Column to match on")
    match_parser.add_argument("--object", "-obj", required=True, help="Salesforce object (Account, Contact, Lead)")
    match_parser.add_argument("--sheet", "-s", help="Sheet name for Excel files")
    match_parser.add_argument("--enrich", "-e", help="Comma-separated fields to pull from SF")
    match_parser.add_argument("--strategy", choices=["WEBSITE", "PHONE", "ID", "EMAIL", "TEXT"], help="Force match strategy")

    # EVOLUTION subcommand
    evo_parser = subparsers.add_parser("evolution", help="Manage evolution memory (learned matches)")
    evo_parser.add_argument("action", choices=["list", "forget", "stats", "audit"],
                            help="list=view mappings, forget=remove, stats=summary, audit=history")
    evo_parser.add_argument("value", nargs="?", help="Source value to forget (required for 'forget')")
    evo_parser.add_argument("--object", help="Filter by Salesforce object type")
    evo_parser.add_argument("--search", help="Search term (for list)")
    evo_parser.add_argument("--filter-action", help="Filter audit log by action type (remember/forget/stale_removed)")
    evo_parser.add_argument("--limit", type=int, default=50, help="Max results (default: 50)")

    return parser


def load_data(file_path, sheet_name=None):
    """Load data from CSV or Excel into a list of dictionaries."""
    ext = os.path.splitext(file_path)[1].lower()
    if ext == '.csv':
        df = pd.read_csv(file_path)
    elif ext in ['.xlsx', '.xls']:
        df = pd.read_excel(file_path, sheet_name=sheet_name or 0)
    else:
        raise ValueError(f"Unsupported file type: {ext}")
    
    # Fill NaN with empty string to avoid matching issues
    df = df.fillna("")
    return df.to_dict(orient='records')

async def interactive_query_mode(ninja, custom_style):
    """Interactive query mode - no file needed."""
    print("\n🔍 QUERY MODE (No source file needed)")
    print("=" * 45)

    while True:
        query = input("\n💬 Query (natural language or 'exit'): ").strip()

        if query.lower() in ['exit', 'quit', 'q', 'back']:
            break

        if not query:
            continue

        # Check if it's raw SOQL
        is_soql = query.upper().startswith("SELECT ")

        try:
            if is_soql:
                print("📡 Detected raw SOQL")
                df = ninja.query_soql(query)
            else:
                df = ninja.query_natural(query)

            if df.empty:
                print("⚠️  No records found")
                continue

            # Preview
            print(f"\n📊 Preview ({len(df)} total records):")
            print(df.head(10).to_string())

            # Export option
            export = await questionary.confirm(
                "📂 Export results?",
                style=custom_style
            ).ask_async()

            if export:
                timestamp = pd.Timestamp.now().strftime("%Y%m%d_%H%M%S")
                default_path = f"data/outputs/Query_{timestamp}.csv"

                format_choice = await questionary.select(
                    "Format:",
                    choices=["CSV", "Excel (.xlsx)"],
                    style=custom_style
                ).ask_async()

                if format_choice == "Excel (.xlsx)":
                    default_path = default_path.replace(".csv", ".xlsx")

                output_path = input(f"📂 Output path [{default_path}]: ").strip() or default_path

                if output_path.endswith('.xlsx'):
                    df.to_excel(output_path, index=False, engine='xlsxwriter')
                else:
                    df.to_csv(output_path, index=False)

                print(f"✅ Saved to: {output_path}")

        except Exception as e:
            print(f"❌ Query failed: {e}")

    print("👋 Exiting Query Mode")


async def interactive_loop():
    print("🥷 REVOPS SOVEREIGN ANALYST (DATA NINJA V2) 🥷")
    print("==============================================")

    # 1. Initialize
    ninja = DataNinja()
    parser = IntentParser()

    # Create a consistent dark theme style
    custom_style = questionary.Style([
        ('qmark', 'fg:#FF9D00 bold'),       # Orange question mark
        ('question', 'bold'),               # Question text
        ('answer', 'fg:#00FF00 bold'),      # Selected answer (Green)
        ('pointer', 'fg:#00FF00 bold'),     # Selection pointer
        ('highlighted', 'fg:#000000 bg:#00FF00'), # Hover state (Black on Green)
        ('selected', 'fg:#00FF00'),         # Selected item
        ('separator', 'fg:#6C6C6C'),        # Separator
        ('instruction', 'fg:#888888'),      # Hints
        ('text', 'fg:#FFFFFF'),             # Normal text
    ])

    # 2. Choose Mode First
    mode_choice = await questionary.select(
        "🥷 Select Mode:",
        choices=[
            "🔍 QUERY MODE (Pull data from Salesforce - no file needed)",
            "📂 FILE MODE (Match/Audit/Dedupe a local file)",
            "🛑 Exit"
        ],
        style=custom_style
    ).ask_async()

    if "QUERY MODE" in mode_choice:
        await interactive_query_mode(ninja, custom_style)
        return

    if "Exit" in mode_choice:
        return

    # 3. FILE MODE - Load File
    raw_input = input("📂 Drag & Drop Source File here (or type path): ").strip()
    # Handle terminal drag-and-drop formatting (quotes and escaped spaces)
    file_path = raw_input.replace("'", "").replace('"', "").replace("\\ ", " ").replace("\\(", "(").replace("\\)", ")")
    
    # Fallback: handle escaped paths from terminal drag-and-drop
    if not os.path.exists(file_path) and "\\ " in raw_input:
         file_path = raw_input.replace("\\", "")

    if not os.path.exists(file_path):
        print(f"❌ File not found: {file_path}")
        return

    # Check for multiple sheets
    selected_sheet = None
    if file_path.endswith(".xlsx") or file_path.endswith(".xls"):
        sheets = ninja.list_sheets(file_path)
        sheet_names = list(sheets.keys())
        if len(sheet_names) > 1:
            try:
                selected_sheet = await questionary.select(
                    "📑 Multiple Sheets Found. Select one:",
                    choices=sheet_names,
                    default="Master" if "Master" in sheet_names else None,
                    style=custom_style
                ).ask_async()
            except Exception as e:
                print(f"⚠️  UI Error ({e}). Falling back to text input.")
                # Fallback logic
                print(f"📑 Sheets: {sheet_names}")
                default_sheet = next((s for s in sheet_names if "master" in s.lower()), sheet_names[0])
                user_inp = input(f"👉 Select Sheet (default: {default_sheet}): ").strip()
                selected_sheet = user_inp if user_inp in sheet_names else default_sheet

    try:
        ingest_result = ninja.ingest_file(file_path, sheet_name=selected_sheet)
        print(f"✅ Loaded {ingest_result.rows_count} records from {ingest_result.file_name}")
        source_data = load_data(file_path, sheet_name=selected_sheet)
    except Exception as e:
        print(f"❌ Error loading file: {e}")
        return

    # 🚀 CHOOSE WEAPON (The Arsenal)
    mode = await questionary.select(
        "🥷 Select Operation Mode:",
        choices=[
            "⚔️  MATCH & ENRICH (Reconcile against Salesforce)",
            "🔍 AUDIT FILE (Health Check & Profiling)",
            "🧹 DEDUPE SOURCE (Find Internal Duplicates)",
            "🛑 Exit"
        ],
        style=custom_style
    ).ask_async()

    if "AUDIT" in mode:
        print("\n📊 Running Data Audit...")
        report = ninja.audit_file(file_path)
        print(report)
        return

    if "DEDUPE" in mode:
        dedupe_key = await questionary.select(
            "🔑 Select Key for Deduplication:",
            choices=ingest_result.headers,
            style=custom_style
        ).ask_async()
        
        print(f"\n🧹 Deduping source file on '{dedupe_key}'...")
        deduped_data = ninja.dedupe_source(source_data, dedupe_key)
        
        # Save Result
        df_dedupe = pd.DataFrame(deduped_data)
        out_name = f"data/outputs/Dedupe_{os.path.basename(file_path)}"
        df_dedupe.to_csv(out_name, index=False)
        print("✅ Deduplication Complete. Found duplicates marked in 'Duplicate_Group'.")
        print(f"📂 Saved to: {out_name}")
        return

    if "Exit" in mode:
        return

    # --- MATCH MODE (Existing Logic) ---

    # 3. Get Intent
    print("📡 Loading Salesforce Metadata context...")
    valid_objects = ninja.get_valid_objects()
    
    # 3. Mission & Planning Loop
    strategy_override = None
    edit_mission = True
    enrich_done = False
    
    while True:
        # 3a. Get Intent (if not already set or if user wants to edit)
        if 'intent' not in locals() or edit_mission:
            user_command = input("\n💬 Mission (e.g., 'Match these against Accounts on Name'): ")
            try:
                intent = parser.parse_command(user_command, ingest_result.headers, valid_objects)
                edit_mission = False
            except Exception as e:
                print(f"❌ Could not understand mission: {e}")
                continue

        # 3b. Validate Schema & Apply Synonyms (The "Truth" Check)
        # We do this NOW so the Plan reflects reality.
        try:
            ninja.validate_intent_schema(intent)
        except Exception as e:
            print(f"⚠️  Schema Warning: {e}")

        # 4. Consultative Pause (The Plan)
        print("\n📋 STRATEGIC PLAN:")
        print(f"🧠 Reasoning: {intent.reasoning}")
        plan = ninja.plan_mission(intent, ingest_result.headers, source_data, strategy_override)
        print(plan)

        
        # 5. Enrichment Opportunity (The "Clean Autocomplete" Menu)
        if not enrich_done:
            print("\n🎁 ENRICHMENT OPPORTUNITY:")
            try:
                field_labels = ninja.get_field_labels(intent.target_object)
                all_fields = [f"{label} ({api})" for api, label in sorted(field_labels.items())]
                relationships = ["Account Owner Name (Owner.Name)", "Account Owner Email (Owner.Email)", "Created By Name (CreatedBy.Name)", "Last Modified By Name (LastModifiedBy.Name)", "Parent Account Name (Parent.Name)", "Record Type Name (RecordType.Name)"]
                all_fields = sorted(all_fields + relationships)
                
                selected_fields = []
                print("   Select fields one by one. Type to search. Select '✅ Done' when finished.")
                
                while True:
                    remaining_fields = [f for f in all_fields if f not in selected_fields]
                    choices = ["✅ Done (Finish Selection)"] + remaining_fields
                    selection = await questionary.autocomplete(
                        "   Add a field:",
                        choices=choices,
                        style=custom_style
                    ).ask_async()
                    
                    if not selection or "done" in selection.lower():
                        break
                    selected_fields.append(selection)
                    print(f"      👉 Added: {selection}")

                if selected_fields:
                    api_names = []
                    for s in selected_fields:
                        if "(" in s:
                            api_names.append(s.split("(")[-1].rstrip(")"))
                    
                    if api_names:
                        intent.enrich_fields.extend(api_names)
                        print(f"   ✅ Added: {api_names}")
                
                enrich_done = True
            except Exception as e:
                print(f"   ⚠️ Enrichment menu failed ({e}). Falling back.")
                enrich_done = True

        # 6. Strategic Menu (The Sign-off)
        choice = await questionary.select(
            "🚀 Strategy Sign-off. What's the play?",
            choices=[
                "🚀 Proceed with extraction",
                "🛠  Edit Matching Strategy (Override Logic)",
                "💬 Edit Mission (Change command)",
                "🎁 Edit Enrichment (Add more fields)",
                "🛑 Abort Mission"
            ],
            style=custom_style
        ).ask_async()

        if choice == "🚀 Proceed with extraction":
            break
        elif choice == "🛑 Abort Mission":
            print("🛑 Mission Aborted.")
            return
        elif choice == "🛠  Edit Matching Strategy (Override Logic)":
            strategy_override = await questionary.select(
                "Force Match Strategy to:",
                choices=["WEBSITE", "PHONE", "ID", "EMAIL", "TEXT"],
                style=custom_style
            ).ask_async()
            print(f"✅ Strategy forced to: {strategy_override}")
        elif choice == "💬 Edit Mission (Change command)":
            edit_mission = True
        elif choice == "🎁 Edit Enrichment (Add more fields)":
            enrich_done = False

    # 7. Execution
    try:
        staging_records = await ninja.prepare_mission(source_data, intent, strategy_override)
    except Exception as e:
        print(f"❌ Execution Failed: {e}")
        return

    # 6. Report Results
    stats = {
        "High": 0,
        "Med": 0,
        "Low": 0,
        "No Match": 0,
        "100% Match": 0
    }
    for r in staging_records:
        stats[r.confidence_tier] += 1
        
    print("\n📊 MATCH RESULTS:")
    
    # Defined Priority Order (100% Match at top)
    display_order = [
        ("100% Match", "100% Match"),
        ("High", "High (90-99%)"),
        ("Med", "Med (80-89%)"),
        ("Low", "Low (60-79%)"),
        ("No Match", "No Match (<60%)")
    ]

    for key, label in display_order:
        count = stats.get(key, 0)
        if count > 0:
            print(f"   {label}: {count}")

    output_path = ninja.generate_staging_file(staging_records, ingest_result.file_name)
    print(f"\n✅ Mission Complete. Review file generated: {output_path}")
    print("👉 Open the Excel file, set Actions (MERGE/CREATE), and run the execution script.")

    # Added: Prompt for immediate execution check
    if await questionary.confirm("🚀 Execution: Have you reviewed and saved the Excel file?").ask_async():
        reviewed_records = ninja.parse_reviewed_file(output_path)
        if reviewed_records:
            print(f"⚙️  Executing {len(reviewed_records)} actions...")
            stats = await ninja.execute_actions(reviewed_records, intent.target_object, intent.match_fields[0])
            print(f"📊 EXECUTION STATS: {stats}")
        else:
            print("ℹ️  No actions were set to MERGE/CREATE/UPDATE.")


def main():
    parser = build_parser()
    args = parser.parse_args()

    try:
        # Route based on command
        if args.command is None:
            # No subcommand = interactive mode
            asyncio.run(interactive_loop())
        elif args.command == "query":
            sys.exit(batch_query(args))
        elif args.command == "audit":
            sys.exit(batch_audit(args))
        elif args.command == "dedupe":
            sys.exit(batch_dedupe(args))
        elif args.command == "match":
            sys.exit(asyncio.run(batch_match(args)))
        elif args.command == "evolution":
            sys.exit(batch_evolution(args))
        else:
            parser.print_help()
    except KeyboardInterrupt:
        print("\n👋 Exiting.")
    except Exception as e:
        print(f"❌ Error: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()