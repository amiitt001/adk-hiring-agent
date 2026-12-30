"""Fifty generated documents with known source lines, independent of model replies."""

from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg
import pymupdf
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from review_store import digest

CLAIM = "Implemented a REST API for inventory tracking."
CRITERIA = [
    {"criterion_id": "api", "description": "Hands-on implementation of an inventory REST API",
     "max_points": 8, "points": {"implemented": 7}, "anchors": {"implemented": [CLAIM]}},
    {"criterion_id": "docker", "description": "Containerized an application with Docker",
     "max_points": 2, "points": {"implemented": 2},
     "anchors": {"implemented": ["Containerized the inventory application with Docker."]}},
]
USER, SESSION, TOKEN = "synthetic-reviewer", "review-synthetic", "offline-test-token"


@contextmanager
def database(base_dsn):
    """Create and drop only this run's randomly named schema."""
    schema = "replay_" + uuid4().hex
    with psycopg.connect(base_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        try:
            dsn = make_conninfo(base_dsn, options=f"-c search_path={schema}")
            with psycopg.connect(dsn) as db:
                ddl = Path(__file__).resolve().parents[1] / "sql/resume_reviews.sql"
                db.execute(ddl.read_text())
                db.execute("INSERT INTO review_jobs VALUES ('org','job','1','1',%s,3600)", (Jsonb(CRITERIA),))
                db.execute("INSERT INTO review_applications VALUES ('org','application','job')")
                db.execute("INSERT INTO review_grants VALUES (%s,%s,%s,'org','application','job',now()+interval '1 hour')",
                           (digest(TOKEN.encode()), USER, SESSION))
            yield dsn
        finally:
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


def synthetic(index):
    kind = index % 7
    claim = [CLAIM, CLAIM, CLAIM, "REST API API API Docker Docker Docker",
             "2019? to 2021? Inventory project participation.",
             "Never implemented a REST API.", "Maintained office equipment."][kind]
    paragraphs = [f"Synthetic portfolio {index + 1}", claim]
    text = "\n".join(paragraphs)
    if kind not in (1, 2):
        return text.encode(), "text/plain", text, kind == 0
    with pymupdf.open() as doc:
        page = doc.new_page()
        if kind == 1:
            page.insert_text((40, 50), paragraphs[0], fontsize=10)
            page.insert_text((300, 50), claim, fontsize=10)
        else:
            page.insert_text((40, 50), text, fontsize=12)
            png = page.get_pixmap(matrix=pymupdf.Matrix(2, 2)).tobytes("png")
            doc.delete_page(0)
            page = doc.new_page()
            page.insert_image(page.rect, stream=png)
        return doc.tobytes(no_new_id=True), "application/pdf", text, True
