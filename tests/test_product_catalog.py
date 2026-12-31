"""Run with RUN_POSTGRES_CATALOG_TESTS=1. Each test rolls back its own schema."""
import os
import unittest
from importlib import import_module
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema

from app.database.db import get_db
from app.database.session import SQLALCHEMY_DATABASE_URL
from app.models import Base, ProductCategory, User
from app.models.user import UserRole
from app.routes import interesting_product_router, product_category_router, product_router, retail_chain_router
from app.routes.interesting_product import _interesting_products_cache
from app.services.file_service import file_service
from app.services.s3_file_manager import s3_file_manager
from app.security import create_access_token


def image_file():
    photo = BytesIO()
    Image.new("RGB", (3, 3)).save(photo, format="PNG")
    return {"file": ("photo.png", photo.getvalue(), "image/png")}


@unittest.skipUnless(os.getenv("RUN_POSTGRES_CATALOG_TESTS") == "1", "requires PostgreSQL")
class ProductCatalogTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(SQLALCHEMY_DATABASE_URL)
        self.addCleanup(engine.dispose)
        self.connection = engine.connect()
        self.addCleanup(self.connection.close)
        transaction = self.connection.begin()
        self.addCleanup(transaction.rollback)
        schema = "catalog_test_" + uuid4().hex
        self.connection.execute(CreateSchema(schema))
        self.sql = self.connection.exec_driver_sql
        self.sql(f"SET LOCAL search_path TO {schema}")

    def test_backfill_requires_exact_ean_agreement_subcategory_and_photo(self):
        self.sql("CREATE TABLE product_categories (id integer PRIMARY KEY, parent_category_id integer)")
        self.sql("INSERT INTO product_categories VALUES (1,3), (2,3), (3,NULL)")
        self.sql("CREATE TABLE interesting_products (ean varchar, category_id integer)")
        self.sql("INSERT INTO interesting_products VALUES ('001',1),('001',1),('2',1),('2',2),('3',3),('4',1)")
        self.sql("CREATE TABLE products (id serial PRIMARY KEY, ean varchar UNIQUE)")
        self.sql("INSERT INTO products (ean) VALUES ('001'), ('1'), ('2'), ('3'), ('4')")
        migration = import_module("src.alembic.versions.74e6a9d02b13_add_product_catalog_fields")
        with Operations.context(MigrationContext.configure(self.connection)):
            migration.upgrade()
            self.assertEqual(self.sql("SELECT count(category_id) FROM products").scalar_one(), 0)
            self.sql("UPDATE products SET featured_photo = 'photo.webp' WHERE ean <> '4'")
            migration._backfill_product_categories()
            self.assertEqual(self.sql("SELECT ean, category_id FROM products WHERE category_id IS NOT NULL").all(),
                             [("001", 1)])

    def test_migrations_keep_legacy_categories_live_and_require_images_for_new_drafts(self):
        self.sql("CREATE TABLE product_categories (id integer PRIMARY KEY, image varchar)")
        self.sql("CREATE TABLE interesting_products (id integer PRIMARY KEY)")
        self.sql("INSERT INTO product_categories VALUES (1, NULL)")
        with Operations.context(MigrationContext.configure(self.connection)):
            import_module("src.alembic.versions.eb38de021cad_require_product_category_image").upgrade()
            import_module("src.alembic.versions.d638f92b1174_publish_product_categories").upgrade()
        self.assertTrue(self.sql("SELECT is_published FROM product_categories WHERE id=1").scalar_one())
        self.sql("UPDATE product_categories SET image='repaired.png' WHERE id=1")
        with self.assertRaises(IntegrityError), self.connection.begin_nested():
            self.sql("INSERT INTO product_categories (id, image) VALUES (2, ' ')")
        self.assertFalse(self.sql("INSERT INTO product_categories (id, image) VALUES (2, 'new.png') "
                                  "RETURNING is_published").scalar_one())

    def catalog_client(self, role=UserRole.CONTRIBUTOR):
        tables = ["api_clients", "users", "brands", "product_categories", "interesting_products", "products",
                  "retail_chains", "product_retail_chains", "checkings", "product_edits", "product_locks", "shops"]
        Base.metadata.create_all(self.connection, tables=[Base.metadata.tables[t] for t in tables])

        session = sessionmaker(self.connection, autoflush=False, join_transaction_mode="create_savepoint")

        def get_test_db():
            with session() as db:
                yield db

        with session() as db:
            editor = User(nickname="editor", role=role, email="editor@example.com", password="unused", is_active=True)
            reader = User(nickname="reader", role=UserRole.USER, email="reader@example.com", password="unused", is_active=True)
            parent = ProductCategory(name="Drinks", image="drinks.png")
            category = ProductCategory(name="Plant milks", parent=parent, image="milks.png")
            db.add_all([editor, reader, category])
            db.flush()
            self.category_id, self.root_id = category.id, parent.id
            self.editor_id, self.reader_id = editor.id, reader.id
            db.commit()

        app = FastAPI()
        app.include_router(product_router, prefix="/products")
        app.include_router(product_category_router, prefix="/product-categories")
        app.include_router(interesting_product_router, prefix="/interesting-products")
        app.include_router(retail_chain_router, prefix="/retail-chains")
        app.dependency_overrides[get_db] = get_test_db
        self.reader_headers = {"Authorization": f"Bearer {create_access_token(self.reader_id)}"}
        client = TestClient(app, headers={"Authorization": f"Bearer {create_access_token(self.editor_id)}"})
        self.addCleanup(client.close)
        return client

    def add_cached_interesting_product(self):
        self.addCleanup(_interesting_products_cache.clear)
        self.sql("ALTER TABLE product_categories DROP COLUMN is_published")
        with Operations.context(MigrationContext.configure(self.connection)):
            import_module("src.alembic.versions.d638f92b1174_publish_product_categories").upgrade()
            import_module("src.alembic.versions.fb63f84129c0_invalidate_embedded_products").upgrade()
        return self.sql("INSERT INTO interesting_products (ean, category_id, type, created_at, updated_at) "
                        "VALUES ('111', %s, 'popular', now(), now()) RETURNING id", (self.category_id,)).scalar_one()

    def test_cached_interesting_products_follow_product_deletion_and_restore(self):
        client = self.catalog_client(role=UserRole.ADMIN)
        interesting_id = self.add_cached_interesting_product()
        main = client.post("/products/", json={"ean": "111"}).json()
        alt = client.post("/products/", json={"ean": "222", "interesting_product_id": interesting_id}).json()

        def check_lists(product_id, alternatives):
            items = client.get("/interesting-products/").json()
            page = client.get("/interesting-products/search").json()
            for item in (items[0], page["items"][0]):
                self.assertEqual(item["product"] and item["product"]["id"], product_id)
                self.assertEqual(item["alternative_eans"], alternatives)

        check_lists(main["id"], ["222"])
        self.assertEqual(client.delete(f"/products/{alt['id']}").status_code, 204)
        check_lists(main["id"], [])
        self.assertEqual(client.delete(f"/products/{main['id']}").status_code, 204)
        check_lists(None, [])
        self.assertEqual(client.post("/products/", json={"ean": "111"}).status_code, 201)
        check_lists(main["id"], [])

    def test_unpublishing_a_parent_hides_its_categories_and_interesting_products(self):
        editor = self.catalog_client()
        self.add_cached_interesting_product()
        self.sql("INSERT INTO api_clients (name, api_key, is_active) VALUES ('mobile', 'catalog-test', true)")
        mobile = TestClient(editor.app, headers={"x-api-key": "catalog-test"})
        self.addCleanup(mobile.close)
        root = f"/product-categories/{self.root_id}"
        preview = {"include_unpublished": True}
        self.assertEqual(len(mobile.get("/interesting-products/").json()), 1)
        self.assertEqual(editor.put(root, json={"is_published": False}).status_code, 200)
        for endpoint in ("/product-categories/", "/interesting-products/"):
            self.assertEqual(mobile.get(endpoint).json(), [])
            self.assertEqual(mobile.get(endpoint + "search").json()["total"], 0)
            self.assertTrue(editor.get(endpoint, params=preview).json())
            self.assertEqual(mobile.get(endpoint, params=preview).status_code, 403)
            self.assertEqual(editor.get(endpoint, params=preview, headers=self.reader_headers).status_code, 403)
        for endpoint in (f"/product-categories/{self.category_id}", "/interesting-products/ean/111"):
            self.assertEqual(mobile.get(endpoint).status_code, 404)
            self.assertEqual(editor.get(endpoint, params=preview).status_code, 200)
        self.assertEqual(editor.put(root, json={"is_published": True}).status_code, 200)
        self.assertEqual(len(mobile.get("/interesting-products/").json()), 1)

    def test_only_admins_can_preview_and_delete_categories(self):
        client = self.catalog_client()
        path = f"/product-categories/{self.category_id}"
        for role in (UserRole.USER, UserRole.CONTRIBUTOR, UserRole.MODERATOR):
            self.connection.execute(update(User).where(User.id == self.editor_id).values(role=role))
            self.assertEqual(client.get(path + "/deletion-preview").status_code, 403)
            self.assertEqual(client.delete(path).status_code, 403)

    def test_deletion_requires_current_counts_and_clears_only_affected_assignments(self):
        client = self.catalog_client(role=UserRole.ADMIN)
        path = f"/product-categories/{self.category_id}"
        child = self.sql("INSERT INTO product_categories (name, image, parent_category_id) "
                         "VALUES ('Oat', 'oat.png', %s) RETURNING id", (self.category_id,)).scalar_one()
        grandchild = self.sql("INSERT INTO product_categories (name, image, parent_category_id) "
                              "VALUES ('Barista', 'barista.png', %s) RETURNING id", (child,)).scalar_one()
        for category in (self.category_id, child, grandchild):
            self.sql("INSERT INTO products (ean, category_id, featured_photo, state) VALUES (%s, %s, 'oat.jpg', 'PUBLISHED')",
                     (str(category), category))
        preview = client.get(path + "/deletion-preview").json()
        self.assertEqual(preview, {"affected_product_count": 1, "child_category_count": 1, "has_interesting_products": False})
        confirmed = {"expected_product_count": 1, "expected_child_count": 1}
        self.sql("INSERT INTO products (ean, category_id, featured_photo) VALUES ('later', %s, 'new.jpg')", (self.category_id,))
        self.assertEqual(client.delete(path, params=confirmed).status_code, 409)
        self.assertEqual(self.sql("SELECT count(category_id) FROM products").scalar_one(), 4)

        confirmed["expected_product_count"] = 2
        self.assertEqual(client.delete(path, params=confirmed).status_code, 204)
        self.assertIsNone(self.sql("SELECT parent_category_id FROM product_categories WHERE id=%s", (child,)).scalar_one())
        # The children keep their products, even the one that became a root
        self.assertEqual(self.sql("SELECT ean, category_id FROM products WHERE category_id IS NOT NULL ORDER BY id").all(),
                         [(str(child), child), (str(grandchild), grandchild)])
        self.assertEqual(self.sql("SELECT count(*) FROM product_edits WHERE user_id=%s", (self.editor_id,)).scalar_one(), 2)

    def test_interesting_product_blocks_category_deletion(self):
        client = self.catalog_client(role=UserRole.ADMIN)
        path = f"/product-categories/{self.category_id}"
        self.sql("INSERT INTO interesting_products (ean, category_id, type) VALUES ('111', %s, 'popular')", (self.category_id,))
        self.assertTrue(client.get(path + "/deletion-preview").json()["has_interesting_products"])
        self.assertEqual(client.delete(path).status_code, 409)

    def test_category_images_are_required_and_replaceable(self):
        client = self.catalog_client()
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(file_service, "upload_dir", directory))
        self.enterContext(patch.object(file_service, "product_categories_dir", directory))
        categories = "/product-categories/"
        for data in ({"name": "Snacks"}, {"name": "Juices", "parent_category_id": self.root_id}):
            self.assertEqual(client.post(categories, data=data).status_code, 422)
        parent = client.post(categories, data={"name": "Snacks"}, files=image_file()).json()
        self.assertFalse(parent["is_published"])
        category = categories + str(parent["id"])
        self.assertEqual(client.delete(category + "/image").status_code, 409)
        self.assertEqual(client.put(category, json={"image": None}).status_code, 409)
        replacement = client.post(category + "/upload-image", files=image_file())
        self.assertEqual(replacement.status_code, 200, replacement.text)
        self.assertTrue(Path(replacement.json()["image"]).is_file())
        self.assertFalse(Path(parent["image"]).exists())

    def test_featured_photo_requires_contributor_and_respects_validation_lock(self):
        client = self.catalog_client()
        product = client.post("/products/", json={"ean": "001"}).json()
        path = f"/products/{product['id']}"
        photo = path + "/featured-photo"
        with patch.object(s3_file_manager, "s3_client") as s3:
            self.assertEqual(client.post(photo, files=image_file(), headers=self.reader_headers).status_code, 403)
            self.connection.execute(update(User).where(User.id == self.reader_id).values(role=UserRole.CONTRIBUTOR))
            self.assertEqual(client.post(path + "/lock").status_code, 200)
            conflict = client.post(photo, files=image_file(), headers=self.reader_headers)
            self.assertEqual(conflict.status_code, 423)
            self.assertEqual(conflict.json()["detail"]["locked_by"], "editor")
            s3.upload_fileobj.assert_not_called()
            self.assertEqual(client.post(photo, files=image_file()).status_code, 200)
            self.assertEqual(client.delete(photo, headers=self.reader_headers).status_code, 423)
            s3.delete_object.assert_not_called()
            self.assertEqual(client.delete(photo).status_code, 204)

    def test_an_alternative_requires_a_featured_photo_and_fits_any_level(self):
        client = self.catalog_client()
        category = {"category_id": self.category_id}
        invalid = client.post("/products/", json={
            "ean": "001", "status": "VEGAN", **category, "featured_photo": "fake.webp"})
        self.assertEqual(invalid.status_code, 400)
        product = client.post("/products/", json={"ean": "001", "image": "original.webp", "status": "VEGAN"}).json()
        path = f"/products/{product['id']}"
        self.assertEqual(client.put(path, json=category).status_code, 400)
        photo = path + "/featured-photo"
        with patch.object(s3_file_manager, "s3_client") as s3:
            first = client.post(photo, files=image_file()).json()
            self.assertEqual(first["image"], "original.webp")
            self.assertTrue(first["featured_photo"].startswith(f"products/featured/{product['id']}/"))
            self.assertEqual(client.put(path, json={"category_id": self.root_id}).status_code, 200)
            self.assertEqual(client.put(path, json=category).status_code, 200)
            self.assertEqual(client.delete(photo).status_code, 409)
            s3.delete_object.assert_not_called()
            self.assertEqual(client.post(photo, files=image_file()).status_code, 200)
            self.assertEqual(s3.delete_object.call_args.kwargs["Key"], first["featured_photo"])

        root = f"/product-categories/{self.root_id}"
        child = f"/product-categories/{self.category_id}"
        self.assertEqual(client.put(root, json={"parent_category_id": self.category_id}).status_code, 400)
        self.assertEqual(client.put(child, json={"parent_category_id": None}).status_code, 200)

    def test_category_only_edits_preserve_the_latest_ean_and_publication_state(self):
        client = self.catalog_client()
        product = client.post("/products/", json={"ean": "001", "name": "Milk", "status": "VEGAN"}).json()
        path = f"/products/{product['id']}"
        # The product was corrected and published after the tool loaded it.
        self.sql("UPDATE products SET ean='002', state='PUBLISHED', featured_photo='milk.webp' WHERE id=%s", (product["id"],))
        other = self.sql("INSERT INTO product_categories (name, parent_category_id, image) "
                         "VALUES ('Juices', %s, 'juice.png') RETURNING id", (self.root_id,)).scalar_one()
        for payload in ({"category_id": self.category_id}, {"category_id": other, "ean": "002", "name": "Milk"},
                        {"category_id": None}):
            response = client.put(path, json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            current = response.json()
            self.assertEqual((current["ean"], current["state"], current["status"]), ("002", "PUBLISHED", "VEGAN"))
            self.assertEqual(client.get(path + "/history").json()[0]["after"], {"category_id": payload["category_id"]})

        for invalid in ({"name": "New"}, {"ean": None}, {"ean": ""}):
            self.assertEqual(client.put(path, json={"category_id": None, **invalid}).status_code, 422)
        self.assertEqual(client.put(path, json={}).status_code, 422)
        changed = client.put(path, json={"ean": "003", "category_id": self.category_id}).json()
        self.assertEqual(changed["state"], "WAITING_PUBLISH")

    def test_a_product_that_is_not_vegan_has_a_category_without_being_an_alternative(self):
        client = self.catalog_client()
        category = {"category_id": self.category_id}
        body = {"ean": "001", "status": "NON_VEGAN", **category}
        self.assertEqual(client.post("/products/", json=body, headers=self.reader_headers).status_code, 403)
        created = client.post("/products/", json=body)
        self.assertEqual(created.status_code, 201, created.text)
        path = f"/products/{created.json()['id']}"
        self.assertEqual(client.put(path, json={"category_id": None}).status_code, 200)
        self.assertEqual(client.put(path, json=category).json()["category_id"], self.category_id)

        def to_complete():
            return client.get("/products/search", params={"catalog_missing": "any"}).json()["total"]

        self.assertEqual(to_complete(), 0)
        # Its featured photo isn't required, so it can be removed
        self.sql("UPDATE products SET featured_photo='milk.webp'")
        with patch.object(s3_file_manager, "s3_client"):
            self.assertEqual(client.delete(path + "/featured-photo").status_code, 204)

        # The verdict can change afterwards: the photo is then to be added
        vegan = {"ean": "001", "status": "VEGAN", "is_bio": True, **category}
        self.assertEqual(client.put(path, json=vegan).status_code, 200)
        chain = client.post("/retail-chains/", json={"name": "Market"}).json()["id"]
        self.assertEqual(client.put(path, json={"retail_chain_ids": [chain]}).status_code, 200)
        self.assertEqual(to_complete(), 1)
        self.sql("UPDATE products SET featured_photo='milk.webp'")
        self.assertEqual(to_complete(), 0)
        self.assertEqual(client.delete(path + "/featured-photo").status_code, 409)

    def test_search_by_barcode_or_words_of_the_name_and_brand(self):
        client = self.catalog_client()
        brand = self.sql("INSERT INTO brands (name) VALUES (%s) RETURNING id", ("Végé 100%",)).scalar_one()
        for ean, name, brand_id in (("0012345678905", "Crème de coco", None), ("222", "Grande crème", brand),
                                    ("333", "Crème", brand), ("444", None, None)):
            self.assertEqual(client.post("/products/", json={"ean": ean, "name": name, "brand_id": brand_id}).status_code, 201)

        def search(term, **filters):
            return [p["ean"] for p in client.get("/products/search", params={"search": term, **filters}).json()["items"]]

        for barcode in ("0012345678905", "12345678905", "12 345 678 905"):
            self.assertEqual(search(barcode), ["0012345678905"], barcode)
        self.assertEqual(search("CREME"), ["333", "0012345678905", "222"])
        self.assertEqual(search("vege creme"), ["333", "222"])
        self.assertEqual(search("creme", brand___id=brand), ["333", "222"])
        self.assertEqual(search("100%"), ["333", "222"])
        self.assertEqual(search("cr_me"), [])

    def test_catalog_missing_only_concerns_filed_products(self):
        client = self.catalog_client()
        chain = client.post("/retail-chains/", json={"name": "Market"}).json()["id"]
        for ean, bio, chains in (("1", None, []), ("2", True, []), ("3", None, [chain]), ("4", False, [chain]), ("5", None, [])):
            client.post("/products/", json={"ean": ean, "is_bio": bio, "retail_chain_ids": chains})
        self.sql("UPDATE products SET category_id=%s, featured_photo='a.webp', status='VEGAN' WHERE ean <> '5'", (self.category_id,))
        for missing, eans in {"bio": {"1", "3"}, "retail_chains": {"1", "2"}, "any": {"1", "2", "3"}}.items():
            page = client.get("/products/search", params={"catalog_missing": missing}).json()
            self.assertEqual({p["ean"] for p in page["items"]}, eans, missing)
            self.assertEqual(page["total"], len(eans))

    def test_retail_chain_assignment_filters_and_history(self):
        client = self.catalog_client()
        chain = client.post("/retail-chains/", json={"name": "Market"}).json()
        second = client.post("/retail-chains/", json={"name": "Co-op"}).json()
        product = client.post("/products/", json={
            "ean": "001", "is_bio": False, "retail_chain_ids": [second["id"], chain["id"], chain["id"]],
        }).json()
        for name, expected in (("MARKET Lyon", chain["id"]), ("Chez Paul", None)):
            self.assertEqual(client.get("/retail-chains/match", params={"name": name}).json(),
                             {"retail_chain_id": expected})
        self.assertEqual([c["id"] for c in product["retail_chains"]], [chain["id"], second["id"]])
        path = f"/products/{product['id']}"
        self.sql("UPDATE products SET category_id=%s, featured_photo='milk.webp', state='PUBLISHED' WHERE id=%s",
                 (self.category_id, product["id"]))
        self.assertEqual(client.post("/products/", json={"ean": "002"}).status_code, 201)
        filters = {"retail_chain_id": chain["id"], "is_bio": "false", "category_id": self.category_id}
        self.assertEqual(client.get("/products/count", params=filters).json(), {"total": 1})
        items = client.get("/products/search", params=filters).json()["items"]
        self.assertEqual([item["ean"] for item in items], ["001"])
        self.assertEqual(client.delete(f"/retail-chains/{chain['id']}").status_code, 409)
        self.assertEqual(client.put(path, json={"ean": "001", "retail_chain_ids": [-1]}).status_code, 400)
        labelled = client.put(path, json={"is_bio": True, "retail_chain_ids": [second["id"]]}).json()
        self.assertEqual((labelled["state"], labelled["is_bio"], labelled["category_id"]),
                         ("PUBLISHED", True, self.category_id))
        cleared = client.put(path, json={"ean": "001", "category_id": None, "retail_chain_ids": []}).json()
        self.assertEqual(cleared["state"], "PUBLISHED")
        self.assertEqual(cleared["retail_chains"], [])
        edit = client.get(path + "/history").json()[0]
        self.assertEqual(edit["before"]["retail_chain_ids"], [second["id"]])
        self.assertEqual(edit["after"]["retail_chain_ids"], [])
        self.assertEqual(client.delete(f"/retail-chains/{chain['id']}").status_code, 204)
