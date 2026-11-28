"""Health evidence changes are checked inside the real activation transaction."""
from datetime import timedelta, timezone

import pytest

from backend.application.ports.profile_target_repository import ConstraintSnapshot
from backend.domain.errors import ApplicationError
from backend.domain.health_memory import HealthMemoryCard, effective_health_constraints
from backend.infrastructure.repositories.postgres_health_memory_repository import PostgresHealthMemoryRepository
from backend.tests.test_plan_adjustment_service import NOW, _real_wiring


def _card(**changes):
    return HealthMemoryCard(user_id='alice', category='injury', subject='knee',
                            summary='Declared knee injury', source_type='user_confirmed',
                            source_ref='confirmation-1', **changes)


def _confirm(service, task, candidate):
    return service.confirm('alice', task['task_id'], candidate['task']['version'], 1,
                           candidate['task']['candidate']['digest'], key='confirm-health')


def test_storage_metadata_and_duplicate_evidence_do_not_block_confirmation(tmp_path):
    old = _card(valid_from=NOW - timedelta(days=2), expires_at=NOW + timedelta(days=1000))
    service, plans, task, candidate = _real_wiring(
        tmp_path, allergies=('花生',), health_memories=[old.model_dump(mode='json')])
    memories = PostgresHealthMemoryRepository(service.repository.database, clock=lambda: NOW)
    replacement = old.model_copy(update={
        'id': 'replacement', 'source_ref': 'confirmation-2',
        'subject': 'KNEE', 'created_at': NOW, 'updated_at': NOW,
        'valid_from': old.valid_from.astimezone(timezone(timedelta(hours=8))),
    })
    memories.archive('alice', old.id)
    memories.add('alice', replacement)
    memories.add('alice', replacement.model_copy(update={'id': 'duplicate', 'source_ref': 'confirmation-3'}))

    result = _confirm(service, task, candidate)

    assert result['plan']['head_revision'] == 2
    assert plans.current_head('alice').revision == 2


@pytest.mark.parametrize('change', [
    'added', 'removed', 'archived', 'severity', 'confidence', 'scope', 'source_type',
    'valid_from', 'expires_at', 'summary',
])
def test_substantive_health_changes_refuse_activation(tmp_path, change):
    old = _card()
    initial = [] if change == 'added' else [old.model_dump(mode='json')]
    service, plans, task, candidate = _real_wiring(
        tmp_path, allergies=('花生',), health_memories=initial)
    memories = PostgresHealthMemoryRepository(service.repository.database, clock=lambda: NOW)
    updates = {
        'severity': {'severity': 'critical'},
        'confidence': {'confidence': 0.5},
        'scope': {'structured_json': {'movement': 'loaded flexion'}},
        'source_type': {'source_type': 'profile'},
        'valid_from': {'valid_from': NOW - timedelta(days=1)},
        'expires_at': {'expires_at': NOW + timedelta(days=1000)},
        'summary': {'summary': 'Updated declared knee restriction'},
    }
    if change == 'added':
        memories.add('alice', old)
    elif change == 'removed':
        memories.delete_user_data('alice')
    elif change == 'archived':
        memories.archive('alice', old.id)
    else:
        memories.add('alice', old.model_copy(update={'id': 'new', **updates[change]}), supersedes=old.id)

    with pytest.raises(ApplicationError, match='CONSTRAINT_CHANGED'):
        _confirm(service, task, candidate)

    assert plans.current_head('alice').revision == 1
    assert len(plans.list('alice')) == 1


def test_unversioned_health_authority_refuses_real_activation(tmp_path):
    service, plans, task, candidate = _real_wiring(tmp_path, allergies=('花生',))
    reader = plans.constraints_reader

    def unversioned(connection, owner):
        snapshot = reader(connection, owner)
        return ConstraintSnapshot(constraints=snapshot.constraints,
                                  versions={**snapshot.versions, 'health_memories': None})

    plans.constraints_reader = unversioned
    with pytest.raises(ApplicationError, match='CONSTRAINT_SOURCE_UNVERSIONED'):
        _confirm(service, task, candidate)
    assert plans.current_head('alice').revision == 1


@pytest.mark.parametrize('declaration', ['missing', 'unknown', 'empty', 'unversioned'])
def test_partial_reader_preserves_task_clarifications_until_explicitly_changed(tmp_path, declaration):
    service, plans, task, candidate = _real_wiring(tmp_path, allergies=('花生',))
    reader = plans.constraints_reader

    def partial(connection, owner):
        snapshot = reader(connection, owner)
        constraints = dict(snapshot.constraints, health_memories=[])
        versions = dict(snapshot.versions)
        constraints.pop('allergies_or_restrictions')
        versions.pop('allergies_or_restrictions')
        if declaration == 'unknown':
            constraints['allergies_or_restrictions'] = None
        elif declaration == 'empty':
            constraints['allergies_or_restrictions'] = []
            versions['allergies_or_restrictions'] = 'explicit-empty'
        elif declaration == 'unversioned':
            versions['allergies_or_restrictions'] = None
        return ConstraintSnapshot(constraints=constraints, versions=versions)

    plans.constraints_reader = partial
    if declaration in {'missing', 'unknown'}:
        assert _confirm(service, task, candidate)['plan']['head_revision'] == 2
    else:
        code = 'CONSTRAINT_CHANGED' if declaration == 'empty' else 'CONSTRAINT_SOURCE_UNVERSIONED'
        with pytest.raises(ApplicationError, match=code):
            _confirm(service, task, candidate)
        assert plans.current_head('alice').revision == 1


@pytest.mark.parametrize('change', ['added', 'removed'])
def test_partial_reader_still_detects_independent_health_changes(tmp_path, change):
    old = _card()
    initial = [] if change == 'added' else [old.model_dump(mode='json')]
    service, plans, task, candidate = _real_wiring(
        tmp_path, allergies=('花生',), health_memories=initial)
    memories = PostgresHealthMemoryRepository(service.repository.database, clock=lambda: NOW)
    if change == 'added':
        memories.add('alice', old)
    else:
        memories.delete_user_data('alice')
    reader = plans.constraints_reader

    def partial(connection, owner):
        snapshot = reader(connection, owner)
        constraints, versions = dict(snapshot.constraints), dict(snapshot.versions)
        constraints.pop('allergies_or_restrictions')
        versions.pop('allergies_or_restrictions')
        constraints['health_memories'] = [card for card in constraints['health_memories']
                                          if card['category'] == 'injury']
        return ConstraintSnapshot(constraints=constraints, versions=versions)

    plans.constraints_reader = partial
    with pytest.raises(ApplicationError, match='CONSTRAINT_CHANGED'):
        _confirm(service, task, candidate)
    assert plans.current_head('alice').revision == 1


def test_comparison_uses_only_effective_explicit_evidence_without_inference():
    ignored = [
        _card(status='archived'), _card(status='superseded'),
        _card(expires_at=NOW - timedelta(days=1)),
        _card(valid_from=NOW + timedelta(days=1)),
        _card().model_copy(update={'source_type': 'model_guess'}),
    ]
    assert effective_health_constraints({'health_memories': ignored}, now=NOW) == ()
    assert effective_health_constraints({'allergies_or_restrictions': ['unknown symptom']}, now=NOW) == ()
