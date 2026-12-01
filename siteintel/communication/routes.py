"""Project-scoped contact and unsent email draft API."""
import logging
import unicodedata

from flask import jsonify, request, url_for
from flask_login import current_user
from sqlalchemy.exc import SQLAlchemyError

from siteintel.auth.validation import validate_email
from siteintel.communication import communication_bp
from siteintel.communication.models import Contact, EmailDraft
from siteintel.communication.service import generate_draft, improve_draft, project_update
from siteintel.documents import llm
from siteintel.extensions import db
from siteintel.projects.access import get_accessible_project
from siteintel.projects.models import Document, DocumentChunk

logger = logging.getLogger(__name__)


def _error(code, message, status):
    return jsonify({"error": {"code": code, "message": message}}), status


@communication_bp.before_request
def _authorize():
    if not current_user.is_authenticated:
        return _error("authentication_required", "Please log in to continue.", 401)
    permission = "viewer" if request.method in ("GET", "HEAD", "OPTIONS") else "editor"
    if get_accessible_project(int(current_user.get_id()), request.view_args["project_id"], permission) is None:
        return _error("project_not_found", "Project not found or not editable.", 404)


def _payload(keys):
    data = request.get_json(silent=True) if request.is_json else None
    if not isinstance(data, dict) or set(data) - keys:
        raise ValueError("Send a valid JSON object with the supported fields.")
    return data


def _text(data, key, limit, required=True, multiline=False):
    value = data.get(key, "")
    if not isinstance(value, str):
        raise ValueError(f"{key.replace('_', ' ').capitalize()} must be text.")
    value = value.strip()
    if (required and not value) or len(value) > limit:
        raise ValueError(f"{key.replace('_', ' ').capitalize()} must be {'1 to ' if required else 'at most '}{limit} characters.")
    if any(unicodedata.category(char).startswith("C") and not (multiline and char in "\n\r\t") for char in value):
        raise ValueError(f"{key.replace('_', ' ').capitalize()} contains invalid characters.")
    return value


def _contact_data(data):
    name = _text(data, "name", 120)
    role = _text(data, "role", 120, required=False)
    email = _text(data, "email", 254)
    phone = _text(data, "phone", 40, required=False)
    if validate_email(email):
        raise ValueError("Enter a valid email address.")
    return dict(name=name, role=role, email=email, phone=phone)


def _sources(project_id, ids):
    if not isinstance(ids, list) or len(ids) > 5 or any(
        isinstance(item, bool) or not isinstance(item, int) or item < 1 for item in ids
    ) or len(set(ids)) != len(ids):
        raise ValueError("Sources must contain up to five distinct document passage IDs.")
    if not ids:
        return []
    rows = db.session.execute(
        db.select(DocumentChunk, Document)
        .join(Document, Document.id == DocumentChunk.document_id)
        .where(
            DocumentChunk.id.in_(ids), DocumentChunk.project_id == project_id,
            Document.project_id == project_id, Document.category.is_not(None),
            Document.processing_status == "completed",
        )
    ).all()
    if len(rows) != len(ids):
        raise ValueError("One or more sources are unavailable for this project.")
    found = {chunk.id: {
        "chunk_id": chunk.id, "document_id": doc.id, "document_name": doc.file_name,
        "page_number": chunk.page_number,
        "view_url": url_for("documents.view_file", project_id=project_id, document_id=doc.id) + f"#page={chunk.page_number}",
    } for chunk, doc in rows}
    return [found[item] for item in ids]


def _contact(item):
    return {"id": item.id, "name": item.name, "role": item.role, "email": item.email, "phone": item.phone}


def _draft(item):
    return {
        "id": item.id, "recipient_email": item.recipient_email, "subject": item.subject,
        "body": item.body, "sources": item.sources,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


def _save():
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Could not save communication changes")
        return _error("storage_error", "Changes could not be saved. Please try again.", 500)


@communication_bp.get("")
def list_communication(project_id):
    contacts = db.session.scalars(db.select(Contact).where(Contact.project_id == project_id)
                                  .order_by(Contact.name, Contact.id)).all()
    drafts = db.session.scalars(db.select(EmailDraft).where(EmailDraft.project_id == project_id)
                                .order_by(EmailDraft.updated_at.desc(), EmailDraft.id.desc())).all()
    editable = get_accessible_project(int(current_user.get_id()), project_id, "editor") is not None
    return jsonify({"contacts": [_contact(item) for item in contacts],
                    "drafts": [_draft(item) for item in drafts], "editable": editable})


@communication_bp.post("/contacts")
def create_contact(project_id):
    try:
        values = _contact_data(_payload({"name", "role", "email", "phone"}))
    except ValueError as error:
        return _error("invalid_contact", str(error), 400)
    contact = Contact(project_id=project_id, **values)
    db.session.add(contact)
    failure = _save()
    return failure if failure else (jsonify({"contact": _contact(contact)}), 201)


@communication_bp.route("/contacts/<int:contact_id>", methods=["PUT", "DELETE"])
def contact_detail(project_id, contact_id):
    contact = db.session.scalar(db.select(Contact).where(Contact.id == contact_id, Contact.project_id == project_id))
    if contact is None:
        return _error("contact_not_found", "Contact not found.", 404)
    if request.method == "DELETE":
        db.session.delete(contact)
    else:
        try:
            values = _contact_data(_payload({"name", "role", "email", "phone"}))
        except ValueError as error:
            return _error("invalid_contact", str(error), 400)
        for key, value in values.items():
            setattr(contact, key, value)
    failure = _save()
    return failure if failure else jsonify({"success": True})


@communication_bp.post("/generate")
def generate(project_id):
    try:
        data = _payload({"instruction", "contact_id"})
        instruction = _text(data, "instruction", 1000, multiline=True)
        contact = _selected_contact(project_id, data)
    except ValueError as error:
        return _error("invalid_request", str(error), 400)
    project = get_accessible_project(int(current_user.get_id()), project_id, "editor")
    try:
        subject, body, chunks = generate_draft(project, instruction, contact)
        sources = _sources(project_id, [chunk.chunk_id for chunk in chunks])
    except llm.LLMError as error:
        logger.warning("Email draft generation unavailable: %s", error)
        return _error("draft_generation_failed", str(error), 503)
    except ValueError:
        logger.warning("Email draft sources changed during generation")
        return _error("sources_changed", "Source documents changed. Please generate the draft again.", 409)
    return jsonify({"subject": subject, "body": body, "sources": sources,
                    "notice": "Review this AI draft and its sources. No email has been sent." if sources
                    else "No relevant indexed project documents were found. Review the draft carefully; no email has been sent."})


def _selected_contact(project_id, data):
    contact_id = data.get("contact_id")
    if contact_id is None:
        return None
    if isinstance(contact_id, bool) or not isinstance(contact_id, int) or contact_id < 1:
        raise ValueError("Choose a valid project contact.")
    contact = db.session.scalar(db.select(Contact).where(
        Contact.id == contact_id, Contact.project_id == project_id
    ))
    if contact is None:
        raise ValueError("Choose a valid project contact.")
    return contact


@communication_bp.post("/improve")
def improve(project_id):
    try:
        data = _payload({"subject", "body", "tone"})
        subject = _text(data, "subject", 200, required=False)
        body = _text(data, "body", 20000, multiline=True)
        tone = _text(data, "tone", 20)
        if tone not in ("Professional", "Polite", "Friendly", "Urgent"):
            raise ValueError("Choose a valid tone.")
    except ValueError as error:
        return _error("invalid_request", str(error), 400)
    try:
        result_subject, result_body = improve_draft(subject, body, tone)
    except llm.LLMError as error:
        logger.warning("Email improvement unavailable: %s", error)
        return _error("draft_generation_failed", str(error), 503)
    return jsonify({"subject": result_subject, "body": result_body,
                    "notice": "Review the improved draft against your original before copying."})


@communication_bp.post("/project-update")
def generate_project_update(project_id):
    try:
        contact = _selected_contact(project_id, _payload({"contact_id"}))
    except ValueError as error:
        return _error("invalid_request", str(error), 400)
    project = get_accessible_project(int(current_user.get_id()), project_id, "editor")
    try:
        subject, body, reports, has_data = project_update(project, contact)
    except llm.LLMError as error:
        logger.warning("Project update generation unavailable: %s", error)
        return _error("draft_generation_failed", str(error), 503)
    return jsonify({
        "subject": subject, "body": body,
        "reports": [{"id": report.id, "date": report.reporting_date.isoformat(),
                     "url": url_for("dashboard.daily_report_detail", project_id=project_id, report_id=report.id)}
                    for report in reports],
        "notice": ("Review the update against the project data, including any unverified values."
                   if has_data else "No project report observations are available. Review the general draft carefully."),
    })


def _draft_data(project_id, data):
    recipient = _text(data, "recipient_email", 254, required=False)
    if recipient and validate_email(recipient):
        raise ValueError("Enter a valid recipient email address.")
    return {
        "recipient_email": recipient,
        "subject": _text(data, "subject", 200),
        "body": _text(data, "body", 20000, multiline=True),
        "sources": _sources(project_id, data.get("source_ids", [])),
    }


@communication_bp.post("/drafts")
def create_draft(project_id):
    try:
        values = _draft_data(project_id, _payload({"recipient_email", "subject", "body", "source_ids"}))
    except ValueError as error:
        return _error("invalid_draft", str(error), 400)
    draft = EmailDraft(project_id=project_id, created_by_id=int(current_user.get_id()), **values)
    db.session.add(draft)
    failure = _save()
    return failure if failure else (jsonify({"draft": _draft(draft)}), 201)


@communication_bp.route("/drafts/<int:draft_id>", methods=["PUT", "DELETE"])
def draft_detail(project_id, draft_id):
    draft = db.session.scalar(db.select(EmailDraft).where(EmailDraft.id == draft_id, EmailDraft.project_id == project_id))
    if draft is None:
        return _error("draft_not_found", "Draft not found.", 404)
    if request.method == "DELETE":
        db.session.delete(draft)
    else:
        try:
            values = _draft_data(project_id, _payload({"recipient_email", "subject", "body", "source_ids"}))
        except ValueError as error:
            return _error("invalid_draft", str(error), 400)
        for key, value in values.items():
            setattr(draft, key, value)
    failure = _save()
    return failure if failure else jsonify({"success": True})
