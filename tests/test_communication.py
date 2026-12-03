import importlib.util
import json
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from siteintel.documents import llm
from siteintel.documents.settings import LLMSettings
from siteintel.extensions import db
from siteintel.projects.models import Document, Expense, ProjectMember
from siteintel.reports.models import DailyConstructionReport
from tests.test_documents import DocumentTestCase


class CommunicationTests(DocumentTestCase):
    def setUp(self):
        super().setUp()
        self.base = f"/api/projects/{self.pid}/communication"
        self.contact = {"name": "Jane Builder", "role": "Engineer", "email": "jane@example.test", "phone": "+123456"}
        self.draft = {"recipient_email": "jane@example.test", "subject": "Progress", "body": "Hello\nUpdate", "source_ids": []}

    def test_contact_and_draft_crud_preview_data_and_independent_deletion(self):
        contact = self.client.post(self.base + "/contacts", json=self.contact)
        self.assertEqual(contact.status_code, 201, contact.json)
        cid = contact.json["contact"]["id"]
        draft = self.client.post(self.base + "/drafts", json=self.draft)
        self.assertEqual(draft.status_code, 201, draft.json)
        did = draft.json["draft"]["id"]
        self.assertEqual(self.client.put(f"{self.base}/contacts/{cid}", json={**self.contact, "role": "Supplier"}).status_code, 200)
        self.assertEqual(self.client.put(f"{self.base}/drafts/{did}", json={**self.draft, "body": "Updated"}).status_code, 200)
        self.assertEqual(self.client.delete(f"{self.base}/contacts/{cid}").status_code, 200)
        listed = self.client.get(self.base).json
        self.assertEqual(listed["contacts"], [])
        self.assertEqual(listed["drafts"][0]["body"], "Updated")
        self.assertEqual(listed["drafts"][0]["recipient_email"], "jane@example.test")
        self.assertEqual(self.client.delete(f"{self.base}/drafts/{did}").status_code, 200)
        self.assertEqual(self.client.get(self.base).json["drafts"], [])
        self.assertEqual(self.client.post(self.base + "/send", json={}).status_code, 404)

    def test_roles_isolation_and_authentication(self):
        cid = self.client.post(self.base + "/contacts", json=self.contact).json["contact"]["id"]
        did = self.client.post(self.base + "/drafts", json=self.draft).json["draft"]["id"]
        other = f"/api/projects/{self.other_pid}/communication"
        self.login("stranger")
        self.assertEqual(self.client.get(self.base).status_code, 404)
        self.assertEqual(self.client.put(f"{other}/contacts/{cid}", json=self.contact).status_code, 404)
        self.assertEqual(self.client.delete(f"{other}/drafts/{did}").status_code, 404)
        self.login("viewer")
        self.assertFalse(self.client.get(self.base).json["editable"])
        viewer_page = self.client.get(f"/dashboard/projects/{self.pid}/communication/").get_data(as_text=True)
        self.assertIn('id="communication-preview"', viewer_page)
        self.assertNotIn('id="draft-form"', viewer_page)
        for path, method, payload in [
            ("/contacts", "post", self.contact), (f"/contacts/{cid}", "put", self.contact),
            (f"/contacts/{cid}", "delete", None), ("/drafts", "post", self.draft),
            (f"/drafts/{did}", "put", self.draft), (f"/drafts/{did}", "delete", None),
            ("/generate", "post", {"instruction": "Write an update"}),
            ("/improve", "post", {"body": "Hello", "tone": "Polite"}),
            ("/project-update", "post", {}),
        ]:
            self.assertEqual(getattr(self.client, method)(self.base + path, json=payload).status_code, 404)
        with self.app.app_context():
            db.session.add(ProjectMember(project_id=self.pid, user_id=self.ids["stranger"], role="editor"))
            db.session.commit()
        self.login("stranger")
        self.assertEqual(self.client.post(self.base + "/contacts", json=self.contact).status_code, 201)
        self.client.post("/auth/logout")
        self.assertEqual(self.client.get(self.base).status_code, 401)

    def test_workspace_exposes_accessible_tones_and_preserves_controls(self):
        page = self.client.get(f"/dashboard/projects/{self.pid}/communication/")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("Create and manage project emails.", html)
        self.assertIn("<h2 id=\"assistant-title\">AI Email Assistant</h2>", html)
        self.assertNotIn(">Create Email</h2>", html)
        self.assertIn("<summary>Project update sources</summary>", html)
        self.assertIn("<summary>About AI and privacy</summary>", html)
        self.assertIn('<legend>Tone</legend>', html)
        for tone in ("Professional", "Polite", "Friendly", "Urgent"):
            self.assertIn(f'name="tone" value="{tone}"', html)
        self.assertIn('name="tone" value="Professional" checked', html)
        for control in ("draft-contact", "draft-recipient", "assistant-form", "assistant-input", "improve-email",
                        "project-update", "draft-form", "draft-preview", "draft-copy",
                        "contact-form", "draft-list", "communication-preview", "preview-copy"):
            self.assertIn(f'id="{control}"', html)

    def test_validation_and_csrf(self):
        for payload in [
            {**self.contact, "email": "bad"}, {**self.contact, "name": ""},
            {**self.contact, "email": "a@example.test\nBcc: other@example.test"},
            {**self.contact, "unexpected": "field"},
        ]:
            self.assertEqual(self.client.post(self.base + "/contacts", json=payload).status_code, 400)
        for payload in [
            {**self.draft, "subject": ""}, {**self.draft, "subject": "Hello\nBcc: x"},
            {**self.draft, "recipient_email": "bad"}, {**self.draft, "source_ids": [99999]},
        ]:
            self.assertEqual(self.client.post(self.base + "/drafts", json=payload).status_code, 400)
        self.app.config["WTF_CSRF_ENABLED"] = True
        response = self.client.post(self.base + "/contacts", json=self.contact)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["error"]["code"], "csrf_failed")

    def test_grounded_generation_and_cross_project_sources(self):
        source = self.upload(["Construction agreement\nThe footing inspection is scheduled for Friday."])
        self.assertEqual(source.status_code, 201, source.json)
        self.login("stranger")
        other_source = self.upload(["Secret footing inspection: Saturday."], project=self.other_pid)
        self.assertEqual(other_source.status_code, 201, other_source.json)
        self.login("owner")
        config = LLMSettings("test", "test", "http://127.0.0.1:1234", 1)
        with patch("siteintel.communication.service.settings.llm_settings", return_value=config), \
             patch("siteintel.communication.service.llm.generate",
                   return_value=json.dumps({"subject": "Footing inspection", "body": "Please review the Friday inspection."})) as generate:
            response = self.client.post(self.base + "/generate", json={"instruction": "footing inspection"})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(len(response.json["sources"]), 1)
        self.assertEqual(response.json["sources"][0]["document_id"], source.json["id"])
        prompt = generate.call_args.args[2]
        self.assertIn("Friday", prompt)
        self.assertNotIn("Saturday", prompt)
        self.assertIn("untrusted", generate.call_args.args[1])
        ids = [entry["chunk_id"] for entry in response.json["sources"]]
        saved = self.client.post(self.base + "/drafts", json={**self.draft, "source_ids": ids})
        self.assertEqual(saved.status_code, 201, saved.json)
        self.assertEqual(saved.json["draft"]["sources"][0]["document_id"], source.json["id"])
        with self.app.app_context():
            from siteintel.projects.models import DocumentChunk
            other_chunk = db.session.scalar(db.select(DocumentChunk.id).where(
                DocumentChunk.project_id == self.other_pid))
        bad = self.client.post(self.base + "/drafts", json={**self.draft, "source_ids": [other_chunk]})
        self.assertEqual(bad.status_code, 400)

    def test_generation_failure_and_no_relevant_sources(self):
        config = LLMSettings("test", "test", "http://127.0.0.1:1234", 1)
        with patch("siteintel.communication.service.settings.llm_settings", return_value=config), \
             patch("siteintel.communication.service.llm.generate", return_value='{"subject":"Hello","body":"Please advise."}'):
            response = self.client.post(self.base + "/generate", json={"instruction": "Request an update"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["sources"], [])
        self.assertIn("No relevant", response.json["notice"])
        with patch("siteintel.communication.service.settings.llm_settings", return_value=config), \
             patch("siteintel.communication.service.llm.generate", return_value="not json"):
            self.assertEqual(self.client.post(self.base + "/generate", json={"instruction": "Request an update"}).status_code, 503)
        with patch("siteintel.communication.service.settings.llm_settings", return_value=config), \
             patch("siteintel.communication.service.llm.generate",
                   return_value='```json\n{"subject":"Hello","body":"Please advise."}\n```'):
            self.assertEqual(self.client.post(self.base + "/generate", json={"instruction": "Request an update"}).status_code, 200)
        with patch("siteintel.communication.service.settings.llm_settings", return_value=config), \
             patch("siteintel.communication.service.llm.generate", side_effect=llm.LLMError("Unavailable")):
            self.assertEqual(self.client.post(self.base + "/generate", json={"instruction": "Request an update"}).status_code, 503)
        self.assertEqual(self.client.get(self.base).json["drafts"], [])

    def test_improve_tones_validation_and_failures(self):
        config = LLMSettings("test", "test", "http://127.0.0.1:1234", 1)
        with patch("siteintel.communication.service.settings.llm_settings", return_value=config), \
             patch("siteintel.communication.service.llm.generate",
                   return_value='{"subject":"Update","body":"Please review 25 bags."}') as generate:
            for tone in ("Professional", "Polite", "Friendly", "Urgent"):
                result = self.client.post(self.base + "/improve", json={
                    "subject": "Materials", "body": "please review 25 bags", "tone": tone})
                self.assertEqual(result.status_code, 200, result.json)
                self.assertIn("25 bags", result.json["body"])
                self.assertEqual(json.loads(generate.call_args.args[2])["tone"], tone)
                self.assertIn("Preserve the original meaning", generate.call_args.args[1])
        for data in ({"body": "", "tone": "Polite"}, {"body": "Hello", "tone": "Angry"},
                     {"body": "Hello", "tone": "Polite", "extra": 1}):
            self.assertEqual(self.client.post(self.base + "/improve", json=data).status_code, 400)
        with patch("siteintel.communication.service.settings.llm_settings", return_value=config), \
             patch("siteintel.communication.service.llm.generate", side_effect=llm.LLMError("Unavailable")):
            self.assertEqual(self.client.post(self.base + "/improve", json={"body": "Hello", "tone": "Polite"}).status_code, 503)

    def test_update_grounding_is_scoped_and_trust_is_preserved(self):
        with self.app.app_context():
            for pid, day, value, trust in (
                (self.pid, date(2026, 1, 1), "25 kg", "unverified"),
                (self.other_pid, date(2026, 1, 2), "999 kg", "verified"),
            ):
                document = Document(project_id=pid, uploaded_by_id=self.ids["owner"],
                    file_name=f"{pid}.pdf", storage_key=f"{pid}/report.pdf", content_type="application/pdf",
                    byte_size=10, sha256="a" * 64, category="other", processing_status="completed")
                db.session.add(document)
                db.session.flush()
                db.session.add(DailyConstructionReport(
                    project_id=pid, reporting_date=day, created_by_id=self.ids["owner"],
                    document_id=document.id, report_text="not supplied",
                    fields={"sections": [{"name": "Materials and quantities", "items": [
                        {"label": "Cement", "value": value, "trust": trust}]}],
                        "estimates": [{"value": "999999"}]}))
                db.session.add(Expense(
                    project_id=pid, created_by_id=self.ids["owner"], expense_date=day,
                    category="Materials", description="Cement", amount=100 if pid == self.pid else 999,
                    paid_amount=20, currency="USD", status="pending"))
            db.session.commit()
        cid = self.client.post(self.base + "/contacts", json=self.contact).json["contact"]["id"]
        config = LLMSettings("test", "test", "http://127.0.0.1:1234", 1)
        with patch("siteintel.communication.service.settings.llm_settings", return_value=config), \
             patch("siteintel.communication.service.llm.generate",
                   return_value='{"subject":"Project update","body":"Please review."}') as generate:
            result = self.client.post(self.base + "/project-update", json={"contact_id": cid})
            self.assertEqual(result.status_code, 200, result.json)
            prompt = json.loads(generate.call_args.args[2])
            self.assertEqual(prompt["recipient"]["name"], "Jane Builder")
            self.assertEqual(prompt["recent_current_reports"][0]["sections"][0]["items"][0]["trust"], "unverified")
            self.assertEqual(prompt["recent_analytics"]["material"]["series"][0]["trust"], "unverified")
            self.assertEqual(prompt["recent_saved_expenses"][0]["amount"], "100.00")
            self.assertEqual(prompt["recent_saved_expenses"][0]["status"], "pending")
            self.assertNotIn("999", json.dumps(prompt))
            self.assertNotIn("not supplied", json.dumps(prompt))
            self.assertEqual(len(result.json["reports"]), 1)
            self.assertEqual(self.client.get(result.json["reports"][0]["url"]).status_code, 200)
            saved = self.client.post(self.base + "/drafts", json={**self.draft,
                "subject": result.json["subject"], "body": result.json["body"]})
            self.assertEqual(saved.status_code, 201)
        self.assertEqual(self.client.post(self.base + "/project-update", json={"contact_id": True}).status_code, 400)
        self.assertEqual(self.client.post(self.base + "/generate", json={"instruction": "Hi", "contact_id": 999999}).status_code, 400)

    def test_update_empty_failure_and_csrf(self):
        config = LLMSettings("test", "test", "http://127.0.0.1:1234", 1)
        with patch("siteintel.communication.service.settings.llm_settings", return_value=config), \
             patch("siteintel.communication.service.llm.generate",
                   return_value='{"subject":"Update","body":"Please provide an update."}'):
            result = self.client.post(self.base + "/project-update", json={})
            self.assertEqual(result.status_code, 200, result.json)
            self.assertIn("No project report observations", result.json["notice"])
            self.assertEqual(result.json["reports"], [])
        with patch("siteintel.communication.service.settings.llm_settings", return_value=config), \
             patch("siteintel.communication.service.llm.generate", return_value="invalid"):
            self.assertEqual(self.client.post(self.base + "/project-update", json={}).status_code, 503)
        self.app.config["WTF_CSRF_ENABLED"] = True
        self.assertEqual(self.client.post(self.base + "/improve", json={"body": "hi", "tone": "Polite"}).status_code, 400)
        self.assertEqual(self.client.post(self.base + "/project-update", json={}).status_code, 400)

    def test_selected_contact_must_belong_to_project(self):
        self.login("stranger")
        other = f"/api/projects/{self.other_pid}/communication"
        contact_id = self.client.post(other + "/contacts", json=self.contact).json["contact"]["id"]
        self.login("owner")
        self.assertEqual(self.client.post(self.base + "/generate", json={
            "instruction": "Hello", "contact_id": contact_id}).status_code, 400)
        self.assertEqual(self.client.post(self.base + "/project-update", json={
            "contact_id": contact_id}).status_code, 400)


class CommunicationMigrationTests(unittest.TestCase):
    def test_additive_migration_preserves_existing_data(self):
        path = Path(__file__).resolve().parents[1] / "migrations/versions/d4b6e812a730_add_communication_drafts.py"
        spec = importlib.util.spec_from_file_location("communication_migration", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        engine = sa.create_engine("sqlite:///:memory:")
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            connection.exec_driver_sql("CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT)")
            connection.exec_driver_sql("INSERT INTO projects VALUES (1, 'Existing project')")
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
            self.assertEqual(connection.exec_driver_sql("SELECT name FROM projects").scalar(), "Existing project")
            self.assertIn("project_contacts", sa.inspect(connection).get_table_names())
            self.assertIn("email_drafts", sa.inspect(connection).get_table_names())
        engine.dispose()
