from typing import Dict, List
from rsi.core.intent_parser import Intent

class MissionBrief:
    def __init__(self, intent: Intent, field_labels: Dict[str, str], source_map: Dict[str, str]):
        self.intent = intent
        self.field_labels = field_labels
        self.source_map = source_map

    def generate_display(self) -> str:
        """Formats the Strategic Plan for Salesforce tasks."""
        output = f"\n🎯 Mission: {self.intent.goal} {self.intent.target_object}s\n"
        output += f"🏢 Target Object: {self.intent.target_object}\n"
        output += f"🧠 Logic: {self.intent.reasoning}\n"
        
        for match_field in self.intent.match_fields:
            output += f"🔗 Match Strategy: Using CSV Column '{match_field}'\n"
        output += "\n📋 Fields:\n"
        all_fields = self.intent.match_fields + self.intent.enrich_fields
        seen_fields = set()
        for field in all_fields:
            if field not in seen_fields:
                label = self.field_labels.get(field, field)
                output += f"   - Label: {label} | API: {field}\n"
                seen_fields.add(field)
        output += "\n💡 Gap Killer:\n"
        if self.intent.goal == "MATCH":
            output += "   We're just linking records to see what exists. Safe and simple."
        elif self.intent.goal == "ENRICH":
            output += "   We're pulling fresh data from Salesforce to fill in the blanks."
        else:
            output += "   Executing your custom command."
        return output

class ResearchBrief:
    def __init__(self, topic: str, criteria: str, signals: List[str], rubric: str = None):
        self.topic = topic
        self.criteria = criteria
        self.signals = signals
        self.rubric = rubric

    def generate_display(self) -> str:
        """Formats the Strategic Plan for Research tasks."""
        output = f"\n🎯 Research Mission: {self.topic}\n"
        output += f"🔬 Mission Criteria: {self.criteria}\n"
        if self.rubric:
            output += f"⚖️  Scoring Rubric: {self.rubric}\n"
        output += "\n📡 Signals to Extract:\n"
        for signal in self.signals:
            output += f"   - {signal}\n"
        output += "\n💡 Gap Killer:\n"
        output += f"   We're defining the boundary for '{self.topic}' so we don't bring back noise."
        return output
