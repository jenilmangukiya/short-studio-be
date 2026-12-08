"""add pipeline job operation state

Revision ID: e17ac04b6d92
Revises: d4a8e21c3b70
Create Date: 2026-12-08 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "e17ac04b6d92"
down_revision: Union[str, Sequence[str], None] = "d4a8e21c3b70"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    with op.batch_alter_table("pipeline_jobs") as batch_op:
        batch_op.add_column(sa.Column("operation_state", json_type, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("pipeline_jobs") as batch_op:
        batch_op.drop_column("operation_state")
