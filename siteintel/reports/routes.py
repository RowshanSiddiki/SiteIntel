import json
import hashlib
import logging
import re
from datetime import date
from functools import wraps
from pathlib import Path
from typing import Any, Callable, TypeVar

import pytesseract
from flask import current_app, jsonify, request, send_file
from flask_login import current_user
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from PIL import Image
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename
from sqlalchemy.exc import SQLAlchemyError

from siteintel.auth.models import User
from siteintel.documents import storage as knowledge_storage
from siteintel.documents.processing import process_document
from siteintel.extensions import db
from siteintel.ml.document_predictions import (
    _feature, _report_items, _source_dates, generate_for_document, generate_for_review,
)
from siteintel.ml.models import DocumentPrediction
from siteintel.projects import Document, get_accessible_project
from siteintel.reports import reports_bp
from siteintel.reports import builder as report_builder
from siteintel.reports import automation
from siteintel.reports.extraction import extract_report_fields
from siteintel.reports.models import DailyConstructionReport, ReportReview
from siteintel.reports.ocr import PDFProcessingError
from siteintel.reports.handwriting_ocr import (
    HandwritingOcrError,
    add_unstructured_notes,
    OcrResult,
    confidence_by_field,
    extract_with_azure,
    handwriting_ocr_configured,
    low_confidence_fields,
)
from siteintel.reports.ocr import extract_ocr, extract_pdf_ocr
from siteintel.reports.storage import (
    InvalidReportImage,
    load_report_record,
    save_report_image,
    save_report_pdf,
    save_report_record,
    report_file_path,
    REPORT_ID_PATTERN,
)

logger = logging.getLogger(__name__)
F = TypeVar("F", bound=Callable[..., Any])


def _extract_uploaded_document(path: Path, *, is_pdf: bool) -> OcrResult:
    if handwriting_ocr_configured():
        return extract_with_azure(path)
    if is_pdf:
        text = extract_pdf_ocr(path)
    else:
        text = extract_ocr(path)[0]
    return OcrResult(
        text=text,
        provider="local_tesseract",
        lines=[],
    )


def _error(code: str, message: str, status: int):
    return jsonify({"error": {"code": code, "message": message}}), status


def require_authenticated_api(view: F) -> F:
    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any):
        if not current_user.is_authenticated:
            return _error("authentication_required", "Please log in to continue.", 401)
        return view(*args, **kwargs)

    return wrapped  # type: ignore[return-value]


def _report_response(report: dict[str, Any]):
    response = {
            "report_id": report["report_id"],
            "extracted_text": report["extracted_text"],
            "extracted_information": {"report": report["fields"]},
            "ocr": report.get("ocr", {}),
            "document_type": report.get("document_type", "unknown"),
        }
    if "project_id" in report:
        response.update(project_id=report["project_id"], document_id=report["document_id"])
    return jsonify(response)


def _failed_upload(project, upload, report_id, path, reporting_date, upload_hash, code, message, status):
    """Keep the original reachable even when OCR fails."""
    user_id = int(current_user.get_id())
    try:
        save_report_record(str(user_id), report_id, {
            "report_id": report_id, "user_id": str(user_id), "image_filename": path.name,
            "extracted_text": "", "fields": {}, "ocr": {},
        })
        document_id = None
        if project is not None:
            document = Document(
                project_id=project.id, uploaded_by_id=user_id,
                file_name=(secure_filename(upload.filename or "") or "report")[:255],
                storage_key=f"{user_id}/{report_id}.json",
                content_type="application/pdf" if path.suffix == ".pdf" else
                    ("image/jpeg" if path.suffix == ".jpg" else "image/png"),
                byte_size=path.stat().st_size, sha256=upload_hash,
                reporting_date=reporting_date, processing_status="failed",
                processing_error=message,
            )
            db.session.add(document)
            db.session.commit()
            document_id = document.id
        return jsonify({"error": {"code": code, "message": message},
                        "document_id": document_id, "report_id": report_id}), status
    except (OSError, SQLAlchemyError):
        db.session.rollback()
        logger.exception("Could not save failed extraction metadata")
        return _error("storage_error", "The original was stored but its metadata could not be saved.", 500)


@reports_bp.post("/extract")
@require_authenticated_api
def extract_report():
    upload = request.files.get("image")
    if upload is None:
        return _error("image_required", "Choose a report image to upload.", 400)

    project = None
    request_id = request.headers.get("Idempotency-Key")
    if request_id and not REPORT_ID_PATTERN.fullmatch(request_id):
        return _error("invalid_request_id", "Invalid upload identifier.", 400)
    project_id = request.form.get("project_id", "").strip()
    reporting_date = None
    requested_date = request.form.get("reporting_date", "").strip()
    if requested_date:
        try:
            reporting_date = date.fromisoformat(requested_date)
        except ValueError:
            return _error("invalid_reporting_date", "Choose a valid reporting date.", 400)
        if reporting_date.isoformat() != requested_date:
            return _error("invalid_reporting_date", "Choose a valid reporting date.", 400)
    if project_id:
        if (
            not project_id.isascii() or not project_id.isdecimal()
            or len(project_id) > 10 or int(project_id) > 2147483647
        ):
            return _error("invalid_project", "Select a valid project.", 400)
        project = get_accessible_project(int(current_user.get_id()), int(project_id), "editor")
        if project is None:
            return _error("project_not_found", "Project not found or not editable.", 404)
    if request_id and project is not None:
        db.session.execute(db.select(User.id).where(User.id == current_user.id).with_for_update()).scalar_one()
        digest = hashlib.sha256()
        for chunk in iter(lambda: upload.stream.read(65536), b""):
            digest.update(chunk)
        upload.stream.seek(0)
        upload_hash = digest.hexdigest()
        existing = db.session.scalar(db.select(Document).where(
            Document.storage_key == f"{current_user.get_id()}/{request_id}.json",
        ))
        if existing:
            if existing.project_id != project.id or existing.sha256 != upload_hash:
                return _error("upload_conflict", "This upload identifier was already used for a different file.", 409)
            if existing.processing_status == "failed":
                return _error("processing_failed", "The original was saved; retry processing.", 409)
            try:
                saved = _document_report(existing)
            except (OSError, UnicodeError, json.JSONDecodeError):
                logger.exception("Could not read an existing uploaded report")
                return _error("storage_error", "Report information could not be read.", 500)
            if saved is None:
                return _error("storage_error", "Report information could not be read.", 500)
            saved.update(project_id=project.id, document_id=existing.id)
            return _report_response(saved), 200
    else:
        upload_hash = None

    is_pdf = Path(upload.filename or "").suffix.lower() == ".pdf"
    try:
        save = save_report_pdf if is_pdf else save_report_image
        report_id, image_path = save(upload, str(current_user.get_id()), request_id if project is not None else None)
    except InvalidReportImage as error:
        return _error("invalid_image", str(error), 400)
    except OSError:
        logger.exception("Could not securely store an uploaded report image")
        return _error("storage_error", "The report image could not be stored.", 500)

    try:
        ocr_result = _extract_uploaded_document(image_path, is_pdf=is_pdf)
    except PDFProcessingError:
        logger.exception("PDF processing failed")
        return _failed_upload(project, upload, report_id, image_path, reporting_date, upload_hash,
                              "invalid_pdf", "The PDF could not be processed; use an unencrypted PDF of at most 20 pages.", 422)
    except HandwritingOcrError:
        logger.exception("Configured handwriting OCR could not process an uploaded report")
        return _failed_upload(project, upload, report_id, image_path, reporting_date, upload_hash,
            "handwriting_ocr_unavailable",
            "Handwriting recognition could not process this document. Try again or review the source manually.",
            503,
        )
    except (pytesseract.TesseractNotFoundError, pytesseract.TesseractError):
        logger.exception("Tesseract OCR failed for an uploaded report")
        return _failed_upload(project, upload, report_id, image_path, reporting_date, upload_hash,
            "ocr_unavailable",
            "Local OCR could not process this image. Check the Tesseract installation and try again.",
            503,
        )
    except (OSError, Image.DecompressionBombError):
        logger.exception("Image processing failed for an uploaded report")
        return _failed_upload(project, upload, report_id, image_path, reporting_date, upload_hash,
            "image_processing_failed",
            "The image could not be processed. Upload a clear JPG or PNG image.",
            422,
        )

    extracted_text = ocr_result.text
    fields = extract_report_fields(extracted_text)
    field_confidences = confidence_by_field(fields, ocr_result.lines)
    field_confidences.update(add_unstructured_notes(fields, extracted_text, ocr_result.lines))
    report = {
        "report_id": report_id,
        "user_id": str(current_user.get_id()),
        "image_filename": image_path.name,
        "extracted_text": extracted_text,
        "fields": fields,
        "ocr": {
            "provider": ocr_result.provider,
            "handwriting_detected": ocr_result.handwriting_detected,
            "field_confidence": field_confidences,
            "low_confidence_fields": low_confidence_fields(field_confidences),
        },
    }
    try:
        save_report_record(str(current_user.get_id()), report_id, report)
    except OSError:
        logger.exception("Could not store extracted report information")
        image_path.unlink(missing_ok=True)
        return _error("storage_error", "Extracted report data could not be stored.", 500)
    if project is not None:
        try:
            document = Document(
                project_id=project.id,
                uploaded_by_id=int(current_user.get_id()),
                file_name=(secure_filename(upload.filename or "") or "report")[:255],
                storage_key=f"{current_user.get_id()}/{report_id}.json",
                content_type="application/pdf" if is_pdf else
                    ("image/jpeg" if image_path.suffix == ".jpg" else "image/png"),
                byte_size=image_path.stat().st_size,
                sha256=upload_hash,
                reporting_date=reporting_date,
            )
            db.session.add(document)
            db.session.flush()
            db.session.commit()
        except (SQLAlchemyError, OSError):
            db.session.rollback()
            logger.exception("Could not save project report and predictions")
            image_path.unlink(missing_ok=True)
            image_path.with_suffix(".json").unlink(missing_ok=True)
            return _error("storage_error", "The project report could not be saved.", 500)
        report["project_id"] = project.id
        report["document_id"] = document.id
    return _report_response(report), 201


@reports_bp.get("/<report_id>")
@require_authenticated_api
def get_report(report_id: str):
    try:
        report = load_report_record(str(current_user.get_id()), report_id)
    except (OSError, UnicodeError, json.JSONDecodeError):
        logger.exception("Could not read an extracted report")
        return _error("storage_error", "Extracted report data could not be read.", 500)
    if report is None:
        return _error("report_not_found", "Report not found.", 404)
    return _report_response(report)


def _project_document(document_id, permission="viewer"):
    document = db.session.get(Document, document_id)
    if document is None or document.category is not None or get_accessible_project(
        int(current_user.get_id()), document.project_id, permission
    ) is None:
        return None
    return document


def _document_report(document):
    owner, separator, filename = document.storage_key.partition("/")
    if (
        not separator or owner != str(document.uploaded_by_id)
        or not filename.endswith(".json") or "/" in filename
    ):
        return None
    report = load_report_record(owner, filename[:-5])
    if report is not None:
        # Reports stored before model-feature scanning lack those fields; the
        # extraction is deterministic, so recompute from the saved OCR text.
        report["fields"] = {**report["fields"], **extract_report_fields(report["extracted_text"])}
    return report


@reports_bp.get("/documents/<int:document_id>")
@require_authenticated_api
def project_report(document_id):
    document = _project_document(document_id)
    if document is None:
        return _error("report_not_found", "Report not found.", 404)
    try:
        report = _document_report(document)
    except (OSError, UnicodeError, json.JSONDecodeError):
        logger.exception("Could not read project report")
        return _error("storage_error", "Report information could not be read.", 500)
    if report is None:
        return _error("report_not_found", "Report information not found.", 404)
    review = db.session.scalar(
        db.select(ReportReview).where(ReportReview.document_id == document.id)
        .order_by(ReportReview.id.desc()).limit(1)
    )
    return jsonify({
        "document_id": document.id,
        "file_name": document.file_name,
        "content_type": document.content_type,
        "extracted_text": report["extracted_text"],
        "fields": {**report["fields"], **review.fields} if review else report["fields"],
        "ocr": report.get("ocr", {}),
        "reviewed": review is not None,
        "review_id": review.id if review else None,
        "editable": _project_document(document_id, "editor") is not None,
    })


@reports_bp.get("/documents/<int:document_id>/file")
@require_authenticated_api
def project_report_file(document_id):
    document = _project_document(document_id)
    if document is None:
        return _error("report_not_found", "Report not found.", 404)
    try:
        report = _document_report(document)
        path = report_file_path(
            str(document.uploaded_by_id), report["report_id"], report["image_filename"]
        ) if report else None
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError):
        logger.exception("Could not read project report file")
        return _error("storage_error", "Report file could not be read.", 500)
    if path is None:
        return _error("report_not_found", "Report file not found.", 404)
    response = send_file(path, mimetype=document.content_type, conditional=True)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, no-store"
    return response


@reports_bp.post("/documents/<int:document_id>/confirm")
@require_authenticated_api
def confirm_project_report(document_id):
    document = _project_document(document_id, "editor")
    if document is None:
        return _error("report_not_found", "Report not found or not editable.", 404)
    payload = request.get_json(silent=True) if request.is_json else None
    fields = payload.get("fields") if isinstance(payload, dict) else None
    revision = payload.get("review_id") if isinstance(payload, dict) else None
    if not isinstance(payload, dict) or "review_id" not in payload or (
        revision is not None and (isinstance(revision, bool) or not isinstance(revision, int))
    ):
        return _error("invalid_fields", "Reload the report before confirming.", 400)
    if not isinstance(fields, dict) or len(fields) > 500:
        return _error("invalid_fields", "Provide the report fields as an object.", 400)
    if any(
        not isinstance(key, str) or not isinstance(value, str)
        or len(value) > (4000 if key.startswith("Site notes") else 2000)
        or (("\n" in value or "\r" in value) and not key.startswith("Site notes"))
        for key, value in fields.items()
    ):
        return _error("invalid_fields", "Each field must be valid report text within its size limit.", 400)
    try:
        report = _document_report(document)
    except (OSError, UnicodeError, json.JSONDecodeError):
        logger.exception("Could not read project report for review")
        return _error("storage_error", "Report information could not be read.", 500)
    if report is None:
        return _error("report_not_found", "Report information not found.", 404)
    original = report["fields"]
    if set(fields) != set(original):
        return _error("invalid_fields", "Only the extracted fields can be reviewed.", 400)
    db.session.execute(
        db.select(Document.id).where(Document.id == document.id).with_for_update()
    ).scalar_one()
    review = db.session.scalar(
        db.select(ReportReview).where(ReportReview.document_id == document.id)
        .order_by(ReportReview.id.desc()).limit(1).with_for_update()
    )
    if revision != (review.id if review else None):
        return _error("review_conflict", "This report was reviewed elsewhere. Reload it before confirming.", 409)
    previous = {**original, **review.fields} if review else original
    if review is None or fields != previous:
        try:
            review = ReportReview(document_id=document.id, reviewed_by_id=int(current_user.get_id()), fields=fields)
            db.session.add(review)
            generate_for_review(document, int(current_user.get_id()), report["extracted_text"], original, fields, previous)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Could not save report review")
            return _error("storage_error", "Report information could not be saved.", 500)
    else:
        try:
            generate_for_review(document, int(current_user.get_id()), report["extracted_text"], original, fields, previous)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Could not update report predictions")
            return _error("storage_error", "Report predictions could not be saved.", 500)
    current_report = db.session.scalar(db.select(DailyConstructionReport).where(
        DailyConstructionReport.project_id == document.project_id,
        DailyConstructionReport.reporting_date == document.reporting_date,
        DailyConstructionReport.is_current.is_(True),
        DailyConstructionReport.source_documents.any(Document.id == document.id),
    )) if document.reporting_date else None
    if current_report:
        try:
            automation.generate(document.project_id, document.reporting_date, int(current_user.get_id()))
        except (ValueError, OSError, SQLAlchemyError, knowledge_storage.InvalidDocument):
            db.session.rollback()
            logger.exception("Could not update the generated report after confirmation")
            return _error("report_generation_failed",
                          "Information was confirmed, but the report could not be updated. Retry report processing.", 500)
    return jsonify({"success": True, "document_id": document.id, "review_id": review.id})


@reports_bp.errorhandler(RequestEntityTooLarge)
def handle_upload_too_large(exception: RequestEntityTooLarge):
    logger.info(
        "Report upload exceeded the configured size limit (%s).",
        type(exception).__name__,
    )
    return _error(
        "image_too_large",
        "The selected files exceed the maximum total upload size."
        if request.path.endswith("/builder/upload")
        else "The image exceeds the maximum upload size.",
        413,
    )


def _builder_project(project_id: int, permission: str = "viewer"):
    return get_accessible_project(int(current_user.get_id()), project_id, permission)


def _parse_reporting_date(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def _report_url_values(project_id: int, report: DailyConstructionReport):
    return {
        "id": report.id,
        "reporting_date": report.reporting_date.isoformat(),
        "version": report.version,
        "is_current": report.is_current,
        "project_name": report.generated_document.project.name,
        "document_id": report.document_id,
        "document_name": report.generated_document.file_name,
        "source_count": len(report.source_documents),
        "processing_status": report.generated_document.processing_status,
        "created_at": report.created_at.isoformat() if report.created_at else None,
        "url": f"/dashboard/projects/{project_id}/report-builder/{report.id}/",
        "download_url": f"/api/reports/projects/{project_id}/builder/reports/{report.id}/file",
    }


@reports_bp.get("/projects/<int:project_id>/builder/intake")
@require_authenticated_api
def report_builder_intake(project_id: int):
    project = _builder_project(project_id)
    if project is None:
        return _error("project_not_found", "Project not found.", 404)
    requested_date = request.args.get("date", "")
    reporting_date = _parse_reporting_date(requested_date)
    if reporting_date is None:
        return _error("invalid_reporting_date", "Choose a valid reporting date.", 400)

    documents = db.session.scalars(
        db.select(Document)
        .where(
            Document.project_id == project_id,
            Document.category.is_(None),
            Document.reporting_date == reporting_date,
        )
        .order_by(Document.created_at, Document.id)
    ).all()
    reviews = db.session.scalars(
        db.select(ReportReview)
        .where(ReportReview.document_id.in_([item.id for item in documents]))
        .order_by(ReportReview.id)
    ).all() if documents else []
    latest_reviews = {review.document_id: review for review in reviews}

    result = []
    try:
        for document in documents:
            report = _document_report(document)
            if report is None:
                continue
            review = latest_reviews.get(document.id)
            result.append({
                "id": document.id,
                "file_name": document.file_name,
                "content_type": document.content_type,
                "uploaded_at": document.created_at.isoformat() if document.created_at else None,
                "fields": {**report["fields"], **(review.fields if review else {})},
                "ocr": report.get("ocr", {}),
                "document_type": report.get("document_type", "unknown"),
                "processing_status": document.processing_status or "completed",
                "processing_error": document.processing_error,
                "reviewed": review is not None,
                "review_id": review.id if review else None,
                "view_url": f"/api/reports/documents/{document.id}/file",
            })
    except (OSError, UnicodeError, json.JSONDecodeError):
        logger.exception("Could not read daily report intake")
        return _error("storage_error", "Uploaded report information could not be read.", 500)

    return jsonify({
        "project_id": project_id,
        "reporting_date": reporting_date.isoformat(),
        "editable": _builder_project(project_id, "editor") is not None,
        "documents": result,
    })


@reports_bp.post("/projects/<int:project_id>/builder/upload")
@require_authenticated_api
def automatic_upload(project_id):
    if _builder_project(project_id, "editor") is None:
        return _error("project_not_found", "Project not found or not editable.", 404)
    reporting_date = _parse_reporting_date(request.form.get("reporting_date"))
    uploads = request.files.getlist("files")
    if reporting_date is None or not uploads or any(not item.filename for item in uploads):
        return _error("invalid_upload", "Choose a reporting date and documents.", 400)
    try:
        ids = automation.store_uploads(project_id, int(current_user.get_id()), reporting_date, uploads)
        for document_id in dict.fromkeys(ids):
            automation.process_source(document_id, _extract_uploaded_document)
        return _automatic_finish(project_id, reporting_date)
    except InvalidReportImage as error:
        db.session.rollback()
        return _error("invalid_image", str(error), 400)
    except (OSError, SQLAlchemyError):
        db.session.rollback()
        logger.exception("Could not save uploaded report documents")
        return _error("storage_error", "Documents could not be saved or processed.", 500)


def _automatic_finish(project_id, reporting_date, **options):
    try:
        report, created, prediction_status = automation.generate(
            project_id, reporting_date, int(current_user.get_id()), **options)
    except automation.ReportChangedError as error:
        return _error("report_changed", str(error), 409)
    except ValueError as error:
        return _error("processing_incomplete", str(error), 409)
    except (OSError, SQLAlchemyError, knowledge_storage.InvalidDocument):
        db.session.rollback()
        logger.exception("Automatic report generation failed")
        return _error("report_generation_failed", "Report generation failed. Retry processing.", 500)
    values = _report_url_values(project_id, report)
    return jsonify({
        "report": values, "created": created, "url": values["url"],
        "download_url": values["download_url"], "index_status": values["processing_status"],
        "prediction_status": prediction_status,
    }), 201


@reports_bp.post("/projects/<int:project_id>/builder/retry")
@require_authenticated_api
def retry_automatic_report(project_id):
    if _builder_project(project_id, "editor") is None:
        return _error("project_not_found", "Project not found or not editable.", 404)
    payload = request.get_json(silent=True) or {}
    reporting_date = _parse_reporting_date(payload.get("reporting_date"))
    if reporting_date is None:
        return _error("invalid_reporting_date", "Choose a valid reporting date.", 400)
    documents = db.session.scalars(db.select(Document).where(
        Document.project_id == project_id, Document.category.is_(None),
        Document.reporting_date == reporting_date,
        Document.processing_status.in_(("pending", "failed", "processing")),
    ).order_by(Document.id)).all()
    for document in documents:
        automation.process_source(document.id, _extract_uploaded_document)
    return _automatic_finish(project_id, reporting_date)


@reports_bp.post("/documents/<int:document_id>/retry")
@require_authenticated_api
def retry_source_document(document_id):
    document = _project_document(document_id, "editor")
    if document is None:
        return _error("report_not_found", "Report not found or not editable.", 404)
    status = automation.process_source(document_id, _extract_uploaded_document)
    if status != "completed":
        return _error("processing_failed", "Extraction did not complete; the original is saved.", 409)
    return jsonify({"document_id": document_id, "processing_status": status})


def _reprocessing_serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="report-reprocessing-preview-v1")


@reports_bp.post("/documents/<int:document_id>/reprocess/preview")
@require_authenticated_api
def preview_reprocessing(document_id):
    document = _project_document(document_id, "editor")
    if document is None or document.category is not None or not document.reporting_date:
        return _error("report_not_found", "Report not found or not editable.", 404)
    if document.processing_status not in (None, "completed"):
        return _error("processing_in_progress", "Only completed documents can be reprocessed.", 409)
    try:
        owner, _, name = document.storage_key.partition("/")
        record = load_report_record(owner, name.removesuffix(".json"))
        if record is None:
            raise OSError("Saved extraction data is missing.")
        candidate, original_hash = automation.extract_source(document, record, _extract_uploaded_document)
        review_id = db.session.scalar(db.select(ReportReview.id).where(
            ReportReview.document_id == document.id
        ).order_by(ReportReview.id.desc()).limit(1))
        token = _reprocessing_serializer().dumps({
            "user_id": int(current_user.get_id()), "document_id": document.id,
            "record_hash": automation.source_record_hash(record), "original_hash": original_hash,
            "review_id": review_id, "record": candidate,
        })
        if len(token) > 4_000_000:
            return _error("preview_too_large", "The extracted text is too large to preview.", 413)
        return jsonify({"document_id": document.id, "file_name": document.file_name,
                        "reporting_date": document.reporting_date.isoformat(),
                        "current_fields": record.get("fields", {}), "fields": candidate["fields"],
                        "extracted_text": candidate["extracted_text"], "reviewed": review_id is not None,
                        "token": token})
    except (OSError, ValueError, HandwritingOcrError, PDFProcessingError, pytesseract.TesseractError):
        logger.exception("Could not preview reprocessing for document %s", document_id)
        return _error("reprocessing_failed", "The original could not be reprocessed. No changes were saved.", 422)


@reports_bp.post("/documents/<int:document_id>/reprocess")
@require_authenticated_api
def save_reprocessing(document_id):
    document = _project_document(document_id, "editor")
    if document is None or document.category is not None or not document.reporting_date:
        return _error("report_not_found", "Report not found or not editable.", 404)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or payload.get("confirmed") is not True or not isinstance(payload.get("token"), str):
        return _error("confirmation_required", "Preview and confirm the extracted information first.", 400)
    try:
        preview = _reprocessing_serializer().loads(payload["token"], max_age=1800)
    except (BadSignature, SignatureExpired):
        return _error("invalid_preview", "The preview expired or is invalid. Preview the document again.", 409)
    if preview.get("user_id") != int(current_user.get_id()) or preview.get("document_id") != document_id:
        return _error("invalid_preview", "The preview does not match this document.", 409)
    try:
        automation._lock_project(document.project_id)
        document = db.session.execute(db.select(Document).where(
            Document.id == document_id
        ).with_for_update().execution_options(populate_existing=True)).scalar_one()
        owner, _, name = document.storage_key.partition("/")
        record = load_report_record(owner, name.removesuffix(".json"))
        latest_review = db.session.scalar(db.select(ReportReview.id).where(
            ReportReview.document_id == document.id
        ).order_by(ReportReview.id.desc()).limit(1))
        path = report_file_path(str(document.uploaded_by_id), record["report_id"], record["image_filename"]) if record else None
        if not path:
            raise OSError("Saved original document or extraction data is missing.")
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(65536), b""):
                digest.update(chunk)
        if (document.processing_status not in (None, "completed")
                or automation.source_record_hash(record) != preview["record_hash"]
                or latest_review != preview["review_id"] or digest.hexdigest() != preview["original_hash"]):
            db.session.rollback()
            return _error("preview_changed", "The document or review changed. Preview it again.", 409)
        candidate = preview["record"]
        unchanged = automation.source_record_hash(candidate) == automation.source_record_hash(record)
        if not unchanged:
            save_report_record(owner, record["report_id"], candidate)
        db.session.commit()
        return jsonify({"success": True, "document_id": document.id, "changed": not unchanged,
                        "review_preserved": latest_review is not None,
                        "reporting_date": document.reporting_date.isoformat()})
    except (OSError, SQLAlchemyError, ValueError):
        db.session.rollback()
        logger.exception("Could not save reprocessing for document %s", document_id)
        return _error("storage_error", "Reprocessing could not be saved.", 500)


@reports_bp.get("/projects/<int:project_id>/builder/reports")
@require_authenticated_api
def report_builder_history(project_id: int):
    if _builder_project(project_id) is None:
        return _error("project_not_found", "Project not found.", 404)
    reports = db.session.scalars(
        db.select(DailyConstructionReport)
        .where(DailyConstructionReport.project_id == project_id)
        .order_by(DailyConstructionReport.reporting_date.desc(), DailyConstructionReport.version.desc())
    ).all()
    return jsonify({
        "reports": [_report_url_values(project_id, report) for report in reports],
    })


@reports_bp.post("/projects/<int:project_id>/builder/generate")
@require_authenticated_api
def generate_daily_report(project_id: int):
    project = _builder_project(project_id, "editor")
    if project is None:
        return _error("project_not_found", "Project not found or not editable.", 404)
    payload = request.get_json(silent=True) if request.is_json else None
    reporting_date = _parse_reporting_date(payload.get("reporting_date")) if isinstance(payload, dict) else None
    if reporting_date is None:
        return _error("invalid_reporting_date", "Choose a valid reporting date.", 400)

    expected = payload.get("expected_report_id")
    if "expected_report_id" in payload and expected is not None and (
        isinstance(expected, bool) or not isinstance(expected, int) or expected <= 0
    ):
        return _error("invalid_report_id", "Refresh before generating the report.", 400)
    return _automatic_finish(project_id, reporting_date, force_new=True,
                             expected_report_id=expected, check_expected="expected_report_id" in payload)


def _daily_report_or_404(project_id: int, report_id: int):
    if _builder_project(project_id) is None:
        return None
    return db.session.scalar(
        db.select(DailyConstructionReport).where(
            DailyConstructionReport.project_id == project_id,
            DailyConstructionReport.id == report_id,
        )
    )


@reports_bp.get("/projects/<int:project_id>/builder/reports/<int:report_id>")
@require_authenticated_api
def get_daily_report(project_id: int, report_id: int):
    report = _daily_report_or_404(project_id, report_id)
    if report is None:
        return _error("report_not_found", "Report not found.", 404)
    return jsonify({
        **_report_url_values(project_id, report),
        "fields": report.fields,
        "report_text": report.report_text,
        "sources": [
            {"id": source.id, "file_name": source.file_name}
            for source in report.source_documents
        ],
    })


@reports_bp.get("/projects/<int:project_id>/builder/reports/<int:report_id>/extracted-ml-inputs")
@require_authenticated_api
def extracted_daily_report_ml_inputs(project_id: int, report_id: int):
    report = _daily_report_or_404(project_id, report_id)
    if report is None:
        return _error("report_not_found", "Report not found.", 404)
    source_dates = _source_dates(report)
    observations = {}
    for item in _report_items(report):
        label, value = item.get("label"), item.get("value")
        feature = _feature(label) if isinstance(label, str) else None
        if not feature or not isinstance(value, str) or not value.strip():
            continue
        sources = [{"id": item.get("source_document_id"), "name": item.get("source_name")}]
        sources.extend({"id": source.get("document_id"), "name": source.get("file_name")}
                       for source in item.get("additional_sources", []) if isinstance(source, dict))
        observations.setdefault(feature, []).append({
            "label": label, "value": value,
            "trust": "verified" if item.get("trust") == "verified" else "unverified",
            "sources": [
                {"name": source["name"], "dates": sorted(day.isoformat() for day in source_dates.get(source["id"], set()))}
                for source in sources if isinstance(source.get("name"), str)
            ],
        })
    return jsonify({"report_id": report.id, "reporting_date": report.reporting_date.isoformat(),
                    "version": report.version, "observations": observations})


@reports_bp.get("/projects/<int:project_id>/builder/reports/<int:report_id>/file")
@require_authenticated_api
def download_daily_report(project_id: int, report_id: int):
    report = _daily_report_or_404(project_id, report_id)
    path = (
        knowledge_storage.resolve_path(report.generated_document.storage_key, project_id)
        if report else None
    )
    if report is None or path is None:
        return _error("report_not_found", "Report not found.", 404)
    response = send_file(
        path,
        mimetype="application/pdf",
        as_attachment=request.args.get("inline") != "1",
        download_name=report.generated_document.file_name,
        conditional=True,
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, no-store"
    return response
