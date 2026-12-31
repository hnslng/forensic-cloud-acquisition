"""Source binding and the durable inventory findings of a single acquisition."""
from contextlib import contextmanager
from psycopg.types.json import Jsonb

from backend.db import audit, connect
from providers.apple.adapter import ProviderError


class SourceIdentityError(ProviderError):
    """The run must stop before processing inventory or files."""


LEGACY_SOURCE = 'Dieser Lauf hat keine belegbare Quellbindung. Bitte einen neuen Sicherungslauf starten.'


@contextmanager
def account_guard(account_id):
    """Keep the source authorization stable while a worker or OAuth callback uses it."""
    with connect() as conn:
        conn.autocommit = True
        result = conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended('fca-acquisition-account:' || %s, 0)) AS held",
            (str(account_id),),
        ).fetchone()
        yield result['held']


def binding_for(job, identity):
    provider = job['provider']
    fields = {
        'apple': ('session_generation',),
        'google': ('permissionId',),
        'microsoft': ('id', 'drive_id', 'drive_type') if job['category'] == 'drive' else ('id',),
    }[provider]
    if not isinstance(identity, dict) or any(
        not isinstance(identity.get(field), str) or not identity[field].strip()
        for field in fields
    ):
        raise SourceIdentityError('Die Cloud-Quellidentität ist nicht eindeutig belegbar. Der Lauf ist gesperrt.')
    return {'provider': provider, **{field: identity[field] for field in fields}}


def bind_source(conn, job, identity):
    binding = binding_for(job, identity)
    persisted = job['source_identity']
    if persisted is None:
        raise SourceIdentityError(LEGACY_SOURCE)
    if persisted == {}:
        display = {key: value for key, value in identity.items() if key != 'session_generation'}
        conn.execute(
            'UPDATE acquisitions SET source_identity=%s,account_identity=%s WHERE id=%s',
            (Jsonb(binding), Jsonb(display), job['id']),
        )
    elif persisted != binding:
        raise SourceIdentityError('Cloud-Quellidentität oder Laufwerk weicht vom Laufbeginn ab. Der Lauf ist gesperrt.')


def block_source(conn, job, reason, actor=None):
    conn.execute(
        "UPDATE acquisitions SET status='failed',source_blocked=true,reason=%s,ended_at=now(),speed=0 WHERE id=%s",
        (reason, job['id']),
    )
    audit(conn, actor, 'acquisition_source_blocked', job['case_id'], job['operator_initials'],
          {'acquisition_id': str(job['id']), 'reason': reason})


def record_gap(acquisition_id, category, area, object_id, code, detail):
    # Commit at discovery, independently of file inserts and the producer's exit.
    with connect() as conn:
        conn.execute("""
            INSERT INTO acquisition_inventory_gaps(acquisition_id,category,area,object_id,code,detail)
            VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
        """, (acquisition_id, category, area, object_id, code, detail))


def resolve_verified_objects(conn, acquisition_id):
    # A verified file first observed *after* the gap is positive evidence for
    # that exact object and area. Absence in a later listing is never evidence.
    conn.execute("""
        INSERT INTO acquisition_inventory_resolutions(gap_id,file_id,sha256)
        SELECT g.id,f.id,f.sha256
        FROM acquisition_inventory_gaps g
        JOIN acquisition_files f ON f.acquisition_id=g.acquisition_id AND f.source_id=g.object_id
        JOIN acquisitions a ON a.id=g.acquisition_id AND a.category=g.category
        WHERE g.acquisition_id=%s AND g.code='unsupported_object'
          AND f.inventory_observed_at>g.discovered_at
          AND f.metadata->>'_fca_inventory_area'=g.area
          AND f.status='completed' AND f.sha256 IS NOT NULL
        ON CONFLICT DO NOTHING
    """, (acquisition_id,))


def has_open_findings(conn, acquisition_id):
    return conn.execute("""
        SELECT EXISTS(
            SELECT 1 FROM acquisition_inventory_gaps g
            LEFT JOIN acquisition_inventory_resolutions r ON r.gap_id=g.id
            WHERE g.acquisition_id=%s AND r.gap_id IS NULL
        ) AS pending
    """, (acquisition_id,)).fetchone()['pending']


def inventory_findings(conn, acquisition_id):
    return conn.execute("""
        SELECT g.id,g.category,g.area,g.object_id,g.code,g.detail,g.discovered_at,
               CASE WHEN r.gap_id IS NULL THEN 'offen' ELSE 'geklärt' END AS status,
               r.resolved_at,r.file_id AS verification_file_id,r.sha256 AS verification_sha256
        FROM acquisition_inventory_gaps g
        LEFT JOIN acquisition_inventory_resolutions r ON r.gap_id=g.id
        WHERE g.acquisition_id=%s ORDER BY g.id
    """, (acquisition_id,)).fetchall()
