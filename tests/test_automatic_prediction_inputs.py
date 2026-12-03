import unittest
from datetime import date, timedelta

from siteintel.extensions import db
from siteintel.ml.document_predictions import collect_report_inputs
from siteintel.projects.models import Document
from siteintel.reports.models import DailyConstructionReport
from siteintel.ml.models import ProjectModelObservation
from tests.test_documents import DocumentTestCase


class AutomaticPredictionInputsTests(DocumentTestCase):
    def report(self, day, entries, project_id=None, estimates=None):
        project_id = project_id or self.pid
        document = Document(
            project_id=project_id, uploaded_by_id=self.ids["owner"],
            file_name=f"{project_id}-{day}.pdf", storage_key=f"{project_id}/{day}.pdf",
            content_type="application/pdf", byte_size=1, category="other",
            processing_status="completed",
        )
        db.session.add(document)
        db.session.flush()
        report = DailyConstructionReport(
            project_id=project_id, reporting_date=day, document_id=document.id,
            created_by_id=self.ids["owner"], report_text="report",
            fields={"sections": [{"name": "Observations", "items": entries}], "estimates": estimates or []},
        )
        db.session.add(report)
        db.session.flush()
        return report

    def test_all_features_sources_units_and_trust(self):
        entries = [
            {"label": label, "value": value, "trust": trust, "source_document_id": source}
            for label, value, trust, source in (
                ("Planned pour", "2500 kg", "verified", 1),
                ("30-day site demand average", "35 tonnes", "verified", 1),
                ("Rainfall", "1.5 cm", "unverified", 2),
                ("Average temperature", "86 °F", "verified", 2),
                ("Cement", "350 kg/m3", "verified", 1),
                ("Slag", "0 kg/m3", "verified", 1),
                ("Water", "180 kg/m3", "unverified", 2),
                ("Concrete age", "4 weeks", "verified", 2),
                ("Material availability", "Medium", "verified", 1),
                ("Equipment availability", "High", "verified", 1),
                ("Weather risk", "Low", "unverified", 2),
                ("Supplier delay", "No", "verified", 2),
            )
        ]
        with self.app.app_context():
            report = self.report(date(2026, 3, 1), entries)
            cement, missing = collect_report_inputs(report, "cement_demand")
            self.assertEqual(missing, {})
            self.assertEqual(cement["planned_pour_tonnes"]["value"], 2.5)
            self.assertEqual(cement["rain_mm"]["value"], 15)
            self.assertAlmostEqual(cement["avg_temp_c"]["value"], 30)
            self.assertEqual(cement["rain_mm"]["trust"], "unverified")
            self.assertEqual(cement["rain_mm"]["document_ids"], [2])
            concrete, missing = collect_report_inputs(report, "concrete_strength")
            self.assertFalse(missing)
            self.assertEqual(concrete["age"]["value"], 28)
            self.assertEqual(concrete["water"]["trust"], "unverified")
            delay, missing = collect_report_inputs(report, "delay_risk")
            self.assertFalse(missing)
            self.assertEqual(delay["Weather_Risk"]["trust"], "unverified")

    def test_history_requires_thirty_verified_observed_days_and_is_project_scoped(self):
        with self.app.app_context():
            day = date(2026, 4, 1)
            for index in range(30):
                self.report(day - timedelta(days=index + 1), [{
                    "label": "Daily cement consumption", "value": "2000 kg", "trust": "verified",
                }])
            self.report(day - timedelta(days=1), [{
                "label": "Daily cement consumption", "value": "999 tonnes", "trust": "verified",
            }], project_id=self.other_pid)
            current = self.report(day, [], estimates=[{"label": "Rainfall", "value": "1 mm"}])
            inputs, missing = collect_report_inputs(current, "cement_demand")
            self.assertEqual(inputs["site_rolling_mean_30"]["value"], 2)
            self.assertEqual(inputs["site_rolling_mean_30"]["source"], "derived")
            self.assertEqual(inputs["site_rolling_mean_30"]["trust"], "verified")
            self.assertEqual(len(inputs["site_rolling_mean_30"]["report_ids"]), 30)
            self.assertIn("rain_mm", missing)
            old = db.session.scalar(db.select(DailyConstructionReport).where(
                DailyConstructionReport.project_id == self.pid,
                DailyConstructionReport.reporting_date == day - timedelta(days=1)))
            old.fields = {"sections": [{"items": [{
                "label": "Daily cement consumption", "value": "2000 kg", "trust": "unverified"}]}]}
            db.session.flush()
            inputs, missing = collect_report_inputs(current, "cement_demand")
            self.assertNotIn("site_rolling_mean_30", inputs)
            self.assertIn("complete 30 days", missing["site_rolling_mean_30"])

    def test_conflicts_and_missing_units_never_produce_inputs(self):
        with self.app.app_context():
            report = self.report(date(2026, 4, 1), [
                {"label": "Cement", "value": "350", "trust": "verified"},
                {"label": "Slag (kg/m³)", "value": "0 kg/m3", "trust": "verified"},
                {"label": "Water", "value": "180 kg/m3", "trust": "verified"},
                {"label": "Water", "value": "200 kg/m3", "trust": "unverified"},
            ])
            inputs, missing = collect_report_inputs(report, "concrete_strength")
            self.assertEqual(set(inputs), {"slag"})
            self.assertEqual(set(missing), {"cement", "water", "age"})
            self.assertIn("Conflicting", missing["water"])

    def test_batch_mass_requires_unambiguous_same_document_volume(self):
        with self.app.app_context():
            report = self.report(date(2026, 4, 1), [
                {"label": "Cement", "value": "350 kg", "trust": "verified", "source_document_id": 1},
                {"label": "Water", "value": "175 liters", "trust": "verified", "source_document_id": 1},
                {"label": "Batch volume", "value": "2.5 m3", "trust": "verified", "source_document_id": 1},
            ])
            inputs, missing = collect_report_inputs(report, "concrete_strength")
            self.assertEqual(inputs["cement"]["value"], 140)
            self.assertEqual(inputs["cement"]["document_ids"], [1])
            self.assertNotIn("water", inputs)
            self.assertIn("water", missing)
            report.fields["sections"][0]["items"][2]["source_document_id"] = 2
            inputs, _ = collect_report_inputs(report, "concrete_strength")
            self.assertNotIn("cement", inputs)

    def test_history_created_after_report_is_not_used(self):
        with self.app.app_context():
            day = date(2026, 4, 1)
            target = self.report(day, [])
            for index in range(30):
                self.report(day - timedelta(days=index + 1), [{
                    "label": "Daily cement consumption", "value": "2 tonnes", "trust": "verified",
                }])
            inputs, missing = collect_report_inputs(target, "cement_demand")
            self.assertNotIn("site_rolling_mean_30", inputs)
            self.assertIn("site_rolling_mean_30", missing)

    def test_approved_reviewed_specification_requires_bounded_applicability(self):
        with self.app.app_context():
            spec = [
                {"label": label, "value": value, "trust": "verified", "source_document_id": 15}
                for label, value in (
                    ("Document type", "Concrete mix specification"),
                    ("Specification status", "Approved"),
                    ("Date", "19 Nov 2026"),
                    ("Valid from", "19 Nov 2026"),
                    ("Valid until", "31 Dec 2026"),
                    ("Cement", "350 kg/m3"),
                    ("Water", "180 kg/m3"),
                    ("Slag", "0 kg/m3"),
                )
            ]
            self.report(date(2026, 11, 19), spec)
            target = self.report(date(2026, 12, 3), [])
            inputs, missing = collect_report_inputs(target, "concrete_strength")
            self.assertEqual(inputs["cement"]["value"], 350)
            self.assertEqual(inputs["cement"]["source_date"], "2026-11-19")
            self.assertEqual(inputs["cement"]["document_ids"], [15])
            self.assertIn("age", missing)
            self.assertNotIn("cement", collect_report_inputs(self.report(date(2027, 1, 1), []),
                                                             "concrete_strength")[0])
            unreviewed = [{**item, "trust": "unverified", "source_document_id": 16} for item in spec]
            self.report(date(2026, 11, 20), unreviewed)
            later = self.report(date(2026, 12, 4), [])
            self.assertEqual(collect_report_inputs(later, "concrete_strength")[0]["cement"]["document_ids"], [15])

    def test_comma_separated_quantities_and_consumption_line(self):
        from siteintel.reports.extraction import extract_report_fields

        fields = extract_report_fields("Daily cement consumption 1,200 kg\nCement: 1,200 kg/m3")
        self.assertEqual(fields["Daily cement consumption"], "1,200 kg")
        with self.app.app_context():
            report = self.report(date(2026, 4, 1), [{
                "label": "Cement", "value": fields["Cement"], "trust": "verified",
            }])
            self.assertEqual(collect_report_inputs(report, "concrete_strength")[0]["cement"]["value"], 1200)

    def test_source_date_mismatch_is_not_relabelled_as_current(self):
        with self.app.app_context():
            report = self.report(date(2026, 12, 3), [
                {"label": "Date", "value": "19 Nov 2026", "trust": "verified", "source_document_id": 1},
                {"label": "Cement", "value": "350 kg/m3", "trust": "verified", "source_document_id": 1},
                {"label": "Water", "value": "175 kg/m3", "trust": "verified", "source_document_id": 1},
                {"label": "Slag", "value": "0 kg/m3", "trust": "verified", "source_document_id": 2},
            ])
            inputs, missing = collect_report_inputs(report, "concrete_strength")
            self.assertEqual(inputs["slag"]["value"], 0)
            self.assertNotIn("cement", inputs)
            self.assertNotIn("water", inputs)
            self.assertIn("2026-11-19", missing["cement"])
            self.assertIn("2026-12-03", missing["cement"])

    def test_available_ocr_confidence_is_retained_with_model_input(self):
        with self.app.app_context():
            report = self.report(date(2026, 12, 3), [{
                "label": "Cement", "value": "350 kg/m3", "trust": "unverified",
                "source_document_id": 1, "confidence": 0.81,
            }])
            inputs, _ = collect_report_inputs(report, "concrete_strength")
            self.assertEqual(inputs["cement"]["confidence"], 0.81)
            self.assertEqual(inputs["cement"]["trust"], "unverified")

    def test_reviewed_consumption_history_requires_all_thirty_days(self):
        with self.app.app_context():
            day = date(2026, 12, 3)
            for offset in range(1, 31):
                source_day = day - timedelta(days=offset)
                db.session.add(ProjectModelObservation(
                    project_id=self.pid, reviewed_by_id=self.ids["owner"], kind="consumption",
                    feature="cement_consumption", value=2.0, source_date=source_day,
                    applies_on=source_day, evidence="Site consumption record", original_value="2 tonnes",
                ))
            db.session.flush()
            report = self.report(day, [])
            inputs, missing = collect_report_inputs(report, "cement_demand")
            self.assertNotIn("site_rolling_mean_30", inputs)
            self.assertIn("site_rolling_mean_30", missing)


if __name__ == "__main__":
    unittest.main()
