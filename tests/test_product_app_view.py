"""Tests for how the mobile app sees a cosmetic to investigate."""
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database.base_class import Base
from app.models import ApiClient, Brand, Checking, InterestingProduct, Product, ProductCategory, User
from app.models.product import ProductState, ProductStatus
from app.models.retail_chain import RetailChain, product_retail_chains
from app.routes.export import EXPORTED_STATES, export_status
from app.routes.product import fetch_product_by_ean


class ProductAppViewTestCase(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
        )
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            Base.metadata.create_all(connection, tables=[
                User.__table__, Brand.__table__, ProductCategory.__table__,
                InterestingProduct.__table__, Product.__table__, Checking.__table__,
                RetailChain.__table__, product_retail_chains,
            ])
        self.db = Session(engine)
        self.addCleanup(self.db.close)

        brand = Brand(name="Brand")
        self.db.add_all([
            Product(ean="1", name="Cosmetic", brand=brand, state=ProductState.TO_INVESTIGATE,
                    status=ProductStatus.MAYBE_VEGAN),
            Product(ean="2", name="Published", state=ProductState.PUBLISHED,
                    status=ProductStatus.VEGAN),
            Product(ean="3", name="Odd cosmetic", state=ProductState.TO_INVESTIGATE,
                    status=ProductStatus.VEGAN),
        ])
        self.db.commit()

    def fetch(self, ean, caller):
        return fetch_product_by_ean(ean, db=self.db, caller=caller)

    def test_app_sees_cosmetic_to_investigate_as_awaiting_answer(self):
        product = self.fetch("1", ApiClient())
        self.assertEqual(product.state, "NEED_CONTACT")
        self.assertEqual(product.status, "MAYBE_VEGAN")
        self.assertEqual(product.brand.name, "Brand")

    def test_app_sees_it_maybe_vegan_whatever_its_status(self):
        product = self.fetch("3", ApiClient())
        self.assertEqual(product.state, "NEED_CONTACT")
        self.assertEqual(product.status, "MAYBE_VEGAN")

    def test_app_sees_other_products_unchanged(self):
        product = self.fetch("2", ApiClient())
        self.assertEqual(product.state, "PUBLISHED")
        self.assertEqual(product.status, "VEGAN")

    def test_logged_in_user_sees_the_real_state(self):
        product = self.fetch("1", User())
        self.assertEqual(product.state, ProductState.TO_INVESTIGATE)
        # The stored product is left untouched.
        self.db.expire_all()
        stored = self.db.query(Product).filter(Product.ean == "1").one()
        self.assertEqual(stored.state, ProductState.TO_INVESTIGATE)

    def test_export_includes_cosmetics_to_investigate_as_maybe_vegan(self):
        self.assertIn(ProductState.TO_INVESTIGATE, EXPORTED_STATES)
        for ean in ("1", "3"):
            product = self.db.query(Product).filter(Product.ean == ean).one()
            self.assertEqual(export_status(product), "M")
        published = self.db.query(Product).filter(Product.ean == "2").one()
        self.assertEqual(export_status(published), "V")


if __name__ == "__main__":
    unittest.main()
