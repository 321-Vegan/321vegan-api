"""Tests for brand suggestions from an EAN prefix."""
import unittest

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.crud import brand_crud
from app.database.base_class import Base
from app.models import (
    Brand, BrandCriterionScore, Criterion, InterestingProduct, Product, User,
)
from app.routes.brand import suggest_brands_from_ean


class BrandEanSuggestionTestCase(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
        )
        # As in PostgreSQL: a foreign key must point to an existing row
        event.listen(engine, "connect",
                     lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            Base.metadata.create_all(connection, tables=[
                User.__table__, Brand.__table__,
                InterestingProduct.__table__, Product.__table__,
                # BrandOut reads criterion_scores, so their tables must exist
                Criterion.__table__, BrandCriterionScore.__table__,
            ])
        self.db = Session(engine)
        self.addCleanup(self.db.close)

    def add_product(self, ean, brand):
        product = Product(ean=ean, brand=brand)
        self.db.add(product)
        self.db.commit()
        return product

    def test_suggests_brand_sharing_prefix(self):
        # The queried EAN shares its 10-digit prefix with the product
        ferrero = Brand(name="Ferrero")
        self.db.add(ferrero)
        self.db.commit()
        self.add_product("3017620425025", ferrero)

        suggestions = brand_crud.suggest_by_ean(self.db, "3017620425999")

        self.assertEqual(len(suggestions), 1)
        brand, product_count, prefix_length = suggestions[0]
        self.assertIs(brand, ferrero)
        self.assertEqual(product_count, 1)
        self.assertEqual(prefix_length, 10)

    def test_shortens_prefix_until_a_match(self):
        # No product shares the 10 and 9 digit prefixes, but the 8 digit
        # one matches, so the suggestion is made on it
        ferrero = Brand(name="Ferrero")
        self.db.add(ferrero)
        self.db.commit()
        self.add_product("3017620425025", ferrero)
        self.add_product("3017620429427", ferrero)

        suggestions = brand_crud.suggest_by_ean(self.db, "3017620499999")

        self.assertEqual(len(suggestions), 1)
        brand, product_count, prefix_length = suggestions[0]
        self.assertIs(brand, ferrero)
        self.assertEqual(product_count, 2)
        self.assertEqual(prefix_length, 8)

    def test_most_matching_brand_first(self):
        # Two brands share the prefix: the one with the most matching
        # products is suggested first
        alpro = Brand(name="Alpro")
        danone = Brand(name="Danone")
        self.db.add_all([alpro, danone])
        self.db.commit()
        self.add_product("3017620411111", alpro)
        self.add_product("3017620422222", danone)
        self.add_product("3017620433333", danone)

        suggestions = brand_crud.suggest_by_ean(self.db, "3017620400000")

        self.assertEqual([brand.name for brand, _, _ in suggestions],
                         ["Danone", "Alpro"])

    def test_in_store_ean_suggests_nothing(self):
        # EANs starting with 2 are in-store codes: no suggestion is made,
        # even when products share the prefix
        carrefour = Brand(name="Carrefour")
        self.db.add(carrefour)
        self.db.commit()
        self.add_product("2400000000001", carrefour)

        suggestions = brand_crud.suggest_by_ean(self.db, "2400000000002")

        self.assertEqual(suggestions, [])

    def test_no_matching_brand_suggests_nothing(self):
        brand = Brand(name="Ferrero")
        self.db.add(brand)
        self.db.commit()
        self.add_product("3017620425025", brand)

        suggestions = brand_crud.suggest_by_ean(self.db, "9999999999999")

        self.assertEqual(suggestions, [])

    def test_ignores_products_without_a_brand(self):
        # Products with no brand can't suggest one, whatever their prefix
        self.add_product("3017620425025", None)

        suggestions = brand_crud.suggest_by_ean(self.db, "3017620425999")

        self.assertEqual(suggestions, [])

    def test_limit_of_suggestions(self):
        brands = [Brand(name=f"Brand {n}") for n in range(6)]
        self.db.add_all(brands)
        self.db.commit()
        for n, brand in enumerate(brands):
            self.add_product(f"3017620{n}11111", brand)

        suggestions = brand_crud.suggest_by_ean(self.db, "3017620900000")

        self.assertEqual(len(suggestions), 5)

    def test_route_returns_suggestions_with_counts(self):
        ferrero = Brand(name="Ferrero")
        self.db.add(ferrero)
        self.db.commit()
        self.add_product("3017620425025", ferrero)
        self.add_product("3017620429427", ferrero)

        suggestions = suggest_brands_from_ean(
            ean="3017620499999", db=self.db)

        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0].name, "Ferrero")
        self.assertEqual(suggestions[0].product_count, 2)
        self.assertEqual(suggestions[0].prefix_length, 8)

    def test_route_with_brand_having_a_parent(self):
        # A parent brand is serialized in the suggestion: validating the
        # brand directly needs from_attributes propagated to the nested
        # Brand schema, which the BrandOut config alone doesn't do
        parent = Brand(name="Ferrero Group")
        child = Brand(name="Nutella", parent=parent)
        self.db.add_all([parent, child])
        self.db.commit()
        self.add_product("3017620425025", child)

        suggestions = suggest_brands_from_ean(
            ean="3017620425999", db=self.db)

        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0].name, "Nutella")
        self.assertEqual(suggestions[0].parent.name, "Ferrero Group")


if __name__ == "__main__":
    unittest.main()
