"""Tests for the products SQLite export read by the mobile app."""
import asyncio
import os
import sqlite3
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database.base_class import Base
from app.models import Brand, Checking, InterestingProduct, Product, ProductCategory, User
from app.models.product import ProductState, ProductStatus, ProductType
from app.routes.export import export_products_to_sqlite


class ProductsExportTestCase(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
        )
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            Base.metadata.create_all(connection, tables=[
                User.__table__, Brand.__table__, ProductCategory.__table__,
                InterestingProduct.__table__, Product.__table__, Checking.__table__,
            ])
        self.db = Session(engine)
        self.addCleanup(self.db.close)

    def export(self):
        """The exported products as {code: product_type}."""
        response = asyncio.run(export_products_to_sqlite(current_user=User(), db=self.db))
        self.addCleanup(os.unlink, response.path)
        connection = sqlite3.connect(response.path)
        try:
            return dict(connection.execute("SELECT code, product_type FROM products"))
        finally:
            connection.close()

    def test_export_includes_the_product_type(self):
        self.db.add_all([
            Product(ean="1", name="Food", state=ProductState.PUBLISHED,
                    status=ProductStatus.VEGAN, product_type=ProductType.FOOD),
            Product(ean="2", name="Cosmetic", state=ProductState.TO_INVESTIGATE,
                    status=ProductStatus.MAYBE_VEGAN, product_type=ProductType.COSMETIC),
            Product(ean="3", name="Cleaner", state=ProductState.PUBLISHED,
                    status=ProductStatus.VEGAN, product_type=ProductType.HOUSEHOLD),
        ])
        self.db.commit()

        self.assertEqual(self.export(), {"1": "FOOD", "2": "COSMETIC", "3": "HOUSEHOLD"})

    def test_product_type_defaults_to_food(self):
        self.db.add(Product(ean="1", name="Food", state=ProductState.PUBLISHED,
                            status=ProductStatus.VEGAN))
        self.db.commit()

        self.assertEqual(self.export(), {"1": "FOOD"})


if __name__ == "__main__":
    unittest.main()
