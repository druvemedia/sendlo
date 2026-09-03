"""`review.questions` + `review.answer_options`.

Both hang off a `QuestionSetVersion` and are immutable once that version is
`PUBLISHED` (enforced in the service layer, not by a trigger). A session's
answers reference `questions` by id and always carry the pinned
`question_set_version_id`, so a question can never be answered outside the
version the session is bound to.
"""

import uuid

from sqlalchemy import Boolean, Enum, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.enums import QuestionKind
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Question(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One question inside a `QuestionSetVersion`."""

    __tablename__ = "questions"

    question_set_version_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("question_set_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[QuestionKind] = mapped_column(
        Enum(
            QuestionKind,
            name="question_kind_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    is_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # TEXT questions only — NULL means "fall back to the service default cap".
    max_length: Mapped[int | None] = mapped_column(Integer, nullable=True)

    options: Mapped[list["AnswerOption"]] = relationship(
        "AnswerOption",
        cascade="all, delete-orphan",
        order_by="AnswerOption.position",
    )

    __table_args__ = (
        Index("ix_review_questions_qsv_id", "question_set_version_id"),
    )


class AnswerOption(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One selectable option for a SINGLE_SELECT / MULTI_SELECT question."""

    __tablename__ = "answer_options"

    question_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("questions.id", ondelete="CASCADE"), nullable=False
    )
    value: Mapped[str] = mapped_column(String(120), nullable=False)
    label: Mapped[str] = mapped_column(String(500), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (
        UniqueConstraint("question_id", "value", name="uq_review_answer_options_question_value"),
        Index("ix_review_answer_options_question_id", "question_id"),
    )
