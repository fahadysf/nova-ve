from sqlalchemy import Column, String, Integer, Boolean, Text, ForeignKey, JSON
from sqlalchemy.dialects.postgresql import UUID
import uuid
from app.database import Base


class LabMeta(Base):
    __tablename__ = "labs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner = Column(String(64), ForeignKey("users.username"), nullable=False)
    filename = Column(String(255), nullable=False)
    name = Column(String(255), nullable=False)
    path = Column(Text, nullable=False)

    author = Column(String(255), default="", nullable=False)
    description = Column(Text, default="", nullable=False)
    body = Column(Text, default="", nullable=False)
    version = Column(String(16), default="0", nullable=False)
    scripttimeout = Column(Integer, default=300, nullable=False)
    countdown = Column(Integer, default=0, nullable=False)
    linkwidth = Column(String(8), default="1", nullable=False)
    grid = Column(Boolean, default=True, nullable=False)
    lock = Column(Boolean, default=False, nullable=False)


class LabBuildReceipt(Base):
    """A creation intent until publication, then a replayable API result."""

    __tablename__ = "lab_build_receipts"

    id = Column(UUID(as_uuid=True), primary_key=True)
    # Assigned together with the registered LabMeta after the file is complete.
    lab_id = Column(UUID(as_uuid=True), ForeignKey("labs.id", ondelete="CASCADE"), nullable=True)
    filename = Column(String(255), nullable=False, index=True)
    owner = Column(String(64), nullable=False)
    key_hash = Column(String(64), nullable=True)
    request_digest = Column(String(64), nullable=False)
    response = Column(JSON, nullable=False)
    registration = Column(JSON(none_as_null=True), nullable=True)
