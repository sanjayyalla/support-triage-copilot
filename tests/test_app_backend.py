import os
import unittest
from time import time
from unittest.mock import MagicMock, patch
from uuid import UUID

from fastapi.testclient import TestClient
from langchain_core.documents import Document
from langchain_core.runnables import RunnableLambda
from supabase_auth.errors import AuthApiError

from support_copilot import api, worker
from support_copilot.answers import ModelAnswer, answer_question
from support_copilot.conversation import ConversationTurn, SearchQuestion, contextual_search_question
from support_copilot.session_ticket import seal_session

WORKSPACE = UUID("11111111-1111-4111-8111-111111111111")
DOCUMENT = UUID("22222222-2222-4222-8222-222222222222")
BASE = f"/workspaces/{WORKSPACE}"


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(api.app)
        self.addCleanup(self.client.close)
        self.addCleanup(api.app.dependency_overrides.clear)

    def test_private_routes_require_sign_in_and_guest_is_optional(self):
        self.assertEqual(self.client.get("/health/live").status_code, 200)
        self.assertEqual(self.client.get(f"{BASE}/documents").status_code, 401)
        with patch.dict(os.environ, {name: "test" for name in
                        ("SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY", "SUPABASE_SECRET_KEY")}):
            with patch.dict(os.environ, {"DEMO_WORKSPACE_ID": ""}):
                self.assertEqual(self.client.post("/demo/questions", json={"question": "billing"}).status_code, 404)

    def test_oversize_multipart_is_rejected_before_reading_the_upload(self):
        response = self.client.post(f"{BASE}/documents", content=b"", headers={"Content-Length": "999999999"})
        self.assertEqual(response.status_code, 413)

    def test_password_reset_requires_a_valid_recovery_code(self):
        self.client.app.dependency_overrides[api.cloud_configured] = lambda: None
        auth = MagicMock()
        auth.verify_otp.side_effect = AuthApiError("Code expired", 403, "otp_expired")
        payload = {"email": "test@example.com", "code": "123456", "password": "new-password"}
        with patch.object(api, "budget"), patch.object(api, "public_client", return_value=MagicMock(auth=auth)):
            response = self.client.post("/auth/recovery/complete", json=payload)
        self.assertEqual(response.status_code, 400)
        auth.verify_otp.assert_called_once_with({"email": payload["email"], "token": payload["code"], "type": "recovery"})
        auth.update_user.assert_not_called()

    def test_restore_checks_ticket_and_only_refreshes_an_expiring_session(self):
        self.client.app.dependency_overrides[api.cloud_configured] = lambda: None
        tokens = {"access_token": "access", "refresh_token": "refresh", "expires_at": time() + 600}
        with patch.dict(os.environ, {"SUPABASE_SECRET_KEY": "test-secret"}), \
                patch.object(api, "budget"), patch.object(api, "public_client") as client, \
                patch.object(api, "session_tokens", return_value={"browser_session": "rotated"}):
            ticket = seal_session(tokens)
            restored = self.client.post("/auth/restore", json={"ticket": ticket})
            self.assertEqual(restored.json(), {**tokens, "browser_session": ticket})
            self.assertFalse(client.called)
            expired = seal_session({**tokens, "expires_at": time() - 1})
            refreshed = self.client.post("/auth/restore", json={"ticket": expired})
            self.assertEqual(refreshed.json(), {"browser_session": "rotated"})
            client.return_value.auth.refresh_session.assert_called_once_with("refresh")
            rejected = self.client.post("/auth/restore", json={"ticket": "invalid"})
            self.assertEqual(rejected.status_code, 401)

    def test_cross_workspace_download_does_not_sign_storage_url(self):
        api.app.dependency_overrides[api.require_user] = lambda: api.User("user-id", MagicMock())
        with patch.object(api, "document_for_user", return_value=None), patch.object(api, "service_client") as service:
            result = self.client.get(f"{BASE}/documents/{DOCUMENT}/download")
            self.assertEqual(result.status_code, 404)
            service.assert_not_called()

    def test_upload_stores_file_and_queues_without_loading_embeddings(self):
        api.app.dependency_overrides[api.require_user] = lambda: api.User("user-id", MagicMock())
        service = MagicMock()
        storage = service.storage.from_.return_value
        service.table.return_value.update.return_value.eq.return_value.eq.return_value.execute.return_value.data = [
            {"id": str(DOCUMENT)}
        ]
        reserved = [{"id": str(DOCUMENT), "object_path": "scope/id/original.txt"}]
        with patch.object(api, "workspace_role", return_value="member"), patch.object(api, "budget"), \
                patch.object(api, "rpc", return_value=reserved), patch.object(api, "service_client", return_value=service):
            result = self.client.post(f"{BASE}/documents", files={"file": ("billing.txt", b"Invoice instructions")})
        self.assertEqual(result.status_code, 202, result.text)
        self.assertEqual(result.json()["status"], "queued")
        storage.upload.assert_called_once_with("scope/id/original.txt", b"Invoice instructions", {"content-type": "text/plain"})

    def test_public_demo_never_calls_gemini_or_uses_a_supplied_document_id(self):
        match = Document(page_content="Invoices live under Billing.", metadata={
            "source": "billing.txt", "page": None, "document_id": str(DOCUMENT),
        })
        credentials = {name: "test" for name in ("SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY", "SUPABASE_SECRET_KEY")}
        service = MagicMock()
        service.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data = [
            {"id": str(WORKSPACE)}
        ]
        with patch.dict(os.environ, credentials | {"DEMO_WORKSPACE_ID": str(WORKSPACE)}), \
                patch.object(api, "service_client", return_value=service), patch.object(api, "budget"), \
                patch.object(api, "search", return_value=[match]) as search, patch.object(api, "create_answer_chain") as chain:
            response = self.client.post("/demo/questions", json={
                "question": "Where are invoices?", "generate": True, "document_id": str(DOCUMENT), "limit": 10,
            }, headers={"X-Gemini-API-Key": "test-key-not-a-credential"})
        self.assertEqual(response.status_code, 200, response.text)
        search.assert_called_once_with(service, str(WORKSPACE), "Where are invoices?", None, "hybrid", 5)
        chain.assert_not_called()

    def test_private_gemini_key_is_scoped_to_the_request(self):
        api.app.dependency_overrides[api.require_user] = lambda: api.User("user-id", MagicMock())
        passage = Document(page_content="Invoices live under Billing.", metadata={
            "source": "billing.txt", "page": None, "document_id": str(DOCUMENT),
        })
        answer_chain = RunnableLambda(lambda _: {"parsed": ModelAnswer(answer="Open Billing.", source_ids=[1])})
        key = "test-key-not-a-credential"
        with patch.object(api, "workspace_role"), patch.object(api, "budget"), \
                patch.object(api, "search", return_value=[passage]), \
                patch.object(api, "create_gemini_model", side_effect=[MagicMock(), None]) as model, \
                patch.object(api, "create_answer_chain", return_value=answer_chain) as chain:
            payload = {"question": "Where are invoices?", "generate": True}
            result = self.client.post(f"{BASE}/questions", json=payload, headers={"X-Gemini-API-Key": key})
            without_key = self.client.post(f"{BASE}/questions", json=payload)
            invalid_key = self.client.post(f"{BASE}/questions", json=payload, headers={"X-Gemini-API-Key": "invalid key"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["citations"][0]["filename"], "billing.txt")
        self.assertEqual(without_key.status_code, 503)
        self.assertEqual(invalid_key.status_code, 422)
        self.assertNotIn("invalid key", invalid_key.text)
        self.assertEqual([call.args for call in model.call_args_list], [(key,), (None,)])
        chain.assert_called_once()

    def test_follow_up_rewrites_before_search_and_cites_the_new_results(self):
        user = api.User("user-id", MagicMock())
        api.app.dependency_overrides[api.require_user] = lambda: user
        query = "Where do admins download invoices?"
        rewrite = RunnableLambda(lambda _: {"parsed": SearchQuestion(question=query)})
        model = MagicMock()
        answer = MagicMock()
        answer.invoke.return_value = {"parsed": ModelAnswer(answer="Open Invoice history.", source_ids=[1])}
        passage = Document(page_content="Open Invoice history.", metadata={
            "source": "current-billing.pdf", "page": 2, "document_id": str(DOCUMENT),
        })
        with patch.object(api, "workspace_role"), patch.object(api, "budget"), \
                patch.object(api, "create_gemini_model", return_value=model), \
                patch.object(api, "create_query_chain", return_value=rewrite), \
                patch.object(api, "create_answer_chain", return_value=answer), \
                patch.object(api, "search", return_value=[passage]) as search:
            result = self.client.post(f"{BASE}/questions", json={
                "question": "Where can they download them?",
                "generate": True,
                "history": [{"question": "Who can download invoices?", "answer": "Admins can download them."}],
                "document_id": str(DOCUMENT),
            })
        self.assertEqual(result.status_code, 200)
        search.assert_called_once_with(user.client, str(WORKSPACE), query, str(DOCUMENT), "hybrid", 5)
        self.assertEqual(answer.invoke.call_args.args[0]["question"], query)
        self.assertEqual(result.json()["citations"][0]["filename"], "current-billing.pdf")

    def test_passage_search_carries_the_topic_only_for_a_follow_up(self):
        history = [ConversationTurn(question="Who can download invoices?")]
        self.assertIn("invoices", contextual_search_question("Where can they do that?", history))
        self.assertEqual(contextual_search_question("How can I reset my password?", history), "How can I reset my password?")


class WorkerTests(unittest.TestCase):
    def test_job_indexes_bytes_and_acknowledges_with_the_lease_token(self):
        client = MagicMock()
        client.storage.from_.return_value.download.return_value = b"Reset passwords from account settings."
        model = MagicMock()
        model.embed_documents.return_value = [[1.0] * 384]
        job = {"id": str(DOCUMENT), "job_token": "lease", "status": "processing", "filename": "account.txt",
               "object_path": "scope/id/original.txt", "attempts": 2}
        with patch.object(worker, "rpc", return_value=True) as rpc, patch.object(worker, "embeddings", return_value=model):
            worker.process_job(client, job)
        rpc.assert_called_once()
        self.assertEqual(rpc.call_args.args[1], "support_finish_index")
        self.assertEqual(rpc.call_args.kwargs["p_token"], "lease")
        self.assertIn("Reset passwords", rpc.call_args.kwargs["p_chunks"][0]["content"])

    def test_unreadable_file_fails_without_retry(self):
        client = MagicMock()
        client.storage.from_.return_value.download.return_value = b""
        job = {"id": str(DOCUMENT), "job_token": "lease", "status": "processing", "filename": "account.txt",
               "object_path": "path", "attempts": 1}
        with patch.object(worker, "rpc", return_value=True) as rpc:
            worker.process_job(client, job)
        rpc.assert_called_once_with(client, "support_fail_job", p_error="unreadable_document", p_retry=False,
                                    p_document=str(DOCUMENT), p_token="lease")


class AnswerTests(unittest.TestCase):
    def test_citation_resolves_to_the_real_page_and_invalid_reference_hands_off(self):
        match = Document(page_content="Invoices live under Billing.", metadata={
            "source": "manual.pdf", "page": 3, "document_id": str(DOCUMENT),
        })
        valid = RunnableLambda(lambda _: {"parsed": ModelAnswer(answer="Open Billing.", source_ids=[1])})
        invalid = RunnableLambda(lambda _: {"parsed": ModelAnswer(answer="Open Billing.", source_ids=[9])})
        self.assertEqual(answer_question("Where?", [match], valid).citations[0].page, 4)
        self.assertIsNotNone(answer_question("Where?", [match], invalid).handoff)
