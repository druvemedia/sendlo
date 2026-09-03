"""`review.session_selected_services` + `review.session_answers`.

The per-session questionnaire record. Both tables carry
`question_set_version_id` so everything a session touches is anchored to
the immutable version pinned when the customer selected the service —
later catalog edits cannot retroactively change an in-progress session.

`session_answers` has a unique `(session_id, question_id)` — resubmitting
an answer is an in-place upsert, never a duplicate row.
"""

import uuid

from sqlalchemy import ForeignKey, Index, Integer, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class SessionSelectedService(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One service a customer picked for this session, with the exact
    questionnaire version it was pinned to."""

    __tablename__ = "session_selected_services"

    session_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("review_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    service_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("services.id", ondelete="CASCADE"), nullable=False
    )
    # Always pinned: a service is only selectable if a PUBLISHED
    # questionnaire version resolves for it (the business override, else the
    # global template). Selection of a service without one is rejected, so
    # this row can never carry a NULL version.
    question_set_version_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("question_set_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (
        UniqueConstraint("session_id", "service_id", name="uq_review_sss_session_service"),
        Index("ix_review_sss_session_id", "session_id"),
    )


class SessionAnswer(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One customer answer to one questionnaire question in one session."""

    __tablename__ = "session_answers"

    session_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("review_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    question_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("questions.id", ondelete="RESTRICT"), nullable=False
    )
    question_set_version_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("question_set_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    # Exactly one of these is populated, by question kind:
    #   SINGLE_SELECT -> selected_option_ids has length 1
    #   MULTI_SELECT  -> selected_option_ids has length >= 1
    #   TEXT          -> text_value is set
    selected_option_ids: Mapped[list[uuid.UUID] | None] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)), nullable=True
    )
    text_value: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("session_id", "question_id", name="uq_review_session_answers_session_question"),
        Index("ix_review_session_answers_session_id", "session_id"),
    )
