import unittest
from datetime import date

from siteintel import create_app
from siteintel.auth.models import User
from siteintel.extensions import db
from siteintel.projects.models import Document, Project
from siteintel.reports.imputation import estimate_weather
from siteintel.reports.models import ReportReview


class ReportImputationTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-key-that-is-long-enough-for-siteintel",
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
            "WTF_CSRF_ENABLED": False,
        })
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()

        user = User(
            full_name="Reviewer",
            email="reviewer@example.com",
            password_hash="unused",
        )
        db.session.add(user)
        db.session.flush()
        self.user_id = user.id
        project = Project(owner_id=user.id, name="Weather project")
        other_project = Project(owner_id=user.id, name="Other project")
        db.session.add_all((project, other_project))
        db.session.flush()
        self.project_id = project.id
        self.other_project_id = other_project.id
        self.documents = []
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.context.pop()

    def add_report(
        self,
        day,
        fields,
        *,
        project_id=None,
        review=True,
        duplicate_review_fields=None,
    ):
        document = Document(
            project_id=project_id or self.project_id,
            uploaded_by_id=self.user_id,
            file_name=f"report-{len(self.documents)}.png",
            storage_key=f"reports/{len(self.documents)}.json",
            content_type="image/png",
            byte_size=1,
            reporting_date=day,
        )
        db.session.add(document)
        db.session.flush()
        self.documents.append(document)
        reviews = []
        if review:
            for reviewed_fields in (fields, duplicate_review_fields):
                if reviewed_fields is None:
                    continue
                review_record = ReportReview(
                    document_id=document.id,
                    reviewed_by_id=self.user_id,
                    fields=reviewed_fields,
                )
                db.session.add(review_record)
                db.session.flush()
                reviews.append(review_record)
        db.session.commit()
        return document, reviews

    def add_weather_samples(self):
        samples = (
            (date(2026, 1, 1), "Average temperature (°C)", "20 °C", "Low"),
            (date(2026, 1, 2), "avg_temp_c", "22", "High"),
            (date(2026, 1, 3), "Mean temperature", "24 °C", "Low"),
        )
        reviews = []
        for index, (day, temp_label, temp, risk) in enumerate(samples):
            fields = {temp_label: temp, "Weather risk": risk}
            _, created = self.add_report(
                day,
                fields,
                duplicate_review_fields=fields if index == 0 else None,
            )
            reviews.extend(created)
        return reviews

    def test_estimates_only_weather_mean_and_mode_with_latest_unique_sources(self):
        reviews = self.add_weather_samples()

        estimates = estimate_weather(
            self.project_id,
            date(2026, 1, 4),
            observed_fields=(),
        )
        by_method = {item["method"]: item for item in estimates}
        self.assertEqual(len(estimates), 2)
        self.assertEqual(
            by_method["mean"],
            {
                "label": "Average temperature (°C)",
                "original_value": None,
                "value": 22.0,
                "method": "mean",
                "source_review_ids": [reviews[1].id, reviews[2].id, reviews[3].id],
                "is_imputed": True,
                "units": "°C",
            },
        )
        self.assertEqual(by_method["mode"]["value"], "Low")
        self.assertEqual(
            by_method["mode"]["source_review_ids"],
            [reviews[1].id, reviews[2].id, reviews[3].id],
        )
        self.assertNotIn("units", by_method["mode"])
        self.assertNotIn("rain_mm", {item["label"] for item in estimates})
        self.assertNotIn(reviews[0].id, by_method["mean"]["source_review_ids"])

    def test_requires_three_valid_prior_human_reviewed_records(self):
        self.add_report(date(2026, 1, 1), {"avg_temp_c": "20 °C", "Weather_Risk": "Low"})
        self.add_report(date(2026, 1, 2), {"avg_temp_c": "21 °C", "Weather_Risk": "High"})
        self.add_report(date(2026, 1, 3), {"avg_temp_c": "22 °F", "Weather_Risk": "Severe"})
        self.add_report(
            date(2026, 1, 4),
            {"avg_temp_c": "23 °C", "Weather_Risk": "Low"},
            review=False,
        )

        self.assertEqual(
            estimate_weather(self.project_id, date(2026, 1, 5), ()),
            [],
        )

        self.add_report(date(2026, 1, 3), {"avg_temp_c": "22 °C", "Weather_Risk": "Low"})
        estimates = estimate_weather(self.project_id, date(2026, 1, 5), ())
        self.assertEqual({item["method"] for item in estimates}, {"mean", "mode"})

    def test_excludes_other_projects_and_same_or_future_dates(self):
        self.add_weather_samples()
        self.add_report(
            date(2026, 1, 3),
            {"avg_temp_c": "30 °C", "Weather_Risk": "High"},
            project_id=self.other_project_id,
        )
        self.add_report(
            date(2026, 1, 4),
            {"avg_temp_c": "80 °C", "Weather_Risk": "High"},
        )
        self.add_report(
            date(2026, 1, 5),
            {"avg_temp_c": "90 °C", "Weather_Risk": "High"},
        )

        estimates = estimate_weather(self.project_id, date(2026, 1, 4), ())
        by_method = {item["method"]: item for item in estimates}
        self.assertEqual(by_method["mean"]["value"], 22.0)
        self.assertEqual(len(by_method["mean"]["source_review_ids"]), 3)

    def test_any_observed_weather_field_suppresses_estimation_even_if_invalid(self):
        reviews = self.add_weather_samples()
        source_ids = [reviews[1].id, reviews[2].id, reviews[3].id]

        self.assertEqual(
            estimate_weather(
                self.project_id,
                date(2026, 1, 4),
                [{"Average temperature (°F)": "not a value"}],
            ),
            [
                {
                    "label": "Weather risk",
                    "original_value": None,
                    "value": "Low",
                    "method": "mode",
                    "source_review_ids": source_ids,
                    "is_imputed": True,
                }
            ],
        )
        self.assertEqual(
            estimate_weather(
                self.project_id,
                date(2026, 1, 4),
                [{"Weather_Risk": ["Low", "High"]}],
            ),
            [
                {
                    "label": "Average temperature (°C)",
                    "original_value": None,
                    "value": 22.0,
                    "method": "mean",
                    "source_review_ids": source_ids,
                    "is_imputed": True,
                    "units": "°C",
                }
            ],
        )

    def test_ambiguous_historical_aliases_and_invalid_units_are_ignored(self):
        self.add_report(date(2026, 1, 1), {
            "Average temperature": "20 °C",
            "avg_temp_c": "30 °C",
            "Weather risk": "Low",
        })
        self.add_report(date(2026, 1, 2), {
            "Average temperature (°C)": "21 °F",
            "Weather risk": "High",
        })
        self.add_report(date(2026, 1, 3), {
            "Average temperature": "22 °C",
            "Weather risk": "Low",
        })

        estimates = estimate_weather(self.project_id, date(2026, 1, 4), ())
        self.assertEqual(len(estimates), 1)
        self.assertEqual(estimates[0]["method"], "mode")
        self.assertEqual(estimates[0]["value"], "Low")

    def test_weather_mode_ties_use_low_medium_high_order(self):
        self.add_report(date(2026, 1, 1), {"Weather risk": "High"})
        self.add_report(date(2026, 1, 2), {"Weather risk": "Low"})
        self.add_report(date(2026, 1, 3), {"Weather risk": "Medium"})

        estimates = estimate_weather(
            self.project_id,
            date(2026, 1, 4),
            [{"Average temperature": "27 °C"}],
        )
        self.assertEqual(estimates[0]["value"], "Low")


if __name__ == "__main__":
    unittest.main()
