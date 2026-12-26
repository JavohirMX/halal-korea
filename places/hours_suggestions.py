"""
Conflict rules for business-hours suggestions.

Decision (2026-11-10, item 5 of the project decisions): when two suggestions
for the same place propose different hours, the newest suggestion wins.

The rule is enforced where hours are actually written - approval in the admin -
so a pending suggestion is never closed without a reviewer looking at it, and an
older suggestion approved after a newer one can no longer overwrite it. Both
approval paths (the change form and the bulk action) go through
``BusinessHoursSuggestionAdmin._approve_suggestion``, which uses the helpers
here.

"Conflict" means the two suggestions would leave the place with different
hours. Two suggestions that propose the same schedule, 24-hour flag and notes
do not conflict: approving either one gives the same result, so neither is
superseded.
"""

from __future__ import annotations

import json

from django.db.models import Q
from django.utils import timezone

SUPERSEDED = "superseded"


def normalize_hours(raw):
    """Return a comparable form of a ``suggested_hours`` payload.

    The payload is ``{"0": [{"open": "09:00", "close": "22:00"}], "6": "closed"}``
    with days 0-6 (Monday-Sunday). Key order, string vs list form, and slot
    order do not change the meaning, so they are normalized away.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = {}
    if not isinstance(raw, dict):
        raw = {}

    normalized = {}
    for day in range(7):
        value = raw.get(str(day), raw.get(day))
        if value == "closed":
            normalized[day] = "closed"
        elif isinstance(value, list):
            slots = []
            for slot in value:
                if not isinstance(slot, dict):
                    continue
                slots.append((str(slot.get("open") or ""), str(slot.get("close") or "")))
            normalized[day] = tuple(sorted(slots))
        elif value is None:
            normalized[day] = None
        else:
            normalized[day] = str(value)
    return normalized


def suggestion_signature(suggestion):
    """What a suggestion would write to the place's hours."""
    return (
        bool(suggestion.is_24_hours),
        normalize_hours(suggestion.suggested_hours),
        (suggestion.suggested_notes or "").strip(),
    )


def suggestions_conflict(first, second):
    """True when the two suggestions would leave the place with different hours."""
    if first.place_id != second.place_id:
        return False
    return suggestion_signature(first) != suggestion_signature(second)


def _newer_than(suggestion):
    """Suggestions for the same place that are newer than ``suggestion``."""
    from .models import BusinessHoursSuggestion

    return (
        BusinessHoursSuggestion.objects.filter(place_id=suggestion.place_id)
        .exclude(pk=suggestion.pk)
        .filter(
            Q(created_at__gt=suggestion.created_at)
            | Q(created_at=suggestion.created_at, pk__gt=suggestion.pk)
        )
    )


def newer_approved_conflict(suggestion):
    """The newer approved suggestion this one would overwrite, or ``None``.

    Used before applying a suggestion: if a newer suggestion for the same place
    has already been approved and conflicts, the newer one wins and this one is
    superseded instead of applied.
    """
    for other in _newer_than(suggestion).filter(status="approved").order_by(
        "-created_at", "-pk"
    ):
        if suggestions_conflict(suggestion, other):
            return other
    return None


def supersede_older_conflicts(suggestion, reviewer=None):
    """Mark older pending suggestions that conflict with ``suggestion`` as superseded.

    Called after ``suggestion`` has been applied, so those older suggestions can
    no longer be approved later and revert the place's hours. Newer pending
    suggestions are left alone: they win a conflict when they are reviewed.

    Returns the list of suggestions that were superseded.
    """
    from .models import BusinessHoursSuggestion

    older = (
        BusinessHoursSuggestion.objects.filter(
            place_id=suggestion.place_id, status="pending"
        )
        .exclude(pk=suggestion.pk)
        .filter(
            Q(created_at__lt=suggestion.created_at)
            | Q(created_at=suggestion.created_at, pk__lt=suggestion.pk)
        )
    )

    superseded = []
    for other in older:
        if not suggestions_conflict(suggestion, other):
            continue
        other.status = SUPERSEDED
        other.reviewed_by = reviewer
        other.reviewed_at = timezone.now()
        other.admin_notes = superseded_note(other, suggestion)
        other.save(update_fields=["status", "reviewed_by", "reviewed_at", "admin_notes"])
        superseded.append(other)
    return superseded


def superseded_note(suggestion, winner):
    """Admin note explaining why a suggestion was closed without being applied."""
    note = (
        f"Superseded by suggestion #{winner.pk} "
        f"({timezone.localtime().strftime('%Y-%m-%d %H:%M')}): "
        "the newest suggestion wins a conflict."
    )
    existing = (suggestion.admin_notes or "").strip()
    if existing:
        return f"{existing}\n{note}"
    return note
