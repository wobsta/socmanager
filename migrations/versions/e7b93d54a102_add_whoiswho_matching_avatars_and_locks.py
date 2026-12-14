"""Add Who-is-Who matching columns, exclusions, member avatars, and photo edit locks

Revision ID: e7b93d54a102
Revises: c4e8a21f9b73
Create Date: 2026-12-14 20:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e7b93d54a102"
down_revision: Union[str, Sequence[str], None] = "c4e8a21f9b73"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "photo_face",
        sa.Column("member_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "photo_face",
        sa.Column("confirmed_by_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "photo_face",
        sa.Column("match_score", sa.Float(), nullable=True),
    )
    op.add_column(
        "photo_face",
        sa.Column(
            "discarded",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.alter_column("photo_face", "discarded", server_default=None)

    op.create_foreign_key(
        "fk_photo_face_member_id",
        "photo_face",
        "member",
        ["member_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_photo_face_confirmed_by_id",
        "photo_face",
        "member",
        ["confirmed_by_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_photo_face_member_id", "photo_face", ["member_id"], unique=False
    )
    op.create_unique_constraint(
        "uq_photo_face_photo_member", "photo_face", ["photo_id", "member_id"]
    )
    op.create_check_constraint(
        "ck_photo_face_discarded_unassigned",
        "photo_face",
        "not discarded or (member_id is null and confirmed_by_id is null)",
    )

    op.create_table(
        "photo_face_exclusion",
        sa.Column("face_id", sa.Integer(), nullable=False),
        sa.Column("member_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["face_id"], ["photo_face.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["member_id"], ["member.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("face_id", "member_id"),
    )

    op.create_table(
        "member_whoiswho",
        sa.Column("member_id", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("avatar_source", sa.String(length=16), nullable=False),
        sa.Column("avatar_face_id", sa.Integer(), nullable=True),
        sa.Column("avatar_jpeg", sa.LargeBinary(), nullable=True),
        sa.Column("avatar_sha256", sa.String(length=64), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "avatar_source in ('auto', 'face', 'upload')",
            name="ck_member_whoiswho_avatar_source",
        ),
        sa.ForeignKeyConstraint(
            ["avatar_face_id"],
            ["photo_face.id"],
            name="fk_member_whoiswho_avatar_face_id",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["member_id"], ["member.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("member_id"),
    )

    op.create_table(
        "photo_edit_lock",
        sa.Column("photo_id", sa.Integer(), nullable=False),
        sa.Column("member_id", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["member_id"], ["member.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["photo_id"], ["photo.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("photo_id"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("photo_edit_lock")
    op.drop_table("member_whoiswho")
    op.drop_table("photo_face_exclusion")

    op.drop_constraint(
        "ck_photo_face_discarded_unassigned", "photo_face", type_="check"
    )
    op.drop_constraint(
        "uq_photo_face_photo_member", "photo_face", type_="unique"
    )
    op.drop_index("ix_photo_face_member_id", table_name="photo_face")
    op.drop_constraint(
        "fk_photo_face_confirmed_by_id", "photo_face", type_="foreignkey"
    )
    op.drop_constraint(
        "fk_photo_face_member_id", "photo_face", type_="foreignkey"
    )
    op.drop_column("photo_face", "discarded")
    op.drop_column("photo_face", "match_score")
    op.drop_column("photo_face", "confirmed_by_id")
    op.drop_column("photo_face", "member_id")
