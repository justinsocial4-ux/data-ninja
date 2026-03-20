"""
Confidence Scorer: Adaptive Signal Confidence for Deep Researcher v2 Phase 4

Calculates final confidence scores using:
- Adaptive weighting based on source reliability
- Agreement boost when independent sources align
- Verification status multiplier
- Recency weighting

Based on 2026 research: Adaptive weight allocation > static hierarchy
(Source: Nature Scientific Reports - confidence-guided multi-stage fusion)

BAKED Rules:
- Min confidence for SFDC write: 0.7
- Agreement boost: +0.1 per agreeing source (max +0.3)
- Verification multiplier: 1.2x for verified signals
- Recency decay: -0.05 per month for data > 6 months old
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from rsi.core.signal_aggregator import (
    AggregatedSignal,
    SignalValue,
    SourceProvenance,
    SourceType,
    SOURCE_HIERARCHY,
)


class ConfidenceFactors(BaseModel):
    """Breakdown of confidence score factors."""

    base_confidence: float = Field(description="Raw extraction confidence")
    source_reliability: float = Field(description="Source type reliability weight")
    verification_boost: float = Field(description="Boost from verification status")
    agreement_boost: float = Field(description="Boost from source agreement")
    recency_penalty: float = Field(description="Penalty for stale data")
    final_confidence: float = Field(description="Final calculated confidence")

    # Metadata
    independent_sources: int = 0
    agreeing_sources: int = 0
    data_age_days: int = 0


@dataclass
class ScoringConfig:
    """BAKED configuration for confidence scoring."""

    # Thresholds
    min_confidence_for_write: float = 0.7
    high_confidence_threshold: float = 0.85

    # Agreement boost
    agreement_boost_per_source: float = 0.1
    agreement_boost_max: float = 0.3
    min_agreement_for_boost: float = 0.7  # 70% agreement needed

    # Verification
    verification_multiplier: float = 1.2
    unverified_penalty: float = 0.9

    # Recency
    recency_threshold_days: int = 180  # 6 months
    recency_penalty_per_month: float = 0.05
    recency_penalty_max: float = 0.3

    # Source reliability weights (BAKED)
    source_weights: Dict[SourceType, float] = None

    def __post_init__(self):
        if self.source_weights is None:
            self.source_weights = {
                SourceType.SFDC: 1.0,         # Full trust in CRM data
                SourceType.VERIFIED_WEB: 0.95,  # High trust if verified
                SourceType.UNVERIFIED_WEB: 0.7,  # Lower trust
                SourceType.CACHE: 0.8,         # Decent trust
                SourceType.INFERRED: 0.5,      # Low trust
            }


# Default BAKED config
DEFAULT_CONFIG = ScoringConfig()


class ConfidenceScorer:
    """
    Calculates adaptive confidence scores for signals.

    Uses multi-factor scoring:
    1. Base confidence from extraction
    2. Source reliability weighting
    3. Verification status boost/penalty
    4. Agreement boost from multiple sources
    5. Recency penalty for stale data

    BAKED: Adaptive weighting > static hierarchy
    """

    def __init__(self, config: ScoringConfig = None):
        self.config = config or DEFAULT_CONFIG

    def _get_source_weight(self, source_type: SourceType) -> float:
        """Get reliability weight for a source type."""
        return self.config.source_weights.get(source_type, 0.5)

    def _calculate_verification_factor(self, verified: bool) -> float:
        """Calculate verification boost/penalty."""
        if verified:
            return self.config.verification_multiplier
        return self.config.unverified_penalty

    def _calculate_recency_factor(
        self, observed_at: datetime, reference_date: datetime = None
    ) -> float:
        """
        Calculate recency penalty for stale data.

        BAKED: -0.05 per month after 6 months, max -0.3
        """
        if reference_date is None:
            reference_date = datetime.now()

        age = reference_date - observed_at
        age_days = age.days

        if age_days <= self.config.recency_threshold_days:
            return 1.0  # No penalty for fresh data

        months_stale = (age_days - self.config.recency_threshold_days) / 30
        penalty = months_stale * self.config.recency_penalty_per_month
        penalty = min(penalty, self.config.recency_penalty_max)

        return 1.0 - penalty

    def _calculate_agreement_boost(
        self,
        independent_count: int,
        agreement_score: float,
    ) -> float:
        """
        Calculate confidence boost from source agreement.

        BAKED: +0.1 per agreeing source, max +0.3
        """
        if independent_count <= 1:
            return 0.0

        if agreement_score < self.config.min_agreement_for_boost:
            return 0.0

        agreeing_count = int(independent_count * agreement_score)
        boost = agreeing_count * self.config.agreement_boost_per_source
        return min(boost, self.config.agreement_boost_max)

    def score_single_value(
        self,
        value: SignalValue,
        reference_date: datetime = None,
    ) -> ConfidenceFactors:
        """
        Calculate confidence factors for a single value.

        Returns detailed breakdown of scoring factors.
        """
        base = value.confidence
        source_weight = self._get_source_weight(value.provenance.source_type)
        verification = self._calculate_verification_factor(value.verified)
        recency = self._calculate_recency_factor(
            value.provenance.observed_at, reference_date
        )

        # Calculate final (no agreement boost for single value)
        final = base * source_weight * verification * recency
        final = max(0.0, min(1.0, final))  # Clamp to [0, 1]

        age_days = 0
        if reference_date:
            age_days = (reference_date - value.provenance.observed_at).days
        else:
            age_days = (datetime.now() - value.provenance.observed_at).days

        return ConfidenceFactors(
            base_confidence=base,
            source_reliability=source_weight,
            verification_boost=verification - 1.0,  # Show as delta
            agreement_boost=0.0,
            recency_penalty=1.0 - recency,  # Show as penalty
            final_confidence=final,
            independent_sources=1,
            agreeing_sources=1,
            data_age_days=age_days,
        )

    def score_aggregated(
        self,
        aggregated: AggregatedSignal,
        reference_date: datetime = None,
    ) -> ConfidenceFactors:
        """
        Calculate confidence for an aggregated signal.

        Uses the winning value as base, then applies agreement boost.
        """
        if not aggregated.values:
            return ConfidenceFactors(
                base_confidence=0.0,
                source_reliability=0.0,
                verification_boost=0.0,
                agreement_boost=0.0,
                recency_penalty=0.0,
                final_confidence=0.0,
            )

        # If conflict, return low confidence
        if aggregated.has_conflict:
            return ConfidenceFactors(
                base_confidence=aggregated.winning_confidence or 0.0,
                source_reliability=0.0,
                verification_boost=0.0,
                agreement_boost=0.0,
                recency_penalty=0.0,
                final_confidence=0.0,  # Zero confidence on conflict
                independent_sources=aggregated.independent_source_count,
                agreeing_sources=0,
            )

        # Find winning value for base scoring
        winning_value = None
        for v in aggregated.values:
            if v.value == aggregated.winning_value:
                winning_value = v
                break

        if not winning_value:
            winning_value = aggregated.values[0]

        # Score the winning value
        base_factors = self.score_single_value(winning_value, reference_date)

        # Add agreement boost
        agreement_boost = self._calculate_agreement_boost(
            aggregated.independent_source_count,
            aggregated.agreement_score,
        )

        agreeing_count = int(
            aggregated.independent_source_count * aggregated.agreement_score
        )

        final = base_factors.final_confidence + agreement_boost
        final = max(0.0, min(1.0, final))

        return ConfidenceFactors(
            base_confidence=base_factors.base_confidence,
            source_reliability=base_factors.source_reliability,
            verification_boost=base_factors.verification_boost,
            agreement_boost=agreement_boost,
            recency_penalty=base_factors.recency_penalty,
            final_confidence=final,
            independent_sources=aggregated.independent_source_count,
            agreeing_sources=agreeing_count,
            data_age_days=base_factors.data_age_days,
        )

    def is_write_ready(self, factors: ConfidenceFactors) -> bool:
        """
        Check if confidence meets SFDC write threshold.

        BAKED: Min confidence 0.7
        """
        return factors.final_confidence >= self.config.min_confidence_for_write

    def is_high_confidence(self, factors: ConfidenceFactors) -> bool:
        """Check if signal has high confidence."""
        return factors.final_confidence >= self.config.high_confidence_threshold

    def score_batch(
        self,
        signals: Dict[str, AggregatedSignal],
        reference_date: datetime = None,
    ) -> Dict[str, ConfidenceFactors]:
        """Score multiple aggregated signals."""
        return {
            name: self.score_aggregated(signal, reference_date)
            for name, signal in signals.items()
        }

    def get_write_ready_signals(
        self,
        signals: Dict[str, AggregatedSignal],
        reference_date: datetime = None,
    ) -> Dict[str, Tuple[AggregatedSignal, ConfidenceFactors]]:
        """
        Get signals that meet SFDC write threshold.

        Returns only signals with confidence >= 0.7 and no conflicts.
        """
        result = {}

        for name, signal in signals.items():
            if signal.has_conflict:
                continue

            factors = self.score_aggregated(signal, reference_date)
            if self.is_write_ready(factors):
                result[name] = (signal, factors)

        return result

    def rank_by_confidence(
        self,
        signals: Dict[str, AggregatedSignal],
        reference_date: datetime = None,
    ) -> List[Tuple[str, AggregatedSignal, ConfidenceFactors]]:
        """Rank signals by confidence score (descending)."""
        scored = [
            (name, signal, self.score_aggregated(signal, reference_date))
            for name, signal in signals.items()
        ]

        return sorted(
            scored,
            key=lambda x: x[2].final_confidence,
            reverse=True,
        )
