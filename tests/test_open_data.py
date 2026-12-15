"""Tests for the products database published as open data (ODbL)."""
import asyncio
import gzip
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database.base_class import Base
from app.models import Brand, Checking, InterestingProduct, Product, ProductCategory, User
from app.models.product import ProductState, ProductStatus
from app.routes.export import LICENSE, export_products_to_sqlite
from scripts.publish_open_data import DATABASE_KEY, METADATA_KEY, publish_open_data

NOW = datetime(2026, 12, 15, 3, 0, tzinfo=timezone.utc)


class FakeStorage:
    """Keeps what is uploaded instead of sending it to the bucket."""

    def __init__(self):
        self.uploads = []

    def upload_public_file(self, object_name, file, content_type, cache_control,
                           content_disposition=None):
        self.uploads.append({
            "key": object_name,
            "body": file.read(),
            "content_type": content_type,
            "cache_control": cache_control,
            "content_disposition": content_disposition,
        })
        return object_name


def read_sqlite(data: bytes, query: str) -> list:
    """The rows of a query on a SQLite file given as bytes."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as file:
        file.write(data)
    try:
        connection = sqlite3.connect(file.name)
        try:
            return connection.execute(query).fetchall()
        finally:
            connection.close()
    finally:
        os.unlink(file.name)


class OpenDataTestCase(unittest.TestCase):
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

        brand = Brand(name="Brand")
        self.db.add_all([
            Product(ean="1", name="Published", brand=brand, state=ProductState.PUBLISHED,
                    status=ProductStatus.NON_VEGAN, problem_description="Miel"),
            Product(ean="2", name="To verify", state=ProductState.CREATED,
                    status=ProductStatus.VEGAN),
        ])
        self.db.commit()
        self.storage = FakeStorage()

    def publish(self):
        return publish_open_data(self.db, self.storage, NOW)

    def test_uploads_the_database_then_its_description(self):
        self.publish()
        self.assertEqual([u["key"] for u in self.storage.uploads],
                         [DATABASE_KEY, METADATA_KEY])

    def test_the_database_is_the_app_export_gzipped(self):
        self.publish()
        database = gzip.decompress(self.storage.uploads[0]["body"])
        self.assertEqual(
            read_sqlite(database, "SELECT code, name, status, problem FROM products"),
            [("1", "Published", "R", "Miel")],
        )
        self.assertEqual(read_sqlite(database, "SELECT name FROM brands"), [("Brand",)])

    def test_the_database_carries_its_license(self):
        self.publish()
        database = gzip.decompress(self.storage.uploads[0]["body"])
        license = dict(read_sqlite(database, "SELECT key, value FROM license"))
        self.assertEqual(license["license"], "Open Database License (ODbL) 1.0")
        self.assertIn("Open Food Facts", license["attribution"])
        self.assertIn("https://321vegan.fr", license["required_notice"])
        self.assertTrue(license["attribution_guidelines"].endswith(
            "/donnees-ouvertes#mention"))
        self.assertEqual(license["generated_at"], "2026-12-15T03:00:00+00:00")

    def test_the_database_downloads_under_its_name(self):
        self.publish()
        upload = self.storage.uploads[0]
        self.assertEqual(upload["content_type"], "application/gzip")
        self.assertEqual(upload["content_disposition"],
                         'attachment; filename="321vegan-produits.db.gz"')

    def test_the_description(self):
        metadata = self.publish()
        uploaded = json.loads(self.storage.uploads[1]["body"])
        self.assertEqual(uploaded, metadata)
        self.assertEqual(metadata["updated_at"], "2026-12-15T03:00:00+00:00")
        self.assertEqual(metadata["file"], DATABASE_KEY)
        self.assertEqual(metadata["size"], len(self.storage.uploads[0]["body"]))
        self.assertEqual(metadata["products"], 1)
        self.assertEqual(metadata["brands"], 1)
        self.assertEqual(metadata["license"], LICENSE["license"])
        self.assertEqual(metadata["required_notice"], LICENSE["required_notice"])

    def test_the_app_export_carries_the_license_too(self):
        response = asyncio.run(export_products_to_sqlite(current_user=User(), db=self.db))
        self.addCleanup(os.unlink, response.path)
        connection = sqlite3.connect(response.path)
        try:
            keys = {key for (key,) in connection.execute("SELECT key FROM license")}
        finally:
            connection.close()
        self.assertTrue({"license", "attribution", "notice", "generated_at"} <= keys)


if __name__ == "__main__":
    unittest.main()
