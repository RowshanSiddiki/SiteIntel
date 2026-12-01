import io
import re
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

from PIL import Image

from siteintel import create_app
from siteintel.auth.models import User
from siteintel.documents.storage import resolve_path
from siteintel.extensions import db
from siteintel.ml.models import DocumentPrediction
from siteintel.projects.models import Document, Project, ProjectMember
from siteintel.reports.models import DailyConstructionReport, ReportReview
from siteintel.reports.builder import make_report_pdf


def image(color):
    output = io.BytesIO()
    Image.new("RGB", (20, 20), color).save(output, "PNG")
    output.seek(0)
    return output


class AutomaticReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "test-key-that-is-long-enough-for-siteintel",
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:", "SQLALCHEMY_ENGINE_OPTIONS": {},
            "WTF_CSRF_ENABLED": False, "REPORT_UPLOAD_ROOT": self.temp.name,
            "DOCUMENT_UPLOAD_ROOT": self.temp.name, "HANDWRITING_OCR_ENDPOINT": "",
            "HANDWRITING_OCR_KEY": "",
        })
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            owner = User(full_name="Owner", email="owner@auto.test", password_hash="unused")
            viewer = User(full_name="Viewer", email="viewer@auto.test", password_hash="unused")
            outsider = User(full_name="Other", email="other@auto.test", password_hash="unused")
            db.session.add_all([owner, viewer, outsider])
            db.session.flush()
            project = Project(owner_id=owner.id, name="Test project")
            db.session.add(project)
            db.session.flush()
            db.session.add(ProjectMember(project_id=project.id, user_id=viewer.id, role="viewer"))
            db.session.commit()
            self.project_id = project.id
            self.users = [owner.id, viewer.id, outsider.id]
        self.login(0)
        self.base = f"/api/reports/projects/{self.project_id}/builder"
        self.day = "2026-03-15"

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()
        self.temp.cleanup()

    def login(self, index):
        with self.client.session_transaction() as session:
            session["_user_id"] = str(self.users[index])
            session["_fresh"] = True

    def upload(self, files, texts):
        with patch("siteintel.reports.routes.extract_ocr", side_effect=[(text, []) for text in texts]):
            return self.client.post(f"{self.base}/upload", data={
                "reporting_date": self.day,
                "files": [(image(color), name) for color, name in files],
            })

    def test_batch_versions_originals_and_deduplication(self):
        first = self.upload([("white", "one.png"), ("red", "two.png")], [
            "Work completed: Footings poured", "Mason: 4",
        ])
        self.assertEqual(first.status_code, 201, first.json)
        first_id = first.json["report"]["id"]
        pdf = self.client.get(first.json["download_url"])
        self.assertEqual(pdf.status_code, 200)
        original_pdf = pdf.data
        pdf.close()
        duplicate = self.upload([("white", "copy.png")], [])
        self.assertEqual(duplicate.status_code, 201, duplicate.json)
        self.assertFalse(duplicate.json["created"])
        second = self.upload([("blue", "three.png")], ["Work completed: Walls raised"])
        self.assertEqual(second.status_code, 201, second.json)
        self.assertEqual(second.json["report"]["version"], 2)
        self.assertEqual(second.json["report"]["source_count"], 3)
        with self.app.app_context():
            versions = db.session.scalars(db.select(DailyConstructionReport).order_by(
                DailyConstructionReport.version)).all()
            self.assertEqual([report.is_current for report in versions], [False, True])
            self.assertEqual(db.session.query(ReportReview).count(), 0)
            self.assertTrue(resolve_path(versions[0].generated_document.storage_key, self.project_id).is_file())
            self.assertEqual(db.session.query(Document).filter_by(category=None).count(), 3)
        previous = self.client.get(f"{self.base}/reports/{first_id}/file")
        self.assertEqual(previous.data, original_pdf)
        previous.close()
        page = self.client.get(f"/dashboard/projects/{self.project_id}/reports/")
        self.assertIn(b"Version 1", page.data)
        self.assertIn(b"Version 2", page.data)
        html = page.get_data(as_text=True)
        self.assertLess(html.index("Daily reports"), html.index("Uploaded documents"))
        self.assertEqual(html.count('<article class="reports-date-card">'), 1)
        self.assertIn('class="reports-version is-current"', html)
        self.assertIn("3 sources", html)
        self.assertIn("2 sources", html)
        self.assertIn("Previous versions", html)
        for report_id, version in ((first_id, 1), (second.json["report"]["id"], 2)):
            self.assertIn(f"/dashboard/projects/{self.project_id}/report-builder/{report_id}/", html)
            self.assertIn(f"{self.base}/reports/{report_id}/file", html)
            self.assertIn(f"Preview {self.day} version {version}", html)
            self.assertIn(f"Download PDF {self.day} version {version}", html)
        retry = self.client.post(f"{self.base}/retry", json={"reporting_date": self.day})
        self.assertFalse(retry.json["created"])

    def test_automatic_report_predictions_are_visible_runnable_and_versioned(self):
        source = """Planned pour: 40 tonnes
30-day site demand average: 35 tonnes
Rainfall: 12 mm
Average temperature: 27 C
Cement: 350 kg/m3
Slag: 0 kg/m3
Water: 180 kg/m3
Concrete age: 28 days
Material availability: Medium
Equipment availability: High
Weather risk: Medium
Supplier delay: Yes"""
        first = self.upload([("white", "one.png")], [source])
        self.assertEqual(first.status_code, 201, first.json)
        response = self.client.get(first.json["download_url"])
        old_pdf = response.data
        response.close()
        url = f"/api/projects/{self.project_id}/predictions"
        predictions = self.client.get(url).json["current"]
        self.assertEqual({item["model_key"] for item in predictions},
                         {"cement_demand", "concrete_strength", "delay_risk"})
        self.assertTrue(all(item["reporting_date"] == self.day and
                            item["source_trust"] == "unverified" for item in predictions))
        generated = self.client.post(url + "/generate", json={})
        self.assertEqual(generated.status_code, 200, generated.json)
        predictions = self.client.get(url).json["current"]
        self.assertEqual(len(predictions), 3)
        self.assertTrue(all(item["status"] == "complete" and item["result"] for item in predictions),
                        predictions)
        for item in predictions:
            if item["status"] == "complete":
                rerun = self.client.post(f"/api/predictions/{item['id']}/rerun", json={})
                self.assertEqual(rerun.status_code, 201, rerun.json)
        repeat = self.client.post(f"{self.base}/retry", json={"reporting_date": self.day})
        self.assertFalse(repeat.json["created"])
        second = self.upload([("red", "two.png")], ["Work completed: Walls raised"])
        self.assertEqual(second.json["report"]["version"], 2)
        response = self.client.get(first.json["download_url"])
        self.assertEqual(response.data, old_pdf)
        response.close()
        current = self.client.get(url).json["current"]
        self.assertTrue(all("v2.pdf" in item["document_name"] for item in current))
        self.login(1)
        self.assertEqual(self.client.post(url + "/generate", json={}).status_code, 404)
        self.login(2)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url + "/generate", json={}).status_code, 404)

    def test_predictions_reject_failed_sources_and_unsafe_legacy_inputs(self):
        result = self.upload([("white", "one.png")], ["Cement: 350 kg/m3"])
        self.assertEqual(result.status_code, 201, result.json)
        url = f"/api/projects/{self.project_id}/predictions"
        with self.app.app_context():
            report = db.session.get(DailyConstructionReport, result.json["report"]["id"])
            prediction = db.session.scalar(db.select(DocumentPrediction).where(
                DocumentPrediction.document_id == report.document_id,
                DocumentPrediction.model_key == "concrete_strength",
            ))
            inputs = dict(prediction.inputs)
            inputs["cement"] = {"value": 999, "source": "ocr", "evidence": "invalid"}
            prediction.inputs = inputs
            db.session.commit()
            prediction_id = prediction.id
        self.assertNotIn(prediction_id, [item["id"] for item in self.client.get(url).json["current"]])
        self.assertEqual(self.client.post(f"/api/predictions/{prediction_id}/complete", json={}).status_code, 409)
        self.assertEqual(self.client.post(url + "/generate", json={}).status_code, 200)
        with self.app.app_context():
            report = db.session.get(DailyConstructionReport, result.json["report"]["id"])
            report.source_documents[0].processing_status = "failed"
            db.session.commit()
        self.assertEqual(self.client.get(url).json["current"], [])
        self.assertEqual(self.client.post(url + "/generate", json={}).status_code, 409)

    def test_reports_document_metadata_and_permissions(self):
        uploaded = self.upload([("white", "one.png")], ["Work completed: Footings"])
        self.assertEqual(uploaded.status_code, 201)
        with self.app.app_context():
            original = db.session.scalar(db.select(Document).where(
                Document.project_id == self.project_id, Document.category.is_(None)))
            duplicate = Document(
                project_id=self.project_id, uploaded_by_id=self.users[0],
                file_name="copy.png", storage_key="another-original.json",
                content_type=original.content_type, byte_size=original.byte_size,
                sha256=original.sha256, reporting_date=original.reporting_date,
                processing_status="failed",
            )
            db.session.add(duplicate)
            db.session.commit()
        documents = self.client.get(f"/api/projects/{self.project_id}").json["documents"]
        self.assertEqual(len(documents), 2)
        self.assertEqual(documents[0]["sha256"], documents[1]["sha256"])
        self.assertTrue(all(d["reporting_date"] == self.day for d in documents))
        self.assertEqual({d["processing_status"] for d in documents}, {"completed", "failed"})
        with self.app.app_context():
            self.assertEqual(db.session.query(Document).filter_by(category=None).count(), 2)
        self.login(1)
        page = self.client.get(f"/dashboard/projects/{self.project_id}/reports/")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(b'id="report-upload-form"', page.data)
        self.login(2)
        self.assertEqual(self.client.get(f"/dashboard/projects/{self.project_id}/reports/").status_code, 404)
        self.assertEqual(self.client.get(f"/api/projects/{self.project_id}").status_code, 404)

    def test_multiple_supported_file_types_with_csrf(self):
        self.app.config["WTF_CSRF_ENABLED"] = True
        page = self.client.get(f"/dashboard/projects/{self.project_id}/report-builder/")
        token = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.get_data(as_text=True)).group(1)
        jpeg = io.BytesIO()
        Image.new("RGB", (20, 20), "blue").save(jpeg, "JPEG")
        jpeg.seek(0)
        with patch("siteintel.reports.routes.extract_ocr", return_value=("Work completed: Footings", [])), \
             patch("siteintel.reports.routes.extract_pdf_ocr", return_value="Workers: 4"):
            result = self.client.post(f"{self.base}/upload", headers={"X-CSRFToken": token}, data={
                "reporting_date": self.day,
                "files": [
                    (image("white"), "one.png"),
                    (jpeg, "two.JPG"),
                    (io.BytesIO(make_report_pdf("Daily work")), "three.PDF"),
                ],
            })
        self.assertEqual(result.status_code, 201, result.json)
        self.assertEqual(result.json["report"]["source_count"], 3)
        intake = self.client.get(f"{self.base}/intake?date={self.day}").json
        self.assertEqual(len(intake["documents"]), 3)
        self.assertTrue(all(item["processing_status"] == "completed" for item in intake["documents"]))
        self.assertEqual(len(self.client.get(f"{self.base}/reports").json["reports"]), 1)
        missing_token = self.client.post(f"{self.base}/upload", data={
            "reporting_date": self.day, "files": (image("red"), "four.png"),
        })
        self.assertEqual(missing_token.status_code, 400)
        self.assertEqual(missing_token.json["error"]["code"], "csrf_failed")

    def test_invalid_upload_type_returns_clear_error(self):
        result = self.client.post(f"{self.base}/upload", data={
            "reporting_date": self.day, "files": (io.BytesIO(b"not an image"), "report.txt"),
        })
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.json["error"]["code"], "invalid_image")
        self.assertTrue(result.json["error"]["message"])

    def test_invalid_image_content_and_oversized_batch_are_rejected(self):
        mismatched = self.client.post(f"{self.base}/upload", data={
            "reporting_date": self.day, "files": (image("white"), "wrong.jpg"),
        })
        self.assertEqual(mismatched.status_code, 400)
        self.assertIn("does not match", mismatched.json["error"]["message"])
        self.app.config["MAX_CONTENT_LENGTH"] = 1024
        too_large = self.client.post(f"{self.base}/upload", data={
            "reporting_date": self.day, "files": (io.BytesIO(b"x" * 2048), "large.pdf"),
        })
        self.assertEqual(too_large.status_code, 413)
        self.assertIn("files", too_large.json["error"]["message"])

    def test_failure_retains_original_and_retry(self):
        with patch("siteintel.reports.routes.extract_ocr", side_effect=RuntimeError("OCR test failure")):
            result = self.client.post(f"{self.base}/upload", data={
                "reporting_date": self.day, "files": (image("white"), "failed.png"),
            })
        self.assertEqual(result.status_code, 409)
        intake = self.client.get(f"{self.base}/intake?date={self.day}").json
        document = intake["documents"][0]
        self.assertEqual(document["processing_status"], "failed")
        original = self.client.get(document["view_url"])
        self.assertEqual(original.status_code, 200)
        original.close()
        with patch("siteintel.reports.routes.extract_ocr", return_value=("Mason: 4", [])):
            result = self.client.post(f"{self.base}/retry", json={"reporting_date": self.day})
        self.assertEqual(result.status_code, 201, result.json)
        self.assertEqual(result.json["report"]["source_count"], 1)

    def test_interrupted_processing_can_be_reclaimed(self):
        with patch("siteintel.reports.routes.extract_ocr", side_effect=RuntimeError("interrupted")):
            self.client.post(f"{self.base}/upload", data={
                "reporting_date": self.day, "files": (image("white"), "interrupted.png"),
            })
        with self.app.app_context():
            document = db.session.scalar(db.select(Document).where(Document.category.is_(None)))
            document.processing_status = "processing"
            document.report_processing_token = "a" * 32
            db.session.commit()
        with patch("siteintel.reports.routes.extract_ocr", return_value=("Work completed: Footings", [])):
            result = self.client.post(f"{self.base}/retry", json={"reporting_date": self.day})
        self.assertEqual(result.status_code, 201, result.json)
        with self.app.app_context():
            document = db.session.scalar(db.select(Document).where(Document.category.is_(None)))
            self.assertEqual(document.processing_status, "completed")
            self.assertIsNone(document.report_processing_token)

    def test_invalid_values_are_not_consolidated(self):
        result = self.upload([("white", "site.png")], [
            "Daily report\nDate: 2026-99-99\nQuantity: many bags\n"
            "Mason: unknown\nWeather risk: Extreme\nWork completed: Footings",
        ])
        self.assertEqual(result.status_code, 201, result.json)
        detail = self.client.get(f"{self.base}/reports/{result.json['report']['id']}").json
        values = {item["label"] for section in detail["fields"]["sections"] for item in section["items"]}
        self.assertIn("Work completed", values)
        self.assertTrue({"Date", "Quantity", "Mason", "Weather risk"}.isdisjoint(values))
        intake = self.client.get(f"{self.base}/intake?date={self.day}").json
        self.assertEqual(intake["documents"][0]["document_type"], "daily_report")

    def test_identical_extracted_items_retain_both_sources(self):
        response = self.upload([("white", "one.png"), ("red", "two.png")], [
            "Work completed: Footings poured", "Work completed: Footings poured",
        ])
        self.assertEqual(response.status_code, 201)
        report = self.client.get(f"{self.base}/reports/{response.json['report']['id']}").json
        items = [item for section in report["fields"]["sections"] for item in section["items"]]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["source_name"], "one.png")
        self.assertEqual(items[0]["additional_sources"][0]["file_name"], "two.png")

    def test_unverified_analytics_and_estimates_not_sent_to_ml(self):
        result = self.upload([("white", "site.png")], ["Mason: 4\nAverage temperature: 27 C"])
        self.assertEqual(result.status_code, 201, result.json)
        analytics = self.client.get(f"/projects/{self.project_id}/finance/analytics.json").json
        series = analytics["charts"]["labour"]["series"]
        self.assertTrue(any(s["trust"] == "unverified" and s["values"] == [4] for s in series))
        with self.app.app_context():
            report = db.session.get(DailyConstructionReport, result.json["report"]["id"])
            self.assertEqual(report.fields["sections"][0]["items"][0]["trust"], "unverified")
            self.assertTrue(db.session.scalars(db.select(DocumentPrediction).where(
                DocumentPrediction.document_id == report.document_id)).all())

    def test_unverified_expense_is_separate_and_quotation_is_excluded(self):
        result = self.upload([("white", "site.png"), ("red", "quote.png")], [
            "Daily report\nMaterial cost: BDT 230.00",
            "Material quotation\nTotal: BDT 900.00",
        ])
        self.assertEqual(result.status_code, 201, result.json)
        analytics = self.client.get(f"/projects/{self.project_id}/finance/analytics.json").json
        expense = analytics["charts"]["expense"]
        self.assertEqual(len(expense["series"]), 1)
        self.assertEqual(expense["series"][0]["trust"], "unverified")
        self.assertEqual(expense["series"][0]["values"], [230.0])
        self.assertIsNone(analytics["kpis"]["expenses"])
        self.assertEqual(expense["unverified_provenance"][0]["source_name"], "site.png")

    def test_expense_charts_do_not_count_confirmed_superseded_versions(self):
        result = self.upload([("white", "site.png")], ["Daily report\nMaterial cost: BDT 230.00"])
        self.assertEqual(result.status_code, 201)
        from siteintel.projects.models import FinancialObservation
        with self.app.app_context():
            observation = db.session.scalar(db.select(FinancialObservation).where(
                FinancialObservation.document_id == result.json["report"]["document_id"],
                FinancialObservation.kind == "direct_expense",
            ))
            self.assertIsNotNone(observation)
            observation.status = "confirmed"
            db.session.commit()
        second = self.upload([("red", "extra.png")], ["Daily report\nWork completed: Wall"])
        self.assertEqual(second.status_code, 201)
        analytics = self.client.get(f"/projects/{self.project_id}/finance/analytics.json").json
        series = analytics["charts"]["expense"]["series"]
        self.assertEqual([(item["trust"], item["values"]) for item in series], [("verified", [230.0])])

    def test_estimates_are_separate_from_factual_analytics_and_predictions(self):
        with self.app.app_context():
            for index in range(3):
                source = Document(
                    project_id=self.project_id, uploaded_by_id=self.users[0],
                    file_name=f"old-{index}.png", storage_key=f"old-{index}.json",
                    content_type="image/png", byte_size=1,
                    reporting_date=date(2026, 3, 10 + index),
                )
                db.session.add(source)
                db.session.flush()
                db.session.add(ReportReview(
                    document_id=source.id, reviewed_by_id=self.users[0],
                    fields={"Average temperature (°C)": f"{20 + index} C",
                            "Weather risk": "Low"},
                ))
            db.session.commit()
        result = self.upload([("white", "site.png")], ["Mason: 4"])
        self.assertEqual(result.status_code, 201, result.json)
        self.assertEqual(self.client.post(
            f"/api/projects/{self.project_id}/predictions/generate", json={}
        ).status_code, 200)
        with self.app.app_context():
            report = db.session.get(DailyConstructionReport, result.json["report"]["id"])
            self.assertEqual({e["method"] for e in report.fields["estimates"]}, {"mean", "mode"})
            self.assertEqual(report.fields["estimates"][0]["value"], 21)
            self.assertIn("ESTIMATES (not observed)", report.report_text)
            predictions = db.session.scalars(db.select(DocumentPrediction).where(
                DocumentPrediction.document_id == report.document_id)).all()
            self.assertTrue(predictions)
            for prediction in predictions:
                self.assertNotIn("avg_temp_c", prediction.inputs)
                self.assertNotIn("Weather_Risk", prediction.inputs)
        chart = self.client.get(f"/projects/{self.project_id}/finance/analytics.json").json["charts"]["weather"]
        self.assertEqual(chart["series"], [])

    def test_access_control(self):
        self.login(1)
        result = self.client.post(f"{self.base}/upload", data={
            "reporting_date": self.day, "files": (image("white"), "site.png"),
        })
        self.assertEqual(result.status_code, 404)
        self.assertEqual(self.client.post(f"{self.base}/retry", json={"reporting_date": self.day}).status_code, 404)
        self.login(2)
        self.assertEqual(self.client.get(f"{self.base}/intake?date={self.day}").status_code, 404)


if __name__ == "__main__":
    unittest.main()
