from __future__ import annotations

import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Table,
    Unicode,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base
from .helpers import passwd, strorder

SYSTEM_TAGS = frozenset({"admin", "Verein", "inaktiv", "verstorben"})

member_tag_table = Table(
    "member_tag",
    Base.metadata,
    Column("member_id", Integer, ForeignKey("member.id"), nullable=False),
    Column("tag_id", Integer, ForeignKey("tag.id"), nullable=False),
    UniqueConstraint("member_id", "tag_id"),
)


class Instance(Base):
    __tablename__ = "instance"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Unicode, unique=True, nullable=False)
    onsale_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("tag.id", use_alter=True, name="instance_onsale_id_fkey"),
        nullable=True,
    )
    sale_temporarily_closed: Mapped[bool | None] = mapped_column(Boolean)
    bank_transfer_possible: Mapped[bool | None] = mapped_column(Boolean)
    shipment_possible: Mapped[bool | None] = mapped_column(Boolean)
    description: Mapped[str | None] = mapped_column(Unicode)

    members: Mapped[list[Member]] = relationship(
        "Member",
        back_populates="instance",
        order_by="Member.instance_order",
    )
    tags: Mapped[list[Tag]] = relationship(
        "Tag",
        foreign_keys="Tag.instance_id",
        back_populates="instance",
        order_by="Tag.instance_order",
    )
    onsale: Mapped[Tag | None] = relationship(
        "Tag",
        foreign_keys=[onsale_id],
        post_update=True,
    )
    circulars: Mapped[list[Circular]] = relationship(
        "Circular",
        back_populates="instance",
        order_by="Circular.instance_order",
    )
    entrances: Mapped[list[Entrance]] = relationship(
        "Entrance",
        back_populates="instance",
        order_by="Entrance.instance_order",
    )
    newsletter: Mapped[list[Newsletter]] = relationship(
        "Newsletter",
        back_populates="instance",
        order_by="Newsletter.id",
    )

    def insert_member(self, pos: int, member: Member) -> None:
        strorder.insert(self, pos, member)

    def append_member(self, member: Member) -> None:
        strorder.append(self, member)

    def insert_tag(self, pos: int, tag: Tag) -> None:
        strorder.insert(self, pos, tag)

    def append_tag(self, tag: Tag) -> None:
        strorder.append(self, tag)

    def insert_circular(self, pos: int, circular: Circular) -> None:
        strorder.insert(self, pos, circular)

    def append_circular(self, circular: Circular) -> None:
        strorder.append(self, circular)

    def insert_entrance(self, pos: int, entrance: Entrance) -> None:
        strorder.insert(self, pos, entrance)

    def append_entrance(self, entrance: Entrance) -> None:
        strorder.append(self, entrance)


class Member(Base):
    __tablename__ = "member"
    __table_args__ = (
        CheckConstraint("gender in ('female', 'male')", name="member_gender_check"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    login: Mapped[str | None] = mapped_column(Unicode, unique=True)
    salt: Mapped[str | None] = mapped_column(Unicode)
    passwd: Mapped[str | None] = mapped_column(Unicode)
    gender: Mapped[str] = mapped_column(Unicode, nullable=False)
    title: Mapped[str | None] = mapped_column(Unicode)
    firstname: Mapped[str] = mapped_column(Unicode, nullable=False)
    lastname: Mapped[str] = mapped_column(Unicode, nullable=False)
    co: Mapped[str | None] = mapped_column(Unicode)
    street: Mapped[str | None] = mapped_column(Unicode)
    zip: Mapped[str | None] = mapped_column(Unicode)
    city: Mapped[str | None] = mapped_column(Unicode)
    lateral: Mapped[Decimal | None] = mapped_column(
        "lateral", Numeric(precision=8, scale=6), quote=True
    )
    longitudinal: Mapped[Decimal | None] = mapped_column(
        "longitudinal", Numeric(precision=9, scale=6), quote=True
    )
    email: Mapped[str | None] = mapped_column(Unicode)
    email_private: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    phone: Mapped[str | None] = mapped_column(Unicode)
    birthday: Mapped[datetime.date | None] = mapped_column(Date)
    birthday_private: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    note: Mapped[str | None] = mapped_column(Unicode)
    subscription_active: Mapped[bool | None] = mapped_column(Boolean)
    subscription_holder: Mapped[str | None] = mapped_column(Unicode)
    subscription_iban: Mapped[str | None] = mapped_column(Unicode)
    subscription_bic: Mapped[str | None] = mapped_column(Unicode)
    subscription_pw: Mapped[str | None] = mapped_column(Unicode)
    instance_order: Mapped[str] = mapped_column(String, nullable=False)
    instance_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instance.id"), nullable=False
    )

    instance: Mapped[Instance] = relationship("Instance", back_populates="members")
    changes: Mapped[list[Change]] = relationship(
        "Change",
        foreign_keys="Change.member_id",
        back_populates="member",
        order_by="Change.timestamp",
    )
    edits: Mapped[list[Change]] = relationship(
        "Change",
        foreign_keys="Change.editor_id",
        back_populates="editor",
        order_by="Change.timestamp",
    )
    links: Mapped[list[Link]] = relationship("Link", back_populates="member")
    tags: Mapped[list[Tag]] = relationship(
        "Tag",
        secondary=member_tag_table,
        back_populates="members",
        order_by="Tag.instance_order",
    )
    entrances: Mapped[list[Entrance]] = relationship(
        "Entrance",
        secondary="link",
        viewonly=True,
        order_by="Entrance.instance_order",
    )
    messages: Mapped[list[Message]] = relationship("Message", back_populates="member")
    subscriptions: Mapped[list[Subscription]] = relationship(
        "Subscription",
        back_populates="member",
        order_by="Subscription.created",
    )
    recordings: Mapped[list[Recording]] = relationship(
        "Recording",
        back_populates="member",
        order_by="Recording.created",
    )
    whoiswho: Mapped[MemberWhoiswho | None] = relationship(
        "MemberWhoiswho",
        back_populates="member",
        uselist=False,
        cascade="all, delete-orphan",
    )

    @property
    def voice_name(self) -> str | None:
        names = self.tag_names
        for v in ("Sopran", "Alt", "Tenor", "Bass"):
            if v in names:
                return v
        return None

    @property
    def tag_names(self) -> set[str]:
        return {t.name for t in self.tags}

    @property
    def is_admin(self) -> bool:
        return "admin" in self.tag_names

    @property
    def is_verein(self) -> bool:
        return "Verein" in self.tag_names

    @property
    def is_deceased(self) -> bool:
        return "verstorben" in self.tag_names

    @property
    def is_active(self) -> bool:
        names = self.tag_names
        return "inaktiv" not in names and "verstorben" not in names

    @property
    def salutation(self) -> str:
        if self.gender == "female":
            return f"Liebe {self.firstname}"
        if self.gender == "male":
            return f"Lieber {self.firstname}"
        return f"Liebe/r {self.firstname}"

    def audit_snapshot(self) -> str:
        lines = [
            f"member.{col.name}={getattr(self, col.name)}"
            for col in self.__table__.columns
            if not col.name.startswith("subscription_")
        ]
        lines.append("tags=" + " ".join(tag.name for tag in self.tags))
        return "\n".join(lines)


class Change(Base):
    __tablename__ = "change"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    text: Mapped[str | None] = mapped_column(Unicode)
    note: Mapped[str | None] = mapped_column(Unicode)
    member_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("member.id"), nullable=False
    )
    editor_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("member.id"), nullable=False
    )
    timestamp: Mapped[datetime.datetime | None] = mapped_column(
        DateTime, default=datetime.datetime.now
    )

    member: Mapped[Member] = relationship(
        "Member", foreign_keys=[member_id], back_populates="changes"
    )
    editor: Mapped[Member] = relationship(
        "Member", foreign_keys=[editor_id], back_populates="edits"
    )


class Tag(Base):
    __tablename__ = "tag"
    __table_args__ = (UniqueConstraint("instance_id", "instance_order"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Unicode, unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Unicode)
    visible: Mapped[bool] = mapped_column(Boolean, nullable=False)
    photopath: Mapped[str | None] = mapped_column(Unicode)
    photographer: Mapped[str | None] = mapped_column(Unicode)
    ticket_title: Mapped[str | None] = mapped_column(Unicode)
    ticket_description: Mapped[str | None] = mapped_column(Unicode)
    ticketmap: Mapped[bytes | None] = mapped_column(LargeBinary)
    ticketmap_width: Mapped[int | None] = mapped_column(Integer)
    ticketmap_height: Mapped[int | None] = mapped_column(Integer)
    ticketmap_latexname: Mapped[str | None] = mapped_column(Unicode)
    recording: Mapped[str | None] = mapped_column(Unicode)
    instance_order: Mapped[str] = mapped_column(String, nullable=False)
    instance_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instance.id"), nullable=False
    )

    instance: Mapped[Instance] = relationship(
        "Instance", foreign_keys=[instance_id], back_populates="tags"
    )
    members: Mapped[list[Member]] = relationship(
        "Member",
        secondary=member_tag_table,
        back_populates="tags",
        order_by="Member.instance_order",
    )
    photos: Mapped[list[Photo]] = relationship(
        "Photo", back_populates="tag", order_by="Photo.name"
    )
    recordings: Mapped[list[Recording]] = relationship(
        "Recording", back_populates="tag"
    )
    recording_files: Mapped[list[RecordingFile]] = relationship(
        "RecordingFile",
        back_populates="tag",
        order_by="RecordingFile.filename",
        cascade="all, delete-orphan",
    )
    tickets: Mapped[list[Ticket]] = relationship("Ticket", back_populates="tag")
    solds: Mapped[list[Sold]] = relationship("Sold", back_populates="tag")
    coupons: Mapped[list[Coupon]] = relationship("Coupon", back_populates="tag")

    @property
    def is_system_tag(self) -> bool:
        return self.name in SYSTEM_TAGS


class Entrance(Base):
    __tablename__ = "entrance"
    __table_args__ = (UniqueConstraint("instance_id", "instance_order"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str] = mapped_column(Unicode, nullable=False)
    expire: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    instance_order: Mapped[str] = mapped_column(String, nullable=False)
    instance_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instance.id"), nullable=False
    )

    instance: Mapped[Instance] = relationship("Instance", back_populates="entrances")
    links: Mapped[list[Link]] = relationship("Link", back_populates="entrance")


class Link(Base):
    __tablename__ = "link"
    __table_args__ = (UniqueConstraint("member_id", "entrance_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uuid: Mapped[str] = mapped_column(Unicode, unique=True, nullable=False)
    member_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("member.id"), nullable=False
    )
    entrance_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("entrance.id"), nullable=False
    )

    member: Mapped[Member] = relationship("Member", back_populates="links")
    entrance: Mapped[Entrance] = relationship("Entrance", back_populates="links")


class Circular(Base):
    __tablename__ = "circular"
    __table_args__ = (UniqueConstraint("instance_id", "instance_order"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Unicode, unique=True, nullable=False)
    title: Mapped[str] = mapped_column(Unicode, nullable=False)
    html: Mapped[str] = mapped_column(Unicode, nullable=False)
    email: Mapped[str] = mapped_column(Unicode, nullable=False)
    created: Mapped[datetime.datetime | None] = mapped_column(
        DateTime, default=datetime.datetime.now
    )
    instance_order: Mapped[str] = mapped_column(String, nullable=False)
    instance_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instance.id"), nullable=False
    )

    instance: Mapped[Instance] = relationship("Instance", back_populates="circulars")
    messages: Mapped[list[Message]] = relationship("Message", back_populates="circular")
    attachments: Mapped[list[Attachment]] = relationship(
        "Attachment",
        back_populates="circular",
        order_by="Attachment.circular_order",
    )

    def insert_attachment(self, pos: int, attachment: Attachment) -> None:
        strorder.insert(self, pos, attachment)

    def append_attachment(self, attachment: Attachment) -> None:
        strorder.append(self, attachment)


class Message(Base):
    __tablename__ = "message"
    __table_args__ = (
        CheckConstraint(
            "access_by in ('online', 'snailmail', 'phone')",
            name="message_access_by_check",
        ),
        UniqueConstraint("member_id", "circular_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("member.id"), nullable=False
    )
    circular_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("circular.id"), nullable=False
    )
    access_by: Mapped[str | None] = mapped_column(Unicode)
    access_when: Mapped[datetime.datetime | None] = mapped_column(DateTime)

    member: Mapped[Member] = relationship("Member", back_populates="messages")
    circular: Mapped[Circular] = relationship("Circular", back_populates="messages")


class Attachment(Base):
    __tablename__ = "attachment"
    __table_args__ = (
        UniqueConstraint("name", "circular_id"),
        UniqueConstraint("circular_id", "circular_order"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Unicode, nullable=False)
    mimetype: Mapped[str] = mapped_column(Unicode, nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    circular_order: Mapped[str] = mapped_column(String, nullable=False)
    circular_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("circular.id"), nullable=False
    )

    circular: Mapped[Circular] = relationship("Circular", back_populates="attachments")


class Photo(Base):
    __tablename__ = "photo"
    __table_args__ = (UniqueConstraint("name", "tag_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Unicode, nullable=False)
    hash: Mapped[str] = mapped_column(Unicode, unique=True, nullable=False)
    tag_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tag.id"), nullable=False
    )
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    thumbwidth: Mapped[int] = mapped_column(Integer, nullable=False)
    thumbheight: Mapped[int] = mapped_column(Integer, nullable=False)
    thumbsize: Mapped[int] = mapped_column(Integer, nullable=False)
    midwidth: Mapped[int] = mapped_column(Integer, nullable=False)
    midheight: Mapped[int] = mapped_column(Integer, nullable=False)
    midsize: Mapped[int] = mapped_column(Integer, nullable=False)
    allow_labels: Mapped[bool] = mapped_column(Boolean, nullable=False)

    tag: Mapped[Tag] = relationship("Tag", back_populates="photos")
    labels: Mapped[list[PhotoLabel]] = relationship(
        "PhotoLabel", back_populates="photo"
    )
    faces: Mapped[list[PhotoFace]] = relationship(
        "PhotoFace",
        back_populates="photo",
        order_by="PhotoFace.left, PhotoFace.top, PhotoFace.id",
        cascade="all, delete-orphan",
    )
    edit_lock: Mapped[PhotoEditLock | None] = relationship(
        "PhotoEditLock",
        back_populates="photo",
        uselist=False,
        cascade="all, delete-orphan",
    )


class PhotoLabel(Base):
    __tablename__ = "photo_label"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    photo_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("photo.id"), nullable=False
    )
    top: Mapped[int] = mapped_column(Integer, nullable=False)
    left: Mapped[int] = mapped_column(Integer, nullable=False)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Unicode, nullable=False)

    photo: Mapped[Photo] = relationship("Photo", back_populates="labels")


class PhotoFace(Base):
    __tablename__ = "photo_face"
    __table_args__ = (
        Index("ix_photo_face_photo_id", "photo_id"),
        Index("ix_photo_face_member_id", "member_id"),
        UniqueConstraint(
            "photo_id", "member_id", name="uq_photo_face_photo_member"
        ),
        CheckConstraint(
            "not discarded or (member_id is null and confirmed_by_id is null)",
            name="ck_photo_face_discarded_unassigned",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    photo_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("photo.id", ondelete="CASCADE"), nullable=False
    )
    left: Mapped[int] = mapped_column(Integer, nullable=False)
    top: Mapped[int] = mapped_column(Integer, nullable=False)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    det_score: Mapped[float | None] = mapped_column(Float)
    landmarks: Mapped[str | None] = mapped_column(Unicode)
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary)
    member_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("member.id", ondelete="SET NULL", name="fk_photo_face_member_id"),
    )
    confirmed_by_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "member.id", ondelete="SET NULL", name="fk_photo_face_confirmed_by_id"
        ),
    )
    match_score: Mapped[float | None] = mapped_column(Float)
    discarded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=datetime.datetime.now, nullable=False
    )

    photo: Mapped[Photo] = relationship("Photo", back_populates="faces")
    member: Mapped[Member | None] = relationship(
        "Member", foreign_keys=[member_id]
    )
    confirmed_by: Mapped[Member | None] = relationship(
        "Member", foreign_keys=[confirmed_by_id]
    )
    exclusions: Mapped[list[PhotoFaceExclusion]] = relationship(
        "PhotoFaceExclusion",
        back_populates="face",
        cascade="all, delete-orphan",
    )


class PhotoFaceExclusion(Base):
    __tablename__ = "photo_face_exclusion"

    face_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("photo_face.id", ondelete="CASCADE"), primary_key=True
    )
    member_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("member.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=datetime.datetime.now, nullable=False
    )

    face: Mapped[PhotoFace] = relationship("PhotoFace", back_populates="exclusions")
    member: Mapped[Member] = relationship("Member")


class MemberWhoiswho(Base):
    __tablename__ = "member_whoiswho"
    __table_args__ = (
        CheckConstraint(
            "avatar_source in ('auto', 'face', 'upload')",
            name="ck_member_whoiswho_avatar_source",
        ),
    )

    member_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("member.id", ondelete="CASCADE"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    avatar_source: Mapped[str] = mapped_column(
        String(16), nullable=False, default="auto"
    )
    avatar_face_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "photo_face.id",
            ondelete="SET NULL",
            name="fk_member_whoiswho_avatar_face_id",
        ),
    )
    avatar_jpeg: Mapped[bytes | None] = mapped_column(LargeBinary)
    avatar_sha256: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=datetime.datetime.now, nullable=False
    )

    member: Mapped[Member] = relationship("Member", back_populates="whoiswho")
    avatar_face: Mapped[PhotoFace | None] = relationship(
        "PhotoFace", foreign_keys=[avatar_face_id]
    )


class PhotoEditLock(Base):
    __tablename__ = "photo_edit_lock"

    photo_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("photo.id", ondelete="CASCADE"), primary_key=True
    )
    member_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("member.id", ondelete="CASCADE"), nullable=False
    )
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False)

    photo: Mapped[Photo] = relationship("Photo", back_populates="edit_lock")
    member: Mapped[Member] = relationship("Member")


class Subscription(Base):
    __tablename__ = "subscription"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("member.id"), nullable=False
    )
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    created: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=datetime.datetime.now, nullable=False
    )
    payed: Mapped[datetime.datetime | None] = mapped_column(DateTime)

    member: Mapped[Member] = relationship("Member", back_populates="subscriptions")


class Recording(Base):
    __tablename__ = "recording"
    __table_args__ = (UniqueConstraint("member_id", "tag_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("member.id"), nullable=False
    )
    tag_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tag.id"), nullable=False
    )
    account_holder: Mapped[str] = mapped_column(Unicode, nullable=False)
    account_iban: Mapped[str] = mapped_column(Unicode, nullable=False)
    account_bic: Mapped[str] = mapped_column(Unicode, nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    created: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=datetime.datetime.now, nullable=False
    )
    payed: Mapped[datetime.datetime | None] = mapped_column(DateTime)

    member: Mapped[Member] = relationship("Member", back_populates="recordings")
    tag: Mapped[Tag] = relationship("Tag", back_populates="recordings")


class RecordingFile(Base):
    __tablename__ = "recording_file"
    __table_args__ = (UniqueConstraint("tag_id", "filename"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tag_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tag.id"), nullable=False
    )
    filename: Mapped[str] = mapped_column(Unicode, nullable=False)
    timestamp: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False)
    duration: Mapped[int] = mapped_column(Integer, nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    checksum_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    tag: Mapped[Tag] = relationship("Tag", back_populates="recording_files")


class Sold(Base):
    __tablename__ = "sold"
    __table_args__ = (
        CheckConstraint("gender in ('female', 'male')", name="sold_gender_check"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Unicode, nullable=False)
    email: Mapped[str | None] = mapped_column(Unicode)
    online: Mapped[bool] = mapped_column(Boolean, nullable=False)
    bankcode: Mapped[str | None] = mapped_column(Unicode, default=passwd.generate)
    pickupcode: Mapped[str | None] = mapped_column(Unicode, default=passwd.generate)
    payment: Mapped[str | None] = mapped_column(Unicode)
    account_holder: Mapped[str | None] = mapped_column(Unicode)
    account_iban: Mapped[str | None] = mapped_column(Unicode)
    account_bic: Mapped[str | None] = mapped_column(Unicode)
    shipment: Mapped[bool | None] = mapped_column(Boolean)
    shipment_firstname: Mapped[str | None] = mapped_column(Unicode)
    shipment_surname: Mapped[str | None] = mapped_column(Unicode)
    shipment_street: Mapped[str | None] = mapped_column(Unicode)
    shipment_zip: Mapped[str | None] = mapped_column(Unicode)
    shipment_city: Mapped[str | None] = mapped_column(Unicode)
    count: Mapped[str | None] = mapped_column(Unicode)
    gender: Mapped[str] = mapped_column(Unicode, nullable=False)
    tag_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tag.id"), nullable=False
    )
    created: Mapped[datetime.datetime] = mapped_column(
        DateTime, default=datetime.datetime.now, nullable=False
    )
    payed: Mapped[datetime.datetime | None] = mapped_column(DateTime)

    tag: Mapped[Tag] = relationship("Tag", back_populates="solds")
    tickets: Mapped[list[Ticket]] = relationship(
        "Ticket", back_populates="sold", order_by="Ticket.id"
    )
    coupons: Mapped[list[Coupon]] = relationship(
        "Coupon", back_populates="sold", order_by="Coupon.id"
    )


class Ticket(Base):
    __tablename__ = "ticket"
    __table_args__ = (
        CheckConstraint(
            "wheelchair in ('no', 'possible', 'only', 'used')",
            name="ticket_wheelchair_check",
        ),
        UniqueConstraint("block", "row", "seat", "tag_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    block: Mapped[str] = mapped_column(Unicode, nullable=False)
    row: Mapped[str] = mapped_column(Unicode, nullable=False)
    seat: Mapped[str] = mapped_column(Unicode, nullable=False)
    cathegory: Mapped[str] = mapped_column(Unicode, nullable=False)
    wheelchair: Mapped[str] = mapped_column(Unicode, nullable=False)
    regular: Mapped[int] = mapped_column(Integer, nullable=False)
    image_light: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    image_strong: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    left: Mapped[int] = mapped_column(Integer, nullable=False)
    right: Mapped[int] = mapped_column(Integer, nullable=False)
    top: Mapped[int] = mapped_column(Integer, nullable=False)
    bottom: Mapped[int] = mapped_column(Integer, nullable=False)
    tag_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tag.id"), nullable=False
    )
    sold_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("sold.id"))

    tag: Mapped[Tag] = relationship("Tag", back_populates="tickets")
    sold: Mapped[Sold | None] = relationship("Sold", back_populates="tickets")


class Coupon(Base):
    __tablename__ = "coupon"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    code: Mapped[str] = mapped_column(Unicode, nullable=False, default=passwd.generate)
    tag_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tag.id"), nullable=False
    )
    sold_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("sold.id"))

    tag: Mapped[Tag] = relationship("Tag", back_populates="coupons")
    sold: Mapped[Sold | None] = relationship("Sold", back_populates="coupons")


class Newsletter(Base):
    __tablename__ = "newsletter"
    __table_args__ = (
        CheckConstraint("gender in ('female', 'male')", name="newsletter_gender_check"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    gender: Mapped[str] = mapped_column(Unicode, nullable=False)
    name: Mapped[str] = mapped_column(Unicode, nullable=False)
    email: Mapped[str] = mapped_column(Unicode, nullable=False)
    instance_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instance.id"), nullable=False
    )

    instance: Mapped[Instance] = relationship("Instance", back_populates="newsletter")
