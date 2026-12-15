"""Tests that only an admin publishes a product, whoever posts or updates it."""
import unittest

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database.base_class import Base
from app.models import (
    ApiClient, Brand, Checking, InterestingProduct, Product, ProductCategory,
    ProductEdit, ProductLock, User,
)
from app.models.product import ProductState, ProductStatus
from app.models.user import UserRole
from app.routes.product import allowed_state, create_product, update_product
from app.schemas.product import ProductCreate, ProductUpdate


@compiles(JSONB, "sqlite")
def _jsonb_as_json(_type, _compiler, **_kw):
    # The product history is stored as JSONB, which SQLite doesn't know
    return "JSON"


class AllowedStateTestCase(unittest.TestCase):
    def setUp(self):
        self.admin = User(role=UserRole.ADMIN)
        self.moderator = User(role=UserRole.MODERATOR)
        self.contributor = User(role=UserRole.CONTRIBUTOR)
        self.user = User(role=UserRole.USER)

    def test_admin_gets_any_state(self):
        for state in ("PUBLISHED", "NEED_CONTACT", "CREATED", None):
            self.assertEqual(allowed_state(self.admin, state), state)

    def test_contributors_and_moderators_publication_waits_for_the_admin(self):
        for caller in (self.contributor, self.moderator):
            self.assertEqual(allowed_state(caller, "PUBLISHED"), "WAITING_PUBLISH")

    def test_contributors_and_moderators_keep_the_other_states(self):
        for caller in (self.contributor, self.moderator):
            for state in ("CREATED", "NEED_CONTACT", "WAITING_BRAND_REPLY",
                          "TO_INVESTIGATE", "WAITING_PUBLISH", None):
                self.assertEqual(allowed_state(caller, state), state)

    def test_their_change_to_a_published_product_waits_for_the_admin(self):
        for caller in (self.contributor, self.moderator):
            for state in ("NEED_CONTACT", None):
                self.assertEqual(
                    allowed_state(caller, state, ProductState.PUBLISHED),
                    "WAITING_PUBLISH",
                )

    def test_users_and_api_clients_only_create_products_to_verify(self):
        for caller in (self.user, ApiClient()):
            for state in ("PUBLISHED", "NEED_CONTACT", "WAITING_PUBLISH", None):
                self.assertEqual(allowed_state(caller, state), "CREATED")


class ProductPublicationTestCase(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
        )
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            Base.metadata.create_all(connection, tables=[
                User.__table__, Brand.__table__, ProductCategory.__table__,
                InterestingProduct.__table__, Product.__table__, Checking.__table__,
                ProductEdit.__table__, ProductLock.__table__,
            ])
        self.db = Session(engine)
        self.addCleanup(self.db.close)

        self.admin = User(nickname="admin", email="a@test", password="x",
                          role=UserRole.ADMIN)
        self.moderator = User(nickname="moderator", email="m@test", password="x",
                              role=UserRole.MODERATOR)
        self.contributor = User(nickname="contributor", email="c@test", password="x",
                                role=UserRole.CONTRIBUTOR)
        self.user = User(nickname="user", email="u@test", password="x",
                         role=UserRole.USER)
        self.to_verify = Product(ean="1", name="To verify", state=ProductState.CREATED,
                                 status=ProductStatus.MAYBE_VEGAN)
        self.published = Product(ean="2", name="Published", state=ProductState.PUBLISHED,
                                  status=ProductStatus.VEGAN)
        self.db.add_all([self.admin, self.moderator, self.contributor, self.user,
                         self.to_verify, self.published])
        self.db.commit()

    def post(self, caller, **values):
        return create_product(
            ProductCreate(ean="9", status="VEGAN", **values), db=self.db,
            current_user_or_client=caller,
        )

    def put(self, product, caller, **values):
        return update_product(
            product.id, ProductUpdate(ean=product.ean, **values), db=self.db,
            active_user=caller,
        )

    def test_a_user_cannot_post_a_published_product(self):
        product = self.post(self.user, state="PUBLISHED")
        self.assertEqual(product.state, ProductState.CREATED)

    def test_the_app_cannot_post_a_product_shown_in_the_app(self):
        # Waiting for the brand's reply is exported to the app too
        product = self.post(ApiClient(), state="NEED_CONTACT", user_id=self.user.id)
        self.assertEqual(product.state, ProductState.CREATED)

    def test_a_product_posted_without_state_is_to_verify(self):
        product = self.post(ApiClient(), user_id=self.user.id)
        self.assertEqual(product.state, ProductState.CREATED)
        self.assertEqual(product.status, ProductStatus.VEGAN)

    def test_a_contributor_posting_a_published_product_waits_for_the_admin(self):
        product = self.post(self.contributor, state="PUBLISHED")
        self.assertEqual(product.state, ProductState.WAITING_PUBLISH)

    def test_the_admin_posts_a_published_product(self):
        product = self.post(self.admin, state="PUBLISHED")
        self.assertEqual(product.state, ProductState.PUBLISHED)

    def test_a_contributor_cannot_publish_a_product_to_verify(self):
        product = self.put(self.to_verify, self.contributor,
                           state="PUBLISHED", status="VEGAN")
        self.assertEqual(product.state, ProductState.WAITING_PUBLISH)
        self.assertEqual(product.status, ProductStatus.VEGAN)

    def test_a_moderator_cannot_publish_a_product_to_verify(self):
        product = self.put(self.to_verify, self.moderator, state="PUBLISHED")
        self.assertEqual(product.state, ProductState.WAITING_PUBLISH)

    def test_a_moderator_change_to_a_published_product_waits_for_the_admin(self):
        product = self.put(self.published, self.moderator, status="NON_VEGAN")
        self.assertEqual(product.state, ProductState.WAITING_PUBLISH)
        self.assertEqual(product.status, ProductStatus.NON_VEGAN)

    def test_a_contributor_keeps_the_brand_contact_states(self):
        product = self.put(self.to_verify, self.contributor, state="NEED_CONTACT")
        self.assertEqual(product.state, ProductState.NEED_CONTACT)

    def test_a_contributor_update_without_state_keeps_it(self):
        product = self.put(self.to_verify, self.contributor, name="New name")
        self.assertEqual(product.state, ProductState.CREATED)
        self.assertEqual(product.name, "New name")

    def test_the_admin_publishes_a_product_to_verify(self):
        product = self.put(self.to_verify, self.admin, state="PUBLISHED")
        self.assertEqual(product.state, ProductState.PUBLISHED)

    def test_the_admin_edits_a_published_product_without_unpublishing_it(self):
        product = self.put(self.published, self.admin, name="New name")
        self.assertEqual(product.state, ProductState.PUBLISHED)


if __name__ == "__main__":
    unittest.main()
