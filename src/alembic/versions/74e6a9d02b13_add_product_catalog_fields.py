"""Add Vegandex product fields and retail chains."""
from alembic import op
import sqlalchemy as sa


revision = "74e6a9d02b13"
down_revision = "887c9e1d19e3"
branch_labels = None
depends_on = None


def _backfill_product_categories() -> None:
    # InterestingProduct.category_id is required. Repeated EANs are safe only
    # when every source row has the same category. Alternative links are unrelated.
    op.execute("""
        UPDATE products AS p SET category_id = matched.category_id
        FROM (
            SELECT ean, MIN(category_id) AS category_id
            FROM interesting_products
            GROUP BY ean
            HAVING COUNT(DISTINCT category_id) = 1
        ) AS matched
        JOIN product_categories AS category ON category.id = matched.category_id
        WHERE p.ean = matched.ean AND p.category_id IS NULL
          AND category.parent_category_id IS NOT NULL
          AND NULLIF(trim(p.featured_photo), '') IS NOT NULL
    """)


def upgrade() -> None:
    op.add_column("products", sa.Column("category_id", sa.Integer(), nullable=True))
    op.create_foreign_key("fk_products_category_id", "products", "product_categories",
                          ["category_id"], ["id"], ondelete="RESTRICT")
    op.create_index("ix_products_category_id", "products", ["category_id"])
    op.add_column("products", sa.Column("featured_photo", sa.String(), nullable=True))
    op.add_column("products", sa.Column("is_bio", sa.Boolean(), nullable=True))

    _backfill_product_categories()
    op.create_table(
        "retail_chains",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
    )
    op.create_index("uq_retail_chains_name_lower", "retail_chains", [sa.text("lower(name)")], unique=True)
    op.create_table(
        "product_retail_chains",
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("products.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("retail_chain_id", sa.Integer(), sa.ForeignKey("retail_chains.id", ondelete="RESTRICT"),
                  primary_key=True),
    )
    op.create_index("ix_product_retail_chains_retail_chain_id", "product_retail_chains", ["retail_chain_id"])


def downgrade() -> None:
    op.drop_table("product_retail_chains")
    op.drop_table("retail_chains")
    op.drop_index("ix_products_category_id", table_name="products")
    op.drop_constraint("fk_products_category_id", "products", type_="foreignkey")
    op.drop_column("products", "category_id")
    op.drop_column("products", "featured_photo")
    op.drop_column("products", "is_bio")
