import json
import io
import tempfile
import unittest
import urllib.error
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from siteintel import create_app
from siteintel.agent.models import AgentConversation
from siteintel.agent.service import run_agent
from siteintel.agent.tools import ToolArgumentError, execute_tool
from siteintel.auth.models import User
from siteintel.documents import llm
from siteintel.documents.llm import LLMError, ToolCall, ToolResponse
from siteintel.documents.settings import LLMSettings
from siteintel.extensions import db
from siteintel.ml.document_predictions import collect_report_inputs
from siteintel.ml.models import DocumentPrediction, PredictionHead
from siteintel.projects.models import (
    Document,
    Expense,
    ExpenseBill,
    Project,
    ProjectMember,
)
from siteintel.reports.models import DailyConstructionReport
from sqlalchemy.exc import SQLAlchemyError


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-key-that-is-long-enough-for-siteintel",
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
            "WTF_CSRF_ENABLED": False,
            "REPORT_UPLOAD_ROOT": self.directory.name,
            "DOCUMENT_UPLOAD_ROOT": self.directory.name,
        })
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            users = [
                User(full_name=name, email=f"{name}@example.test", password_hash="unused")
                for name in ("owner", "viewer", "stranger")
            ]
            db.session.add_all(users)
            db.session.flush()
            self.user_ids = {user.full_name: user.id for user in users}
            project = Project(owner_id=self.user_ids["owner"], name="Agent project")
            other = Project(owner_id=self.user_ids["stranger"], name="Private project")
            db.session.add_all([project, other])
            db.session.flush()
            self.project_id = project.id
            self.other_project_id = other.id
            db.session.add(ProjectMember(
                project_id=project.id,
                user_id=self.user_ids["viewer"],
                role="viewer",
            ))
            db.session.commit()
        self.login("owner")

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()
        self.directory.cleanup()

    def login(self, name):
        with self.client.session_transaction() as session:
            session["_user_id"] = str(self.user_ids[name])
            session["_fresh"] = True

    def add_document(self, *, category="other", name="spec.pdf"):
        document = Document(
            project_id=self.project_id,
            uploaded_by_id=self.user_ids["owner"],
            file_name=name,
            storage_key=f"{self.project_id}/{name}",
            content_type="application/pdf",
            byte_size=10,
            sha256=(name.encode().hex() * 4)[:64],
            category=category,
            processing_status="completed",
        )
        db.session.add(document)
        db.session.flush()
        return document

    def post_chat(self, payload):
        return self.client.post(
            f"/api/projects/{self.project_id}/agent/chat",
            json=payload,
        )

    def test_structured_tools_run_and_conversation_history_is_persisted(self):
        responses = [
            ToolResponse(None, [ToolCall("overview-1", "get_project_overview", {})]),
            ToolResponse("This project has no daily reports yet.", []),
        ]
        with patch("siteintel.agent.service.settings.llm_settings", return_value=object()), \
             patch("siteintel.agent.service.llm.generate_with_tools", side_effect=responses) as generate:
            response = self.post_chat({"message": "Give me a project overview."})

        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["message"]["content"], "This project has no daily reports yet.")
        self.assertEqual(response.json["message"]["actions"][0]["name"], "get_project_overview")
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(generate.call_args_list[0].args[2][0]["type"], "function")
        conversation_id = response.json["conversation"]["id"]
        history = self.client.get(
            f"/api/projects/{self.project_id}/agent/conversations/{conversation_id}"
        )
        self.assertEqual(history.status_code, 200)
        self.assertEqual([item["role"] for item in history.json["messages"]], ["user", "assistant"])
        self.assertEqual(
            history.json["messages"][1]["actions"][0]["result"]["name"],
            "Agent project",
        )

    def test_agent_page_renders_chat_and_conversation_history(self):
        response = self.client.get(
            f"/dashboard/projects/{self.project_id}/ai-agent/"
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'id="agent-form"', response.data)
        self.assertIn(b'id="agent-conversations"', response.data)
        self.assertIn(b'id="agent-history"', response.data)
        self.assertIn(b'aria-label="Send message"', response.data)
        self.assertIn(b"Shift + Enter", response.data)
        self.assertIn(b"Read-only", response.data)
        self.assertIn(b"vendor/marked/marked.min.js", response.data)
        self.assertIn(b"vendor/dompurify/purify.min.js", response.data)
        for path in ("/static/vendor/marked/marked.min.js", "/static/vendor/dompurify/purify.min.js"):
            asset = self.client.get(path)
            self.assertEqual(asset.status_code, 200)
            asset.close()

    def test_groq_compatible_tool_response_is_parsed_as_structured_arguments(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return json.dumps({
                    "choices": [{
                        "message": {
                            "content": None,
                            "tool_calls": [{
                                "id": "tool-1",
                                "type": "function",
                                "function": {
                                    "name": "get_project_overview",
                                    "arguments": "{}",
                                },
                            }],
                        },
                    }],
                }).encode()

        with patch(
            "siteintel.documents.llm.urllib.request.build_opener",
        ) as build_opener:
            build_opener.return_value.open.return_value = FakeResponse()
            result = llm.generate_with_tools(
                LLMSettings("test-key", "test-model", "https://example.test/v1", 10),
                [{"role": "user", "content": "Overview"}],
                [],
            )

        self.assertEqual(result.tool_calls, [ToolCall("tool-1", "get_project_overview", {})])
        request = build_opener.return_value.open.call_args.args[0]
        self.assertEqual(
            json.loads(request.data)["messages"],
            [{"role": "user", "content": "Overview"}],
        )

    def test_agent_retries_rate_limited_tool_response_without_repeating_tool(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return json.dumps({"choices": [{"message": {"content": "Progress is on track."}}]}).encode()

        failure = urllib.error.HTTPError(
            "https://example.test", 429, "rate limited", {},
            io.BytesIO(b'{"error":{"code":"rate_limit_exceeded","message":"Please try again in 1.25s"}}'),
        )
        with patch("siteintel.agent.service.settings.llm_settings", return_value=LLMSettings("k", "m", "https://example.test", 60)), \
             patch("siteintel.documents.llm.urllib.request.build_opener") as opener, \
             patch("siteintel.agent.service.execute_tool", return_value={"status": "on track"}) as execute, \
             patch("siteintel.agent.service.time.sleep") as sleep:
            tool_response = json.dumps({"choices": [{"message": {
                "content": None, "tool_calls": [{"id": "summary", "function": {
                    "name": "get_project_overview", "arguments": "{}",
                }}],
            }}]}).encode()
            class ToolResult(FakeResponse):
                def read(self):
                    return tool_response
            opener.return_value.open.side_effect = [ToolResult(), failure, FakeResponse()]
            with self.app.app_context():
                answer, actions = run_agent(self.project_id, "Tell me the progress summary.")
        self.assertEqual(answer, "Progress is on track.")
        self.assertEqual(len(actions), 1)
        execute.assert_called_once()
        self.assertAlmostEqual(sleep.call_args.args[0], 1.35)
        self.assertEqual(opener.return_value.open.call_count, 3)

    def test_size_recovery_keeps_followup_and_tool_sequence(self):
        captured = []
        calls = 0
        def generate(_config, messages, _tools):
            nonlocal calls
            calls += 1
            captured.append(json.loads(json.dumps(messages)))
            if calls == 1:
                return ToolResponse(None, [ToolCall("report-1", "get_daily_reports", {})])
            if calls == 2:
                raise llm.LLMContextLimitError("too large")
            return ToolResponse("Today's risk is not recorded.", [])
        history = [{"role": "user" if index % 2 == 0 else "assistant", "content": "previous " * 400}
                   for index in range(20)]
        result = {"reports": [{"id": index, "text": "detail " * 200} for index in range(20)]}
        with patch("siteintel.agent.service.settings.llm_settings", return_value=object()), \
             patch("siteintel.agent.service.llm.generate_with_tools", side_effect=generate), \
             patch("siteintel.agent.service.execute_tool", return_value=result) as execute:
            with self.app.app_context():
                answer, events = run_agent(self.project_id, "What is the daily risk today?", history)
        self.assertEqual(answer, "Today's risk is not recorded.")
        execute.assert_called_once()
        self.assertEqual(len(events), 1)
        self.assertLess(len(json.dumps(captured[2])), len(json.dumps(captured[1])))
        self.assertIn({"role": "user", "content": "What is the daily risk today?"}, captured[2])
        self.assertEqual(captured[2][-2]["tool_calls"][0]["id"], captured[2][-1]["tool_call_id"])
        self.assertIn("condensed_notice", json.loads(captured[2][-1]["content"]))

    def test_provider_errors_are_classified_and_logged_without_prompt_contents(self):
        config = LLMSettings("k", "m", "https://example.test", 60)
        messages = [{"role": "user", "content": "private prompt"}]
        def error(status, body, headers=None):
            return urllib.error.HTTPError("https://example.test", status, "failure", headers or {}, io.BytesIO(body))
        cases = [
            (error(413, b'{"error":{"code":"rate_limit_exceeded","message":"private prompt"}}'), llm.LLMContextLimitError),
            (error(503, b'{"error":{"code":"unavailable"}}'), llm.LLMTemporaryError),
            (error(400, b'{"error":{"code":"invalid_request"}}'), llm.LLMError),
        ]
        for failure, expected in cases:
            with self.subTest(status=failure.code), \
                 patch("siteintel.documents.llm.urllib.request.build_opener") as opener, \
                 self.assertLogs("siteintel.documents.llm", level="WARNING") as logs:
                opener.return_value.open.side_effect = failure
                with self.assertRaises(expected):
                    llm.generate_with_tools(config, messages, [])
                self.assertNotIn("private prompt", " ".join(logs.output))
                self.assertIn(str(failure.code), " ".join(logs.output))
        with patch("siteintel.agent.service.settings.llm_settings", return_value=config), \
             patch("siteintel.agent.service.llm.generate_with_tools", side_effect=llm.LLMRateLimitError(46)) as generate, \
             patch("siteintel.agent.service.time.sleep") as sleep:
            response = self.post_chat({"message": "Give me a short answer."})
        self.assertEqual(response.status_code, 503)
        generate.assert_called_once()
        sleep.assert_not_called()

    def test_followups_and_temporary_failures_do_not_duplicate_history(self):
        with patch("siteintel.agent.service.settings.llm_settings", return_value=object()), \
             patch("siteintel.agent.service.time.sleep"), \
             patch("siteintel.agent.service.llm.generate_with_tools", side_effect=[
                 ToolResponse("Progress summary.", []),
                 llm.LLMRateLimitError(0), ToolResponse("No risk was recorded.", []),
                 ToolResponse("No risk recorded.", []),
             ]) as generate:
            first = self.post_chat({"message": "Tell me the progress summary."})
            conversation_id = first.json["conversation"]["id"]
            second = self.post_chat({"message": "What is the daily risk today?", "conversation_id": conversation_id})
            third = self.post_chat({"message": "Give me a short answer.", "conversation_id": conversation_id})
        self.assertEqual([first.status_code, second.status_code, third.status_code], [200, 200, 200])
        history = self.client.get(f"/api/projects/{self.project_id}/agent/conversations/{conversation_id}").json["messages"]
        self.assertEqual(len(history), 6)
        self.assertEqual(generate.call_args_list[-1].args[1][-1]["content"], "Give me a short answer.")

    def test_persistent_rate_limit_does_not_save_or_duplicate_a_turn(self):
        with patch("siteintel.agent.service.settings.llm_settings", return_value=object()), \
             patch("siteintel.agent.service.time.sleep") as sleep, \
             patch("siteintel.agent.service.llm.generate_with_tools", side_effect=llm.LLMRateLimitError(0)) as generate:
            response = self.post_chat({"message": "What is the daily risk today?"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(generate.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        with self.app.app_context():
            self.assertEqual(db.session.scalar(db.select(db.func.count(AgentConversation.id))), 0)

    def test_rag_tool_uses_project_retrieval_and_returns_cited_source_link(self):
        with self.app.app_context():
            document = self.add_document(name="foundation-spec.pdf")
            document_id = document.id
            db.session.commit()

        from siteintel.documents.retrieval import SearchResult, SourceChunk

        search_result = SearchResult(
            question="What concrete grade is specified?",
            indexed_documents=1,
            sufficient=True,
            chunks=[SourceChunk(
                chunk_id=8,
                document_id=document_id,
                document_name="foundation-spec.pdf",
                category="other",
                page_number=3,
                text="The foundation concrete grade is C30.",
                excerpt="The foundation concrete grade is C30.",
                score=1.0,
                coverage=1.0,
            )],
        )
        responses = [
            ToolResponse(None, [ToolCall(
                "search-1",
                "search_project_documents",
                {"question": "What concrete grade is specified?"},
            )]),
            ToolResponse("The specification states C30 [1].", []),
        ]
        with patch(
            "siteintel.documents.retrieval.search_project_documents",
            return_value=search_result,
        ) as search, patch(
            "siteintel.agent.service.settings.llm_settings",
            return_value=object(),
        ), patch(
            "siteintel.agent.service.llm.generate_with_tools",
            side_effect=responses,
        ):
            response = self.post_chat({"message": "Find the concrete grade."})

        self.assertEqual(response.status_code, 200, response.json)
        search.assert_called_once()
        self.assertEqual(search.call_args.args[0], self.project_id)
        source = response.json["message"]["actions"][0]["result"]["sources"][0]
        self.assertEqual(source["number"], 1)
        self.assertIn(f"/documents/{document_id}/file#page=3", source["view_url"])

    def test_daily_report_tool_retrieves_reports_only_for_its_project(self):
        with self.app.app_context():
            document = self.add_document(name="daily-report.pdf")
            db.session.add(DailyConstructionReport(
                project_id=self.project_id,
                reporting_date=date(2026, 11, 20),
                created_by_id=self.user_ids["owner"],
                document_id=document.id,
                fields={"sections": []},
                report_text="DAILY CONSTRUCTION REPORT\nWork completed: footing pour.",
            ))
            db.session.commit()
            result = execute_tool(self.project_id, "get_daily_reports", {
                "start_date": "2026-11-20",
                "end_date": "2026-11-20",
            })

        self.assertEqual(result["total_matching"], 1)
        self.assertEqual(result["reports"][0]["reporting_date"], "2026-11-20")
        self.assertIn("footing pour", result["reports"][0]["report_text"])

    def test_progress_comparison_reports_changed_and_added_fields(self):
        with self.app.app_context():
            earlier = self.add_document(name="daily-early.pdf")
            later = self.add_document(name="daily-later.pdf")
            db.session.add_all([
                DailyConstructionReport(
                    project_id=self.project_id,
                    reporting_date=date(2026, 11, 19),
                    created_by_id=self.user_ids["owner"],
                    document_id=earlier.id,
                    fields={"sections": [{
                        "name": "Work completed",
                        "items": [{"label": "Footings", "value": "2 completed"}],
                    }]},
                    report_text="Earlier report",
                ),
                DailyConstructionReport(
                    project_id=self.project_id,
                    reporting_date=date(2026, 11, 20),
                    created_by_id=self.user_ids["owner"],
                    document_id=later.id,
                    fields={"sections": [{
                        "name": "Work completed",
                        "items": [
                            {"label": "Footings", "value": "4 completed"},
                            {"label": "Columns", "value": "1 started"},
                        ],
                    }]},
                    report_text="Later report",
                ),
            ])
            db.session.commit()
            result = execute_tool(self.project_id, "compare_project_progress", {
                "from_date": "2026-11-19",
                "to_date": "2026-11-20",
            })

        self.assertEqual(result["status"], "compared")
        self.assertEqual(result["changed"][0]["from"], "2 completed")
        self.assertEqual(result["changed"][0]["to"], "4 completed")
        self.assertEqual(result["added"], [{
            "field": "Work completed: Columns",
            "value": "1 started",
        }])

    def test_ml_tool_returns_saved_current_predictions_without_running_models(self):
        with self.app.app_context():
            document = self.add_document(name="prediction-report.pdf")
            record = DocumentPrediction(
                document_id=document.id,
                created_by_id=self.user_ids["owner"],
                model_key="cement_demand",
                input_hash="saved-inputs",
                status="complete",
                inputs={},
                missing={},
                result={"prediction": 12.5, "unit": "tonnes"},
            )
            db.session.add(record)
            db.session.flush()
            db.session.add(PredictionHead(
                document_id=document.id,
                model_key="cement_demand",
                prediction_id=record.id,
            ))
            db.session.commit()

            result = execute_tool(self.project_id, "get_ml_predictions", {
                "model_key": "cement_demand",
            })

        self.assertEqual(len(result["predictions"]), 1)
        self.assertEqual(result["predictions"][0]["result"]["prediction"], 12.5)
        self.assertIn("no model was run", result["note"])

    def test_ml_tool_matches_latest_report_workspace_predictions(self):
        with self.app.app_context():
            earlier = self.add_document(name="older-report.pdf")
            newest = self.add_document(name="newest-report.pdf")
            old_report = DailyConstructionReport(project_id=self.project_id, reporting_date=date(2026, 11, 19),
                                                 version=1, created_by_id=self.user_ids["owner"],
                                                 document_id=earlier.id, fields={}, report_text="Older")
            latest = DailyConstructionReport(project_id=self.project_id, reporting_date=date(2026, 11, 20),
                                              version=2, created_by_id=self.user_ids["owner"],
                                              document_id=newest.id, fields={}, report_text="Latest")
            db.session.add_all([old_report, latest])
            db.session.flush()
            old = DocumentPrediction(
                document_id=earlier.id, created_by_id=self.user_ids["owner"],
                model_key="cement_demand", input_hash="old", status="complete",
                inputs={}, missing={}, result={"predicted_consumption_tonnes": 99},
            )
            db.session.add(old)
            automatic_inputs, automatic_missing = collect_report_inputs(latest, "cement_demand")
            automatic = DocumentPrediction(
                document_id=newest.id, created_by_id=self.user_ids["owner"],
                model_key="cement_demand", input_hash="automatic", status="missing_information",
                inputs=automatic_inputs, missing=automatic_missing, result=None,
            )
            db.session.add(automatic)
            for index, key in enumerate(("cement_demand", "concrete_strength", "delay_risk")):
                db.session.add(DocumentPrediction(
                    document_id=newest.id, created_by_id=self.user_ids["owner"],
                    model_key=key, input_hash=f"workspace-{index}", status="complete",
                    inputs={"cement": {"value": 1, "source": "manual", "workflow": "report_workspace"}},
                    missing={}, result={"value": index + 10},
                ))
            db.session.flush()
            db.session.add(PredictionHead(document_id=earlier.id, model_key="cement_demand", prediction_id=old.id))
            db.session.add(PredictionHead(document_id=newest.id, model_key="cement_demand", prediction_id=automatic.id))
            db.session.commit()
            count_before = db.session.scalar(db.select(db.func.count()).select_from(DocumentPrediction))
            with patch("siteintel.ml.document_predictions.predict_cement_demand", side_effect=AssertionError("model ran")):
                result = execute_tool(self.project_id, "get_ml_predictions", {})
                summary = execute_tool(self.project_id, "generate_project_summary", {})
                filtered = execute_tool(self.project_id, "get_ml_predictions", {"model_key": "cement_demand"})
            self.assertEqual(len(result["predictions"]), 3)
            self.assertTrue(all(item["report_version"] == 2 for item in result["predictions"]))
            self.assertEqual(filtered["predictions"][0]["result"]["value"], 10)
            self.assertEqual(len(summary["current_predictions"]), 3)
            self.assertTrue(all(item["input_sources"] == ["manual"] for item in summary["current_predictions"]))
            self.assertEqual(execute_tool(self.other_project_id, "get_ml_predictions", {})["predictions"], [])
            responses = [
                ToolResponse(None, [ToolCall("predictions-1", "get_ml_predictions", {})]),
                ToolResponse("Latest saved predictions.", []),
            ]
            with patch("siteintel.agent.service.settings.llm_settings", return_value=object()), \
                 patch("siteintel.agent.service.llm.generate_with_tools", side_effect=responses):
                _, actions = run_agent(self.project_id, "What are the current predictions?", [
                    {"role": "assistant", "content": "The older cement prediction was 99."},
                ])
            self.assertEqual({p["id"] for p in actions[0]["result"]["predictions"]},
                             {p["id"] for p in result["predictions"]})
            self.assertEqual(db.session.scalar(db.select(db.func.count()).select_from(DocumentPrediction)), count_before)
        dashboard = self.client.get(f"/api/projects/{self.project_id}/predictions").json["overview_current"]
        self.assertEqual({item["id"] for item in result["predictions"]}, {item["id"] for item in dashboard})

    def test_ml_tool_falls_back_to_safe_automatic_prediction_for_latest_report(self):
        with self.app.app_context():
            document = self.add_document(name="automatic-report.pdf")
            report = DailyConstructionReport(
                project_id=self.project_id, reporting_date=date(2026, 12, 3), version=1,
                created_by_id=self.user_ids["owner"], document_id=document.id, fields={}, report_text="Report",
            )
            db.session.add(report)
            db.session.flush()
            inputs, missing = collect_report_inputs(report, "cement_demand")
            automatic = DocumentPrediction(
                document_id=document.id, created_by_id=self.user_ids["owner"],
                model_key="cement_demand", input_hash="automatic", status="missing_information",
                inputs=inputs, missing=missing, result=None,
            )
            db.session.add(automatic)
            db.session.flush()
            db.session.add(PredictionHead(document_id=document.id, model_key="cement_demand",
                                          prediction_id=automatic.id))
            db.session.commit()
            prediction = execute_tool(self.project_id, "get_ml_predictions", {})["predictions"]
            self.assertEqual(len(prediction), 1)
            self.assertEqual(prediction[0]["id"], automatic.id)
            self.assertEqual(prediction[0]["status"], "missing_information")
            self.assertTrue(prediction[0]["missing"])

    def test_expense_tool_calculates_payments_and_uploaded_bill_status(self):
        with self.app.app_context():
            expense = Expense(
                project_id=self.project_id,
                created_by_id=self.user_ids["owner"],
                expense_date=date(2026, 11, 18),
                category="Materials",
                description="Cement delivery",
                vendor="Supplier",
                amount=Decimal("100.00"),
                currency="USD",
                paid_amount=Decimal("40.00"),
                status="approved",
            )
            db.session.add(expense)
            db.session.flush()
            db.session.add(ExpenseBill(
                project_id=self.project_id,
                uploaded_by_id=self.user_ids["owner"],
                expense_id=expense.id,
                file_name="cement-bill.pdf",
                storage_id="bill-test",
                stored_name="bill.pdf",
                sha256="billhash",
            ))
            db.session.commit()
            result = execute_tool(self.project_id, "get_expense_summary", {
                "start_date": "2026-11-01",
                "end_date": "2026-11-30",
            })
            db.session.add(ExpenseBill(
                project_id=self.project_id,
                uploaded_by_id=self.user_ids["owner"],
                file_name="unmatched-bill.pdf",
                storage_id="bill-test-2",
                stored_name="bill-2.pdf",
                sha256="unlinked-bill",
            ))
            db.session.commit()
            all_bills = execute_tool(self.project_id, "get_expense_summary", {})

        self.assertEqual(result["expense_totals"][0]["amount"], "100.00")
        self.assertEqual(result["expense_totals"][0]["paid_amount"], "40.00")
        self.assertEqual(result["expense_totals"][0]["unpaid_amount"], "60.00")
        self.assertEqual(
            result["uploaded_bill_payment_counts"],
            [{"payment_status": "partial", "count": 1}],
        )
        self.assertEqual(
            {item["payment_status"] for item in all_bills["uploaded_bill_payment_counts"]},
            {"partial", "unlinked"},
        )

    def test_overpaid_expenses_keep_actual_totals_and_never_report_negative_unpaid(self):
        with self.app.app_context():
            db.session.add(Expense(
                project_id=self.project_id,
                created_by_id=self.user_ids["owner"],
                expense_date=date(2026, 11, 24),
                category="Materials",
                description="Overpaid delivery",
                amount=Decimal("100.00"),
                currency="USD",
                paid_amount=Decimal("120.00"),
                status="approved",
            ))
            db.session.commit()
            result = execute_tool(self.project_id, "get_expense_summary", {})

        totals = result["expense_totals"][0]
        self.assertEqual(totals["currency"], "USD")
        self.assertEqual(totals["category"], "Materials")
        self.assertEqual(totals["amount"], "100.00")
        self.assertEqual(totals["paid_amount"], "120.00")
        self.assertEqual(Decimal(totals["unpaid_amount"]), Decimal("0"))
        self.assertEqual(result["recent_expenses"][0]["amount"], "100.00")
        self.assertEqual(result["recent_expenses"][0]["paid_amount"], "120.00")
        self.assertEqual(
            Decimal(result["recent_expenses"][0]["unpaid_amount"]), Decimal("0")
        )

    def test_multi_step_task_executes_multiple_tools_before_answering(self):
        responses = [
            ToolResponse(None, [ToolCall("overview-1", "get_project_overview", {})]),
            ToolResponse(None, [ToolCall(
                "reports-1",
                "get_daily_reports",
                {"limit": 2},
            )]),
            ToolResponse("There are no generated reports for this project.", []),
        ]
        with patch("siteintel.agent.service.settings.llm_settings", return_value=object()), \
             patch("siteintel.agent.service.llm.generate_with_tools", side_effect=responses) as generate:
            with self.app.app_context():
                answer, actions = run_agent(self.project_id, "Summarize recent progress.")

        self.assertIn("no generated reports", answer)
        self.assertEqual([item["name"] for item in actions], [
            "get_project_overview",
            "get_daily_reports",
        ])
        self.assertEqual(generate.call_count, 3)

    def add_progress_reports(self, count, items_per_section=30):
        for day in range(1, count + 1):
            document = self.add_document(name=f"daily-{day}.pdf")
            db.session.add(DailyConstructionReport(
                project_id=self.project_id,
                reporting_date=date(2026, 11, day),
                created_by_id=self.user_ids["owner"],
                document_id=document.id,
                fields={"sections": [{"name": "Work", "items": [
                    {"label": f"Task {index}", "value": f"Day {day} progress {'x' * 400}"}
                    for index in range(items_per_section)
                ]}]},
                report_text=f"Day {day} report. " + "Concrete work completed. " * 200,
            ))
        db.session.commit()

    def test_progress_summary_combines_reports_within_context_limit(self):
        from siteintel.agent.service import MAX_TOOL_RESULT_CHARS, _bounded_tool_result

        with self.app.app_context():
            self.add_progress_reports(12)
            result = execute_tool(self.project_id, "generate_project_summary", {})
        progress = result["progress"]
        self.assertEqual(progress["total_reports"], 12)
        self.assertEqual(progress["first_report_date"], "2026-11-01")
        self.assertEqual(progress["latest_report_date"], "2026-11-12")
        self.assertEqual(len(progress["recent_reports"]), 5)
        self.assertEqual(progress["latest_changes"]["to_date"], "2026-11-12")
        self.assertTrue(progress["latest_changes"]["changed"])
        self.assertEqual(result["project"]["name"], "Agent project")
        self.assertEqual(_bounded_tool_result(result), result)
        self.assertLess(len(json.dumps(result)), MAX_TOOL_RESULT_CHARS)

    def test_oversized_tool_result_is_condensed_not_rejected(self):
        from siteintel.agent.service import MAX_TOOL_RESULT_CHARS, _bounded_tool_result

        huge = {
            "total_matching": 500,
            "reports": [
                {"reporting_date": f"2026-01-{i % 28 + 1:02d}", "report_text": "x" * 5000}
                for i in range(100)
            ],
        }
        bounded = _bounded_tool_result(huge)
        self.assertLessEqual(len(json.dumps(bounded, ensure_ascii=False)), MAX_TOOL_RESULT_CHARS)
        self.assertNotEqual(bounded.get("status"), "result_too_large")
        self.assertEqual(bounded["total_matching"], 500)
        self.assertEqual(bounded["reports"][0]["reporting_date"], "2026-01-01")
        self.assertIn("condensed_notice", bounded)
        self.assertEqual(huge["reports"][0]["report_text"], "x" * 5000)

    def test_normal_tool_result_is_passed_through_unchanged(self):
        from siteintel.agent.service import _bounded_tool_result

        small = {"name": "Project", "reports": [{"reporting_date": "2026-11-01"}]}
        self.assertIs(_bounded_tool_result(small), small)

    def test_progress_question_gets_an_answer_with_oversized_data(self):
        responses = [
            ToolResponse(None, [ToolCall("summary-1", "generate_project_summary", {})]),
            ToolResponse(None, [ToolCall("reports-1", "get_daily_reports", {"limit": 10})]),
            ToolResponse("Progress covers 12 daily reports; some detail was omitted.", []),
        ]
        with self.app.app_context():
            self.add_progress_reports(12)
        with patch("siteintel.agent.service.settings.llm_settings", return_value=object()), \
             patch("siteintel.agent.service.llm.generate_with_tools", side_effect=responses) as generate:
            response = self.post_chat({"message": "Tell me the progress summary"})

        self.assertEqual(response.status_code, 200, response.json)
        self.assertIn("12 daily reports", response.json["message"]["content"])
        statuses = [action["status"] for action in response.json["message"]["actions"]]
        self.assertEqual(statuses, ["completed", "completed"])
        tool_messages = [
            message for message in generate.call_args_list[-1].args[1] if message["role"] == "tool"
        ]
        for message in tool_messages:
            self.assertNotIn("result_too_large", message["content"])
            self.assertLessEqual(len(message["content"]), 30000)

    def test_progress_summary_states_when_no_reports_exist(self):
        with self.app.app_context():
            result = execute_tool(self.project_id, "generate_project_summary", {})
        self.assertEqual(result["progress"]["total_reports"], 0)
        self.assertIsNone(result["progress"]["latest_report_date"])
        self.assertEqual(result["progress"]["recent_reports"], [])

    def test_progress_summary_is_isolated_to_its_project(self):
        with self.app.app_context():
            self.add_progress_reports(2)
            other = self.add_document(name="other.pdf")
            other.project_id = self.other_project_id
            db.session.add(DailyConstructionReport(
                project_id=self.other_project_id, reporting_date=date(2026, 12, 1),
                created_by_id=self.user_ids["stranger"], document_id=other.id,
                fields={"sections": []}, report_text="PRIVATE",
            ))
            db.session.commit()
            result = execute_tool(self.project_id, "generate_project_summary", {})
        self.assertEqual(result["progress"]["total_reports"], 2)
        self.assertNotIn("PRIVATE", json.dumps(result))

    def test_invalid_tool_arguments_are_rejected(self):
        with self.app.app_context():
            with self.assertRaises(ToolArgumentError):
                execute_tool(self.project_id, "get_daily_reports", {"limit": True})
            with self.assertRaises(ToolArgumentError):
                execute_tool(self.project_id, "search_project_documents", {})
            with self.assertRaises(ToolArgumentError):
                execute_tool(self.project_id, "compare_project_progress", {
                    "from_date": "2026-11-22",
                    "to_date": "2026-11-20",
                    "project_id": self.other_project_id,
                })
            for model_key in ([], {}, True, 7):
                with self.subTest(model_key=model_key):
                    with self.assertRaises(ToolArgumentError):
                        execute_tool(self.project_id, "get_ml_predictions", {
                            "model_key": model_key,
                        })

    def test_conversations_are_isolated_by_project_and_user(self):
        with patch(
            "siteintel.agent.service.settings.llm_settings",
            return_value=object(),
        ), patch(
            "siteintel.agent.service.llm.generate_with_tools",
            return_value=ToolResponse("A grounded response.", []),
        ):
            created = self.post_chat({"message": "Project summary"})
        conversation_id = created.json["conversation"]["id"]

        self.login("viewer")
        other_user = self.client.get(
            f"/api/projects/{self.project_id}/agent/conversations/{conversation_id}"
        )
        wrong_project = self.client.get(
            f"/api/projects/{self.other_project_id}/agent/conversations"
        )
        self.assertEqual(other_user.status_code, 404)
        self.assertEqual(wrong_project.status_code, 404)

    def test_unauthenticated_requests_are_rejected(self):
        with self.client.session_transaction() as session:
            session.clear()
        response = self.client.get(f"/api/projects/{self.project_id}/agent/conversations")
        self.assertEqual(response.status_code, 401)

    def test_llm_failure_is_reported_without_creating_a_conversation(self):
        with patch("siteintel.agent.service.settings.llm_settings", return_value=object()), \
             patch(
                 "siteintel.agent.service.llm.generate_with_tools",
                 side_effect=LLMError("provider unavailable"),
             ):
            response = self.post_chat({"message": "Summarize this project."})

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json["error"]["code"], "agent_unavailable")
        with self.app.app_context():
            self.assertEqual(db.session.query(AgentConversation).count(), 0)

    def test_conversation_list_and_detail_database_errors_return_json(self):
        with self.app.app_context(), patch(
            "siteintel.agent.routes.db.session.scalars",
            side_effect=SQLAlchemyError("database unavailable"),
        ):
            list_response = self.client.get(
                f"/api/projects/{self.project_id}/agent/conversations"
            )

        self.assertEqual(list_response.status_code, 500)
        self.assertEqual(list_response.json["error"]["code"], "agent_storage_error")

        with patch(
            "siteintel.agent.routes._owned_conversation",
            side_effect=SQLAlchemyError("database unavailable"),
        ):
            detail_response = self.client.get(
                f"/api/projects/{self.project_id}/agent/conversations/1"
            )

        self.assertEqual(detail_response.status_code, 500)
        self.assertEqual(detail_response.json["error"]["code"], "agent_storage_error")

    def test_sensitive_unregistered_actions_are_not_executable(self):
        with self.app.app_context():
            expense = Expense(
                project_id=self.project_id,
                created_by_id=self.user_ids["owner"],
                expense_date=date(2026, 11, 18),
                category="Materials",
                description="Cement delivery",
                amount=Decimal("100.00"),
                currency="USD",
                paid_amount=Decimal("0.00"),
                status="pending",
            )
            db.session.add(expense)
            db.session.commit()
            with self.assertRaises(ToolArgumentError):
                execute_tool(self.project_id, "delete_expense", {"expense_id": expense.id})
            db.session.refresh(expense)
            self.assertEqual(expense.amount, Decimal("100.00"))


if __name__ == "__main__":
    unittest.main()
