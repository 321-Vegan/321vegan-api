"""Products seen at a shop: only those still in the Vegandex are returned."""
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.crud.shop import shop_crud
from app.database.base_class import Base
from app.models import (
    Brand, Checking, InterestingProduct, Product, ProductCategory, ScanEvent, Shop, User,
)
from app.models.product_found_report import ProductFoundReport
from app.models.product_not_found_report import ProductNotFoundReport
from app.models.shop_review import ShopReview


class ShopProductsTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
        )
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            Base.metadata.create_all(connection, tables=[
                User.__table__, Brand.__table__, ProductCategory.__table__,
                InterestingProduct.__table__, Product.__table__, Checking.__table__,
                Shop.__table__, ShopReview.__table__, ScanEvent.__table__,
                ProductFoundReport.__table__, ProductNotFoundReport.__table__,
            ])
        self.db = Session(engine)
        self.addCleanup(self.db.close)

        user = User(nickname="owner", email="owner@example.com", password="test", is_active=True)
        self.category = ProductCategory(name="Steaks", image="steaks.webp", is_published=True)
        self.shop = Shop(name="Épicerie", latitude=48.85, longitude=2.35)
        self.db.add_all([user, self.category, self.shop])
        self.db.flush()
        self.scanned = InterestingProduct(ean="1", name="Scanned", category=self.category)
        self.reported = InterestingProduct(ean="2", name="Reported", category=self.category)
        self.db.add_all([
            self.scanned, self.reported,
            ScanEvent(ean="1", shop_id=self.shop.id),
            ProductFoundReport(ean="2", shop_id=self.shop.id, user_id=user.id),
        ])
        self.db.commit()

    def eans(self, include_reported=True):
        summary = shop_crud.get_shop_scan_summary(
            self.db, self.shop.id, include_reported=include_reported)
        return sorted(product["ean"] for product in summary)

    def test_vegandex_products_are_returned(self):
        self.assertEqual(self.eans(), ["1", "2"])
        self.assertEqual(self.eans(include_reported=False), ["1"])

    def test_products_removed_from_the_vegandex_are_left_out_and_come_back_with_their_history(self):
        self.db.delete(self.scanned)
        self.db.delete(self.reported)
        self.db.commit()
        self.assertEqual(self.eans(), [])

        self.db.add(InterestingProduct(ean="1", name="Back", category=self.category))
        self.db.commit()
        self.assertEqual(self.eans(), ["1"])

    def test_products_of_an_unpublished_category_are_left_out(self):
        self.category.is_published = False
        self.db.commit()
        self.assertEqual(self.eans(), [])


if __name__ == "__main__":
    unittest.main()
