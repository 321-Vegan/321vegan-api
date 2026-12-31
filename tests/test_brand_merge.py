"""Tests for merging a duplicate brand into another one."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database.base_class import Base
from app.models import (
    Brand, BrandCriterionScore, Category, Checking, Criterion,
    InterestingProduct, Product, ProductCategory, User,
)
from app.models.user import UserRole
from app.routes.brand import merge_brand, router as brand_router
from app.routes.dependencies import RoleChecker
from app.routes.interesting_product import _interesting_products_cache
from app.schemas.brand import BrandMerge


class BrandMergeTestCase(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
        )
        # As in PostgreSQL: deleting a brand still referenced must fail
        event.listen(engine, "connect",
                     lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            Base.metadata.create_all(connection, tables=[
                User.__table__, Brand.__table__, ProductCategory.__table__,
                InterestingProduct.__table__, Product.__table__, Checking.__table__,
                Category.__table__, Criterion.__table__, BrandCriterionScore.__table__,
            ])
        self.db = Session(engine)
        self.addCleanup(self.db.close)

        self.target = Brand(name="Alpro")
        self.source = Brand(name="alpro")
        self.db.add_all([self.target, self.source])
        self.db.commit()
        self.target_id, self.source_id = self.target.id, self.source.id

        delete_image = patch("app.routes.brand.file_service.delete_image")
        self.delete_image = delete_image.start()
        self.addCleanup(delete_image.stop)

    def merge(self):
        return merge_brand(
            self.target_id, BrandMerge(source_id=self.source_id), self.db,
            SimpleNamespace(id=1),
        )

    def brand(self, brand_id):
        self.db.expire_all()
        return self.db.get(Brand, brand_id)

    def test_products_and_interesting_products_move_to_the_target(self):
        category = ProductCategory(name="Milks", image="milks.png")
        self.db.add_all([
            category,
            Product(ean="1", name="Kept", brand=self.target),
            Product(ean="2", name="Moved", brand=self.source),
            Product(ean="3", name="Moved too", brand=self.source),
            InterestingProduct(ean="2", category=category, brand=self.source),
        ])
        self.db.commit()
        # Loaded, so deleting the source could unlink them from any brand
        self.assertEqual(len(self.source.products), 2)

        merged = self.merge()

        self.assertEqual(merged.id, self.target_id)
        self.assertIsNone(self.brand(self.source_id))
        products = self.db.query(Product).order_by(Product.ean).all()
        self.assertEqual([p.brand_id for p in products], [self.target_id] * 3)
        self.assertEqual(self.db.query(InterestingProduct).one().brand_id, self.target_id)

    def test_target_takes_the_details_it_lacks(self):
        self.target.contact_form_url = "https://alpro.test/contact"
        self.target.logo_path = "uploads/brands/brand_1_a.png"
        self.source.email = "contact@alpro.test"
        self.source.contact_form_url = "https://other.test"
        self.source.background = "Belgian brand"
        self.source.logo_path = "uploads/brands/brand_2_b.png"
        self.source.boycott = True
        self.db.commit()

        self.merge()

        target = self.brand(self.target_id)
        self.assertEqual(target.name, "Alpro")
        self.assertEqual(target.email, "contact@alpro.test")
        self.assertEqual(target.contact_form_url, "https://alpro.test/contact")
        self.assertEqual(target.background, "Belgian brand")
        self.assertEqual(target.logo_path, "uploads/brands/brand_1_a.png")
        self.assertTrue(target.boycott)
        # The target keeps its logo: the source's one is no longer used
        self.delete_image.assert_called_once_with("uploads/brands/brand_2_b.png")

    def test_target_without_logo_takes_the_source_one(self):
        self.source.logo_path = "uploads/brands/brand_2_b.png"
        self.db.commit()

        self.merge()

        self.assertEqual(self.brand(self.target_id).logo_path, "uploads/brands/brand_2_b.png")
        self.delete_image.assert_not_called()

    def test_target_keeps_its_own_score_for_a_shared_criterion(self):
        category = Category(name="Ethics")
        shared, other = Criterion(name="Shared", category=category), Criterion(name="Other", category=category)
        self.db.add_all([
            category, shared, other,
            BrandCriterionScore(brand=self.target, criterion=shared, score=4),
            BrandCriterionScore(brand=self.source, criterion=shared, score=1),
            BrandCriterionScore(brand=self.source, criterion=other, score=3),
        ])
        self.db.commit()

        self.merge()

        scores = {s.criterion.name: s.score for s in self.brand(self.target_id).criterion_scores}
        self.assertEqual(scores, {"Shared": 4, "Other": 3})
        self.assertEqual(self.db.query(BrandCriterionScore).count(), 2)

    def test_sub_brands_of_the_source_move_to_the_target(self):
        child = Brand(name="Alpro Barista", parent=self.source)
        self.db.add(child)
        self.db.commit()

        self.merge()

        self.assertEqual(self.brand(child.id).parent_id, self.target_id)

    def test_target_without_parent_takes_the_source_one(self):
        group = Brand(name="Danone")
        self.source.parent = group
        self.db.add(group)
        self.db.commit()

        self.merge()

        self.assertEqual(self.brand(self.target_id).parent_id, group.id)

    def test_target_below_the_source_takes_its_place(self):
        # Danone > alpro > Alpro Europe > Alpro: the merged brand takes the
        # place of the source, above its former parent
        group, europe = Brand(name="Danone"), Brand(name="Alpro Europe")
        self.source.parent = group
        europe.parent = self.source
        self.target.parent = europe
        self.db.add_all([group, europe])
        self.db.commit()

        self.merge()

        target = self.brand(self.target_id)
        self.assertEqual(target.parent_name_tree, ["Alpro", "Danone"])
        self.assertEqual(self.brand(europe.id).parent_name_tree, ["Alpro Europe", "Alpro", "Danone"])

    def test_target_above_the_source_keeps_its_place(self):
        self.source.parent = self.target
        self.db.commit()

        self.merge()

        self.assertIsNone(self.brand(self.target_id).parent_id)

    def test_cached_interesting_products_are_dropped(self):
        _interesting_products_cache.get_or_set("all", lambda: "stale")

        self.merge()

        self.assertEqual(_interesting_products_cache.get_or_set("all", lambda: "fresh"), "fresh")

    def test_moderators_only(self):
        route = next(r for r in brand_router.routes if r.path == "/{id}/merge")
        [check] = [d.dependency for d in route.dependencies
                   if isinstance(d.dependency, RoleChecker)]
        check(User(role=UserRole.MODERATOR))
        check(User(role=UserRole.ADMIN))
        with self.assertRaises(HTTPException) as raised:
            check(User(role=UserRole.CONTRIBUTOR))
        self.assertEqual(raised.exception.status_code, 403)

    def test_refuses_merging_a_brand_into_itself(self):
        with self.assertRaises(HTTPException) as raised:
            merge_brand(self.target_id, BrandMerge(source_id=self.target_id), self.db,
                        SimpleNamespace(id=1))
        self.assertEqual(raised.exception.status_code, 400)

    def test_unknown_source(self):
        with self.assertRaises(HTTPException) as raised:
            merge_brand(self.target_id, BrandMerge(source_id=999), self.db,
                        SimpleNamespace(id=1))
        self.assertEqual(raised.exception.status_code, 404)
        self.assertIsNotNone(self.brand(self.target_id))


if __name__ == "__main__":
    unittest.main()
