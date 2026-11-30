import hashlib
import hmac
import os
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db import Base


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, 200_000)
    return salt.hex() + ':' + digest.hex()


def verify_password(password: str, stored: str) -> bool:
    salt_hex, digest_hex = stored.split(':')
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt_hex), 200_000)
    return hmac.compare_digest(digest.hex(), digest_hex)


class User(Base):
    __tablename__ = 'users'
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(50), unique=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20), default='agent')


class Ticket(Base):
    __tablename__ = 'tickets'
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text)
    priority: Mapped[str] = mapped_column(String(10), default='Medium')
    status: Mapped[str] = mapped_column(String(20), default='Open')
    created_by: Mapped[int] = mapped_column(ForeignKey('users.id'))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    creator = relationship('User')
    attachments = relationship('Attachment', back_populates='ticket', cascade='all, delete-orphan')
    comments = relationship('Comment', back_populates='ticket', cascade='all, delete-orphan',
                            order_by='Comment.created_at')
    meta = relationship('TicketMeta', back_populates='ticket', uselist=False, cascade='all, delete-orphan')

    # Tickets created before ticket_meta existed have no meta row: these fall back to defaults.
    @property
    def category(self) -> str:
        return self.meta.category if self.meta else 'General'

    @property
    def assignee(self):
        return self.meta.assignee if self.meta else None

    @property
    def rating(self):
        return self.meta.rating if self.meta else None

    @property
    def resolved_at(self):
        return self.meta.resolved_at if self.meta else None


class Attachment(Base):
    __tablename__ = 'attachments'
    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey('tickets.id'))
    filename: Mapped[str] = mapped_column(String(255))
    storage_key: Mapped[str] = mapped_column(String(500))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    ticket = relationship('Ticket', back_populates='attachments')


class Comment(Base):
    """A comment, or an automatic activity entry (kind='event') such as a status change."""
    __tablename__ = 'comments'
    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey('tickets.id'))
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'))
    kind: Mapped[str] = mapped_column(String(10), default='comment')
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    ticket = relationship('Ticket', back_populates='comments')
    author = relationship('User')


class TicketMeta(Base):
    """Extra fields for a ticket, kept in their own table so the existing tickets table is unchanged."""
    __tablename__ = 'ticket_meta'
    ticket_id: Mapped[int] = mapped_column(ForeignKey('tickets.id'), primary_key=True)
    category: Mapped[str] = mapped_column(String(30), default='General')
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey('users.id'), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ticket = relationship('Ticket', back_populates='meta')
    assignee = relationship('User')
