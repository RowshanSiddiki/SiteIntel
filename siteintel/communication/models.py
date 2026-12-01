from sqlalchemy import DateTime, ForeignKey, Index, String, Text, func

from siteintel.extensions import db


class Contact(db.Model):
    __tablename__ = "project_contacts"
    __table_args__ = (Index("ix_project_contacts_project_id", "project_id"),)

    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False)
    name = db.Column(String(120), nullable=False)
    role = db.Column(String(120), nullable=False, default="")
    email = db.Column(String(254), nullable=False)
    phone = db.Column(String(40), nullable=False, default="")
    created_at = db.Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = db.Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class EmailDraft(db.Model):
    __tablename__ = "email_drafts"
    __table_args__ = (Index("ix_email_drafts_project_id", "project_id"),)

    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False)
    created_by_id = db.Column(db.Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    recipient_email = db.Column(String(254), nullable=False, default="")
    subject = db.Column(String(200), nullable=False)
    body = db.Column(Text, nullable=False)
    sources = db.Column(db.JSON, nullable=False, default=list)
    created_at = db.Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = db.Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
