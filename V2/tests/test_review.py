import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import psycopg
import pymupdf
from google.genai.errors import ClientError

from model_fallback import approved_review_models, extract_with_fallback
from review_document import ReviewPaused, parse_document
from review_evidence import Rubric, assess
from review_fixtures import CLAIM, CRITERIA, SESSION, TOKEN, USER, database, synthetic
from review_service import ReviewOutcome, review_upload
from review_store import ReviewStore

ROWS = [{"criterion_id": "api", "lines": ["p1-l2"], "evidence": "implemented"},
        {"criterion_id": "docker", "lines": [], "evidence": "unknown"}]


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.doc = parse_document(synthetic(0)[0], "text/plain")
        self.rubric = Rubric.model_validate(CRITERIA)

    def test_anchored_points_and_coverage(self):
        report, missing, disputed = assess(json.dumps(ROWS), self.rubric, self.doc)
        self.assertIn("7/8 assessed, 80% coverage", report)
        self.assertIn(f"[p1-l2] ` {CLAIM} `", report)
        self.assertEqual((missing, disputed), (1, 0))
        self.rubric.root[0].points.clear()
        self.assertIn("no approved points rule", assess(json.dumps(ROWS), self.rubric, self.doc)[0])

    def test_invalid_evidence(self):
        for change in ({"evidence": "advanced"}, {"score": 7}, {"lines": ["p99-l9"]},
                       {"lines": []}, {"lines": ["p1-l2", "p1-l2"]}, {"criterion_id": "bogus"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                assess(json.dumps([ROWS[0] | change, ROWS[1]]), self.rubric, self.doc)
        for inputs in (ROWS[:1], [ROWS[0], ROWS[0]], ROWS + ROWS):
            with self.assertRaises(ValueError):
                assess(json.dumps(inputs), self.rubric, self.doc)

    def test_negation_stuffing_dates_and_missing_skill(self):
        for i in range(3, 7):
            doc = parse_document(synthetic(i)[0], "text/plain")
            report, _, disputed = assess(json.dumps(ROWS), self.rubric, doc)
            self.assertIn("0% coverage", report)
            self.assertEqual(disputed, 1)

    def test_contacts_headers_and_references(self):
        doc = pymupdf.open()
        for i in (1, 2):
            doc.new_page().insert_text((40, 45), f"Portfolio\nname@example.org\ngithub.com/sample\nProject {i}")
        parsed = parse_document(doc.tobytes(), "application/pdf")
        doc.close()
        self.assertEqual(parsed.lines, {"p1-l1": "Portfolio", "p1-l4": "Project 1", "p2-l4": "Project 2"})
        self.assertEqual(parsed.github, ["sample"])

    def test_hidden_or_oversized_text_pauses(self):
        doc = pymupdf.open()
        doc.new_page().insert_text((10, 20), CLAIM, render_mode=3)
        with self.assertRaises(ReviewPaused):
            parse_document(doc.tobytes(), "application/pdf")
        doc.close()
        with self.assertRaises(ReviewPaused):
            parse_document(b"a" * 100000, "text/plain")

    def test_endpoint_approval_is_independent(self):
        self.assertEqual(approved_review_models({"MODEL_FALLBACKS": "openai/other"}), ())
        with self.assertRaises(ValueError):
            approved_review_models({"RESUME_APPROVED_MODELS": "arbitrary/endpoint"})


class BillingTests(unittest.TestCase):
    def test_resumed_usage_and_free_tier(self):
        from summarize_review_benchmark import summarize
        rows = []
        for case in range(1, 51):
            for flow, attempts in (("original", 3), ("cold", 1), ("repeat", 0)):
                events = [{"event": "provider_attempt", "model": "primary"},
                          {"event": "provider_response", "model": "primary", "input_tokens": 100,
                           "cached_input_tokens": 40, "billable_output_tokens": 10}] * attempts
                rows.append({"case": case, "live": True, "report": "sample", "ok": True, "flow": flow,
                             "elapsed_ms": 1, "events": events})
        rows.append({"case": 1, "live": True, "report": "failed", "ok": False, "flow": "cold", "elapsed_ms": 2,
                     "events": [{"event": "provider_attempt", "model": "primary"},
                                {"event": "provider_failure", "model": "primary"}]})
        rates = {"per_million": {"primary": {"input": 2, "cached_input": 1, "output": 4}},
                 "hosting": {"original": 0.01, "cold": 0.01, "repeat": 0.01}, "ocr_per_page": 0}
        result = summarize(rows, rates)
        self.assertNotIn("savings_percent", result["cold"])
        rates["unmetered_charge"] = {"cold": 0}
        result = summarize(rows, rates)
        self.assertEqual(result["cold"]["provider_attempts"], 51)
        self.assertAlmostEqual(result["cold"]["operating_cost"], 0.02)
        self.assertAlmostEqual(result["cold"]["savings_percent"], 50)
        rates["per_million"]["primary"] = dict.fromkeys(("input", "cached_input", "output"), 0)
        rates["hosting"] = dict.fromkeys(("original", "cold", "repeat"), 0)
        self.assertNotIn("savings_percent", summarize(rows, rates)["cold"])


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limit_is_counted_and_only_approved_models_run(self):
        reply = AsyncMock(side_effect=[ClientError(429, {}), ("[]", {"input_tokens": 123})])
        with patch("model_fallback.review_provider", reply), patch("model_fallback.review_metric") as metrics:
            self.assertEqual(await extract_with_fallback(("gemini-a", "openai/b"), "rules", "private", "run"), "[]")
        self.assertEqual([c.args[0] for c in reply.await_args_list], ["gemini-a", "openai/b"])
        self.assertEqual([c.args[0] for c in metrics.call_args_list],
                         ["provider_attempt", "provider_failure", "provider_attempt", "provider_response"])
        self.assertNotIn("private", str(metrics.call_args_list))

    async def test_review_provider_and_settings_use_vertex_adc_when_enabled(self):
        import importlib
        from types import SimpleNamespace
        import model_fallback
        import settings

        fake_result = SimpleNamespace(
            text="[]",
            usage_metadata=SimpleNamespace(prompt_token_count=10, cached_content_token_count=0,
                                           candidates_token_count=2, thoughts_token_count=0),
        )
        fake_aio = SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(return_value=fake_result)))

        class FakeClient:
            calls = []

            def __init__(self, **kwargs):
                FakeClient.calls.append(kwargs)
                self.aio = self

            async def __aenter__(self):
                return fake_aio

            async def __aexit__(self, *args):
                return False

        vertex_env = {
            "GOOGLE_GENAI_USE_VERTEXAI": "true",
            "GOOGLE_CLOUD_PROJECT": "lostfound-ec39d",
            "GOOGLE_CLOUD_LOCATION": "us-central1",
            "GEMINI_API_KEY": "stale-key",
            "GOOGLE_API_KEY": "stale-google-key",
        }
        with patch.dict(os.environ, vertex_env), \
                patch("model_fallback.Client", FakeClient):
            importlib.reload(settings)
            self.assertNotIn("GEMINI_API_KEY", os.environ)
            self.assertNotIn("GOOGLE_API_KEY", os.environ)
            raw, usage = await model_fallback.review_provider("gemini-3.5-flash", "rules", "payload", 15)
            self.assertEqual(raw, "[]")
            self.assertEqual(usage["input_tokens"], 10)
            self.assertEqual(FakeClient.calls[0]["vertexai"], True)
            self.assertEqual(FakeClient.calls[0]["project"], "lostfound-ec39d")
            self.assertEqual(FakeClient.calls[0]["location"], "us-central1")
            self.assertNotIn("api_key", FakeClient.calls[0])
            self.assertIsNone(FakeClient.calls[0]["http_options"].base_url)
        importlib.reload(settings)


@unittest.skipUnless(os.getenv("REVIEW_TEST_DSN"), "set REVIEW_TEST_DSN to a disposable PostgreSQL database")
class PostgresTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dsn = self.enterContext(database(os.environ["REVIEW_TEST_DSN"]))
        self.enterContext(patch.dict(os.environ, REVIEW_DATABASE_URL=self.dsn, RESUME_APPROVED_MODELS="gemini-test"))
        self.mock = self.enterContext(patch("review_service.extract_with_fallback", return_value=json.dumps(ROWS)))
        self.data, self.mime, _, _ = synthetic(0)

    def upload(self, token=TOKEN):
        return review_upload(USER, SESSION, token, self.data, self.mime)

    def sql(self, query, *params):
        with psycopg.connect(self.dsn) as db:
            db.execute(query, params)

    async def test_cache_revocation_version_expiry_and_deletion(self):
        original = await self.upload()
        self.assertEqual(original.status, "completed")
        self.assertFalse(original.cached)
        self.assertIn("7/8 assessed", original.message)
        cached = await self.upload()
        self.assertEqual(cached.status, "completed")
        self.assertTrue(cached.cached)
        self.assertEqual(cached.message, original.message)
        denied = await self.upload("wrong")
        self.assertEqual(denied.status, "denied")
        self.assertEqual(denied.message, "Review access denied.")
        self.assertEqual(self.mock.await_count, 1)
        self.sql("UPDATE review_jobs SET job_version='2'")
        refreshed = await self.upload()
        self.assertEqual((refreshed.status, refreshed.cached, refreshed.message), ("completed", False, original.message))
        self.sql("UPDATE review_results SET expires_at=now()")
        rebuilt = await self.upload()
        self.assertEqual((rebuilt.status, rebuilt.cached, rebuilt.message), ("completed", False, original.message))
        self.assertEqual(self.mock.await_count, 3)
        # Revoking the grant on a cache hit must return no report and trigger zero provider calls.
        self.sql("DELETE FROM review_grants")
        revoked = await self.upload()
        self.assertEqual(revoked.status, "denied")
        self.assertNotIn("7/8", revoked.message)
        self.assertEqual(self.mock.await_count, 3)
        self.sql("DELETE FROM review_applications")
        deleted = await self.upload()
        self.assertEqual(deleted.status, "denied")
        with psycopg.connect(self.dsn) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM review_results").fetchone()[0], 0)

    async def test_atomic_claim_and_stale_writer(self):
        started, resume = asyncio.Event(), asyncio.Event()

        async def delayed(*args):
            started.set()
            await resume.wait()
            return json.dumps(ROWS)

        self.mock.side_effect = delayed
        first = asyncio.create_task(self.upload())
        await asyncio.wait_for(started.wait(), 10)
        pending = await self.upload()
        self.assertEqual(pending.status, "pending")
        self.assertIn("pending", pending.message)
        resume.set()
        done = await first
        self.assertEqual(done.status, "completed")
        self.assertIn("7/8", done.message)
        self.assertEqual(self.mock.await_count, 1)
        store = ReviewStore(self.dsn, TOKEN, USER, SESSION)
        owner = uuid4()
        file_id, key, _, _, _ = store.claim(b"other", ["v1"], owner)
        self.sql("UPDATE review_results SET lease_until=now() WHERE cache_key=%s", key)
        self.assertEqual(store.claim(b"other", ["v1"], uuid4())[3], "claimed")
        with self.assertRaises(ReviewPaused):
            store.update(file_id, ["v1"], key, owner, "finish", "stale")

    async def test_failed_output_resumes_parsing_and_unapproved_rubric_pauses(self):
        self.mock.side_effect = ["{}", json.dumps(ROWS)]
        invalid = await self.upload()
        self.assertEqual(invalid.status, "human_review")
        self.assertIn("invalid evidence", invalid.message)
        with patch("review_service.parse_document", side_effect=AssertionError):
            resumed = await self.upload()
            self.assertEqual(resumed.status, "completed")
            self.assertIn("7/8 assessed", resumed.message)
        self.sql("UPDATE review_jobs SET rubric_version=NULL")
        paused = await self.upload()
        self.assertEqual(paused.status, "human_review")
        self.assertIn("approved", paused.message)
        self.assertEqual(self.mock.await_count, 2)

    async def test_access_revoked_during_extraction(self):
        async def revoke(*args):
            self.sql("DELETE FROM review_grants")
            return json.dumps(ROWS)
        self.mock.side_effect = revoke
        revoked = await self.upload()
        self.assertEqual(revoked.status, "denied")
        self.assertEqual(revoked.message, "Review access denied.")
        with psycopg.connect(self.dsn) as db:
            self.assertIsNone(db.execute("SELECT report FROM review_results").fetchone()[0])


class WebRoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import httpx
        from review_web import app

        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)
        self.body = {"appName": "hiring_agent", "sessionId": SESSION, "userId": USER,
                     "newMessage": {"role": "user", "parts": [{"text": CLAIM}]}}
        self.headers = {"Authorization": "Bearer synthetic"}

    async def test_both_routes_bypass_adk_and_take_credentials_from_transport(self):
        done = ReviewOutcome("completed", "validated", cached=False)
        with patch("agent.review_upload", new_callable=AsyncMock, return_value=done) as upload:
            for path in ("/run", "/run_sse"):
                result = await self.client.post(path, json=self.body, headers=self.headers)
                self.assertEqual(result.status_code, 200)
                self.assertIn("validated", result.text)
                self.assertEqual(result.headers["cache-control"], "no-store")
                self.assertEqual(result.headers["x-review-status"], "completed")
                upload.assert_awaited_with(USER, SESSION, "synthetic", CLAIM.encode(), "text/plain")
            self.assertEqual((await self.client.post("/run", json=self.body)).status_code, 401)
            self.assertEqual(upload.await_count, 2)

    async def test_shared_host_hides_adk_ui_sessions_admin_and_ordinary_chat(self):
        with patch("review_web.route_review", new_callable=AsyncMock) as route:
            for method, path in (
                ("GET", "/"),
                ("GET", "/dev-ui/"),
                ("GET", "/list-apps"),
                ("GET", "/dev/build_graph/hiring_agent"),
                ("GET", "/apps/hiring_agent/users/u1/sessions"),
                ("POST", "/apps/hiring_agent/users/u1/sessions"),
                ("GET", "/debug/trace/session/s1"),
            ):
                resp = await self.client.request(method, path)
                self.assertEqual(resp.status_code, 404, (method, path))

            for session_id, parts in (
                ("ordinary-chat", [{"text": "Hello"}]),
                ("ordinary-chat", [{"inlineData": {"data": "YQ==", "mimeType": "text/plain"}}]),
            ):
                payload = {**self.body, "sessionId": session_id, "newMessage": {"role": "user", "parts": parts}}
                self.assertEqual((await self.client.post("/run", json=payload)).status_code, 401)
                denied = await self.client.post("/run", json=payload, headers=self.headers)
                self.assertEqual(denied.status_code, 403)
                self.assertEqual(denied.json()["status"], "denied")
            route.assert_not_awaited()

    async def test_structured_status_mapping_across_web_and_cli(self):
        import io
        import tempfile
        from contextlib import redirect_stdout
        from pathlib import Path
        import review_service

        cases = [
            ("completed", "7/8 assessed", False, 200, 0),
            ("pending", "Review pending.", False, 202, 2),
            ("denied", "Review access denied.", False, 403, 1),
            ("human_review", "Document extraction needs human review.", False, 422, 3),
            ("unavailable", "Review unavailable.", False, 503, 4),
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            sample = Path(tmpdir) / "resume.txt"
            sample.write_text(CLAIM)
            for status, msg, cached, http_code, cli_code in cases:
                outcome = ReviewOutcome(status, msg, cached=cached)
                with self.subTest(status=status):
                    with patch("agent.review_upload", new_callable=AsyncMock, return_value=outcome):
                        for path in ("/run", "/run_sse"):
                            resp = await self.client.post(path, json=self.body, headers=self.headers)
                            self.assertEqual(resp.status_code, http_code)
                            self.assertEqual(resp.headers["x-review-status"], status)
                            if status != "completed":
                                self.assertEqual(resp.json()["status"], status)
                                self.assertEqual(resp.json()["message"], msg)
                    with patch.dict(os.environ, {"REVIEW_ACCESS_TOKEN": TOKEN}), \
                            patch("review_service.review_upload", new_callable=AsyncMock, return_value=outcome):
                        buf = io.StringIO()
                        with redirect_stdout(buf):
                            code = await asyncio.to_thread(review_service.main, [USER, SESSION, str(sample)])
                        self.assertEqual(code, cli_code)
                        self.assertEqual(buf.getvalue().strip(), msg)

    def test_dockerfile_and_dockerignore_exclude_local_state(self):
        from pathlib import Path
        v2_dir = Path(__file__).resolve().parents[1]
        dockerfile = (v2_dir / "Dockerfile").read_text()
        dockerignore = (v2_dir / ".dockerignore").read_text()
        self.assertNotIn("COPY . .", dockerfile)
        self.assertNotIn("COPY --chown=app:app . .", dockerfile)
        self.assertNotIn("dev_web.py", dockerfile)
        for runtime in ("review_web.py", "review_service.py", "review_store.py",
                        "review_document.py", "review_evidence.py", "sql/resume_reviews.sql", "start.sh"):
            self.assertIn(runtime, dockerfile)
        for excluded in ("**/.adk/", ".venv/", "venv/", ".env", "test_results/", "*.db", "*.evalset.json"):
            self.assertIn(excluded, dockerignore)

    async def test_inline_file_digest_uses_original_bytes(self):
        import base64
        raw = b"\xef\xbb\xbfOriginal bytes\r\n"
        self.body["newMessage"]["parts"] = [{"inlineData": {"mimeType": "text/plain",
                                                           "data": base64.b64encode(raw).decode()}}]
        with patch("agent.review_upload", new_callable=AsyncMock, return_value=ReviewOutcome("completed", "done")) as upload:
            self.assertEqual((await self.client.post("/run", json=self.body, headers=self.headers)).status_code, 200)
            upload.assert_awaited_once_with(USER, SESSION, "synthetic", raw, "text/plain")


class InMemoryReviewStore:
    """Minimal ReviewStore double for offline Phase 1 cross-entry-point checks."""

    def __init__(self, dsn, token, user_id, session_id):
        self.rubric = Rubric.model_validate(CRITERIA)
        self.job = {"org_id": "org", "job_id": "job", "job_version": "1", "rubric_version": "1",
                    "approved_criteria": CRITERIA, "retention_seconds": 3600, "application_id": "application"}
        self.records = {}

    def claim(self, data, versions, owner):
        from review_store import digest
        file_digest = digest(data)
        key = digest(json.dumps([self.job, file_digest, versions], sort_keys=True).encode())
        entry = self.records.setdefault(key, {"owner": None, "parsed": None, "report": None})
        if entry["report"] is not None:
            return file_digest, key, self.rubric, "hit", entry["report"]
        if entry["owner"] is not None:
            return file_digest, key, self.rubric, "pending", None
        entry["owner"] = owner
        return file_digest, key, self.rubric, "claimed", entry["parsed"]

    def update(self, file_digest, versions, key, owner, step, value=None):
        entry = self.records[key]
        if entry["owner"] != owner:
            raise ReviewPaused("Review ownership expired or the file was deleted. Submit again.")
        if step == "parsed":
            entry["parsed"] = value
        elif step == "release":
            entry["owner"] = None
        elif step == "finish":
            entry["report"] = value
            entry["parsed"] = None
            entry["owner"] = None


class Phase1ScoringTests(unittest.IsolatedAsyncioTestCase):
    async def test_phase1_contract_across_direct_cli_and_web_entrypoints(self):
        import io
        import tempfile
        from contextlib import redirect_stdout
        from pathlib import Path
        import httpx
        import review_service
        from review_web import app

        data, mime, text, _ = synthetic(0)
        env = {"REVIEW_DATABASE_URL": "postgresql://offline/phase1",
               "RESUME_APPROVED_MODELS": "gemini-test", "REVIEW_ACCESS_TOKEN": TOKEN}
        expected_lines = (
            "7/8 assessed, 80% coverage",
            "Containerized an application with Docker — unscored (no cited evidence)",
            f"[p1-l2] ` {CLAIM} `",
            "A human reviewer must verify these résumé claims and make any employment decision.",
        )
        reports = {}
        with patch.dict(os.environ, env), \
                patch("review_service.extract_with_fallback", new=AsyncMock(return_value=json.dumps(ROWS))):
            with patch("review_service.ReviewStore", InMemoryReviewStore):
                direct_outcome = await review_service.review_upload(USER, SESSION, TOKEN, data, mime)
                self.assertEqual(direct_outcome.status, "completed")
                reports["direct"] = direct_outcome.message

            with patch("review_service.ReviewStore", InMemoryReviewStore), \
                    tempfile.TemporaryDirectory() as tmpdir:
                sample_path = Path(tmpdir) / "candidate.txt"
                sample_path.write_bytes(data)
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    exit_code = await asyncio.to_thread(review_service.main, [USER, SESSION, str(sample_path)])
                self.assertEqual(exit_code, 0)
                reports["cli"] = stdout.getvalue().strip()

            body = {"appName": "hiring_agent", "userId": USER, "sessionId": SESSION,
                    "newMessage": {"role": "user", "parts": [{"text": text}]}}
            headers = {"Authorization": f"Bearer {TOKEN}"}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                with patch("review_service.ReviewStore", InMemoryReviewStore):
                    res = await client.post("/run", json=body, headers=headers)
                    self.assertEqual(res.status_code, 200)
                    self.assertEqual(res.json()[0]["actions"]["stateDelta"]["review_status"], "completed")
                    reports["web_run"] = res.json()[0]["content"]["parts"][0]["text"]
                with patch("review_service.ReviewStore", InMemoryReviewStore):
                    sse = await client.post("/run_sse", json=body, headers=headers)
                    self.assertEqual(sse.status_code, 200)
                    payload = json.loads(sse.text.removeprefix("data: ").strip())
                    reports["web_run_sse"] = payload["content"]["parts"][0]["text"]

        self.assertEqual(len(set(reports.values())), 1)
        for fragment in expected_lines:
            self.assertIn(fragment, reports["direct"])

    async def test_phase1_github_optional_and_invalid_output_not_cached(self):
        import review_service
        from agent import root_agent
        from tools_agents import verdict_synthesizer

        base_doc = parse_document(synthetic(0)[0], "text/plain")
        with_github_doc = parse_document(synthetic(0)[0] + b"\ngithub.com/sample", "text/plain")
        rubric = Rubric.model_validate(CRITERIA)
        without_gh, _, _ = assess(json.dumps(ROWS), rubric, base_doc)
        with_gh, _, _ = assess(json.dumps(ROWS), rubric, with_github_doc)
        self.assertEqual(without_gh.splitlines()[0], "7/8 assessed, 80% coverage")
        self.assertEqual(with_gh.splitlines()[0], "7/8 assessed, 80% coverage")
        self.assertIn("https://github.com/sample", with_gh)
        self.assertNotIn("github.com", without_gh)

        env = {"REVIEW_DATABASE_URL": "postgresql://offline/phase1", "RESUME_APPROVED_MODELS": "gemini-test"}
        invalid_outputs = [
            json.dumps(ROWS[:1]),
            json.dumps([ROWS[0], ROWS[0]]),
            json.dumps([ROWS[0] | {"lines": ["p99-l9"]}, ROWS[1]]),
        ]
        for bad_raw in invalid_outputs:
            shared_store = InMemoryReviewStore("", TOKEN, USER, SESSION)
            with self.subTest(bad_raw=bad_raw), patch.dict(os.environ, env), \
                    patch("review_service.ReviewStore", return_value=shared_store), \
                    patch("review_service.extract_with_fallback",
                          new=AsyncMock(side_effect=[bad_raw, json.dumps(ROWS)])) as extract:
                first = await review_service.review_upload(USER, SESSION, TOKEN, *synthetic(0)[:2])
                self.assertEqual(first.status, "human_review")
                self.assertIn("invalid evidence", first.message)
                self.assertTrue(all(rec["report"] is None for rec in shared_store.records.values()))
                second = await review_service.review_upload(USER, SESSION, TOKEN, *synthetic(0)[:2])
                self.assertEqual(second.status, "completed")
                self.assertIn("7/8 assessed, 80% coverage", second.message)
                self.assertEqual(extract.await_count, 2)

        self.assertIn("assessed points, assessed maximum and evidence coverage", root_agent.instruction)
        self.assertIn("assessed points", verdict_synthesizer.instruction)
        self.assertIn("score out of ten", verdict_synthesizer.instruction)


class ChatGreetingTests(unittest.IsolatedAsyncioTestCase):
    async def run_chat(self, parts):
        from google.adk.models.google_llm import Gemini
        from google.adk.models.lite_llm import LiteLlm
        from google.adk.models.llm_response import LlmResponse
        from google.adk.runners import Runner
        from google.adk.sessions import InMemorySessionService
        from google.genai import types
        from agent import root_agent

        calls = []

        async def fake_generate(provider, request, stream=False):
            calls.append(request)
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="Normal model reply")]))

        sessions = InMemorySessionService()
        runner = Runner(app_name="hiring_agent", agent=root_agent, session_service=sessions)
        try:
            session = await sessions.create_session(app_name="hiring_agent", user_id="chat-user")
            message = types.Content(role="user", parts=parts)
            reply = ""
            with patch.object(Gemini, "generate_content_async", fake_generate), \
                    patch.object(LiteLlm, "generate_content_async", fake_generate):
                async for event in runner.run_async(user_id="chat-user", session_id=session.id, new_message=message):
                    if event.content and event.is_final_response():
                        reply = "\n".join(p.text for p in event.content.parts if p.text and not p.thought)
            return reply, len(calls)
        finally:
            await runner.close()

    async def test_greeting_shortcut_and_existing_upload_rules(self):
        from google.genai import types

        for greeting in ("hi", " HI ", "Hi!", "hi."):
            with self.subTest(greeting=greeting):
                reply, count = await self.run_chat([types.Part(text=greeting)])
                self.assertEqual(reply, "Hi! How can I help with your hiring review?")
                self.assertEqual(count, 0)

        reply, count = await self.run_chat([types.Part(text="hi, help me draft a rubric")])
        self.assertEqual(reply, "Normal model reply")
        self.assertEqual(count, 1)

        attachment_parts = [
            types.Part(inline_data=types.Blob(data=b"%PDF-1.4", mime_type="application/pdf")),
            types.Part(text="hi"),
        ]
        reply, count = await self.run_chat(attachment_parts)
        self.assertEqual(reply, "Submit this document through your authenticated review session.")
        self.assertEqual(count, 0)

    async def test_greeting_through_web_run_endpoint(self):
        import base64
        import importlib
        import httpx
        from google.adk.models.google_llm import Gemini
        from google.adk.models.lite_llm import LiteLlm
        from google.adk.models.llm_response import LlmResponse
        from google.genai import types
        import dev_web

        with patch.dict(os.environ, {"HOST": "0.0.0.0"}):
            with self.assertRaises(RuntimeError):
                importlib.reload(dev_web)
        with patch.dict(os.environ, {"HOST": "127.0.0.1"}):
            importlib.reload(dev_web)

        calls = []

        async def fake_generate(provider, request, stream=False):
            calls.append(request)
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="Normal model reply")]))

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dev_web.app), base_url="http://localhost") as client:
            with patch.object(Gemini, "generate_content_async", fake_generate), \
                    patch.object(LiteLlm, "generate_content_async", fake_generate):
                info = await client.get("/dev/build_graph/hiring_agent")
                self.assertEqual(info.status_code, 200)
                readme = info.json().get("readme", "")
                self.assertIn("Draft a rubric", readme)
                self.assertIn("Review a résumé", readme)
                self.assertEqual(len(calls), 0)

            created = await client.post("/apps/hiring_agent/users/chat-user/sessions")
            self.assertEqual(created.status_code, 200)
            session_id = created.json()["id"]
            try:
                with patch.object(Gemini, "generate_content_async", fake_generate), \
                        patch.object(LiteLlm, "generate_content_async", fake_generate):
                    res = await client.post("/run", json={
                        "appName": "hiring_agent", "userId": "chat-user", "sessionId": session_id,
                        "newMessage": {"role": "user", "parts": [{"text": "Hi!"}]},
                    })
                    self.assertEqual(res.status_code, 200)
                    self.assertEqual(res.json()[-1]["content"]["parts"][0]["text"],
                                     "Hi! How can I help with your hiring review?")
                    self.assertEqual(len(calls), 0)

                    upload = await client.post("/run", json={
                        "appName": "hiring_agent", "userId": "chat-user", "sessionId": session_id,
                        "newMessage": {"role": "user", "parts": [
                            {"inlineData": {"data": base64.b64encode(b"%PDF-1.4").decode(),
                                            "mimeType": "application/pdf"}},
                            {"text": "hi"},
                        ]},
                    })
                    self.assertEqual(upload.status_code, 400)
                    self.assertEqual(upload.json(), {"error": "Upload in your authenticated review session."})
                    self.assertEqual(len(calls), 0)
            finally:
                await client.delete(f"/apps/hiring_agent/users/chat-user/sessions/{session_id}")


REGRESSION_JD = (
    "Programming & Foundations: Strong proficiency in Python including NumPy, Pandas, and Scikit-learn; "
    "solid software engineering fundamentals with expertise in Object-Oriented Programming (OOP), API "
    "development and integration, software testing, and code quality best practices. GenAI Expertise: Deep "
    "experience in Prompt Engineering, Prompt Design & Optimization, Retrieval-Augmented Generation (RAG), "
    "LLM fine-tuning, model evaluation, and secure integration of enterprise data with Large Language Models "
    "(LLMs). Data & MLOps: Experience with Amazon Redshift and OpenShift Container Platform (OCP), basic "
    "Kubernetes knowledge, model deployment, versioning, monitoring, and lifecycle management using MLflow, "
    "Hugging Face, or similar platforms; strong understanding of data quality management, model drift "
    "detection, retraining strategies, observability, cost optimization, reliability of AI systems, and "
    "familiarity with AI governance, compliance, and responsible AI frameworks."
)

BROKEN_OBSERVED_RUBRIC = json.dumps([
    {
        "criterion_id": "data_cloud_infrastructure",
        "description": "Essential: Experience with Amazon Redshift and OpenShift Container Platform (OCP), along with basic Kubernetes knowledge.",
        "max_points": 5,
        "points": {
            "0": "No evidence of experience with Redshift, OCP, or Kubernetes.",
            "2.5": "Basic awareness or partial experience with one of the infrastructure technologies.",
            "5": "Demonstrated experience working with Amazon Redshift and OpenShift/Kubernetes.",
        },
        "anchors": {
            "implemented": ["Managed analytical workloads in Amazon Redshift and deployed on OCP."],
            "mentioned": ["Lists Amazon Redshift, OCP, and Kubernetes."],
        },
    }
])

VALID_REGRESSION_RUBRIC = [
    {
        "criterion_id": "amazon_redshift",
        "description": "Essential: Experience with Amazon Redshift.",
        "max_points": 2.0,
        "points": {"implemented": 2.0, "mentioned": 1.0},
        "anchors": {
            "implemented": ["Built analytical SQL pipelines and warehouse schemas in Amazon Redshift."],
            "mentioned": ["Used Amazon Redshift for data queries."],
        },
    },
    {
        "criterion_id": "openshift_ocp",
        "description": "Essential: Experience with OpenShift Container Platform (OCP).",
        "max_points": 2.0,
        "points": {"implemented": 2.0, "mentioned": 1.0},
        "anchors": {
            "implemented": ["Deployed and managed containerized workloads on OpenShift Container Platform (OCP)."],
            "mentioned": ["Worked with OpenShift Container Platform (OCP) deployments."],
        },
    },
    {
        "criterion_id": "kubernetes_basic_knowledge",
        "description": "Essential: Basic Kubernetes knowledge.",
        "max_points": 1.0,
        "points": {"implemented": 1.0, "mentioned": 0.5},
        "anchors": {
            "implemented": ["Deployed and inspected application pods and services in Kubernetes."],
            "mentioned": ["Basic knowledge of Kubernetes pods, services, and deployments."],
        },
    },
    {
        "criterion_id": "mlflow_lifecycle",
        "description": "Essential: Experience with model deployment, versioning, monitoring, and lifecycle management using MLflow, Hugging Face, or similar platforms.",
        "max_points": 3.0,
        "points": {"implemented": 3.0, "mentioned": 1.5},
        "anchors": {
            "implemented": ["Managed model registry versioning, deployment, and monitoring with MLflow and Hugging Face."],
            "mentioned": ["Familiar with MLflow and Hugging Face model tracking."],
        },
    },
    {
        "criterion_id": "model_drift_detection",
        "description": "Essential: Strong understanding of model drift detection.",
        "max_points": 2.0,
        "points": {"implemented": 2.0, "mentioned": 1.0},
        "anchors": {
            "implemented": ["Designed statistical feature and prediction drift checks for production ML models."],
            "mentioned": ["Understands data and concept drift metrics for deployed models."],
        },
    },
    {
        "criterion_id": "retraining_strategies",
        "description": "Essential: Strong understanding of retraining strategies.",
        "max_points": 2.0,
        "points": {"implemented": 2.0, "mentioned": 1.0},
        "anchors": {
            "implemented": ["Defined scheduled and drift-triggered model retraining strategies with validation gates."],
            "mentioned": ["Understands continuous and trigger-based model retraining strategies."],
        },
    },
    {
        "criterion_id": "ai_governance_familiarity",
        "description": "Essential: Familiarity with AI governance, compliance, and responsible AI frameworks.",
        "max_points": 1.0,
        "points": {"implemented": 1.0, "mentioned": 0.5},
        "anchors": {
            "implemented": ["Familiar with AI governance, compliance, and responsible AI frameworks."],
            "mentioned": ["AI governance, compliance, and responsible AI."],
        },
    },
]


class RubricBuilderRegressionTests(unittest.IsolatedAsyncioTestCase):
    def test_rejects_observed_invalid_schema_and_checks_builder_rules(self):
        from agent import validate_rubric_draft
        from tools_agents import rubric_builder

        with self.assertRaises(ValueError):
            validate_rubric_draft(BROKEN_OBSERVED_RUBRIC)

        instruction = rubric_builder.instruction.casefold()
        for phrase in ("basic knowledge", "familiarity", "strong understanding",
                       "only when the job description explicitly", "raw json array"):
            self.assertIn(phrase, instruction)

        rubric = Rubric.model_validate(VALID_REGRESSION_RUBRIC)
        by_id = {c.criterion_id: c for c in rubric.root}
        self.assertNotIn("preferred", by_id["ai_governance_familiarity"].description.casefold())
        self.assertEqual(by_id["kubernetes_basic_knowledge"].max_points, 1.0)
        self.assertNotEqual(by_id["retraining_strategies"].criterion_id, by_id["mlflow_lifecycle"].criterion_id)

    def test_specific_requirements_score_independently_without_conflation(self):
        rubric = Rubric.model_validate(VALID_REGRESSION_RUBRIC)
        resume = "\n".join([
            "Deployed and inspected application pods and services in Kubernetes.",
            "Managed model registry versioning, deployment, and monitoring with MLflow and Hugging Face.",
            "Defined scheduled and drift-triggered model retraining strategies with validation gates.",
            "Familiar with AI governance, compliance, and responsible AI frameworks.",
        ])
        doc = parse_document(resume.encode(), "text/plain")
        extraction = [
            {"criterion_id": "amazon_redshift", "lines": [], "evidence": "unknown"},
            {"criterion_id": "openshift_ocp", "lines": [], "evidence": "unknown"},
            {"criterion_id": "kubernetes_basic_knowledge", "lines": ["p1-l1"], "evidence": "implemented"},
            {"criterion_id": "mlflow_lifecycle", "lines": ["p1-l2"], "evidence": "implemented"},
            {"criterion_id": "model_drift_detection", "lines": [], "evidence": "unknown"},
            {"criterion_id": "retraining_strategies", "lines": ["p1-l3"], "evidence": "implemented"},
            {"criterion_id": "ai_governance_familiarity", "lines": ["p1-l4"], "evidence": "implemented"},
        ]
        report, missing, unsupported = assess(json.dumps(extraction), rubric, doc)
        self.assertEqual((missing, unsupported), (3, 0))
        self.assertIn("7/7 assessed, 53.8462% coverage", report)
        self.assertIn("Essential: Basic Kubernetes knowledge. — 1/1 (implemented)", report)
        self.assertIn("Essential: Strong understanding of retraining strategies. — 2/2 (implemented)", report)
        self.assertIn("Essential: Familiarity with AI governance, compliance, and responsible AI frameworks. — 1/1 (implemented)", report)
        self.assertIn("Essential: Experience with Amazon Redshift. — unscored (no cited evidence)", report)

    async def test_root_agent_validates_builder_output_and_prevents_markdown_rewrite(self):
        from google.adk.models.google_llm import Gemini
        from google.adk.models.lite_llm import LiteLlm
        from google.adk.models.llm_response import LlmResponse
        from google.adk.runners import Runner
        from google.adk.sessions import InMemorySessionService
        from google.genai import types
        from agent import root_agent

        async def run_with_responses(scripted):
            sessions = InMemorySessionService()
            runner = Runner(app_name="hiring_agent", agent=root_agent, session_service=sessions)
            try:
                session = await sessions.create_session(app_name="hiring_agent", user_id="rubric-user")
                iterator = iter(scripted)
                calls = []

                async def fake_generate(provider, request, stream=False):
                    calls.append(request)
                    yield next(iterator)

                reply = ""
                with patch.object(Gemini, "generate_content_async", fake_generate), \
                        patch.object(LiteLlm, "generate_content_async", fake_generate):
                    async for ev in runner.run_async(
                        user_id="rubric-user", session_id=session.id,
                        new_message=types.Content(role="user", parts=[types.Part(text=REGRESSION_JD)]),
                    ):
                        if ev.content and ev.is_final_response():
                            reply = "\n".join(p.text for p in ev.content.parts if p.text and not p.thought)
                return reply, len(calls)
            finally:
                await runner.close()

        # Case 1: Builder returns fenced valid JSON -> short-circuits with zero extra root summary call.
        fenced_valid = f"```json\n{json.dumps(VALID_REGRESSION_RUBRIC)}\n```"
        preserved, call_count = await run_with_responses([
            LlmResponse(content=types.Content(role="model", parts=[
                types.Part.from_function_call(name="RubricBuilder", args={"request": REGRESSION_JD})
            ])),
            LlmResponse(content=types.Content(role="model", parts=[types.Part(text=fenced_valid)])),
        ])
        self.assertEqual(call_count, 2)
        self.assertTrue(preserved.startswith("Draft rubric (pending human approval):"))
        self.assertNotIn("### Draft Evaluation Rubric", preserved)
        parsed = Rubric.model_validate_json(preserved.split("\n", 1)[1])
        self.assertEqual(len(parsed.root), len(VALID_REGRESSION_RUBRIC))

        # Case 2: Builder returns observed invalid schema -> root agent never presents unvalidated rubric.
        rejected, _ = await run_with_responses([
            LlmResponse(content=types.Content(role="model", parts=[
                types.Part.from_function_call(name="RubricBuilder", args={"request": REGRESSION_JD})
            ])),
            LlmResponse(content=types.Content(role="model", parts=[types.Part(text=BROKEN_OBSERVED_RUBRIC)])),
            LlmResponse(content=types.Content(role="model", parts=[
                types.Part(text="### Draft Evaluation Rubric\n* **0:** No evidence")
            ])),
        ])
        self.assertIn("validation failed", rejected.casefold())
        self.assertNotIn("Draft Evaluation Rubric", rejected)

    async def test_familiarity_proficiency_passes_through_extraction_and_scoring(self):
        import review_service
        from tools_agents import RESUME_INSTRUCTION

        familiarity_criterion = [c for c in VALID_REGRESSION_RUBRIC if c["criterion_id"] == "ai_governance_familiarity"]
        familiarity_line = "Familiar with AI governance, compliance, and responsible AI frameworks."
        self.assertIn("basic knowledge or familiarity", RESUME_INSTRUCTION.casefold())

        class FamiliarityStore(InMemoryReviewStore):
            def __init__(self, *args):
                super().__init__(*args)
                self.rubric = Rubric.model_validate(familiarity_criterion)
                self.job = {**self.job, "rubric_version": "fam-1", "approved_criteria": familiarity_criterion}

        seen = []

        async def fake_provider(model, instruction, payload, timeout):
            seen.append((instruction, json.loads(payload)))
            evidence = "implemented" if len(seen) == 1 else "mentioned"
            return json.dumps([{"criterion_id": "ai_governance_familiarity", "lines": ["p1-l1"],
                                "evidence": evidence}]), {"input_tokens": 10, "billable_output_tokens": 5}

        env = {"REVIEW_DATABASE_URL": "postgresql://offline/fam", "RESUME_APPROVED_MODELS": "gemini-test"}
        with patch.dict(os.environ, env), \
                patch("review_service.ReviewStore", FamiliarityStore), \
                patch("model_fallback.review_provider", fake_provider):
            ok = await review_service.review_upload(USER, SESSION, TOKEN, familiarity_line.encode(), "text/plain")
            self.assertEqual(ok.status, "completed")
            self.assertIn("1/1 assessed, 100% coverage", ok.message)
            self.assertIn("1/1 (implemented)", ok.message)
            self.assertIn("basic knowledge or familiarity", seen[0][0].casefold())
            self.assertEqual(seen[0][1]["criteria"][0]["anchors"]["implemented"], [familiarity_line])

            # If a model ignores familiarity alignment and emits "mentioned" when only an implemented
            # anchor was approved, scoring escalates to human review rather than under-scoring silently.
            mismatch = await review_service.review_upload(
                USER, SESSION, TOKEN, (familiarity_line + "\n").encode(), "text/plain"
            )
            self.assertEqual(mismatch.status, "completed")
            self.assertIn("0/0 assessed, 0% coverage", mismatch.message)
            self.assertIn("human review of evidence required", mismatch.message)
