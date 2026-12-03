import logging
import re
from datetime import date
from functools import wraps
from typing import Any, Callable, TypeVar
from uuid import uuid4

from flask import Blueprint, current_app, jsonify, request, url_for
from flask_login import current_user
from sqlalchemy.exc import IntegrityError

from siteintel.extensions import db
from siteintel.ml.document_predictions import (
    FIELDS, MODELS, _parse_observation, _parse_value, complete_prediction, create_prediction,
    collect_report_inputs, latest_report_predictions, latest_workspace_prediction,
    safe_report_prediction, serialize, set_current,
)
from siteintel.ml.models import DocumentPrediction, PredictionHead, ProjectModelObservation
from siteintel.ml.model_registry import MODEL_SPECS, ModelArtifactError
from siteintel.ml.predictors import (
    PredictionInputError,
    predict_cement_demand,
    predict_concrete_strength,
    predict_delay_risk,
)
from siteintel.projects import (
    PROJECT_STATUSES,
    ConstructionRecord,
    Document,
    Expense,
    Project,
    get_accessible_project,
    get_owned_project,
)
from siteintel.reports.models import DailyConstructionReport, ReportReview


ml_bp = Blueprint("ml", __name__, url_prefix="/api")
logger = logging.getLogger(__name__)
F = TypeVar("F", bound=Callable[..., Any])


def _error(code: str, message: str, status: int):
    return jsonify({"success": False, "error": {"code": code, "message": message}}), status


def require_authenticated_api(view: F) -> F:
    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any):
        if not current_user.is_authenticated:
            return _error("authentication_required", "Please log in to continue.", 401)
        return view(*args, **kwargs)

    return wrapped  # type: ignore[return-value]


def _request_values():
    if not request.is_json:
        return None, _error(
            "json_required",
            "Send prediction inputs as a JSON object.",
            415,
        )
    values = request.get_json(silent=True)
    if not isinstance(values, dict):
        return None, _error(
            "invalid_json",
            "Request body must be a valid JSON object.",
            400,
        )
    return values, None


def _predict(predictor: Callable[..., dict[str, Any]], *, threshold: float | None = None):
    values, error = _request_values()
    if error is not None:
        return error

    registry = current_app.extensions["siteintel_model_registry"]
    try:
        if threshold is None:
            prediction = predictor(values, registry=registry)
        else:
            prediction = predictor(
                values,
                threshold=threshold,
                registry=registry,
            )
    except PredictionInputError as error:
        return _error("invalid_input", str(error), 400)
    except (ModelArtifactError, OSError):
        logger.exception("Prediction model artifacts are unavailable")
        return _error(
            "model_unavailable",
            "The prediction model is unavailable. Please try again later.",
            503,
        )
    except Exception:
        logger.exception("Prediction failed")
        return _error(
            "prediction_failed",
            "The model could not produce a prediction for these inputs.",
            500,
        )
    return jsonify({"success": True, "prediction": prediction})


@ml_bp.post("/ml/cement-demand")
@require_authenticated_api
def cement_demand():
    return _predict(predict_cement_demand)


@ml_bp.post("/ml/concrete-strength")
@require_authenticated_api
def concrete_strength():
    return _predict(predict_concrete_strength)


@ml_bp.post("/ml/delay-risk")
@require_authenticated_api
def delay_risk():
    threshold = current_app.config["DELAY_RISK_THRESHOLD"]
    return _predict(predict_delay_risk, threshold=threshold)


PROJECT_TEXT_LIMITS = {"name": 160, "location": 200, "description": 2000}


def _project_fields(values, *, require_name):
    """Validate project values shared by creation and the settings form."""
    allowed = {*PROJECT_TEXT_LIMITS, "status"}
    if not isinstance(values, dict) or not set(values) <= allowed:
        return None, "Provide valid project details."
    cleaned = {}
    for field, limit in PROJECT_TEXT_LIMITS.items():
        if field not in values:
            continue
        value = values[field]
        if value is None and field != "name":
            value = ""
        if not isinstance(value, str):
            return None, "Provide valid project details."
        value = value.strip()
        if field == "name" and not value:
            return None, f"Project name must be 1 to {limit} characters."
        if len(value) > limit:
            return None, f"Project {field} must be at most {limit} characters."
        cleaned[field] = value or None
    if require_name and "name" not in cleaned:
        return None, "Provide a project name."
    if "status" in values:
        if values["status"] not in PROJECT_STATUSES:
            return None, "Choose a valid project status."
        cleaned["status"] = values["status"]
    return cleaned, None


@ml_bp.route("/projects", methods=["GET", "POST"])
@require_authenticated_api
def projects():
    user_id = int(current_user.get_id())
    if request.method == "POST":
        values, error = _request_values()
        if error is not None:
            return error
        cleaned, problem = _project_fields(values, require_name=True)
        if problem:
            return _error("invalid_input", problem, 400)
        project = Project(owner_id=user_id, **cleaned)
        db.session.add(project)
        db.session.commit()
        return jsonify({"id": project.id, "name": project.name, "editable": True,
                        "workspace_url": url_for("dashboard.project_workspace", project_id=project.id)}), 201
    accessible = db.session.scalars(Project.accessible_to(user_id).order_by(Project.name, Project.id)).all()
    editable_ids = set(db.session.scalars(
        Project.accessible_to(user_id, "editor").with_only_columns(Project.id)
    ).all())
    return jsonify({"projects": [
        {"id": project.id, "name": project.name, "editable": project.id in editable_ids}
        for project in accessible
    ]})


def _current_per_model(records):
    """One prediction per model: the newest completed one, otherwise the newest
    incomplete one, so a model never shows a result and a missing-input form."""
    chosen = {}
    for record in records:  # newest first
        best = chosen.get(record.model_key)
        if best is None or (best.status != "complete" and record.status == "complete"):
            chosen[record.model_key] = record
    return [chosen[key] for key in reversed(list(MODELS)) if key in chosen]


def _latest_eligible_report(project_id):
    reports = db.session.scalars(
        db.select(DailyConstructionReport).where(
            DailyConstructionReport.project_id == project_id,
            DailyConstructionReport.is_current.is_(True),
        ).order_by(DailyConstructionReport.id.desc())
    ).all()
    for report in reports:
        sources = db.session.scalars(db.select(Document).where(
            Document.project_id == project_id, Document.category.is_(None),
            Document.reporting_date == report.reporting_date,
        )).all()
        if not sources or {item.id for item in sources} != {item.id for item in report.source_documents} or any(
            document.processing_status not in (None, "completed") for document in sources
        ):
            continue
        recorded_reviews = report.fields.get("source_review_ids") if isinstance(report.fields, dict) else None
        reviews = db.session.scalars(db.select(ReportReview).where(
            ReportReview.document_id.in_([item.id for item in sources])
        ).order_by(ReportReview.id)).all()
        latest = {review.document_id: review.id for review in reviews}
        if recorded_reviews is None:
            if latest:
                continue
        else:
            if recorded_reviews != {str(source.id): latest.get(source.id) for source in sources}:
                continue
        return report
    return None


@ml_bp.post("/projects/<int:project_id>/predictions/observations")
@require_authenticated_api
def save_model_observations(project_id):
    user_id = int(current_user.get_id())
    if get_accessible_project(user_id, project_id, "editor") is None:
        return _error("project_not_found", "Project not found or not editable.", 404)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or payload.get("confirmed") is not True:
        return _error("invalid_observation", "Confirm the source and applicability before saving.", 400)
    kind = payload.get("kind")
    permitted = {
        "daily": set(FIELDS) - {"cement", "slag", "water"},
        "specification": {"cement", "slag", "water"},
        "consumption": {"cement_consumption"},
    }
    values = payload.get("values")
    evidence = payload.get("evidence")
    if not isinstance(kind, str) or kind not in permitted or not isinstance(values, dict) or not values or set(values) - permitted[kind]:
        return _error("invalid_observation", "Provide valid observations for the selected type.", 400)
    if not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 500:
        return _error("invalid_observation", "Describe the source in 500 characters or fewer.", 400)
    try:
        source_date = date.fromisoformat(payload.get("source_date", ""))
    except (TypeError, ValueError):
        return _error("invalid_observation", "Provide a valid source date.", 400)
    if source_date.isoformat() != payload.get("source_date"):
        return _error("invalid_observation", "Provide a valid source date.", 400)
    if isinstance(payload.get("report_id"), bool) or not isinstance(payload.get("report_id"), int):
        return _error("invalid_observation", "Provide a valid report identifier.", 400)
    db.session.execute(db.select(Project.id).where(Project.id == project_id).with_for_update()).scalar_one()
    report = _latest_eligible_report(project_id)
    if report is None or payload.get("report_id") != report.id:
        db.session.rollback()
        return _error("report_changed", "The current report changed. Refresh and try again.", 409)
    if ((kind == "daily" and source_date != report.reporting_date)
            or (kind == "specification" and source_date > report.reporting_date)
            or (kind == "consumption" and source_date >= report.reporting_date)):
        db.session.rollback()
        return _error("invalid_source_date", "Daily inputs must match the report date; specifications cannot be from the future and consumption must precede the report.", 400)
    parsed = {}
    try:
        for feature, raw in values.items():
            if not isinstance(raw, str) or not raw.strip() or len(raw) > 160:
                raise PredictionInputError("Each value must include a valid measurement or choice.")
            actual_feature = "site_rolling_mean_30" if kind == "consumption" else feature
            batch = re.fullmatch(
                r"\s*(\d+(?:\.\d+)?)\s*kg\s*/\s*(\d+(?:\.\d+)?)\s*m(?:3|³|\^3)\s*",
                raw, re.I,
            ) if kind == "specification" else None
            liquid_batch = re.fullmatch(
                r"\s*(\d+(?:\.\d+)?)\s*(?:l|lit(?:er|re)s?)\s+at\s+"
                r"(\d+(?:\.\d+)?)\s*kg/l\s*/\s*(\d+(?:\.\d+)?)\s*m(?:3|³|\^3)\s*",
                raw, re.I,
            ) if kind == "specification" and feature == "water" else None
            if liquid_batch:
                density, volume = float(liquid_batch.group(2)), float(liquid_batch.group(3))
                if density <= 0 or volume <= 0:
                    raise PredictionInputError("Water density and batch volume must be greater than zero.")
                value = _parse_observation(feature, {
                    "label": feature,
                    "value": f"{float(liquid_batch.group(1)) * density / volume} kg/m3",
                })
            elif batch:
                volume = float(batch.group(2))
                if volume <= 0:
                    raise PredictionInputError("Batch volume must be greater than zero.")
                value = _parse_observation(feature, {
                    "label": feature, "value": f"{float(batch.group(1)) / volume} kg/m3",
                })
            else:
                if not FIELDS[actual_feature][3] and not re.search(r"[A-Za-z°³]", raw):
                    raise PredictionInputError(f"{FIELDS[actual_feature][0]} requires an explicit unit.")
                value = _parse_observation(actual_feature, {"label": actual_feature, "value": raw})
            parsed[feature] = (value, raw.strip())
    except (PredictionInputError, ValueError, OverflowError) as error:
        db.session.rollback()
        return _error("invalid_observation", str(error), 400)
    for feature, (value, raw) in parsed.items():
        db.session.add(ProjectModelObservation(
            project_id=project_id, reviewed_by_id=user_id, kind=kind, feature=feature,
            value=value, source_date=source_date,
            applies_on=source_date if kind == "consumption" else report.reporting_date,
            evidence=evidence.strip(), original_value=raw,
        ))
    db.session.commit()
    return jsonify({"success": True, "report_id": report.id, "saved": len(parsed)}), 201


@ml_bp.get("/projects/<int:project_id>/predictions")
@ml_bp.get("/projects/<int:project_id>/reports/<int:report_id>/predictions")
@require_authenticated_api
def project_predictions(project_id, report_id=None):
    user_id = int(current_user.get_id())
    if get_accessible_project(user_id, project_id) is None:
        return _error("project_not_found", "Project not found.", 404)
    records = db.session.scalars(
        db.select(DocumentPrediction).join(PredictionHead, PredictionHead.prediction_id == DocumentPrediction.id).join(Document, Document.id == DocumentPrediction.document_id).where(
            Document.project_id == project_id,
            db.exists().where(ReportReview.document_id == Document.id),
        ).order_by(DocumentPrediction.id.desc())
    ).all()
    history = db.session.scalars(
        db.select(DocumentPrediction).join(Document).where(
            Document.project_id == project_id
        ).order_by(DocumentPrediction.id.desc())
    ).all()
    report = (_latest_eligible_report(project_id) if report_id is None else db.session.scalar(
        db.select(DailyConstructionReport).where(
            DailyConstructionReport.project_id == project_id, DailyConstructionReport.id == report_id,
        )
    ))
    if report_id is not None and report is None:
        return _error("report_not_found", "Report not found.", 404)
    if report_id is not None:
        history = [item for item in history if item.document_id == report.document_id]
    if report is not None:
        generated = db.session.scalars(
            db.select(DocumentPrediction).join(PredictionHead, PredictionHead.prediction_id == DocumentPrediction.id)
            .where(DocumentPrediction.document_id == report.document_id)
            .order_by(DocumentPrediction.id.desc())
        ).all()
        generated = [item for item in generated if safe_report_prediction(item, report)]
        current = _current_per_model(generated)
    else:
        has_report = db.session.scalar(db.select(db.exists().where(
            DailyConstructionReport.project_id == project_id,
            DailyConstructionReport.is_current.is_(True),
        )))
        current = [] if has_report else _current_per_model(records)
    current_data = [serialize(record) for record in current]
    input_status = []
    if report:
        for model_key, (model_name, unit, _) in MODELS.items():
            available, missing = collect_report_inputs(report, model_key)
            for value in available.values():
                ids = value.get("document_ids", [])
                if ids:
                    value["source_names"] = db.session.scalars(db.select(Document.file_name).where(
                        Document.project_id == project_id, Document.id.in_(ids)
                    ).order_by(Document.id)).all()
            input_status.append({
                "model_key": model_key, "model_name": model_name, "unit": unit,
                "inputs": {name: {**value, "label": FIELDS[name][0], "unit": FIELDS[name][1]}
                           for name, value in available.items()},
                "missing": [{"name": name, "label": FIELDS[name][0], "unit": FIELDS[name][1],
                             "reason": reason} for name, reason in missing.items()],
                "status": "missing_information" if missing else "ready",
                "result": None, "document_name": report.generated_document.file_name,
                "reporting_date": report.reporting_date.isoformat(), "report_id": report.id,
                "report_version": report.version,
                "checked_sources": [{"id": source.id, "name": source.file_name}
                                    for source in report.source_documents],
            })
        for item in current_data:
            item["reporting_date"] = report.reporting_date.isoformat()
            item["report_id"] = report.id
            item["report_version"] = report.version
            item["checked_sources"] = [{"id": source.id, "name": source.file_name}
                                       for source in report.source_documents]
            expected, _ = collect_report_inputs(report, item["model_key"])
            for feature, input_item in item["inputs"].items():
                if "trust" not in input_item:
                    input_item["trust"] = expected[feature]["trust"]
                ids = expected[feature].get("document_ids", [])
                input_item["source_names"] = db.session.scalars(db.select(Document.file_name).where(
                    Document.project_id == project_id, Document.id.in_(ids)
                ).order_by(Document.id)).all() if ids else []
            item["source_trust"] = (
                "unverified" if any(entry.get("trust") != "verified"
                                    for entry in item["inputs"].values()) else "verified"
            )
    overview = None
    if report_id is None:
        latest_report, selected_predictions = latest_report_predictions(project_id)
        if latest_report:
            overview = []
            for record in selected_predictions:
                item = serialize(record)
                item.update(report_id=latest_report.id, report_version=latest_report.version,
                            reporting_date=latest_report.reporting_date.isoformat())
                overview.append(item)
    return jsonify({
        "predictions": [serialize(record) for record in records],
        "current": current_data,
        "overview_current": overview,
        "history": [serialize(record) for record in history],
        "editable": get_accessible_project(user_id, project_id, "editor") is not None,
        "input_status": input_status,
    })


@ml_bp.route("/projects/<int:project_id>/reports/<int:report_id>/prediction-workspace/<model_key>",
             methods=["GET", "POST"])
@require_authenticated_api
def report_prediction_workspace(project_id, report_id, model_key):
    user_id = int(current_user.get_id())
    permission = "editor" if request.method == "POST" else "viewer"
    if get_accessible_project(user_id, project_id, permission) is None:
        return _error("project_not_found", "Project not found or not editable.", 404)
    report = db.session.scalar(db.select(DailyConstructionReport).where(
        DailyConstructionReport.project_id == project_id, DailyConstructionReport.id == report_id,
    ))
    if report is None:
        return _error("report_not_found", "Report not found.", 404)
    if model_key not in MODELS:
        return _error("invalid_model", "Unknown prediction model.", 404)

    available, _ = collect_report_inputs(report, model_key)
    verified = {name: item for name, item in available.items() if item.get("trust") == "verified"}
    features = MODEL_SPECS[model_key]["expected_features"]
    if request.method == "GET":
        latest = latest_workspace_prediction(report, model_key)
        head = db.session.get(PredictionHead, (report.document_id, model_key))
        automatic = head.prediction if head and safe_report_prediction(head.prediction, report) else None
        return jsonify({
            "inputs": {name: {**item, "label": FIELDS[name][0], "unit": FIELDS[name][1]}
                       for name, item in verified.items()},
            "prediction": serialize(latest) if latest else None,
            "automatic_prediction": serialize(automatic) if automatic and automatic.status == "complete" else None,
            "editable": get_accessible_project(user_id, project_id, "editor") is not None,
        })

    payload, error = _request_values()
    if error is not None:
        return error
    if set(payload) - set(features):
        return _error("invalid_input", "Unexpected prediction input.", 400)
    missing = [FIELDS[feature][0] for feature in features if feature not in payload or payload[feature] is None or payload[feature] == ""]
    if missing:
        return _error("missing_input", f"Missing required information: {', '.join(missing)}.", 400)
    try:
        parsed = {feature: _parse_value(feature, payload[feature]) for feature in features}
    except PredictionInputError as exc:
        return _error("invalid_input", str(exc), 400)
    inputs = {}
    run_id = uuid4().hex
    for feature in features:
        existing = verified.get(feature)
        item = dict(existing) if existing and existing["value"] == parsed[feature] else {
            "value": parsed[feature], "source": "manual", "trust": "user_entered",
        }
        inputs[feature] = {**item, "workflow": "report_workspace", "workspace_run_id": run_id}
    try:
        record = create_prediction(report.generated_document, user_id, model_key, inputs, {})
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        logger.exception("Concurrent report workspace prediction")
        return _error("prediction_conflict", "Predictions changed. Try again.", 409)
    if record.status != "complete":
        return _error("model_unavailable", "The model could not produce a prediction. Try again later.", 503)
    return jsonify({"prediction": serialize(record)})


@ml_bp.post("/projects/<int:project_id>/predictions/generate")
@ml_bp.post("/projects/<int:project_id>/reports/<int:report_id>/predictions/generate")
@require_authenticated_api
def generate_project_predictions(project_id, report_id=None):
    user_id = int(current_user.get_id())
    if get_accessible_project(user_id, project_id, "editor") is None:
        return _error("project_not_found", "Project not found or not editable.", 404)
    try:
        db.session.execute(db.select(Project.id).where(Project.id == project_id).with_for_update()).scalar_one()
        report = (_latest_eligible_report(project_id) if report_id is None else db.session.scalar(
            db.select(DailyConstructionReport).where(
                DailyConstructionReport.project_id == project_id, DailyConstructionReport.id == report_id,
            )
        ))
        if report is None:
            db.session.rollback()
            if report_id is not None:
                return _error("report_not_found", "Report not found.", 404)
            return _error("no_eligible_report", "No current report matches its processed documents and latest reviews. Retry processing or generate a new report.", 409)
        db.session.execute(db.select(Document.id).where(Document.id == report.document_id).with_for_update()).scalar_one()
        for model_key in MODELS:
            inputs, missing = collect_report_inputs(report, model_key)
            record = create_prediction(report.generated_document, user_id, model_key, inputs, missing)
            set_current(record)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        logger.exception("Concurrent prediction generation")
        return _error("prediction_conflict", "Predictions changed. Refresh and try again.", 409)
    return jsonify({"reporting_date": report.reporting_date.isoformat(), "report_id": report.id})


def _generated_prediction_is_eligible(record):
    generated = db.session.scalar(db.select(DailyConstructionReport).where(
        DailyConstructionReport.document_id == record.document_id
    ))
    if generated is None:
        return True
    report = _latest_eligible_report(record.document.project_id)
    return report is not None and report.id == generated.id and safe_report_prediction(record, report)


@ml_bp.patch("/projects/<int:project_id>")
@require_authenticated_api
def update_project(project_id):
    user_id = int(current_user.get_id())
    project = get_owned_project(user_id, project_id)
    if project is None:
        if get_accessible_project(user_id, project_id) is None:
            return _error("project_not_found", "Project not found.", 404)
        return _error("forbidden", "Only the project owner can change project settings.", 403)
    values, error = _request_values()
    if error is not None:
        return error
    cleaned, problem = _project_fields(values, require_name=False)
    if problem or not cleaned:
        return _error("invalid_input", problem or "Provide the details to update.", 400)
    for field, value in cleaned.items():
        setattr(project, field, value)
    if "status" in cleaned:
        project.completed_at = db.func.now() if cleaned["status"] == "completed" else None
    db.session.commit()
    return jsonify({"id": project.id, "name": project.name, "location": project.location,
                    "description": project.description, "status": project.status})


@ml_bp.get("/projects/<int:project_id>")
@require_authenticated_api
def project_details(project_id):
    user_id = int(current_user.get_id())
    project = get_accessible_project(user_id, project_id)
    if project is None:
        return _error("project_not_found", "Project not found.", 404)
    documents = db.session.scalars(
        db.select(Document).where(Document.project_id == project_id, Document.reports_only()).order_by(Document.id.desc())
    ).all()
    reviewed = set(db.session.scalars(
        db.select(ReportReview.document_id).join(Document)
        .where(Document.project_id == project_id)
    ).all())
    records = db.session.scalars(
        db.select(ConstructionRecord).where(ConstructionRecord.project_id == project_id)
        .order_by(ConstructionRecord.work_date.desc(), ConstructionRecord.id.desc())
    ).all()
    expenses = db.session.scalars(
        db.select(Expense).where(Expense.project_id == project_id)
        .order_by(Expense.expense_date.desc(), Expense.id.desc())
    ).all()
    reviews = db.session.scalars(
        db.select(ReportReview).join(Document).where(Document.project_id == project_id)
        .order_by(ReportReview.id.desc())
    ).all()
    predictions = db.session.scalars(
        db.select(DocumentPrediction).join(Document).where(Document.project_id == project_id)
        .order_by(DocumentPrediction.id.desc())
    ).all()
    first_review = {}
    later_reviews = []
    for item in sorted(reviews, key=lambda review: review.id):
        (later_reviews if item.document_id in first_review else []).append(item)
        first_review.setdefault(item.document_id, item)
    project_documents = db.session.scalars(
        db.select(Document).where(Document.project_id == project_id)
    ).all()
    names = {document.id: document.file_name for document in project_documents}
    generated = {}
    for item in sorted(predictions, key=lambda prediction: prediction.id):
        if item.status == "complete":
            entry = generated.setdefault(item.document_id, {"time": item.created_at, "models": set()})
            entry["models"].add(item.model_key)
    events = [
        {"time": project.created_at, "type": "project_created", "report": None, "description": "Project created"},
        *[{"time": item.created_at, "type": "report_uploaded", "report": item.file_name,
           "description": "Report uploaded"} for item in documents],
        *[{"time": item.created_at, "type": "report_confirmed", "report": names[item.document_id],
           "description": "Report confirmed"} for item in first_review.values()],
        *[{"time": item.created_at, "type": "report_updated", "report": names[item.document_id],
           "description": "Report updated"} for item in later_reviews],
        *[{"time": entry["time"], "type": "predictions_generated", "report": names[document_id],
           "description": f"{len(entry['models'])} ML prediction{'s' if len(entry['models']) != 1 else ''} generated"}
          for document_id, entry in generated.items()],
        *[{"time": item.created_at, "type": "construction_record", "report": None,
           "description": f"Construction record: {item.title}"} for item in records],
        *[{"time": item.created_at, "type": "expense", "report": None,
           "description": f"Expense: {item.description}"} for item in expenses],
    ]
    # Several uploads of the same file on one day are indistinguishable to the user.
    history, seen = [], set()
    for event in sorted(events, key=lambda event: event["time"]):
        key = (event["type"], event["report"], event["description"], event["time"].date())
        if key not in seen:
            seen.add(key)
            history.append({**event, "time": event["time"].isoformat()})
    return jsonify({
        "id": project.id, "name": project.name, "description": project.description,
        "location": project.location, "status": project.status, "created_at": project.created_at.isoformat(),
        "editable": get_accessible_project(user_id, project_id, "editor") is not None,
        "documents": [{
            "id": document.id, "name": document.file_name,
            "created_at": document.created_at.isoformat(), "reviewed": document.id in reviewed,
            "reporting_date": document.reporting_date.isoformat() if document.reporting_date else None,
            "processing_status": document.processing_status,
            "sha256": document.sha256,
        } for document in documents],
        "records": [{
            "title": record.title, "date": record.work_date.isoformat(),
            "description": record.description, "type": record.record_type,
        } for record in records],
        "expenses": [{
            "description": expense.description, "date": expense.expense_date.isoformat(),
            "amount": str(expense.amount), "currency": expense.currency, "status": expense.status,
        } for expense in expenses],
        "history": history,
    })


@ml_bp.post("/predictions/<int:prediction_id>/complete")
@require_authenticated_api
def complete_document_prediction(prediction_id):
    record = db.session.get(DocumentPrediction, prediction_id)
    user_id = int(current_user.get_id())
    if record is None or get_accessible_project(user_id, record.document.project_id, "editor") is None:
        return _error("prediction_not_found", "Prediction not found or not editable.", 404)
    if not _generated_prediction_is_eligible(record):
        return _error("ineligible_prediction", "Run predictions again using the latest eligible report.", 409)
    if record.status != "missing_information":
        return _error("invalid_status", "This prediction does not need additional information.", 400)
    values, error = _request_values()
    if error is not None:
        return error
    try:
        db.session.execute(db.select(Document.id).where(Document.id == record.document_id).with_for_update()).scalar_one()
        head = db.session.get(PredictionHead, (record.document_id, record.model_key))
        if head is None or head.prediction_id != record.id:
            return _error("prediction_conflict", "This prediction has changed. Refresh and try again.", 409)
        updated = complete_prediction(record, user_id, values)
        set_current(updated)
        result = serialize(updated)
        db.session.commit()
    except PredictionInputError as exc:
        return _error("invalid_input", str(exc), 400)
    except IntegrityError:
        db.session.rollback()
        logger.exception("Concurrent prediction update")
        return _error("prediction_conflict", "This prediction was updated. Refresh and try again.", 409)
    return jsonify({"prediction": result})


@ml_bp.post("/predictions/<int:prediction_id>/rerun")
@require_authenticated_api
def rerun_document_prediction(prediction_id):
    record = db.session.get(DocumentPrediction, prediction_id)
    user_id = int(current_user.get_id())
    if record is None or get_accessible_project(user_id, record.document.project_id, "editor") is None:
        return _error("prediction_not_found", "Prediction not found or not editable.", 404)
    if not _generated_prediction_is_eligible(record):
        return _error("ineligible_prediction", "Run predictions again using the latest eligible report.", 409)
    if record.missing:
        return _error("invalid_status", "Complete the missing information first.", 400)
    db.session.execute(db.select(Document.id).where(Document.id == record.document_id).with_for_update()).scalar_one()
    head = db.session.get(PredictionHead, (record.document_id, record.model_key))
    if head is None or head.prediction_id != record.id:
        return _error("prediction_conflict", "This prediction has changed. Refresh and try again.", 409)
    updated = create_prediction(
        record.document, user_id, record.model_key, record.inputs, {}
    )
    set_current(updated)
    result = serialize(updated)
    db.session.commit()
    return jsonify({"prediction": result}), 201
