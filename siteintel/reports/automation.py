"""Automatic report intake and versioned report assembly."""
import hashlib
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError
from werkzeug.utils import secure_filename

from siteintel.documents import storage as knowledge_storage
from siteintel.documents.processing import process_document
from siteintel.extensions import db
from siteintel.ml.document_predictions import (
    FIELDS, _feature, _parse_observation, collect_report_inputs, create_prediction, set_current, MODELS,
)
from siteintel.ml.predictors import PredictionInputError
from siteintel.projects.models import Document, Project
from siteintel.reports import builder
from siteintel.reports.extraction import extract_line_fields, extract_report_fields
from siteintel.reports.handwriting_ocr import (
    add_unstructured_notes, confidence_by_field, low_confidence_fields,
)
from siteintel.reports.models import DailyConstructionReport, ReportReview
from siteintel.reports.storage import (
    load_report_record, report_file_path, save_report_image, save_report_pdf,
    save_report_record,
)

logger = logging.getLogger(__name__)


def _document_type(text):
    head = "\n".join(text.splitlines()[:20])
    patterns = (
        ("quotation", r"\b(?:quotation|quote|estimate)\b"),
        ("receipt", r"\breceipt\b"),
        ("invoice", r"\b(?:invoice|bill)\b"),
        ("agreement", r"\b(?:agreement|contract)\b"),
        ("daily_report", r"\b(?:daily|site)\s+(?:construction\s+)?report\b"),
    )
    matches = [name for name, pattern in patterns if re.search(pattern, head, re.I)]
    return matches[0] if len(matches) == 1 else "unknown"


def _lock_project(project_id):
    return db.session.execute(
        db.select(Project).where(Project.id == project_id).with_for_update()
    ).scalar_one()


def store_uploads(project_id, user_id, reporting_date, uploads):
    """Persist every original before OCR; identical files for a date are reused."""
    documents = []
    for upload in uploads:
        _lock_project(project_id)
        digest = hashlib.sha256()
        for chunk in iter(lambda: upload.stream.read(65536), b""):
            digest.update(chunk)
        upload.stream.seek(0)
        checksum = digest.hexdigest()
        existing = db.session.scalar(db.select(Document).where(
            Document.project_id == project_id, Document.category.is_(None),
            Document.reporting_date == reporting_date, Document.sha256 == checksum,
        ).order_by(Document.id).limit(1))
        if existing:
            documents.append(existing.id)
            db.session.commit()
            continue
        is_pdf = Path(upload.filename or "").suffix.lower() == ".pdf"
        report_id, path = (save_report_pdf if is_pdf else save_report_image)(upload, str(user_id))
        record = {
            "report_id": report_id, "user_id": str(user_id), "image_filename": path.name,
            "extracted_text": "", "fields": {}, "ocr": {},
        }
        save_report_record(str(user_id), report_id, record)
        document = Document(
            project_id=project_id, uploaded_by_id=user_id,
            file_name=(secure_filename(upload.filename or "") or "report")[:255],
            storage_key=f"{user_id}/{report_id}.json",
            content_type="application/pdf" if is_pdf else
                ("image/jpeg" if path.suffix == ".jpg" else "image/png"),
            byte_size=path.stat().st_size, sha256=checksum,
            reporting_date=reporting_date, processing_status="pending",
        )
        db.session.add(document)
        db.session.flush()
        documents.append(document.id)
        db.session.commit()
    return documents


def load_source(document):
    owner, _, name = document.storage_key.partition("/")
    record = load_report_record(owner, name.removesuffix(".json"))
    if record is not None:
        record["fields"] = {**record["fields"], **extract_report_fields(record["extracted_text"])}
    return record


def source_record_hash(record):
    return hashlib.sha256(json.dumps(record, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def extract_source(document, record, extract):
    path = report_file_path(str(document.uploaded_by_id), record["report_id"], record["image_filename"])
    if path is None:
        raise OSError("Saved original document is missing.")
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(65536), b""):
            digest.update(chunk)
    if document.sha256 and digest.hexdigest() != document.sha256:
        raise ValueError("The original document no longer matches its saved checksum.")
    result = extract(path, is_pdf=document.content_type == "application/pdf")
    if not result.text.strip():
        raise ValueError("No readable text was extracted.")
    fields = extract_report_fields(result.text)
    confidence = confidence_by_field(fields, result.lines)
    confidence.update(add_unstructured_notes(fields, result.text, result.lines))
    return {**record, "extracted_text": result.text, "fields": fields,
            "document_type": _document_type(result.text), "ocr": {
                "provider": result.provider, "handwriting_detected": result.handwriting_detected,
                "field_confidence": confidence, "low_confidence_fields": low_confidence_fields(confidence),
            }}, digest.hexdigest()


def process_source(document_id, extract):
    """Claim a saved source atomically and retain it on all extraction failures."""
    document = db.session.execute(db.select(Document).where(
        Document.id == document_id, Document.category.is_(None),
    ).with_for_update().execution_options(populate_existing=True)).scalar_one()
    if document.processing_status not in ("pending", "failed", "processing"):
        status = document.processing_status
        db.session.commit()
        return status
    token = uuid4().hex
    document.processing_status = "processing"
    document.processing_error = None
    document.report_processing_token = token
    db.session.commit()
    try:
        document = db.session.execute(db.select(Document).where(
            Document.id == document_id,
        ).with_for_update().execution_options(populate_existing=True)).scalar_one()
        if document.report_processing_token != token:
            status = document.processing_status
            db.session.commit()
            return status
        record = load_source(document)
        if record is None:
            raise OSError("Saved document metadata is missing.")
        record, _ = extract_source(document, record, extract)
        save_report_record(str(document.uploaded_by_id), record["report_id"], record)
        document.processing_status = "completed"
        document.processing_error = None
        document.report_processing_token = None
        db.session.commit()
        return "completed"
    except Exception:
        db.session.rollback()
        logger.exception("Automatic extraction failed for source document %s", document_id)
        db.session.execute(db.update(Document).where(
            Document.id == document_id, Document.report_processing_token == token,
        ).values(processing_status="failed", report_processing_token=None,
                 processing_error="Extraction failed. The original is saved; retry processing."))
        db.session.commit()
        return "failed"


def _validated_fields(record):
    """Reject low-confidence, conflicting, or invalid model values."""
    from siteintel.expenses.analytics import COUNT, QUANTITY, TRADES

    fields = record["fields"]
    low = set(record.get("ocr", {}).get("low_confidence_fields", []))
    occurrences = {}
    for line in record["extracted_text"].splitlines():
        for label, value in extract_line_fields(line).items():
            occurrences.setdefault(label.casefold(), set()).add(value.strip().casefold())
    valid, features, conflicts = {}, {}, set()
    for label, value in fields.items():
        if not isinstance(value, str) or not value.strip() or label in low:
            continue
        if len(occurrences.get(label.casefold(), ())) > 1:
            continue
        feature = _feature(label)
        if feature:
            try:
                parsed = _parse_observation(feature, {"label": label, "value": value})
            except (PredictionInputError, ValueError):
                if feature in {"cement", "water", "slag"} and re.fullmatch(
                    r"\s*\d+(?:\.\d+)?\s*(?:kg|kilograms?|lit(?:er|re)s?)\s*", value, re.I
                ):
                    valid[label] = value
                conflicts.add(feature)
                continue
            if feature in features and features[feature] != parsed:
                conflicts.add(feature)
            features[feature] = parsed
            continue
        key = label.strip().casefold()
        if key in {"date", "report date", "reporting date", "work date"}:
            if not any(_valid_date(value, pattern) for pattern in (
                "%Y-%m-%d", "%d %B %Y", "%d %b %Y", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y",
            )):
                continue
        if key in {"quantity", "material quantity", "quantity received", "quantity used"}:
            if not QUANTITY.fullmatch(value):
                continue
        if key in TRADES and not COUNT.fullmatch(value):
            continue
        valid[label] = value
    for feature, value in features.items():
        if feature in conflicts:
            continue
        name, unit, _, options = FIELDS[feature]
        normalized_label = f"{name} ({unit})" if unit else name
        valid[normalized_label] = str(value) if options else f"{value:g} {unit}"
    return valid


def _valid_date(value, pattern):
    try:
        datetime.strptime(value.strip(), pattern)
        return True
    except ValueError:
        return False


def _financial_evidence(document, record, valid_fields, trust):
    """Keep only identifiable actual invoice or daily-expense observations."""
    from siteintel.documents.extraction import PageText
    from siteintel.expenses.extraction import extract_observations

    text = record["extracted_text"]
    kind = record.get("document_type") or _document_type(text)
    if kind not in {"daily_report", "invoice", "receipt"} or re.search(
        r"\b(?:quotation|quoted|estimate|estimated|forecast|scheduled)\b", text, re.I
    ):
        return []
    accepted_lines = {
        " ".join(f"{label}: {value}".split()).casefold()
        for label, value in valid_fields.items()
        if not label.startswith("Site notes")
    }
    results = []
    for observation in extract_observations(
        [PageText(1, text)], reporting_date=document.reporting_date,
    ).values():
        if observation["source_text"].casefold() not in accepted_lines:
            continue
        if observation["kind"] == "invoice_total" and kind not in {"invoice", "receipt"}:
            continue
        if observation["kind"] == "direct_expense" and kind != "daily_report":
            continue
        if observation["kind"] not in {"invoice_total", "direct_expense"}:
            continue
        results.append({
            "source_document_id": document.id, "source_name": document.file_name,
            "reporting_date": document.reporting_date.isoformat(), "trust": trust,
            "kind": observation["kind"], "label": observation["label"],
            "amount": str(observation["amount"]), "currency": observation["currency"],
        })
    return results


class ReportChangedError(ValueError):
    pass


def _generate_report_predictions(report_id, user_id):
    failed = False
    for model_key in MODELS:
        try:
            with db.session.begin_nested():
                report = db.session.get(DailyConstructionReport, report_id)
                inputs, missing = collect_report_inputs(report, model_key)
                set_current(create_prediction(report.generated_document, user_id, model_key, inputs, missing))
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception("Prediction generation failed for report %s model %s", report_id, model_key)
            failed = True
    return "failed" if failed else "completed"


def generate(project_id, reporting_date, user_id, *, force_new=False, expected_report_id=None, check_expected=False):
    """Serialize report creation per project and leave every prior version intact."""
    from siteintel.reports.imputation import estimate_weather

    project = _lock_project(project_id)
    existing = db.session.scalar(db.select(DailyConstructionReport).where(
        DailyConstructionReport.project_id == project_id,
        DailyConstructionReport.reporting_date == reporting_date,
        DailyConstructionReport.is_current.is_(True),
    ).with_for_update())
    if check_expected and (existing.id if existing else None) != expected_report_id:
        db.session.rollback()
        raise ReportChangedError("The report changed while you were working. Refresh and generate again.")
    sources = db.session.scalars(db.select(Document).where(
        Document.project_id == project_id, Document.category.is_(None),
        Document.reporting_date == reporting_date,
    ).order_by(Document.id)).all()
    if not sources or any(item.processing_status not in (None, "completed") for item in sources):
        db.session.rollback()
        raise ValueError("All uploaded documents must be successfully processed before generating a report.")
    reviews = db.session.scalars(db.select(ReportReview).where(
        ReportReview.document_id.in_([item.id for item in sources])
    ).order_by(ReportReview.id)).all()
    latest = {review.document_id: review for review in reviews}
    pairs, statuses, confidences, original_fields, financial_evidence, rejected = [], {}, {}, [], [], []
    for document in sources:
        record = load_source(document)
        if record is None:
            raise OSError("Saved extraction data is missing.")
        review = latest.get(document.id)
        original_fields.append(review.fields if review else record["fields"])
        values = review.fields if review else _validated_fields(record)
        if not review:
            included = {_feature(label) for label in values}
            rejected.extend({
                "label": label, "source_document_id": document.id,
                "source_name": document.file_name,
            } for label in record["fields"] if _feature(label) and _feature(label) not in included)
        pairs.append((document, values))
        statuses[document.id] = "verified" if review else "unverified"
        raw_confidences = record.get("ocr", {}).get("field_confidence", {})
        confidences[document.id] = dict(raw_confidences)
        for label in values:
            feature = _feature(label)
            matches = [confidence for original, confidence in raw_confidences.items()
                       if feature and _feature(original) == feature and isinstance(confidence, (int, float))]
            if label not in confidences[document.id] and matches:
                confidences[document.id][label] = min(matches)
        financial_evidence.extend(_financial_evidence(document, record, values, statuses[document.id]))
    fields, text = builder.assemble_report(
        project, reporting_date, pairs, trust_by_document=statuses,
        confidence_by_document=confidences,
    )
    fields["financial_observations"] = financial_evidence
    fields["rejected_observations"] = rejected
    fields["source_review_ids"] = {
        str(document.id): latest[document.id].id if document.id in latest else None
        for document in sources
    }
    estimates = estimate_weather(project_id, reporting_date, original_fields)
    fields["estimates"] = estimates
    text += "\n\nOCR-derived values are unverified unless reviewed."
    if estimates:
        text += "\n\nESTIMATES (not observed)\n" + "\n".join(
            f"{item['label']}: {item['value']} ({item['method']} estimate)"
            for item in estimates
        )
    if not force_new and existing and existing.report_text == text and existing.fields == fields and {
        d.id for d in existing.source_documents
    } == {d.id for d in sources}:
        report_id = existing.id
        document_id = existing.document_id
        db.session.commit()
        if db.session.get(Document, document_id).processing_status == "failed":
            process_document(document_id)
        status = _generate_report_predictions(report_id, user_id)
        return db.session.get(DailyConstructionReport, report_id), False, status

    version = existing.version + 1 if existing else 1
    stored = knowledge_storage.save_pdf_bytes(builder.make_report_pdf(text), project_id)
    prediction_status = "completed"
    try:
        if existing:
            existing.is_current = False
        generated = Document(
            project_id=project_id, uploaded_by_id=user_id,
            file_name=f"Daily Construction Report - {reporting_date.isoformat()} - v{version}.pdf",
            storage_key=stored.storage_key, content_type="application/pdf",
            byte_size=stored.byte_size, sha256=stored.sha256, category="other",
            processing_status="pending", reporting_date=reporting_date,
        )
        db.session.add(generated)
        db.session.flush()
        report = DailyConstructionReport(
            project_id=project_id, reporting_date=reporting_date, version=version,
            is_current=True, created_by_id=user_id, document_id=generated.id,
            fields=fields, report_text=text, source_documents=sources,
        )
        db.session.add(report)
        db.session.flush()
        report_id, document_id = report.id, generated.id
        db.session.commit()
    except (SQLAlchemyError, OSError):
        db.session.rollback()
        knowledge_storage.delete_file(stored.storage_key, project_id)
        raise
    index_status = process_document(document_id)
    if index_status != "completed":
        logger.error("Indexing failed for generated report %s", report_id)
    prediction_status = _generate_report_predictions(report_id, user_id)
    return db.session.get(DailyConstructionReport, report_id), True, prediction_status
