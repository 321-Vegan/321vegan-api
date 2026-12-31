"""Tests for the soft delete of products, and their return when posted again."""
import asyncio
import os
import sqlite3
import unittest
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.crud import product_crud
from app.database.base_class import Base
from app.models import (
    ApiClient, Brand, Checking, ErrorReport, InterestingProduct, Product,
    ProductCategory, ProductEdit, ProductLock, User,
)
from app.models.product import ProductState, ProductStatus, ProductType
from app.models.retail_chain import RetailChain, product_retail_chains
from app.routes.export import export_products_to_sqlite
from app.routes.product import (
    create_product, delete_product, fetch_product_by_ean, fetch_product_by_id,
)
from app.schemas.product import ProductCreate


@compiles(JSONB, "sqlite")
def _jsonb_as_json(_type, _compiler, **_kw):
    # The product history is stored as JSONB, which SQLite doesn't know
    return "JSON"


def _levenshtein(a, b):
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


class ProductSoftDeleteTestCase(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
        )
        self.addCleanup(engine.dispose)

        @event.listens_for(engine, "connect")
        def _register_postgres_functions(dbapi_connection, _):
            # Used by the ranked brand search, which only exists in PostgreSQL
            dbapi_connection.create_function("levenshtein", 2, _levenshtein)
            dbapi_connection.create_function("greatest", 2, max)

        with engine.begin() as connection:
            Base.metadata.create_all(connection, tables=[
                User.__table__, Brand.__table__, ProductCategory.__table__,
                InterestingProduct.__table__, Product.__table__, Checking.__table__,
                ProductEdit.__table__, ProductLock.__table__, ErrorReport.__table__,
                RetailChain.__table__, product_retail_chains,
            ])
        self.db = Session(engine)
        self.addCleanup(self.db.close)

        self.contributor = User(nickname="contributor", email="c@test", password="x")
        self.submitter = User(nickname="submitter", email="s@test", password="x",
                              nb_products_sent=0)
        self.brand = Brand(name="Brand")
        category = ProductCategory(name="Category", image="category.png")
        self.interesting = InterestingProduct(ean="1", name="Interesting", category=category)
        self.product = Product(
            ean="1", name="Old name", brand=self.brand, problem_description="Old problem",
            state=ProductState.PUBLISHED, status=ProductStatus.VEGAN,
            category=ProductCategory(name="Milk", parent=category, image="milk.png"),
            featured_photo="featured.webp", is_bio=True, retail_chains=[RetailChain(name="Market")],
            product_type=ProductType.COSMETIC, biodynamic=True,
            has_non_vegan_old_receipe=True, image="old.jpg", brand_answer="answer.jpg",
            interesting_product=self.interesting, created_at=datetime(2024, 1, 1),
        )
        self.other = Product(ean="2", name="Other", brand=self.brand,
                             state=ProductState.PUBLISHED, status=ProductStatus.VEGAN)
        self.db.add_all([self.contributor, self.submitter, self.product, self.other,
                         ErrorReport(ean="1", comment="Wrong status")])
        self.db.commit()
        self.db.add(ProductLock(product_id=self.product.id, user_id=self.contributor.id))
        self.db.commit()

    def delete(self):
        delete_product(self.product.id, db=self.db, active_user=self.contributor)
        self.db.expire_all()

    def post(self, **values):
        return create_product(
            ProductCreate(ean="1", **values), db=self.db,
            current_user_or_client=self.submitter,
        )

    def assert_not_found(self, call):
        with self.assertRaises(HTTPException) as raised:
            call()
        self.assertEqual(raised.exception.status_code, 404)

    def test_delete_keeps_the_row(self):
        self.delete()

        product = self.db.get(Product, self.product.id)
        self.assertIsNotNone(product.date_deleted)
        self.assertEqual(product.name, "Old name")
        self.assertEqual(product.image, "old.jpg")
        self.assertIsNone(product.category_id)
        self.assertEqual(product.retail_chains, [])
        self.assertEqual(product.last_modified_by, self.contributor.id)

    def test_delete_is_in_the_history(self):
        self.delete()

        edit = self.db.query(ProductEdit).one()
        self.assertEqual(edit.user_id, self.contributor.id)
        self.assertIsNone(edit.before["date_deleted"])
        self.assertIsNotNone(edit.after["date_deleted"])

    def test_delete_releases_the_lock_and_leaves_the_alternatives(self):
        self.delete()

        self.assertEqual(self.db.query(ProductLock).count(), 0)
        self.assertIsNone(self.db.get(Product, self.product.id).interesting_product_id)
        self.assertEqual(self.db.get(InterestingProduct, self.interesting.id).alternative_products, [])

    def test_deleted_product_is_hidden_everywhere(self):
        self.delete()

        self.assert_not_found(lambda: fetch_product_by_id(self.product.id, db=self.db))
        self.assert_not_found(lambda: fetch_product_by_ean("1", db=self.db, caller=ApiClient()))
        self.assertEqual([p.ean for p in product_crud.get_all(self.db)], ["2"])
        products, total = product_crud.get_many(self.db)
        self.assertEqual(([p.ean for p in products], total), (["2"], 1))
        products, total = product_crud.get_many_ranked(self.db, "brand___name", "Brand")
        self.assertEqual(([p.ean for p in products], total), (["2"], 1))
        self.assertEqual(product_crud.count(self.db), 1)
        self.assertIsNone(product_crud.get_by_id(self.db, self.product.id))
        self.assertIsNone(self.db.get(InterestingProduct, self.interesting.id).product)
        self.assertIsNone(self.db.query(ErrorReport).one().product)

    def test_deleted_product_leaves_the_app_export(self):
        self.delete()

        response = asyncio.run(export_products_to_sqlite(current_user=User(), db=self.db))
        self.addCleanup(os.unlink, response.path)
        connection = sqlite3.connect(response.path)
        try:
            codes = [code for code, in connection.execute("SELECT code FROM products")]
        finally:
            connection.close()
        self.assertEqual(codes, ["2"])

    def test_deleting_a_deleted_product_is_not_found(self):
        self.delete()

        self.assert_not_found(self.delete)

    def test_posting_it_again_brings_it_back_as_new(self):
        self.delete()

        product = self.post(name="New name", status="NON_VEGAN")

        self.assertEqual(product.id, self.product.id)
        self.assertIsNone(product.date_deleted)
        self.assertEqual(product.name, "New name")
        self.assertEqual(product.status, ProductStatus.NON_VEGAN)
        # What wasn't posted is back to its creation default: moderated again
        self.assertEqual(product.state, ProductState.CREATED)
        self.assertEqual(product.product_type, ProductType.FOOD)
        self.assertFalse(product.biodynamic)
        self.assertIsNone(product.is_bio)
        self.assertIsNone(product.brand_id)
        self.assertIsNone(product.problem_description)
        self.assertIsNone(product.has_non_vegan_old_receipe)
        self.assertEqual(product.last_modified_by, self.submitter.id)
        self.assertGreater(product.created_at, datetime.now() - timedelta(minutes=1))
        # Its photos are kept
        self.assertEqual(product.image, "old.jpg")
        self.assertEqual(product.featured_photo, "featured.webp")
        self.assertEqual(product.brand_answer, "answer.jpg")
        self.assertEqual(self.submitter.nb_products_sent, 1)
        self.assertEqual(fetch_product_by_ean("1", db=self.db, caller=ApiClient()).id, product.id)

    def test_bringing_it_back_is_in_the_history(self):
        self.delete()
        self.post(name="New name")

        restore = self.db.query(ProductEdit).order_by(ProductEdit.id.desc()).first()
        self.assertEqual(restore.user_id, self.submitter.id)
        self.assertIsNotNone(restore.before["date_deleted"])
        self.assertIsNone(restore.after["date_deleted"])
        self.assertEqual(restore.before["name"], "Old name")
        self.assertEqual(restore.after["name"], "New name")
        self.assertEqual(restore.after["state"], "CREATED")

    def test_posting_an_existing_product_is_still_a_conflict(self):
        with self.assertRaises(HTTPException) as raised:
            self.post(name="Duplicate")
        self.assertEqual(raised.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
