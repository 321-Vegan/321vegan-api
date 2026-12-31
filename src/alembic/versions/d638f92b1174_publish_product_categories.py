"""Keep existing categories published and default new categories to drafts."""
from alembic import op
import sqlalchemy as sa


revision = "d638f92b1174"
down_revision = "eb38de021cad"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # A column default preserves existing rows, including legacy categories
    # still awaiting an image, without running an UPDATE against them.
    op.add_column("product_categories", sa.Column("is_published", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.alter_column("product_categories", "is_published", server_default=sa.false())
    # Interesting-product lists embed categories and are cached in multiple API
    # workers. A committed edit must invalidate every worker's response.
    op.create_table("vegandex_cache_revision", sa.Column("revision", sa.BigInteger(), primary_key=True, autoincrement=False))
    op.execute("INSERT INTO vegandex_cache_revision VALUES (0)")
    op.execute("""
        CREATE FUNCTION bump_vegandex_cache_revision() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE vegandex_cache_revision SET revision = revision + 1;
            RETURN NULL;
        END;
        $$
    """)
    for table in ("product_categories", "interesting_products"):
        op.execute(f"""
            CREATE TRIGGER invalidate_vegandex_cache AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION bump_vegandex_cache_revision()
        """)


def downgrade() -> None:
    for table in ("product_categories", "interesting_products"):
        op.execute(f"DROP TRIGGER invalidate_vegandex_cache ON {table}")
    op.execute("DROP FUNCTION bump_vegandex_cache_revision()")
    op.drop_table("vegandex_cache_revision")
    op.drop_column("product_categories", "is_published")
