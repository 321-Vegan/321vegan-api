"""Shop reviews: a rating alone is approved, a comment waits for moderation."""
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database.base_class import Base
from app.models import ScanEvent, Shop, User
from app.models.product_found_report import ProductFoundReport
from app.models.product_not_found_report import ProductNotFoundReport
from app.models.shop_review import ShopReview, ShopReviewStatus
from app.routes.shop_review import create_review, update_review
from app.schemas.shop_review import ShopReviewCreate, ShopReviewUpdate


class ShopReviewModerationTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
        )
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            Base.metadata.create_all(connection, tables=[
                # Shop eager-loads its scan events and product reports
                User.__table__, Shop.__table__, ShopReview.__table__, ScanEvent.__table__,
                ProductFoundReport.__table__, ProductNotFoundReport.__table__,
            ])
        self.db = Session(engine, autoflush=False)
        self.addCleanup(self.db.close)
        self.user = User(nickname="owner", email="owner@example.com",
                         password="test", is_active=True)
        self.db.add(self.user)
        self.db.commit()
        self.shop = Shop(name="Épicerie", latitude=48.85, longitude=2.35,
                         created_by=self.user.id)
        self.db.add(self.shop)
        self.db.commit()

    def create(self, **fields):
        return create_review(
            ShopReviewCreate(shop_id=self.shop.id, rating=4, **fields),
            db=self.db, current_user=self.user,
        )

    def update(self, review, **fields):
        return update_review(
            review.id, ShopReviewUpdate(**fields), db=self.db, current_user=self.user,
        )

    def test_rating_alone_is_approved(self):
        self.assertEqual(self.create().status, ShopReviewStatus.APPROVED)

    def test_blank_comment_is_approved_and_cleared(self):
        review = self.create(comment="   ")
        self.assertEqual(review.status, ShopReviewStatus.APPROVED)
        self.assertIsNone(review.comment)

    def test_comment_is_pending(self):
        review = self.create(comment="  Super choix  ")
        self.assertEqual(review.status, ShopReviewStatus.PENDING)
        self.assertEqual(review.comment, "Super choix")

    def test_new_comment_goes_back_to_moderation(self):
        review = self.update(self.create(), rating=5, comment="Super choix")
        self.assertEqual(review.status, ShopReviewStatus.PENDING)

    def test_rating_change_keeps_status(self):
        review = self.update(self.create(), rating=2, comment=None)
        self.assertEqual(review.status, ShopReviewStatus.APPROVED)
        self.assertEqual(review.rating, 2)

    def test_rating_change_keeps_pending_comment_pending(self):
        review = self.update(self.create(comment="Super choix"),
                             rating=2, comment="Super choix")
        self.assertEqual(review.status, ShopReviewStatus.PENDING)

    def test_removed_comment_is_approved(self):
        review = self.update(self.create(comment="Super choix"), rating=4, comment="")
        self.assertEqual(review.status, ShopReviewStatus.APPROVED)
        self.assertIsNone(review.comment)

    def test_rating_cannot_be_cleared(self):
        review = self.update(self.create(), rating=None)
        self.assertEqual(review.rating, 4)


if __name__ == "__main__":
    unittest.main()
