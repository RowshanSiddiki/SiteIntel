from datetime import date
from unittest import mock
import os

from siteintel.documents import llm
from siteintel.documents.retrieval import search_project_documents
from siteintel.extensions import db
from siteintel.projects.models import Document
from siteintel.reports.models import DailyConstructionReport
from tests.test_documents import DocumentTestCase


class RagRelevanceTests(DocumentTestCase):
    def setUp(self):
        super().setUp()
        self.upload([
            "Material quotation from Delta Suppliers for the new building.",
            "Portland cement 50 bags at BDT 520 per bag. Sand 100 cubic feet at BDT 65 per cubic foot.",
        ], "Material_Quotation.pdf", "quotation")
        self.upload([
            "Construction Agreement between owner and contractor for the villa.",
            "Payment schedule: 20 percent advance and 80 percent on completion.",
        ], "Construction_Agreement.pdf", "agreement")

    def test_unmatched_question_words_do_not_hide_matching_evidence(self):
        with self.app.app_context():
            result = search_project_documents(
                self.pid, "How much does the Portland cement cost per bag at the building site?"
            )
        self.assertTrue(result.sufficient)
        self.assertEqual((result.chunks[0].document_name, result.chunks[0].page_number),
                         ("Material_Quotation.pdf", 2))
        answer = self.client.post(self.url("/ask"), json={
            "question": "How much does the Portland cement cost per bag at the building site?"
        }).get_json()
        self.assertEqual(answer["status"], "answered")
        self.assertTrue(answer["citations"])

    def test_summary_of_latest_daily_report(self):
        older = self.upload(["Site work included excavation and foundation preparation."],
                            "older report.pdf", "other")
        response = self.upload(["Site work included masonry construction and two deliveries.",
                                "Reinforcement steel inspection found twelve bundles ready."],
                               "daily report.pdf", "other")
        with self.app.app_context():
            db.session.add(DailyConstructionReport(
                project_id=self.pid, reporting_date=date(2026, 11, 20),
                created_by_id=self.ids["owner"], document_id=older.get_json()["id"],
                fields={}, report_text="Site work included excavation and foundation preparation.",
            ))
            db.session.add(DailyConstructionReport(
                project_id=self.pid, reporting_date=date(2026, 11, 24),
                created_by_id=self.ids["owner"], document_id=response.get_json()["id"],
                fields={}, report_text="Site work included masonry construction and two deliveries.",
            ))
            db.session.commit()
            result = search_project_documents(self.pid, "Summarize the latest daily report")
            detail = search_project_documents(
                self.pid, "What reinforcement steel was inspected in the latest daily report?"
            )
        self.assertTrue(result.sufficient)
        self.assertEqual(result.chunks[0].reporting_date, "2026-11-24")
        self.assertTrue(all(chunk.reporting_date == "2026-11-24" for chunk in result.chunks))
        self.assertTrue(detail.sufficient)
        self.assertEqual(detail.chunks[0].page_number, 2)

    def test_follow_up_uses_previous_question_and_source_content(self):
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "test", "LLM_MODEL": "test"}), \
                mock.patch.object(llm, "generate", return_value="Cement costs BDT 520 per bag. [1]") as generate:
            response = self.client.post(self.url("/ask"), json={
                "question": "What is its price?",
                "previous_question": "Tell me about Material_Quotation.pdf",
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "answered")
        self.assertIn("BDT 520", generate.call_args.args[2])
        self.assertIn("Material_Quotation.pdf", generate.call_args.args[2])
        self.assertEqual(response.get_json()["citations"][0]["page_number"], 2)

    def test_summary_not_limited_to_daily_reports(self):
        response = self.client.post(self.url("/ask"), json={
            "question": "Summarize the construction agreement"
        }).get_json()
        self.assertEqual(response["status"], "answered")
        self.assertEqual(response["citations"][0]["document_name"], "Construction_Agreement.pdf")

    def test_general_document_summary_includes_multiple_documents(self):
        body = self.client.post(self.url("/ask"), json={
            "question": "Summarize my project documents"
        }).get_json()
        self.assertEqual(body["status"], "answered")
        self.assertEqual({citation["document_name"] for citation in body["citations"]},
                         {"Material_Quotation.pdf", "Construction_Agreement.pdf"})

    def test_evidence_distributed_across_chunks(self):
        self.upload(["Excavation started at the eastern boundary.",
                     "Reinforcement steel arrived at the southern boundary."],
                    "Site_Log.pdf", "other")
        with self.app.app_context():
            result = search_project_documents(
                self.pid, "Excavation eastern reinforcement southern boundary"
            )
        self.assertTrue(result.sufficient)
        self.assertEqual({c.page_number for c in result.chunks if c.document_name == "Site_Log.pdf"},
                         {1, 2})

    def test_related_price_terms_find_material_costs(self):
        body = self.client.post(self.url("/ask"), json={
            "question": "What is the price of cement?"
        }).get_json()
        self.assertEqual(body["status"], "answered")
        self.assertEqual(body["citations"][0]["page_number"], 2)
        self.assertIn("520", body["citations"][0]["excerpt"])

    def test_both_documents_supplied_to_llm(self):
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "test", "LLM_MODEL": "test"}), \
                mock.patch.object(llm, "generate", return_value="Quotation [1] and agreement [2].") as generate:
            body = self.client.post(self.url("/ask"), json={
                "question": "Compare Material_Quotation.pdf and Construction_Agreement.pdf"
            }).get_json()
        self.assertEqual(body["status"], "answered")
        prompt = generate.call_args.args[2]
        self.assertIn("Material_Quotation.pdf", prompt)
        self.assertIn("Construction_Agreement.pdf", prompt)
        self.assertEqual({citation["document_name"] for citation in body["citations"]},
                         {"Material_Quotation.pdf", "Construction_Agreement.pdf"})

    def test_no_evidence_and_unindexed_document(self):
        body = self.client.post(self.url("/ask"), json={
            "question": "What colour are the elevator cables?"
        }).get_json()
        self.assertEqual(body["status"], "no_answer")
        self.assertEqual(body["citations"], [])
        with self.app.app_context():
            doc = db.session.scalar(db.select(Document).where(
                Document.file_name == "Material_Quotation.pdf"))
            doc.processing_status = "failed"
            db.session.commit()
        body = self.client.post(self.url("/ask"), json={
            "question": "Tell me about Material_Quotation.pdf"
        }).get_json()
        self.assertEqual(body["status"], "not_indexed")
        self.assertIn("Material_Quotation.pdf", body["answer"])

    def test_project_scope_and_previous_question_validation(self):
        other = self.app.test_client()
        with other.session_transaction() as session:
            session["_user_id"] = str(self.ids["stranger"])
            session["_fresh"] = True
        self.upload(["The tunnel contains 999 emerald anchors and sapphire cables."],
                    "secret.pdf", "other", project=self.other_pid, client=other)
        body = self.client.post(self.url("/ask"), json={
            "question": "How many emerald anchors are in the tunnel?"
        }).get_json()
        self.assertEqual(body["status"], "no_answer")
        self.assertEqual(body["citations"], [])
        self.login("stranger")
        self.assertEqual(self.client.post(self.url("/ask"), json={
            "question": "Material_Quotation.pdf"
        }).status_code, 404)
        self.login("owner")
        for previous in (["bad"], "x" * 1001):
            self.assertEqual(self.client.post(self.url("/ask"), json={
                "question": "What is its cost?", "previous_question": previous,
            }).status_code, 400)

    def test_document_filter_is_honored_for_follow_up(self):
        with self.app.app_context():
            agreement_id = db.session.scalar(db.select(Document.id).where(
                Document.file_name == "Construction_Agreement.pdf"))
        body = self.client.post(self.url("/ask"), json={
            "question": "What is its price?",
            "previous_question": "Tell me about Material_Quotation.pdf",
            "document_ids": [agreement_id],
        }).get_json()
        self.assertTrue(all(c["document_name"] != "Material_Quotation.pdf"
                            for c in body["citations"]))
