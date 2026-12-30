"""Short PostgreSQL transactions. Never hold a database lock during inference."""

import hashlib
import json
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

if __package__:
    from .review_document import ReviewPaused
    from .review_evidence import Rubric
else:
    from review_document import ReviewPaused
    from review_evidence import Rubric


def digest(value):
    return hashlib.sha256(value).hexdigest()


class ReviewStore:
    def __init__(self, dsn, token, user_id, session_id):
        self.dsn = dsn
        self.identity = (digest(token.encode()), user_id, session_id)

    @contextmanager
    def authorized(self):
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=5) as db:
            job = db.execute("""
                SELECT j.*, a.application_id FROM review_grants g
                JOIN review_applications a USING (org_id, application_id, job_id)
                JOIN review_jobs j USING (org_id, job_id)
                WHERE g.token_sha256=%s AND g.user_id=%s AND g.session_id=%s
                  AND g.expires_at > clock_timestamp() FOR SHARE OF g,a,j
            """, self.identity).fetchone()
            if not job:
                raise ReviewPaused("Review access denied.", status="denied")
            if not job["approved_criteria"] or not job["rubric_version"]:
                raise ReviewPaused("Review paused until the job has an approved, versioned rubric.")
            yield db, job

    @staticmethod
    def key(job, file_digest, versions):
        return digest(json.dumps([job, file_digest, versions], sort_keys=True).encode())

    def claim(self, data, versions, owner):
        with self.authorized() as (db, job):
            file_digest = digest(data)
            rubric = Rubric.model_validate(job["approved_criteria"])
            key = self.key(job, file_digest, versions)
            # Expired results are never returned. Deployment also schedules a
            # periodic expiry DELETE so idle applications are physically purged.
            db.execute("DELETE FROM review_results WHERE cache_key=%s AND expires_at <= now()", (key,))
            row = db.execute("""
                INSERT INTO review_results(cache_key,org_id,application_id,file_digest,owner,lease_until,expires_at)
                VALUES (%s,%s,%s,%s,%s,now()+interval '2 minutes',now()+%s*interval '1 second')
                ON CONFLICT(cache_key) DO UPDATE SET owner=excluded.owner, lease_until=excluded.lease_until
                WHERE review_results.report IS NULL AND
                      (review_results.owner IS NULL OR review_results.lease_until <= now())
                RETURNING parsed
            """, (key, job["org_id"], job["application_id"], file_digest, owner,
                  job["retention_seconds"])).fetchone()
            if row is not None:
                return file_digest, key, rubric, "claimed", row["parsed"]
            result = db.execute("SELECT report FROM review_results WHERE cache_key=%s AND expires_at > now()",
                                (key,)).fetchone()
            if result and result["report"] is not None:
                return file_digest, key, rubric, "hit", result["report"]
            return file_digest, key, rubric, "pending", None

    def update(self, file_digest, versions, key, owner, step, value=None):
        changes = {
            "renew": "lease_until=now()+interval '2 minutes'",
            "parsed": "parsed=%s",
            "release": "owner=NULL, lease_until=NULL",
            "finish": "report=%s, parsed=NULL, owner=NULL, lease_until=NULL",
        }
        args = [Jsonb(value)] if step == "parsed" else [value] if step == "finish" else []
        with self.authorized() as (db, job):
            if self.key(job, file_digest, versions) != key:
                raise ReviewPaused("Review inputs changed. Submit again against the current rubric.")
            updated = db.execute("UPDATE review_results SET " + changes[step] +
                                 " WHERE cache_key=%s AND owner=%s AND lease_until > now() AND expires_at > now()",
                                 [*args, key, owner])
            if updated.rowcount != 1:
                raise ReviewPaused("Review ownership expired or the file was deleted. Submit again.")


def purge_expired(dsn):
    with psycopg.connect(dsn, connect_timeout=5) as db:
        return db.execute("DELETE FROM review_results WHERE expires_at <= now()").rowcount
