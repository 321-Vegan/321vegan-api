"""Require an image on category writes while existing missing images are supplied."""
from alembic import op


revision = "eb38de021cad"
down_revision = "74e6a9d02b13"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_check_constraint(
        "ck_product_categories_image_required", "product_categories",
        "image IS NOT NULL AND trim(image) <> ''", postgresql_not_valid=True,
    )


def downgrade() -> None:
    op.drop_constraint("ck_product_categories_image_required", "product_categories", type_="check")
