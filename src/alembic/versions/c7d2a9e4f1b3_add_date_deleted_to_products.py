"""add date_deleted to products

Revision ID: c7d2a9e4f1b3
Revises: 887c9e1d19e3
Create Date: 2026-12-08 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c7d2a9e4f1b3'
down_revision: Union[str, None] = '887c9e1d19e3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('products', sa.Column('date_deleted', sa.DateTime(timezone=True), nullable=True))
    op.create_index(op.f('ix_products_date_deleted'), 'products', ['date_deleted'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_products_date_deleted'), table_name='products')
    op.drop_column('products', 'date_deleted')
