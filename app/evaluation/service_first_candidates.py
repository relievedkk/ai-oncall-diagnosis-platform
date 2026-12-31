"""Deterministic service-first projection for model-facing hypothesis packets.

The blind evaluator exposes a service-level support bit in the packet.  This
module keeps that bit separate from mechanism ranking and projects a bounded
candidate list that always gives independently supported services a slot when
one is available.  It does not inspect answers or invoke a model.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import TypeVar

HypothesisT = TypeVar("HypothesisT")


def _score(hypothesis: object) -> float:
    value = getattr(hypothesis, "score", 0.0)
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0.0
    # A malformed score should not outrank a measured candidate.
    return value if value == value else 0.0


def _hypothesis_key(hypothesis: object) -> tuple[float, str, str]:
    fault = str(getattr(hypothesis, "fault", ""))
    identifier = str(getattr(hypothesis, "id", ""))
    return (-_score(hypothesis), fault, identifier)


def service_first_hypotheses(
    hypotheses: Iterable[HypothesisT],
    service_support: Mapping[str, bool],
    *,
    limit: int = 5,
) -> tuple[HypothesisT, ...]:
    """Project hypotheses with independently supported services first.

    The first pass contributes the highest-scoring hypothesis from every
    supported service, up to ``limit``.  Remaining slots are filled by the
    highest-scoring alternatives from those selected services.  If no service
    is independently supported, all services compete by score.  Stable keys
    make the result reproducible for equal scores.

    ``service_support`` is intentionally supplied by the caller so this helper
    can be used with either live evidence or a public compact packet.  Missing
    entries are treated as unsupported.  The input objects are returned
    unchanged and no candidate is synthesized.
    """

    if not 1 <= limit <= 30:
        raise ValueError("invalid_hypothesis_limit")

    grouped: dict[str, list[HypothesisT]] = defaultdict(list)
    for hypothesis in hypotheses:
        service = getattr(hypothesis, "service", None)
        if not isinstance(service, str) or not service:
            raise ValueError("invalid_hypothesis_service")
        grouped[service].append(hypothesis)
    if not grouped:
        return ()

    ranked = {
        service: sorted(items, key=_hypothesis_key)
        for service, items in grouped.items()
    }
    supported = [
        service
        for service in ranked
        if bool(service_support.get(service, False))
    ]
    if supported:
        service_order = sorted(
            supported,
            key=lambda service: (_hypothesis_key(ranked[service][0]), service),
        )
        # When there are more supported services than slots, preserve the
        # strongest service-level representatives deterministically.
        selected_services = service_order[:limit]
    else:
        service_order = sorted(
            ranked,
            key=lambda service: (_hypothesis_key(ranked[service][0]), service),
        )
        selected_services = service_order[: min(limit, len(service_order))]

    chosen: list[HypothesisT] = [ranked[service][0] for service in selected_services]
    chosen_keys = {
        (hypothesis.service, hypothesis.fault)
        for hypothesis in chosen
    }
    # Keep the service gate in effect while adding mechanism alternatives.  A
    # service that lost the first pass never re-enters through a high score.
    alternatives = sorted(
        (
            hypothesis
            for service in selected_services
            for hypothesis in ranked[service][1:]
        ),
        key=_hypothesis_key,
    )
    for hypothesis in alternatives:
        if len(chosen) >= limit:
            break
        key = (hypothesis.service, hypothesis.fault)
        if key in chosen_keys:
            continue
        chosen.append(hypothesis)
        chosen_keys.add(key)
    return tuple(chosen)


def score_first_hypotheses(
    hypotheses: Iterable[HypothesisT],
    *,
    limit: int = 5,
) -> tuple[HypothesisT, ...]:
    """Keep globally ranked candidates without service substitution.

    ``rank_hypotheses(..., limit=30)`` returns the complete permission catalog
    in deterministic score order. This projection preserves those strongest
    entries instead of replacing a high-scoring service with a localization
    reservation. The model still sees the independent-support marker and the
    server keeps its existing safety validation.
    """

    if not 1 <= limit <= 30:
        raise ValueError("invalid_hypothesis_limit")
    values = tuple(hypotheses)
    return values[:limit]
