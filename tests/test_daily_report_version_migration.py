import importlib.util
import unittest
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


class DailyReportVersionMigrationTests(unittest.TestCase):
    def test_existing_reports_survive_and_versions_are_unique(self):
        path = Path(__file__).resolve().parents[1] / "migrations/versions/c3f8a027b164_add_daily_report_versions.py"
        spec = importlib.util.spec_from_file_location("daily_report_version_migration", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        engine = sa.create_engine("sqlite:///:memory:")
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE documents (id INTEGER PRIMARY KEY)")
            connection.exec_driver_sql(
                "CREATE TABLE daily_construction_reports ("
                "id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, reporting_date DATE NOT NULL, "
                "report_text TEXT NOT NULL, CONSTRAINT uq_daily_report_project_date "
                "UNIQUE(project_id, reporting_date))"
            )
            connection.exec_driver_sql(
                "INSERT INTO daily_construction_reports VALUES (1, 1, '2026-01-01', 'Original')"
            )
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
            rows = connection.exec_driver_sql(
                "SELECT id, report_text, version, is_current FROM daily_construction_reports"
            ).all()
            self.assertEqual(rows, [(1, "Original", 1, 1)])
            connection.exec_driver_sql(
                "INSERT INTO daily_construction_reports "
                "(id, project_id, reporting_date, report_text, version, is_current) "
                "VALUES (2, 1, '2026-01-01', 'New', 2, 1)"
            )
            with self.assertRaises(sa.exc.IntegrityError):
                connection.exec_driver_sql(
                    "INSERT INTO daily_construction_reports "
                    "(id, project_id, reporting_date, report_text, version) "
                    "VALUES (3, 1, '2026-01-01', 'Duplicate', 2)"
                )
        engine.dispose()
