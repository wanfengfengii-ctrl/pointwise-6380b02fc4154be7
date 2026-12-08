import json

from app.editing.revisions import get_revision
from app.programming.dependencies import find_revisions_by_source, list_revision_sources
from app.recordings.storage import (
    BusinessError, get_source, payload_exists, require_identifier, source_transaction, transaction,
)


def initialize_delivery_schema(db):
    db.execute('''
        CREATE TABLE IF NOT EXISTS catalogue_events (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            programme TEXT NOT NULL,
            revision_id TEXT NOT NULL,
            action TEXT NOT NULL CHECK (action IN ('publish', 'replace', 'hide', 'down'))
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS catalogue_receivers (
            receiver_id TEXT PRIMARY KEY,
            snapshot_cursor INTEGER NOT NULL,
            cursor INTEGER NOT NULL,
            snapshot_items TEXT NOT NULL
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS catalogue_batches (
            batch_id TEXT PRIMARY KEY,
            receiver_id TEXT NOT NULL REFERENCES catalogue_receivers(receiver_id),
            from_cursor INTEGER NOT NULL,
            to_cursor INTEGER NOT NULL,
            acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1)),
            changes TEXT NOT NULL
        )
    ''')


def record_catalogue_event(db, programme, revision_id, action):
    db.execute(
        'INSERT INTO catalogue_events(programme, revision_id, action) VALUES (?, ?, ?)',
        (programme, revision_id, action),
    )


def find_current_by_revision(db, revision_id):
    return db.execute('SELECT * FROM listings WHERE revision_id = ?', (revision_id,)).fetchone()


def list_current_listings(db):
    return db.execute('SELECT * FROM listings ORDER BY programme').fetchall()


def _event_head(db):
    return db.execute('SELECT COALESCE(MAX(sequence), 0) AS head FROM catalogue_events').fetchone()['head']


def _hide_exists(db, revision_id):
    return db.execute(
        "SELECT 1 FROM catalogue_events WHERE revision_id = ? AND action = 'hide' LIMIT 1",
        (revision_id,),
    ).fetchone() is not None


def _source_state(assets, source_id):
    """Mirror availability.check_source_set for one source without cross-importing it."""
    source = get_source(assets, source_id)
    if source is None or source['state'] == 'cleared':
        return 'unavailable'
    if source['state'] == 'withdrawing' or not payload_exists(assets, source_id):
        return 'pending'
    return 'available'


def record_pending_hides(public, source, source_id):
    """Record one hide per currently visible current revision referencing the source.

    Runs when the source enters the pending review stage. Revisions already replaced
    or disabled, and revisions whose remaining sources stay usable, are not hidden.
    The append-only guard keeps this safe to replay while reconciling a retry.
    """
    with source_transaction(source, write=False) as assets:
        with transaction(public, write=False) as db:
            candidates = find_revisions_by_source(db, source_id)
            visible = []
            for revision_id in candidates:
                listing = find_current_by_revision(db, revision_id)
                if listing is None or not listing['enabled'] or _hide_exists(db, revision_id):
                    continue
                sources = list_revision_sources(db, revision_id)
                if any(_source_state(assets, key) != 'available' for key in sources):
                    visible.append((listing['programme'], revision_id))
        if not visible:
            return
        with transaction(public) as db:
            # Re-check inside the write transaction: a concurrent replacement may
            # have moved the current pointer before this commit lands.
            for programme, revision_id in visible:
                listing = find_current_by_revision(db, revision_id)
                if listing is None or not listing['enabled'] or _hide_exists(db, revision_id):
                    continue
                record_catalogue_event(db, programme, revision_id, 'hide')


def _catalogue_item(db, listing):
    edition = get_revision(db, listing['revision_id'])
    return {'programme': listing['programme'], 'revision_id': edition['revision_id'], 'total': edition['total']}


def _visible_snapshot(public, source):
    with source_transaction(source, write=False) as assets:
        with transaction(public, write=False) as db:
            items = []
            for listing in list_current_listings(db):
                if not listing['enabled']:
                    continue
                sources = list_revision_sources(db, listing['revision_id'])
                if all(_source_state(assets, key) == 'available' for key in sources):
                    items.append(_catalogue_item(db, listing))
            return items, _event_head(db)


def snapshot(public, source, receiver_id):
    require_identifier(receiver_id, 'invalid_receiver_id')
    with transaction(public, write=False) as db:
        existing = db.execute(
            'SELECT * FROM catalogue_receivers WHERE receiver_id = ?', (receiver_id,),
        ).fetchone()
        if existing is not None:
            return {'items': json.loads(existing['snapshot_items']), 'cursor': existing['snapshot_cursor']}
    items, head = _visible_snapshot(public, source)
    with transaction(public) as db:
        # A concurrent request may have created the receiver; the first snapshot wins.
        existing = db.execute(
            'SELECT * FROM catalogue_receivers WHERE receiver_id = ?', (receiver_id,),
        ).fetchone()
        if existing is not None:
            return {'items': json.loads(existing['snapshot_items']), 'cursor': existing['snapshot_cursor']}
        db.execute(
            'INSERT INTO catalogue_receivers(receiver_id, snapshot_cursor, cursor, snapshot_items) '
            'VALUES (?, ?, ?, ?)',
            (receiver_id, head, head, json.dumps(items)),
        )
    return {'items': items, 'cursor': head}


def _get_receiver(db, receiver_id):
    receiver = db.execute(
        'SELECT * FROM catalogue_receivers WHERE receiver_id = ?', (receiver_id,),
    ).fetchone()
    if receiver is None:
        raise BusinessError(404, 'unknown_receiver')
    return receiver


def _event_changes(db, after_cursor):
    rows = db.execute(
        'SELECT programme, revision_id, action FROM catalogue_events '
        'WHERE sequence > ? ORDER BY sequence',
        (after_cursor,),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_changes(public, source, receiver_id, batch_id):
    require_identifier(receiver_id, 'invalid_receiver_id')
    require_identifier(batch_id, 'invalid_batch_id')
    with transaction(public) as db:
        receiver = _get_receiver(db, receiver_id)
        existing = db.execute(
            'SELECT * FROM catalogue_batches WHERE batch_id = ?', (batch_id,),
        ).fetchone()
        if existing is not None:
            if existing['receiver_id'] != receiver_id:
                raise BusinessError(409, 'batch_bound_elsewhere')
            return {'changes': json.loads(existing['changes']), 'to_cursor': existing['to_cursor']}

        outstanding = db.execute(
            'SELECT 1 FROM catalogue_batches WHERE receiver_id = ? AND acknowledged = 0 LIMIT 1',
            (receiver_id,),
        ).fetchone()
        if outstanding is not None:
            raise BusinessError(409, 'batch_unacknowledged')

        changes = _event_changes(db, receiver['cursor'])
        to_cursor = db.execute(
            'SELECT COALESCE(MAX(sequence), ?) AS head FROM catalogue_events',
            (receiver['cursor'],),
        ).fetchone()['head']
        if changes:
            # Only a non-empty batch occupies the number and blocks later batches.
            db.execute(
                'INSERT INTO catalogue_batches(batch_id, receiver_id, from_cursor, to_cursor, changes) '
                'VALUES (?, ?, ?, ?, ?)',
                (batch_id, receiver_id, receiver['cursor'], to_cursor, json.dumps(changes)),
            )
        return {'changes': changes, 'to_cursor': to_cursor}


def acknowledge(public, source, receiver_id, batch_id):
    require_identifier(receiver_id, 'invalid_receiver_id')
    require_identifier(batch_id, 'invalid_batch_id')
    with transaction(public) as db:
        _get_receiver(db, receiver_id)
        batch = db.execute(
            'SELECT * FROM catalogue_batches WHERE batch_id = ?', (batch_id,),
        ).fetchone()
        if batch is None:
            raise BusinessError(404, 'unknown_batch')
        if batch['receiver_id'] != receiver_id:
            raise BusinessError(409, 'batch_bound_elsewhere')
        if not batch['acknowledged']:
            db.execute(
                'UPDATE catalogue_batches SET acknowledged = 1 WHERE batch_id = ?', (batch_id,),
            )
            # Acknowledgement only moves the position forward; repeated or older acks
            # never move it backwards.
            db.execute(
                'UPDATE catalogue_receivers SET cursor = MAX(cursor, ?) WHERE receiver_id = ?',
                (batch['to_cursor'], receiver_id),
            )
        return {'to_cursor': batch['to_cursor']}
