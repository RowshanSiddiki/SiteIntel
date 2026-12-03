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
from siteintel.reports.automation import load_source
from siteintel.reports.handwriting_ocr import OcrResult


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

    def test_explicit_generations_create_versions_and_reject_stale_requests(self):
        first = self.upload([("white", "one.png")], ["Cement: 350 kg/m3"])
        first_id = first.json["report"]["id"]
        payload = {"reporting_date": self.day, "expected_report_id": first_id}
        second = self.client.post(f"{self.base}/generate", json=payload)
        self.assertEqual(second.status_code, 201, second.json)
        self.assertTrue(second.json["created"])
        self.assertEqual(second.json["report"]["version"], 2)
        self.assertEqual(self.client.post(f"{self.base}/generate", json=payload).status_code, 409)
        third = self.client.post(f"{self.base}/generate", json={
            "reporting_date": self.day, "expected_report_id": second.json["report"]["id"],
        })
        self.assertEqual(third.json["report"]["version"], 3)
        self.assertEqual(self.client.get(f"{self.base}/reports/{first_id}").status_code, 200)
        predictions = self.client.get(f"/api/projects/{self.project_id}/predictions").json["current"]
        self.assertTrue(all(item["report_id"] == third.json["report"]["id"] for item in predictions))
        self.assertTrue(all(item["report_version"] == 3 for item in predictions))
        self.assertTrue(all(item["checked_sources"][0]["name"] == "one.png" for item in predictions))
        self.assertEqual(self.client.post(f"{self.base}/generate", json={
            "reporting_date": self.day, "expected_report_id": True,
        }).status_code, 400)
        page = self.client.get(f"/dashboard/projects/{self.project_id}/ml-predictions/")
        self.assertIn(f"/dashboard/projects/{self.project_id}/report-builder/".encode(), page.data)

    def test_report_specific_predictions_use_version_snapshot_and_independent_models(self):
        uploaded = self.upload([("white", "conditions.png")], [
            "Weather risk: Low\nSupplier delay: No\nMaterial availability: High\nEquipment availability: Medium"
        ])
        first_id = uploaded.json["report"]["id"]
        second = self.upload([("red", "mix.png")], [
            "Cement: 350 kg/m3\nWater: 180 kg/m3\nSlag: 0 kg/m3\nConcrete age: 28 days"
        ])
        second_id = second.json["report"]["id"]
        def url(report_id):
            return f"/api/projects/{self.project_id}/reports/{report_id}/predictions"
        for report_id in (first_id, second_id):
            result = self.client.post(url(report_id) + "/generate", json={})
            self.assertEqual(result.status_code, 200, result.json)
        first = {item["model_key"]: item for item in self.client.get(url(first_id)).json["current"]}
        second = {item["model_key"]: item for item in self.client.get(url(second_id)).json["current"]}
        self.assertEqual(first["delay_risk"]["status"], "complete")
        self.assertEqual(first["concrete_strength"]["status"], "missing_information")
        self.assertEqual(second["concrete_strength"]["status"], "complete")
        self.assertEqual(first["cement_demand"]["status"], "missing_information")
        self.assertTrue(all(item["report_id"] == first_id and item["report_version"] == 1 for item in first.values()))
        self.assertTrue(all(item["report_id"] == second_id and item["report_version"] == 2 for item in second.values()))
        for report_id in (first_id, second_id):
            page = self.client.get(f"/dashboard/projects/{self.project_id}/report-builder/{report_id}/")
            self.assertIn(f'data-report-id="{report_id}"'.encode(), page.data)
            self.assertIn(b"Predictions are generated automatically", page.data)
            self.assertNotIn(b"Run ML Predictions", page.data)
        self.assertNotIn(b"Complete Missing Information", self.client.get(
            f"/dashboard/projects/{self.project_id}/ml-predictions/").data)
        self.login(1)
        self.assertEqual(self.client.get(url(first_id)).status_code, 200)
        self.assertEqual(self.client.post(url(first_id) + "/generate", json={}).status_code, 404)
        self.login(2)
        self.assertEqual(self.client.get(url(first_id)).status_code, 404)
        self.assertEqual(self.client.post(url(first_id) + "/generate", json={}).status_code, 404)

    def test_confirmed_observations_create_a_new_report_snapshot(self):
        first = self.upload([("white", "mix.png")], ["Cement: 350 kg/m3"])
        source_id = self.client.get(f"{self.base}/reports/{first.json['report']['id']}").json["sources"][0]["id"]
        review = self.client.get(f"/api/reports/documents/{source_id}").json
        review["fields"]["Cement"] = "360 kg/m3"
        result = self.client.post(f"/api/reports/documents/{source_id}/confirm", json={
            "review_id": review["review_id"], "fields": review["fields"],
        })
        self.assertEqual(result.status_code, 200, result.json)
        current = self.client.get(f"/api/projects/{self.project_id}/predictions").json["current"]
        concrete = next(item for item in current if item["model_key"] == "concrete_strength")
        self.assertEqual(concrete["inputs"]["cement"]["value"], 360)
        self.assertEqual(concrete["inputs"]["cement"]["trust"], "verified")
        self.assertNotEqual(concrete["report_id"], first.json["report"]["id"])
        self.assertEqual(concrete["inputs"]["cement"]["source_names"], ["mix.png"])
        old = self.client.get(f"{self.base}/reports/{first.json['report']['id']}").json
        self.assertIn("350", old["report_text"])

    def test_prediction_workspace_uses_verified_inputs_and_runs_all_models(self):
        from siteintel.ml.predictors import predict_cement_demand, predict_concrete_strength, predict_delay_risk
        from siteintel.ml.models import PredictionHead

        first = self.upload([("white", "mix.png")], ["Cement: 350 kg/m3\nWater: 180 kg/m3"])
        report_id = first.json["report"]["id"]
        def url(model):
            return f"/api/projects/{self.project_id}/reports/{report_id}/prediction-workspace/{model}"
        initial = self.client.get(url("concrete_strength")).json
        self.assertEqual(initial["inputs"], {})
        self.assertIsNone(initial["prediction"])
        source_id = self.client.get(f"{self.base}/reports/{report_id}").json["sources"][0]["id"]
        review = self.client.get(f"/api/reports/documents/{source_id}").json
        result = self.client.post(f"/api/reports/documents/{source_id}/confirm", json={
            "review_id": review["review_id"], "fields": review["fields"],
        })
        self.assertEqual(result.status_code, 200, result.json)
        report_id = self.client.get(f"{self.base}/reports").json["reports"][0]["id"]
        verified = self.client.get(url("concrete_strength")).json["inputs"]
        self.assertEqual(verified["cement"]["value"], 350)
        self.assertEqual(verified["water"]["trust"], "verified")
        self.assertNotIn("slag", verified)
        values = {
            "cement_demand": {"planned_pour_tonnes": 40, "site_rolling_mean_30": 35, "rain_mm": 12, "avg_temp_c": 27},
            "concrete_strength": {"cement": 360, "water": 180, "slag": 0, "age": 28},
            "delay_risk": {"Material_Availability": "High", "Equipment_Availability": "Medium", "Weather_Risk": "Low", "Supplier_Delay": "No"},
        }
        with self.app.app_context():
            report = db.session.get(DailyConstructionReport, report_id)
            before = {head.model_key: head.prediction_id for head in db.session.scalars(
                db.select(PredictionHead).where(PredictionHead.document_id == report.document_id)
            ).all()}
            expected = {
                "cement_demand": predict_cement_demand(values["cement_demand"]),
                "concrete_strength": predict_concrete_strength(values["concrete_strength"]),
                "delay_risk": predict_delay_risk(values["delay_risk"], threshold=self.app.config["DELAY_RISK_THRESHOLD"]),
            }
        for model, payload in values.items():
            response = self.client.post(url(model), json=payload)
            self.assertEqual(response.status_code, 200, response.json)
            for key, value in expected[model].items():
                if isinstance(value, float):
                    self.assertAlmostEqual(response.json["prediction"]["result"][key], value, places=10)
                else:
                    self.assertEqual(response.json["prediction"]["result"][key], value)
            self.assertEqual(self.client.get(url(model)).json["prediction"]["id"], response.json["prediction"]["id"])
        overview = self.client.get(f"/api/projects/{self.project_id}/predictions").json["overview_current"]
        self.assertEqual({item["model_key"] for item in overview}, set(values))
        for item in overview:
            self.assertEqual(item["id"], self.client.get(url(item["model_key"])).json["prediction"]["id"])
            self.assertEqual(item["report_id"], report_id)
            self.assertEqual(item["report_version"], 2)
        concrete = self.client.get(url("concrete_strength")).json["prediction"]["inputs"]
        self.assertEqual(concrete["cement"]["source"], "manual")
        self.assertEqual(concrete["water"]["trust"], "verified")
        self.assertEqual(self.client.get(url("concrete_strength")).json["inputs"]["cement"]["value"], 350)
        repeated = self.client.post(url("concrete_strength"), json=values["concrete_strength"]).json["prediction"]
        self.assertEqual(self.client.get(url("concrete_strength")).json["prediction"]["id"], repeated["id"])
        with self.app.app_context():
            report = db.session.get(DailyConstructionReport, report_id)
            after = {head.model_key: head.prediction_id for head in db.session.scalars(
                db.select(PredictionHead).where(PredictionHead.document_id == report.document_id)
            ).all()}
            self.assertEqual(before, after)
        pdf = self.client.get(f"{self.base}/reports/{report_id}/file?inline=1")
        self.assertTrue(pdf.headers["Content-Disposition"].startswith("inline"))
        pdf.close()
        self.assertEqual(self.client.get(f"/api/projects/{self.project_id}/reports/{first.json['report']['id']}/prediction-workspace/concrete_strength").json["inputs"], {})
        self.assertEqual(self.client.post(url("cement_demand"), json={"rain_mm": 12}).status_code, 400)
        self.assertEqual(self.client.post(url("cement_demand"), json={**values["cement_demand"], "rain_mm": -1}).status_code, 400)
        self.assertEqual(self.client.post(url("delay_risk"), json={**values["delay_risk"], "Weather_Risk": "Extreme"}).status_code, 400)
        self.login(1)
        self.assertEqual(self.client.get(url("unknown_model")).status_code, 404)
        self.assertEqual(self.client.get(url("cement_demand")).status_code, 200)
        self.assertEqual(self.client.post(url("cement_demand"), json=values["cement_demand"]).status_code, 404)
        self.login(2)
        self.assertEqual(self.client.get(url("cement_demand")).status_code, 404)
        self.assertEqual(self.client.post(url("cement_demand"), json=values["cement_demand"]).status_code, 404)

    def test_overview_uses_latest_report_and_does_not_mix_older_results(self):
        first = self.upload([("white", "one.png")], [
            "Weather risk: Low\nSupplier delay: No\nMaterial availability: High\nEquipment availability: Medium"
        ])
        first_id = first.json["report"]["id"]
        manual = self.client.post(
            f"/api/projects/{self.project_id}/reports/{first_id}/prediction-workspace/delay_risk",
            json={"Weather_Risk": "High", "Supplier_Delay": "Yes",
                  "Material_Availability": "Low", "Equipment_Availability": "Low"},
        )
        self.assertEqual(manual.status_code, 200)
        next_report = self.upload([("red", "two.png")], ["Work completed: Footings"])
        latest_id = next_report.json["report"]["id"]
        overview = self.client.get(f"/api/projects/{self.project_id}/predictions").json["overview_current"]
        delay = next(item for item in overview if item["model_key"] == "delay_risk")
        workspace = self.client.get(
            f"/api/projects/{self.project_id}/reports/{latest_id}/prediction-workspace/delay_risk"
        ).json
        self.assertEqual(delay["id"], workspace["automatic_prediction"]["id"])
        self.assertNotEqual(delay["id"], manual.json["prediction"]["id"])
        self.assertEqual(delay["report_id"], latest_id)
        self.login(1)
        self.assertEqual(self.client.get(f"/api/projects/{self.project_id}/predictions").json["overview_current"], overview)
        self.login(2)
        self.assertEqual(self.client.get(f"/api/projects/{self.project_id}/predictions").status_code, 404)

    def test_extracted_ml_inputs_are_read_only_and_report_specific(self):
        first = self.upload([("white", "mix.png")], [
            "Date: 2026-03-14\nCement: 350 kg\nWater: 175 liters\nWeather risk: Low"
        ])
        first_id = first.json["report"]["id"]
        source_id = self.client.get(f"{self.base}/reports/{first_id}").json["sources"][0]["id"]
        review = self.client.get(f"/api/reports/documents/{source_id}").json
        review["fields"]["Cement"] = "360 kg"
        confirmed = self.client.post(f"/api/reports/documents/{source_id}/confirm", json={
            "review_id": review["review_id"], "fields": review["fields"],
        })
        self.assertEqual(confirmed.status_code, 200)
        second_id = self.client.get(f"{self.base}/reports").json["reports"][0]["id"]
        def url(report_id):
            return f"{self.base}/reports/{report_id}/extracted-ml-inputs"
        with self.app.app_context():
            before = db.session.scalar(db.select(db.func.count(DocumentPrediction.id)))
        first_data = self.client.get(url(first_id)).json
        second_data = self.client.get(url(second_id)).json
        self.assertEqual(first_data["observations"]["cement"][0]["value"], "350 kg")
        self.assertEqual(first_data["observations"]["cement"][0]["trust"], "unverified")
        self.assertEqual(first_data["observations"]["cement"][0]["sources"][0], {
            "name": "mix.png", "dates": ["2026-03-14"],
        })
        self.assertEqual(second_data["observations"]["cement"][0]["value"], "360 kg")
        self.assertEqual(second_data["observations"]["cement"][0]["trust"], "verified")
        self.assertEqual(second_data["observations"]["water"][0]["value"], "175 liters")
        self.assertNotIn("slag", second_data["observations"])
        self.assertEqual(second_data["report_id"], second_id)
        with self.app.app_context():
            self.assertEqual(before, db.session.scalar(db.select(db.func.count(DocumentPrediction.id))))
        self.login(1)
        self.assertEqual(self.client.get(url(first_id)).status_code, 200)
        self.login(2)
        self.assertEqual(self.client.get(url(first_id)).status_code, 404)

    def test_reprocessing_previews_then_saves_and_versions_report(self):
        uploaded = self.upload([("white", "mix.png")], ["Cement: 358 kg\nWater: 175 liters"])
        report_id = uploaded.json["report"]["id"]
        report = self.client.get(f"{self.base}/reports/{report_id}").json
        document_id = report["sources"][0]["id"]
        endpoint = f"/api/reports/documents/{document_id}/reprocess"
        with self.app.app_context():
            document = db.session.get(Document, document_id)
            before = load_source(document)
            prediction_ids = set(db.session.scalars(db.select(DocumentPrediction.id)).all())
        with patch("siteintel.reports.routes._extract_uploaded_document", return_value=OcrResult(
            text="Cement: 350 kg\nWater: 175 liters\nConcrete prepared: 2.5 m3", provider="test",
        )):
            preview = self.client.post(endpoint + "/preview")
        self.assertEqual(preview.status_code, 200, preview.json)
        self.assertEqual(preview.json["fields"]["Cement"], "350 kg")
        self.assertEqual(preview.json["fields"]["Water"], "175 liters")
        self.assertEqual(preview.json["fields"]["Concrete prepared"], "2.5 m3")
        with self.app.app_context():
            self.assertEqual(load_source(db.session.get(Document, document_id))["extracted_text"], before["extracted_text"])
        self.assertEqual(self.client.post(endpoint, json={"token": preview.json["token"]}).status_code, 400)
        saved = self.client.post(endpoint, json={"token": preview.json["token"], "confirmed": True})
        self.assertEqual(saved.status_code, 200, saved.json)
        self.assertTrue(saved.json["changed"])
        self.assertEqual(self.client.post(endpoint, json={"token": preview.json["token"], "confirmed": True}).status_code, 409)
        generated = self.client.post(f"{self.base}/generate", json={
            "reporting_date": self.day, "expected_report_id": report_id,
        })
        self.assertEqual(generated.status_code, 201, generated.json)
        self.assertEqual(generated.json["report"]["version"], 2)
        self.assertIn("358 kg", self.client.get(f"{self.base}/reports/{report_id}").json["report_text"])
        self.assertIn("350 kg", self.client.get(f"{self.base}/reports/{generated.json['report']['id']}").json["report_text"])
        with self.app.app_context():
            self.assertTrue(prediction_ids.issubset(set(db.session.scalars(db.select(DocumentPrediction.id)).all())))
            self.assertEqual(db.session.scalar(db.select(db.func.count()).select_from(Document).where(
                Document.category.is_(None))), 1)
        with patch("siteintel.reports.routes._extract_uploaded_document", return_value=OcrResult(
            text="Cement: 350 kg\nWater: 175 liters\nConcrete prepared: 2.5 m3", provider="test",
        )):
            again = self.client.post(endpoint + "/preview").json
        self.assertFalse(self.client.post(endpoint, json={
            "token": again["token"], "confirmed": True,
        }).json["changed"])

    def test_reprocessing_preserves_review_and_rejects_stale_preview_and_unauthorized(self):
        uploaded = self.upload([("white", "mix.png")], ["Cement: 358 kg"])
        report_id = uploaded.json["report"]["id"]
        document_id = self.client.get(f"{self.base}/reports/{report_id}").json["sources"][0]["id"]
        endpoint = f"/api/reports/documents/{document_id}/reprocess"
        review = self.client.get(f"/api/reports/documents/{document_id}").json
        review["fields"]["Cement"] = "360 kg"
        self.assertEqual(self.client.post(f"/api/reports/documents/{document_id}/confirm", json={
            "fields": review["fields"], "review_id": review["review_id"],
        }).status_code, 200)
        with patch("siteintel.reports.routes._extract_uploaded_document", return_value=OcrResult(
            text="Cement: 350 kg", provider="test",
        )):
            preview = self.client.post(endpoint + "/preview")
        self.assertTrue(preview.json["reviewed"])
        token = preview.json["token"]
        self.login(1)
        self.assertEqual(self.client.post(endpoint + "/preview").status_code, 404)
        self.assertEqual(self.client.post(endpoint, json={"token": token, "confirmed": True}).status_code, 404)
        self.login(0)
        result = self.client.post(endpoint, json={"token": token, "confirmed": True})
        self.assertEqual(result.status_code, 200, result.json)
        self.assertTrue(result.json["review_preserved"])
        details = self.client.get(f"/api/reports/documents/{document_id}").json
        self.assertEqual(details["fields"]["Cement"], "360 kg")
        self.assertEqual(details["extracted_text"], "Cement: 350 kg")

    def test_preview_is_invalidated_by_new_review(self):
        uploaded = self.upload([("white", "mix.png")], ["Cement: 358 kg"])
        document_id = self.client.get(f"{self.base}/reports/{uploaded.json['report']['id']}").json["sources"][0]["id"]
        endpoint = f"/api/reports/documents/{document_id}/reprocess"
        with patch("siteintel.reports.routes._extract_uploaded_document", return_value=OcrResult(
            text="Cement: 350 kg", provider="test",
        )):
            preview = self.client.post(endpoint + "/preview").json
        review = self.client.get(f"/api/reports/documents/{document_id}").json
        self.assertEqual(self.client.post(f"/api/reports/documents/{document_id}/confirm", json={
            "fields": review["fields"], "review_id": review["review_id"],
        }).status_code, 200)
        response = self.client.post(endpoint, json={"token": preview["token"], "confirmed": True})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["error"]["code"], "preview_changed")

    def test_pdf_reprocessing_preserves_original_bytes(self):
        original = make_report_pdf("Cement: 358 kg/m3")
        with patch("siteintel.reports.routes.extract_pdf_ocr", return_value="Cement: 358 kg/m3"):
            uploaded = self.client.post(f"{self.base}/upload", data={
                "reporting_date": self.day, "files": [(io.BytesIO(original), "mix.pdf")],
            })
        self.assertEqual(uploaded.status_code, 201, uploaded.json)
        document_id = self.client.get(f"{self.base}/reports/{uploaded.json['report']['id']}").json["sources"][0]["id"]
        endpoint = f"/api/reports/documents/{document_id}/reprocess"
        with patch("siteintel.reports.routes.extract_pdf_ocr", return_value="Cement: 350 kg/m3"):
            preview = self.client.post(endpoint + "/preview")
        self.assertEqual(preview.json["fields"]["Cement"], "350 kg/m3")
        self.assertEqual(self.client.post(endpoint, json={
            "token": preview.json["token"], "confirmed": True,
        }).status_code, 200)
        response = self.client.get(f"/api/reports/documents/{document_id}/file")
        self.assertEqual(response.data, original)
        response.close()

    def test_review_can_correct_invalid_units_and_preserves_original_report(self):
        uploaded = self.upload([("white", "mix.png")], [
            "Cement: 358 kg\nWater: 175 liters\nConcrete prepared: 2.5 m3"
        ])
        report_id = uploaded.json["report"]["id"]
        report = self.client.get(f"{self.base}/reports/{report_id}").json
        items = [item for section in report["fields"]["sections"] for item in section["items"]]
        self.assertIn(("Cement", "358 kg"), [(item["label"], item["value"]) for item in items])
        source_id = report["sources"][0]["id"]
        review = self.client.get(f"/api/reports/documents/{source_id}").json
        review["fields"]["Cement"] = "140 kg/m3"
        review["fields"]["Water"] = "70 kg/m3"
        confirmed = self.client.post(f"/api/reports/documents/{source_id}/confirm", json={
            "fields": review["fields"], "review_id": review["review_id"],
        })
        self.assertEqual(confirmed.status_code, 200, confirmed.json)
        current = self.client.get(f"/api/projects/{self.project_id}/predictions").json["current"]
        concrete = next(item for item in current if item["model_key"] == "concrete_strength")
        self.assertEqual(concrete["inputs"]["cement"]["value"], 140)
        self.assertEqual(concrete["inputs"]["water"]["value"], 70)
        self.assertEqual(concrete["inputs"]["cement"]["trust"], "verified")
        self.assertIn("358 kg", self.client.get(f"{self.base}/reports/{report_id}").json["report_text"])

    def test_rejected_unverified_values_explain_missing_inputs(self):
        uploaded = self.upload([("white", "invalid.png")], ["Cement: 350 bags"])
        self.assertEqual(uploaded.status_code, 201)
        predictions = self.client.get(f"/api/projects/{self.project_id}/predictions").json["current"]
        concrete = next(item for item in predictions if item["model_key"] == "concrete_strength")
        cement = next(item for item in concrete["missing"] if item["name"] == "cement")
        self.assertIn("excluded", cement["reason"])
        self.assertEqual(concrete["checked_sources"][0]["name"], "invalid.png")
        self.assertNotIn("cement", concrete["inputs"])

    def test_stale_review_snapshot_is_not_used_for_predictions(self):
        uploaded = self.upload([("white", "one.png")], ["Cement: 350 kg/m3"])
        source = self.client.get(f"{self.base}/reports/{uploaded.json['report']['id']}").json["sources"][0]
        with self.app.app_context():
            db.session.add(ReportReview(document_id=source["id"], reviewed_by_id=self.users[0],
                                        fields={"Cement": "360 kg/m3"}))
            db.session.commit()
        predictions_url = f"/api/projects/{self.project_id}/predictions"
        self.assertEqual(self.client.get(predictions_url).json["current"], [])
        self.assertEqual(self.client.post(predictions_url + "/generate", json={}).status_code, 409)
        retry = self.client.post(f"{self.base}/retry", json={"reporting_date": self.day})
        self.assertTrue(retry.json["created"])
        current = self.client.get(predictions_url).json["current"]
        concrete = next(item for item in current if item["model_key"] == "concrete_strength")
        self.assertEqual(concrete["inputs"]["cement"]["value"], 360)
        self.assertEqual(concrete["inputs"]["cement"]["trust"], "verified")

    def test_latest_eligible_skips_failed_newer_date(self):
        earlier = self.upload([("white", "earlier.png")], ["Cement: 350 kg/m3"])
        self.day = "2026-03-16"
        newer = self.upload([("red", "newer.png")], ["Cement: 300 kg/m3"])
        with self.app.app_context():
            report = db.session.get(DailyConstructionReport, newer.json["report"]["id"])
            report.source_documents[0].processing_status = "failed"
            db.session.commit()
        current = self.client.get(f"/api/projects/{self.project_id}/predictions").json["current"]
        self.assertTrue(current)
        self.assertTrue(all(item["report_id"] == earlier.json["report"]["id"] for item in current))

    def test_latest_generated_report_is_used_even_for_an_earlier_date(self):
        first = self.upload([("white", "one.png")], ["Cement: 350 kg/m3"])
        original_day = self.day
        self.day = "2026-03-14"
        older_day = self.upload([("red", "two.png")], ["Cement: 300 kg/m3"])
        latest = self.client.post(f"{self.base}/generate", json={
            "reporting_date": original_day,
            "expected_report_id": first.json["report"]["id"],
        })
        current = self.client.get(f"/api/projects/{self.project_id}/predictions").json["current"]
        self.assertTrue(all(item["report_id"] == latest.json["report"]["id"] for item in current))
        self.assertNotEqual(latest.json["report"]["id"], older_day.json["report"]["id"])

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

    def test_multiple_documents_feed_automatic_models_with_conversions(self):
        response = self.upload([("white", "mix.png"), ("red", "site.png")], [
            "Cement: 350 kg/m3\nSlag: 0 kg/m3\nWater: 180 kg/m3\nConcrete age: 4 weeks\n"
            "Planned pour: 40000 kg\n30-day site demand average: 35 tonnes",
            "Rainfall: 1.2 cm\nAverage temperature: 80.6 °F\n"
            "Material availability: Medium\nEquipment availability: High\n"
            "Weather risk: Medium\nSupplier delay: Yes",
        ])
        self.assertEqual(response.status_code, 201, response.json)
        report_id = response.json["report"]["id"]
        url = f"/api/projects/{self.project_id}/reports/{report_id}/predictions"
        self.assertEqual(self.client.post(url + "/generate", json={}).status_code, 200)
        records = {item["model_key"]: item for item in self.client.get(url).json["current"]}
        self.assertEqual(set(records), {"cement_demand", "concrete_strength", "delay_risk"})
        self.assertTrue(all(item["status"] == "complete" for item in records.values()), records)
        cement = records["cement_demand"]["inputs"]
        self.assertEqual(cement["rain_mm"]["value"], 12)
        self.assertAlmostEqual(cement["avg_temp_c"]["value"], 27)
        self.assertEqual(cement["planned_pour_tonnes"]["value"], 40)
        self.assertNotEqual(cement["rain_mm"]["document_ids"], cement["planned_pour_tonnes"]["document_ids"])
        self.assertTrue(all(field["trust"] == "unverified" for item in records.values()
                            for field in item["inputs"].values()))
        from siteintel.ml.document_predictions import MODELS
        with self.app.app_context():
            for key, item in records.items():
                args = {"registry": self.app.extensions["siteintel_model_registry"]}
                if key == "delay_risk":
                    args["threshold"] = self.app.config["DELAY_RISK_THRESHOLD"]
                actual = MODELS[key][2]({name: field["value"] for name, field in item["inputs"].items()}, **args)
                persisted = db.session.get(DocumentPrediction, item["id"])
                self.assertEqual(persisted.document_id, db.session.get(DailyConstructionReport, report_id).document_id)
                for name, value in actual.items():
                    if isinstance(value, float):
                        self.assertAlmostEqual(persisted.result[name], value, places=12)
                    else:
                        self.assertEqual(persisted.result[name], value)
                self.assertEqual(item["report_id"], report_id)
                self.assertEqual(item["report_version"], 1)
        script = self.client.get("/static/js/report.js").get_data(as_text=True)
        self.assertNotIn("Complete prediction", script)
        self.assertNotIn("/complete", script)

    def test_batch_mass_and_explicit_volume_reach_report_predictions(self):
        uploaded = self.upload([("white", "batch.png")], [
            "Cement: 350 kg\nWater: 175 kg\nBatch volume: 2.5 m3\n"
            "Slag: 0 kg/m3\nConcrete age: 28 days"
        ])
        self.assertEqual(uploaded.status_code, 201, uploaded.json)
        report_id = uploaded.json["report"]["id"]
        url = f"/api/projects/{self.project_id}/reports/{report_id}/predictions"
        self.assertEqual(self.client.post(url + "/generate", json={}).status_code, 200)
        records = {item["model_key"]: item for item in self.client.get(url).json["current"]}
        concrete = records["concrete_strength"]
        self.assertEqual(concrete["status"], "complete")
        self.assertEqual(concrete["inputs"]["cement"]["value"], 140)
        self.assertEqual(concrete["inputs"]["water"]["value"], 70)
        self.assertEqual(concrete["inputs"]["cement"]["source"], "derived")
        self.assertEqual(concrete["inputs"]["cement"]["source_names"], ["batch.png"])

    def test_automatic_models_continue_when_one_collector_fails(self):
        from siteintel.ml.document_predictions import collect_report_inputs

        def sometimes_fails(report, model):
            if model == "cement_demand":
                raise RuntimeError("test-only collector failure")
            return collect_report_inputs(report, model)

        with patch("siteintel.reports.automation.collect_report_inputs", side_effect=sometimes_fails):
            result = self.upload([("white", "site.png")], [
                "Material availability: High\nEquipment availability: High\n"
                "Weather risk: Low\nSupplier delay: No"
            ])
        self.assertEqual(result.status_code, 201)
        self.assertEqual(result.json["prediction_status"], "failed")
        report_id = result.json["report"]["id"]
        records = {item["model_key"]: item for item in self.client.get(
            f"/api/projects/{self.project_id}/reports/{report_id}/predictions").json["current"]}
        self.assertEqual(records["delay_risk"]["status"], "complete")
        self.assertEqual(records["concrete_strength"]["status"], "missing_information")
        self.assertNotIn("cement_demand", records)
        retry = self.client.post(f"{self.base}/retry", json={"reporting_date": self.day})
        self.assertEqual(retry.json["prediction_status"], "completed")
        self.assertIn("cement_demand", {item["model_key"] for item in self.client.get(
            f"/api/projects/{self.project_id}/reports/{report_id}/predictions").json["current"]})

    def test_reuploaded_generated_pdf_cannot_supply_new_daily_observations(self):
        first = self.upload([("white", "day.png")], ["Work completed: Footings"])
        report_id = first.json["report"]["id"]
        pdf_response = self.client.get(first.json["download_url"])
        pdf = pdf_response.data
        pdf_response.close()
        with patch("siteintel.reports.routes.extract_pdf_ocr", return_value=(
            "Reporting date: 2026-03-15\nRainfall: 12 mm\nAverage temperature: 27 C\n"
            "Planned pour: 40 tonnes\n30-day site demand average: 35 tonnes"
        )):
            second = self.client.post(f"{self.base}/upload", data={
                "reporting_date": self.day, "files": [(io.BytesIO(pdf), "old-report.pdf")],
            })
        self.assertEqual(second.status_code, 201, second.json)
        new_id = second.json["report"]["id"]
        state = self.client.get(f"/api/projects/{self.project_id}/reports/{new_id}/predictions").json
        cement = next(item for item in state["current"] if item["model_key"] == "cement_demand")
        self.assertEqual(cement["status"], "missing_information")
        self.assertEqual(cement["inputs"], {})
        self.assertEqual(len(cement["missing"]), 4)
        self.assertEqual(self.client.get(f"{self.base}/reports/{report_id}").status_code, 200)

    def test_reviewed_approved_mix_is_used_on_date_within_its_validity(self):
        self.day = "2026-03-01"
        uploaded = self.upload([("white", "spec.png")], [
            "Approved Concrete Mix Specification\nDate: 1 Mar 2026\n"
            "Valid from: 1 Mar 2026\nValid until: 31 Mar 2026\n"
            "Cement: 350 kg/m3\nWater: 180 kg/m3\nSlag: 0 kg/m3"
        ])
        source_id = self.client.get(f"{self.base}/reports/{uploaded.json['report']['id']}").json["sources"][0]["id"]
        review = self.client.get(f"/api/reports/documents/{source_id}").json
        self.assertEqual(review["fields"]["Specification status"], "Approved")
        self.assertEqual(self.client.post(f"/api/reports/documents/{source_id}/confirm", json={
            "fields": review["fields"], "review_id": review["review_id"],
        }).status_code, 200)
        self.day = "2026-03-15"
        daily = self.upload([("red", "daily.png")], ["Concrete age: 28 days"])
        report_id = daily.json["report"]["id"]
        url = f"/api/projects/{self.project_id}/reports/{report_id}/predictions"
        self.assertEqual(self.client.post(url + "/generate", json={}).status_code, 200)
        concrete = next(item for item in self.client.get(url).json["current"]
                        if item["model_key"] == "concrete_strength")
        self.assertEqual(concrete["status"], "complete")
        self.assertEqual(concrete["inputs"]["cement"]["source_names"], ["spec.png"])
        self.assertEqual(concrete["inputs"]["cement"]["trust"], "verified")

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
