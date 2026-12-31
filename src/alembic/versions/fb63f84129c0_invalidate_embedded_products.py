"""Refresh cached Vegandex lists when a linked product changes."""
from alembic import op


revision = "fb63f84129c0"
down_revision = "a6df029b47ce"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Lists embed both the product with the matching EAN and its alternatives.
    # Unrelated product submissions should leave the shared cache warm.
    op.execute("""
        CREATE FUNCTION invalidate_embedded_product() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.interesting_product_id IS NOT NULL OR NEW.interesting_product_id IS NOT NULL
               OR EXISTS (SELECT 1 FROM interesting_products WHERE ean IN (OLD.ean, NEW.ean))
            THEN
                UPDATE vegandex_cache_revision SET revision = revision + 1;
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER invalidate_vegandex_cache
        AFTER INSERT OR DELETE OR UPDATE OF date_deleted, interesting_product_id, ean, name ON products
        FOR EACH ROW EXECUTE FUNCTION invalidate_embedded_product()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER invalidate_vegandex_cache ON products")
    op.execute("DROP FUNCTION invalidate_embedded_product()")
