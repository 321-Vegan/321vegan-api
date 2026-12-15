"""add user consents

Revision ID: 5e8b2c4d9a71
Revises: c7d2a9e4f1b3
Create Date: 2026-12-15 16:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '5e8b2c4d9a71'
down_revision: Union[str, None] = 'c7d2a9e4f1b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


consent_type = sa.Enum('TERMS', 'MARKETING_EMAILS', name='consenttype')


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'user_consents',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('consent_type', consent_type, nullable=False),
        sa.Column('version', sa.String(length=32), nullable=True),
        sa.Column('granted', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_user_consents_id'), 'user_consents', ['id'], unique=False)
    op.create_index('ix_user_consents_user_type', 'user_consents',
                    ['user_id', 'consent_type'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_user_consents_user_type', table_name='user_consents')
    op.drop_index(op.f('ix_user_consents_id'), table_name='user_consents')
    op.drop_table('user_consents')
    consent_type.drop(op.get_bind(), checkfirst=True)
