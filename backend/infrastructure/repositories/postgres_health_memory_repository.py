"""Owner-scoped, append-only evidence with explicit historical supersession."""
import json
from datetime import datetime, timezone

from backend.domain.health_memory import HealthMemoryCard, extract_profile_memories


class PostgresHealthMemoryRepository:
    def __init__(self, database, *, clock=None):
        self.database = database
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def list(self, user_id, *, active_only=True):
        with self.database.connection() as connection:
            rows = connection.execute('SELECT * FROM user_health_memories WHERE user_id = ? ORDER BY created_at, id',
                                      (user_id,)).fetchall()
        cards = [HealthMemoryCard.model_validate(dict(row)) for row in rows]
        return [card for card in cards if not active_only or card.effective(self.clock())]

    def get(self, user_id, memory_id):
        return next((card for card in self.list(user_id, active_only=False) if card.id == memory_id), None)

    def add(self, user_id, card, *, supersedes=None):
        with self.database.transaction() as connection:
            return self._add_with(connection, user_id, card, supersedes=supersedes)

    def _add_with(self, connection, user_id, card, *, supersedes=None):
        card = HealthMemoryCard.model_validate(card)
        if card.user_id != user_id:
            raise PermissionError('MEMORY_OWNER_MISMATCH')
        if card.source_type not in {'profile', 'user_confirmed'}:
            raise ValueError('EXPLICIT_MEMORY_SOURCE_REQUIRED')
        # Serialize same-owner evidence changes and dedup, including a first
        # insert. Do not silently replace evidence sharing category/subject.
        connection.execute('SELECT pg_advisory_xact_lock(hashtextextended(?, 0))', ('health-memory:' + user_id,))
        rows = connection.execute('SELECT * FROM user_health_memories WHERE user_id = ?', (user_id,)).fetchall()
        if supersedes is not None:
            old = next((row for row in rows if row['id'] == supersedes), None)
            if old is None or old['category'] != card.category or old['subject'] != card.subject:
                raise ValueError('MEMORY_PREDECESSOR_INVALID')
        duplicate = None
        for row in rows:
            old = HealthMemoryCard.model_validate(dict(row))
            if all(getattr(old, key) == getattr(card, key) for key in (
                'category', 'subject', 'summary', 'structured_json', 'severity', 'confidence',
                'source_type', 'source_ref', 'valid_from', 'expires_at', 'status')):
                duplicate = old
                break
        if supersedes == card.id or (duplicate is not None and supersedes == duplicate.id):
            raise ValueError('MEMORY_SELF_SUPERSESSION')
        if supersedes:
            connection.execute("UPDATE user_health_memories SET status = 'superseded', updated_at = NOW() WHERE user_id = ? AND id = ?",
                               (user_id, supersedes))
        if duplicate is not None:
            return duplicate
        payload = card.model_dump(mode='json')
        columns = tuple(payload)
        values = [json.dumps(payload[key]) if key == 'structured_json' else payload[key] for key in columns]
        placeholders = ['?::jsonb' if key == 'structured_json' else '?' for key in columns]
        connection.execute(f"INSERT INTO user_health_memories ({', '.join(columns)}) VALUES ({', '.join(placeholders)})", values)
        return card

    def archive(self, user_id, memory_id):
        with self.database.connection() as connection:
            connection.execute("UPDATE user_health_memories SET status = 'archived', updated_at = NOW() WHERE user_id = ? AND id = ?",
                               (user_id, memory_id))

    def sync_profile(self, user_id, profile):
        with self.database.transaction() as connection:
            self.sync_profile_with(connection, user_id, profile)

    def sync_profile_with(self, connection, user_id, profile):
        connection.execute('SELECT pg_advisory_xact_lock(hashtextextended(?, 0))', ('health-memory:' + user_id,))
        incoming = extract_profile_memories(profile, user_id)
        for card in incoming:
            self._add_with(connection, user_id, card)
        # Only profile-derived evidence from this exact snapshot source evolves;
        # independently confirmed restrictions remain intact.
        keys = {(card.category, card.subject, card.summary) for card in incoming}
        rows = connection.execute('SELECT * FROM user_health_memories WHERE user_id = ?', (user_id,)).fetchall()
        for row in rows:
            old = HealthMemoryCard.model_validate(dict(row))
            if (old.source_type == 'profile' and old.source_ref == 'current-profile'
                    and old.status == 'active'
                    and (old.category, old.subject, old.summary) not in keys):
                connection.execute("UPDATE user_health_memories SET status = 'archived', updated_at = NOW() WHERE user_id = ? AND id = ?",
                                   (user_id, old.id))

    def export_user_data(self, user_id, *, max_bytes):
        result = json.dumps([card.model_dump(mode='json') for card in self.list(user_id, active_only=False)],
                            ensure_ascii=False).encode('utf-8')
        if len(result) > max_bytes:
            raise ValueError('Health memory export exceeds size limit')
        return result

    def delete_user_data(self, user_id):
        with self.database.connection() as connection:
            connection.execute('DELETE FROM user_health_memories WHERE user_id = ?', (user_id,))
