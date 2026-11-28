"""Explicit user evidence only; this module does not infer diagnoses."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator


def utc_now():
    return datetime.now(timezone.utc)


class HealthMemoryCard(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    user_id: str = Field(min_length=1)
    category: Literal['injury', 'contraindication', 'allergy', 'equipment', 'preference', 'adherence']
    subject: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=2000)
    structured_json: dict = Field(default_factory=dict)
    severity: Literal['low', 'normal', 'high', 'critical'] = 'normal'
    confidence: float = Field(default=1, ge=0, le=1)
    source_type: str = Field(min_length=1)
    source_ref: str | None = None
    valid_from: datetime | None = None
    expires_at: datetime | None = None
    status: Literal['active', 'superseded', 'archived'] = 'active'
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode='after')
    def dates(self):
        for value in (self.valid_from, self.expires_at, self.created_at, self.updated_at):
            if value is not None and value.utcoffset() is None:
                raise ValueError('Memory timestamps require a timezone')
        if self.valid_from and self.expires_at and self.expires_at <= self.valid_from:
            raise ValueError('Memory expiry must follow its start')
        return self

    def effective(self, now=None):
        now = now or utc_now()
        return (self.status == 'active' and (self.valid_from is None or self.valid_from <= now)
                and (self.expires_at is None or self.expires_at > now))

    def overview(self):
        # Do not expose owner IDs, source references, free text notes, or dates.
        return {'category': self.category, 'subject': self.subject, 'severity': self.severity}


def merge_health_memories(existing, incoming):
    """Deduplicate identical evidence, preserve differing sources and scopes."""
    result = list(existing)
    def key(card):
        return (card.user_id, card.category, card.subject.casefold(), card.summary,
                card.structured_json, card.severity, card.confidence, card.source_type, card.source_ref,
                card.valid_from, card.expires_at, card.status)
    for card in incoming:
        if not any(key(card) == key(old) for old in result):
            result.append(card)
    return result


def extract_profile_memories(profile, user_id, *, source_ref='current-profile'):
    """Only exact declared restrictions are carried forward, never model text."""
    cards = []
    known = {
        '膝伤': ('injury', 'knee'), '膝盖受伤': ('injury', 'knee'), 'knee injury': ('injury', 'knee'),
        '膝关节前侧伤病': ('injury', 'knee'),
        '腰伤': ('injury', 'lower_back'), 'lower back injury': ('injury', 'lower_back'),
        '腰椎间盘突出': ('injury', 'lower_back'),
        '花生': ('allergy', 'peanut'), '花生过敏': ('allergy', 'peanut'),
        'peanut': ('allergy', 'peanut'), 'peanut allergy': ('allergy', 'peanut'),
    }
    for item in profile.get('allergies_or_restrictions', ()):
        normalized = str(item).strip().casefold()
        if normalized in known:
            category, subject = known[normalized]
            cards.append(HealthMemoryCard(user_id=user_id, category=category, subject=subject,
                summary=str(item), source_type='profile', source_ref=source_ref))
    return merge_health_memories([], cards)


def effective_health_constraints(constraints, *, now=None):
    """Comparable evidence, including the profile facts the validator derives.

    Storage identities, source record references and ingestion times do not
    change a restriction. Its source type, scope, severity and validity do;
    retain those even when two cards block the same movement today.
    """
    now = now or utc_now()
    evidence = list(constraints.get('health_memories') or ())
    evidence.extend(extract_profile_memories({
        'allergies_or_restrictions': constraints.get('allergies_or_restrictions') or (),
    }, 'profile-validation'))
    facts = set()
    for raw in evidence:
        card = raw if isinstance(raw, HealthMemoryCard) else HealthMemoryCard.model_validate(raw)
        if not card.effective(now) or card.source_type not in {'profile', 'user_confirmed'}:
            continue
        fact = card.model_dump(mode='json', exclude={
            'id', 'user_id', 'source_ref', 'created_at', 'updated_at', 'status',
        })
        fact['subject'] = card.subject.casefold()
        for field in ('valid_from', 'expires_at'):
            value = getattr(card, field)
            fact[field] = value.astimezone(timezone.utc).isoformat() if value is not None else None
        facts.add(json.dumps(fact, sort_keys=True, ensure_ascii=False))
    return tuple(sorted(facts))


def _leaves(value, path):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(item, path + '.' + str(key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _leaves(item, f'{path}[{index}]')
    elif isinstance(value, str):
        yield path, value.casefold().strip()


def check_plan_memory_conflicts(plan_dict, memories):
    """Conservative closed vocabulary check, not a medical safety assessment."""
    conflicts = []
    rules = {
        ('injury', 'knee'): ('workout_plan', ('前蹲', '深跳箱', '深度跳箱', 'front squat', 'depth box jump', 'depth jump')),
        ('injury', 'lower_back'): ('workout_plan', ('大重量直腿硬拉', 'heavy stiff-leg deadlift', 'heavy straight-leg deadlift')),
        ('allergy', 'peanut'): ('diet_plan', ('花生', 'peanut', 'peanuts')),
    }
    for raw in memories:
        card = raw if isinstance(raw, HealthMemoryCard) else HealthMemoryCard.model_validate(raw)
        if not card.effective() or card.source_type not in {'profile', 'user_confirmed'}:
            continue
        rule = rules.get((card.category, card.subject.casefold()))
        if rule is None:
            continue
        section, terms = rule
        for path, text in _leaves(plan_dict.get(section, {}), section):
            # Only actual structured food/exercise names/ingredients count. Notes
            # such as "avoid peanuts" must not become a positive food exposure.
            if not re.search(r'\.(?:name|food|exercise|ingredients|exercises|meals)(?:\[\d+\])?$', path):
                continue
            for term in terms:
                pattern = re.escape(term) if not term.isascii() else r'\b' + re.escape(term) + r'\b'
                hits = list(re.finditer(pattern, text))
                # Negation applies to this ingredient/movement mention only.
                # "peanut-free ... with peanuts" still contains an exposure.
                def excluded(hit):
                    prefix = text[:hit.start()]
                    suffix = text[hit.end():]
                    return bool(re.search(r'(?:不含|无|避免|勿|avoid|without|free of|\bno|do not eat)\s*$', prefix)
                                or re.match(r'-free\b', suffix))
                if any(not excluded(hit) for hit in hits):
                    conflicts.append({'memory_id': card.id, 'category': card.category,
                                      'subject': card.subject, 'path': path, 'code': 'HEALTH_MEMORY_CONFLICT'})
                    break
    return conflicts
