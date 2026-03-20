import json
import os
import re
import logging
from typing import List, Literal, Dict, Optional
from pydantic import BaseModel, Field, ValidationError

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Lazy-load ollama to gracefully handle missing dependency
_ollama = None
_ollama_available = None

def _get_ollama():
    """Lazy-load ollama module, returning None if unavailable."""
    global _ollama, _ollama_available
    if _ollama_available is None:
        try:
            import ollama
            _ollama = ollama
            _ollama_available = True
            logger.info("🧠 Ollama available for NLP parsing")
        except ImportError:
            _ollama_available = False
            logger.warning("⚠️ Ollama not installed. Using regex fallback for intent parsing.")
        except Exception as e:
            _ollama_available = False
            logger.warning(f"⚠️ Ollama error: {e}. Using regex fallback.")
    return _ollama if _ollama_available else None

class Intent(BaseModel):
    target_object: str
    match_fields: List[str]
    enrich_fields: List[str] = Field(default_factory=list)
    goal: Literal["MATCH", "ENRICH", "AUDIT"] = "MATCH"
    reasoning: str = "" # The LLM's "Why" for the executive summary


class QueryIntent(BaseModel):
    """Intent for query-only operations (no source file needed)."""
    target_object: str
    select_fields: List[str] = Field(default_factory=list)
    where_clause: str = ""
    order_by: str = ""
    limit: int = 0  # 0 = no limit
    reasoning: str = ""

class IntentParser:
    # Model fallback chain — best to worst for JSON extraction
    MODEL_CHAIN = [
        os.environ.get("DATA_NINJA_MODEL", "qwen2.5:7b"),
        "llama3.1:8b",
        "llama3:latest",
        "mistral:latest",
    ]

    def __init__(self, model: str = None):
        self.model = model or self._find_available_model()
        self._limited_mode = self.model is None
        if self._limited_mode:
            logger.warning("⚠️  LIMITED MODE: No LLM models available. Using regex fallback only.")
        else:
            logger.info(f"🧠 Intent parser using model: {self.model}")

    def _find_available_model(self) -> Optional[str]:
        """Check which models are pulled locally, pick first from chain."""
        ollama = _get_ollama()
        if ollama is None:
            return None

        try:
            response = ollama.list()
            # Handle both dict and object response formats
            if isinstance(response, dict):
                models_list = response.get("models", [])
                local_models = {m.get("name", m.get("model", "")) for m in models_list}
            else:
                local_models = {m.model for m in response.models}
        except Exception as e:
            logger.warning(f"Cannot reach Ollama server: {e}")
            return None

        for model in self.MODEL_CHAIN:
            if model in local_models:
                logger.info(f"✅ Model available: {model}")
                return model

        logger.warning(f"No models from chain found locally. Available: {local_models}")
        return None

    def _parse_regex(self, command: str) -> Intent:
        """Heuristic fallback for parsing when Brain fails."""
        # 1. Detect Target Object (e.g. "Match against Accounts")
        target_object = "Account" # Default
        object_match = re.search(r"against (\w+)s?", command, re.IGNORECASE)
        if object_match:
            raw_obj = object_match.group(1)
            # Normalize common objects
            if raw_obj.lower().startswith("account"):
                target_object = "Account"
            elif raw_obj.lower().startswith("lead"):
                target_object = "Lead"
            elif raw_obj.lower().startswith("contact"):
                target_object = "Contact"
            elif raw_obj.lower().startswith("opportunit"):
                target_object = "Opportunity"
            else:
                target_object = raw_obj.rstrip('s').capitalize()

        # 2. Detect Match Fields (e.g. "on Name and Website")
        match_fields = ["Name"] # Default
        match_match = re.search(r"on ([\w\s,&]+)", command, re.IGNORECASE)
        if match_match:
            raw_fields = match_match.group(1)
            # Stop at "and check" or "to find" if present
            raw_fields = re.split(r" (and check|to find|for) ", raw_fields)[0]
            # Split by comma or 'and'
            fields = re.split(r",|\s+and\s+", raw_fields)
            match_fields = [f.strip() for f in fields if f.strip()]

        # 3. Detect Enrich Fields
        enrich_fields = []
        enrich_match = re.search(r"(check for|pull|get|find) ([\w\s,&]+)", command, re.IGNORECASE)
        if enrich_match:
            raw_enrich = enrich_match.group(2)
            fields = re.split(r",|\s+and\s+", raw_enrich)
            enrich_fields = [f.strip() for f in fields if f.strip()]

        # 4. Determine Goal
        goal = "MATCH"
        if "enrich" in command.lower():
            goal = "ENRICH"
        elif "audit" in command.lower():
            goal = "AUDIT"

        return Intent(
            target_object=target_object,
            match_fields=match_fields,
            enrich_fields=enrich_fields,
            goal=goal,
            reasoning="Regex Fallback"
        )

    def parse_command(self, command: str, source_headers: List[str], valid_objects: List[str]) -> Intent:
        """
        Parses a natural language command into a structured Intent.
        Uses context-aware LLM reasoning with strict JSON enforcement.
        """
        prompt = f"""
        You are a Senior RevOps Data Ninja. Your life depends on the accuracy of your parsing.
        
        CONTEXT:
        - Available CSV Headers: {source_headers}
        - Valid Salesforce Objects: {valid_objects[:100]}... (Total {len(valid_objects)} objects)
        
        USER COMMAND: "{command}"
        
        TASK:
        1. Identify the 'target_object' from the Valid Salesforce Objects list.
        2. Identify 'match_fields' by mapping user intent to specific CSV Headers.
        3. Identify 'enrich_fields' if the user wants to pull more data.
        4. Determine the 'goal': MATCH (linking), ENRICH (pulling data), or AUDIT (finding gaps).
        
        STRICT RULES:
        - Only use fields present in the 'Available CSV Headers' list for 'match_fields'.
        - Only use objects present in the 'Valid Salesforce Objects' list.
        - If the user is ambiguous, use your RevOps expertise to pick the most logical match.
        - Output ONLY valid JSON.
        
        JSON FORMAT:
        {{
            "target_object": "Account",
            "match_fields": ["Website"],
            "enrich_fields": [],
            "goal": "MATCH",
            "reasoning": "User mentioned matching against websites; mapped 'websites' to CSV header 'Website'."
        }}
        """

        # Short-circuit in limited mode or if ollama unavailable
        ollama = _get_ollama()
        if self._limited_mode or ollama is None:
            logger.info("🔄 Limited mode — using regex fallback")
            return self._parse_regex(command)

        # Retry Loop for Robustness
        max_retries = 3
        for attempt in range(max_retries):
            try:
                response = ollama.chat(
                    model=self.model, 
                    messages=[{'role': 'user', 'content': prompt}],
                    format='json'
                )
                data = json.loads(response['message']['content'])
                
                # Validation Step 1: Pydantic parsing
                intent = Intent(**data)
                
                # Validation Step 2: Hallucination Guard (Object check)
                if intent.target_object not in valid_objects:
                    # Attempt one fuzzy match or fail
                    if intent.target_object.lower() + "s" in [o.lower() for o in valid_objects]:
                        intent.target_object = "Account" # Most likely
                    else:
                        logger.warning(f"Hallucination Detected: {intent.target_object} not in schema.")
                        # On retry, we hope it fixes it, or we fall back eventually
                        raise ValueError(f"Invalid Salesforce Object: {intent.target_object}")

                logger.info(f"🥷 {self.model} Parsed: {intent.target_object} | Reasoning: {intent.reasoning}")
                return intent

            except (json.JSONDecodeError, ValidationError, ValueError) as e:
                logger.warning(f"Sovereign Brain Parse Failed (Attempt {attempt+1}/{max_retries}): {e}")
                if attempt == max_retries - 1:
                    logger.error("All retries failed. Falling back to Regex Heuristics.")
                    return self._parse_regex(command)
                # Ensure we don't spam the logs with retries, but we do try again.
                continue
            except Exception as e:
                logger.error(f"Critical Brain Error: {e}")
                return self._parse_regex(command)

    def _parse_query_regex(self, command: str, valid_objects: List[str]) -> 'QueryIntent':
        """Regex fallback for query parsing."""
        # Detect target object
        target_object = "Account"  # Default

        # Common patterns: "all accounts", "opportunities in", "contacts where"
        for obj in ["Account", "Contact", "Lead", "Opportunity", "Case"]:
            if obj.lower() in command.lower() or f"{obj.lower()}s" in command.lower():
                target_object = obj
                break

        # Detect WHERE clause hints
        where_clause = ""

        # Industry patterns (standard field)
        industry_match = re.search(r"(Healthcare|Financial|Technology|Manufacturing|Retail|Education|Energy)", command, re.IGNORECASE)
        if industry_match:
            industry = industry_match.group(1)
            where_clause = f"Industry = '{industry}'"

        # Revenue patterns (standard field)
        rev_match = re.search(r"revenue (over|above|greater than|>)\s*(\d+)k?", command, re.IGNORECASE)
        if rev_match:
            amount = int(rev_match.group(2))
            if "k" in command.lower():
                amount *= 1000
            field = "AnnualRevenue"
            if where_clause:
                where_clause += f" AND {field} > {amount}"
            else:
                where_clause = f"{field} > {amount}"

        # Limit pattern
        limit = 0
        limit_match = re.search(r"(top |first |limit )?(\d+)\s*(accounts?|contacts?|leads?|opportunities?)?", command, re.IGNORECASE)
        if limit_match and int(limit_match.group(2)) <= 1000:
            limit = int(limit_match.group(2))

        return QueryIntent(
            target_object=target_object,
            select_fields=[],  # Will be populated with auto-fields
            where_clause=where_clause,
            limit=limit,
            reasoning="Regex Fallback - parsed natural language patterns"
        )

    def parse_query_command(self, command: str, valid_objects: List[str], field_labels: Dict[str, str] = None) -> 'QueryIntent':
        """
        Parse a natural language query command into a QueryIntent.
        No source file needed - this is for pure SFDC pulls.
        """
        # Build field context if provided
        fields_context = ""
        if field_labels:
            fields_context = "\n".join([f"{label}: {api}" for api, label in list(field_labels.items())[:300]])

        prompt = f"""
        You are a Senior RevOps Data Analyst. Convert natural language into Salesforce query parameters.

        CONTEXT:
        - Valid Salesforce Objects: {valid_objects[:50]}...
        - Common Fields: Id, Name, Website, Industry, AnnualRevenue, Owner.Name, RecordType.Name
        {f"- Available Fields: {fields_context[:2000]}..." if fields_context else ""}

        USER QUERY: "{command}"

        TASK:
        Parse this into a structured query. Extract:
        1. target_object: The Salesforce object (Account, Contact, Lead, Opportunity)
        2. select_fields: Specific fields mentioned (leave empty for defaults)
        3. where_clause: SOQL WHERE clause (without 'WHERE' keyword)
        4. order_by: ORDER BY clause (without 'ORDER BY' keyword)
        5. limit: Number of records (0 for no limit)
        6. reasoning: Brief explanation of your interpretation

        COMMON MAPPINGS:
        - "Healthcare" → Industry = 'Healthcare'
        - "revenue over 100k" → AnnualRevenue > 100000
        - "closing this quarter" → CloseDate = THIS_FISCAL_QUARTER
        - "open opportunities" → IsClosed = false

        OUTPUT ONLY VALID JSON:
        {{
            "target_object": "Account",
            "select_fields": [],
            "where_clause": "Industry = 'Healthcare' AND AnnualRevenue > 100000",
            "order_by": "AnnualRevenue DESC",
            "limit": 100,
            "reasoning": "User wants top healthcare accounts by revenue"
        }}
        """

        ollama = _get_ollama()
        if self._limited_mode or ollama is None:
            logger.info("🔄 Limited mode — using regex fallback for query")
            return self._parse_query_regex(command, valid_objects)

        max_retries = 3
        for attempt in range(max_retries):
            try:
                response = ollama.chat(
                    model=self.model,
                    messages=[{'role': 'user', 'content': prompt}],
                    format='json'
                )
                data = json.loads(response['message']['content'])

                intent = QueryIntent(**data)

                # Validate object
                if intent.target_object not in valid_objects:
                    # Try common corrections
                    for obj in ["Account", "Contact", "Lead", "Opportunity"]:
                        if obj.lower() in intent.target_object.lower():
                            intent.target_object = obj
                            break
                    else:
                        intent.target_object = "Account"  # Safe default

                logger.info(f"🥷 Query Parsed: {intent.target_object} | WHERE: {intent.where_clause[:50]}...")
                return intent

            except (json.JSONDecodeError, ValidationError, ValueError) as e:
                logger.warning(f"Query Parse Failed (Attempt {attempt+1}/{max_retries}): {e}")
                if attempt == max_retries - 1:
                    return self._parse_query_regex(command, valid_objects)
            except Exception as e:
                logger.error(f"Critical Query Parse Error: {e}")
                return self._parse_query_regex(command, valid_objects)

    def parse_enrichment(self, command: str, target_object: str, field_labels: Dict[str, str]) -> List[str]:
        """
        Translates natural language field requests into Salesforce API names.
        """
        # Create a context string of "Label: API_Name" for the brain
        # Limit to 500 fields to fit context window if needed, but Llama3 handles 8k tokens well.
        fields_context = "\n".join([f"{label}: {api}" for api, label in list(field_labels.items())[:500]])
        
        prompt = f"""
        You are a Salesforce Metadata Translator.
        
        CONTEXT (Available Fields for {target_object}):
        {fields_context}
        ... (and more)
        
        USER REQUEST: "{command}"
        
        TASK:
        Translate the user's request into a list of specific API Names from the context.
        If the user asks for "Account Owner", map it to 'OwnerId' or 'Owner.Name'.
        If the user asks for "Long ID", map it to 'Id' (Salesforce IDs are 18-char by default in API).
        
        OUTPUT FORMAT:
        JSON list of strings. Example: ["Id", "Industry", "Owner.Name"]
        """
        
        ollama = _get_ollama()
        if self._limited_mode or ollama is None:
            logger.info("🔄 Limited mode — returning empty enrichment fields")
            return []

        try:
            response = ollama.chat(
                model=self.model,
                messages=[{'role': 'user', 'content': prompt}],
                format='json'
            )
            content = response['message']['content']

            # Flexible parsing: expecting {"fields": [...]} or just [...]
            data = json.loads(content)
            if isinstance(data, list):
                return data
            elif isinstance(data, dict):
                return data.get("fields", [])
            else:
                return []

        except Exception as e:
            logger.error(f"Enrichment Parse Failed: {e}")
            return []
