"""Tests for brand hierarchies whose parent chain forms a cycle."""
import unittest

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database.base_class import Base
from app.models import (
    Brand, BrandCriterionScore, Category, Checking, Criterion,
    InterestingProduct, Product, ProductCategory, User,
)
from app.models.retail_chain import RetailChain, product_retail_chains
from app.routes.brand import update_brand
from app.schemas.brand import BrandOut, BrandUpdate
from app.schemas.product import ProductOut


class BrandHierarchyTestCase(unittest.TestCase):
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
                Category.__table__, Criterion.__table__, BrandCriterionScore.__table__,
            ])
        self.db = Session(engine)
        self.addCleanup(self.db.close)

        # Hierarchy: Group (email) > Subsidiary > Label
        self.group = Brand(name="Group", email="contact@group.example.com")
        self.subsidiary = Brand(name="Subsidiary", parent=self.group)
        self.label = Brand(name="Label", parent=self.subsidiary)
        self.db.add_all([self.group, self.subsidiary, self.label])
        self.db.commit()

    def make_cycle(self, brand, parent):
        # Bypasses the API check, as data already in the database may loop
        self.db.execute(
            Brand.__table__.update().where(Brand.id == brand.id).values(parent_id=parent.id)
        )
        self.db.commit()
        self.db.expire_all()

    def test_hierarchy_without_cycle(self):
        self.assertEqual(self.label.root_email, "contact@group.example.com")
        self.assertIsNone(self.label.root_contact_form_url)
        self.assertEqual(self.label.parent_name_tree, ["Label", "Subsidiary", "Group"])
        self.assertIs(self.label.root_brand, self.group)

    def test_background_inherited_from_any_ancestor(self):
        self.group.background = "Group answer"
        self.db.commit()

        self.assertEqual(self.label.root_background, "Group answer")
        self.assertIs(self.label.root_background_brand, self.group)
        self.assertIsNone(self.label.background)

    def test_closest_background_wins(self):
        self.group.background = "Group answer"
        self.subsidiary.background = "Subsidiary answer"
        self.db.commit()

        self.assertEqual(self.label.root_background, "Subsidiary answer")
        self.assertIs(self.label.root_background_brand, self.subsidiary)

        self.label.background = "Label answer"
        self.db.commit()
        self.assertEqual(self.label.root_background, "Label answer")
        self.assertIs(self.label.root_background_brand, self.label)

    def test_blank_values_are_inherited(self):
        self.group.background = "Group answer"
        self.group.contact_form_url = "https://group.example.com/contact"
        self.subsidiary.background = "  \n"
        self.subsidiary.email = ""
        self.subsidiary.contact_form_url = ""
        self.db.commit()

        self.assertEqual(self.label.root_background, "Group answer")
        self.assertIs(self.label.root_background_brand, self.group)
        self.assertEqual(self.label.root_email, "contact@group.example.com")
        self.assertEqual(self.label.root_contact_form_url, "https://group.example.com/contact")

    def test_no_background_in_the_lineage(self):
        self.assertIsNone(self.label.root_background)
        self.assertIsNone(self.label.root_background_brand)

    def test_blank_values_are_saved_as_null(self):
        update_brand(
            self.subsidiary.id,
            BrandUpdate(name="Subsidiary", parent_id=self.group.id,
                        email="", contact_form_url=" ", background="\n"),
            self.db,
        )
        self.assertIsNone(self.subsidiary.email)
        self.assertIsNone(self.subsidiary.contact_form_url)
        self.assertIsNone(self.subsidiary.background)

    def test_product_brand_serializes_its_inherited_background(self):
        self.group.background = "Group answer"
        product = Product(ean="1", name="Product", brand=self.label)
        self.db.add(product)
        self.db.commit()

        brand_out = ProductOut.model_validate(product, from_attributes=True).model_dump()["brand"]
        self.assertIsNone(brand_out["background"])
        self.assertEqual(brand_out["root_background"], "Group answer")
        self.assertEqual(
            brand_out["root_background_brand"], {"id": self.group.id, "name": "Group"},
        )

        label_out = BrandOut.model_validate(self.label, from_attributes=True).model_dump()
        self.assertEqual(label_out["root_background"], "Group answer")
        self.assertEqual(
            label_out["root_background_brand"], {"id": self.group.id, "name": "Group"},
        )

    def test_product_brand_serializes_its_parent(self):
        product = Product(ean="1", name="Product", brand=self.label)
        top_product = Product(ean="2", name="Top product", brand=self.group)
        self.db.add_all([product, top_product])
        self.db.commit()

        product_out = ProductOut.model_validate(product, from_attributes=True)
        self.assertEqual(
            product_out.model_dump()["brand"]["parent"],
            {"id": self.subsidiary.id, "name": "Subsidiary"},
        )
        top_product_out = ProductOut.model_validate(top_product, from_attributes=True)
        self.assertIsNone(top_product_out.brand.parent)

    def test_brand_being_its_own_parent(self):
        alone = Brand(name="Alone")
        self.db.add(alone)
        self.db.commit()
        self.make_cycle(alone, alone)

        self.assertIsNone(alone.root_email)
        self.assertIsNone(alone.root_contact_form_url)
        self.assertIsNone(alone.root_background)
        self.assertEqual(alone.parent_name_tree, ["Alone"])
        self.assertIs(alone.root_brand, alone)

    def test_cycle_between_ancestors(self):
        self.make_cycle(self.group, self.label)
        self.group.email = None

        self.assertIsNone(self.label.root_email)
        self.assertEqual(self.label.parent_name_tree, ["Label", "Subsidiary", "Group"])

    def test_product_of_a_brand_being_its_own_parent_serializes(self):
        alone = Brand(name="Alone")
        product = Product(ean="1", name="Product", brand=alone)
        self.db.add_all([alone, product])
        self.db.commit()
        self.make_cycle(alone, alone)

        product_out = ProductOut.model_validate(product, from_attributes=True)
        self.assertIsNone(product_out.brand.root_email)

    def test_update_refuses_the_brand_as_its_own_parent(self):
        with self.assertRaises(HTTPException) as raised:
            update_brand(self.group.id, BrandUpdate(name="Group", parent_id=self.group.id), self.db)
        self.assertEqual(raised.exception.status_code, 400)
        self.assertIsNone(self.group.parent_id)

    def test_update_refuses_a_descendant_as_parent(self):
        with self.assertRaises(HTTPException) as raised:
            update_brand(self.group.id, BrandUpdate(name="Group", parent_id=self.label.id), self.db)
        self.assertEqual(raised.exception.status_code, 400)
        self.assertIsNone(self.group.parent_id)

    def test_update_accepts_another_branch_as_parent(self):
        other = Brand(name="Other")
        self.db.add(other)
        self.db.commit()

        update_brand(self.label.id, BrandUpdate(name="Label", parent_id=other.id), self.db)
        self.assertEqual(self.label.parent_name_tree, ["Label", "Other"])


if __name__ == "__main__":
    unittest.main()
