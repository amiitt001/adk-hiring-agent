-- Install once in the review database. The hiring system owns jobs,
-- applications and grants. The review worker only writes review_results.
CREATE TABLE review_jobs (
    org_id text NOT NULL,
    job_id text NOT NULL,
    job_version text NOT NULL,
    rubric_version text,
    approved_criteria jsonb,
    retention_seconds integer NOT NULL CHECK (retention_seconds > 0),
    PRIMARY KEY (org_id, job_id)
);
CREATE TABLE review_applications (
    org_id text NOT NULL,
    application_id text NOT NULL,
    job_id text NOT NULL,
    PRIMARY KEY (org_id, application_id),
    FOREIGN KEY (org_id, job_id) REFERENCES review_jobs ON DELETE CASCADE,
    UNIQUE (org_id, application_id, job_id)
);
CREATE TABLE review_grants (
    token_sha256 text NOT NULL,
    user_id text NOT NULL,
    session_id text NOT NULL CHECK (left(session_id, 7) = 'review-'),
    org_id text NOT NULL,
    application_id text NOT NULL,
    job_id text NOT NULL,
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (user_id, session_id, token_sha256),
    FOREIGN KEY (org_id, application_id, job_id)
        REFERENCES review_applications (org_id, application_id, job_id) ON DELETE CASCADE
);
CREATE TABLE review_results (
    cache_key text PRIMARY KEY,
    org_id text NOT NULL,
    application_id text NOT NULL,
    file_digest text NOT NULL,
    owner uuid,
    lease_until timestamptz,
    expires_at timestamptz NOT NULL,
    parsed jsonb,
    report text,
    FOREIGN KEY (org_id, application_id) REFERENCES review_applications ON DELETE CASCADE,
    CHECK ((owner IS NULL) = (lease_until IS NULL)),
    CHECK (report IS NULL OR (owner IS NULL AND parsed IS NULL))
);
CREATE INDEX review_results_expiry ON review_results (expires_at);
