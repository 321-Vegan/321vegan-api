"""Tests for the link between shops and retail chains."""
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.crud.retail_chain import build_chain_matcher, retail_chain_crud
from app.crud.shop import shop_crud
from app.database.base_class import Base
from app.models import Product, RetailChain, Shop
from app.models.retail_chain import product_retail_chains
from app.schemas.shop import ShopCreate, ShopUpdate


class ChainMatcherTests(unittest.TestCase):
    def setUp(self):
        self.match = build_chain_matcher([
            RetailChain(id=1, name="Magasins U", aliases=["Super U", "U'tile", "U"]),
            RetailChain(id=2, name="E.Leclerc", aliases=["Leclerc"]),
            RetailChain(id=3, name="Monoprix", aliases=["Monop'"]),
            RetailChain(id=4, name="Carrefour", aliases=[]),
            RetailChain(id=5, name="Carrefour Bio", aliases=None),
            RetailChain(id=6, name="Match", aliases=[]),
        ])

    def test_accents_case_and_punctuation_are_ignored(self):
        for name, chain in {
            "SUPER U - Dol-de-Bretagne": 1, "U'tile Haguenau": 1, "E-Leclerc Express": 2, "E. Leclerc": 2,
            "Monop’ Daily": 3, "Centre Commercial E.Leclerc": 2, "Supermarché Match": 6,
        }.items():
            self.assertEqual(self.match(name), chain, name)

    def test_only_whole_words_at_the_start_count(self):
        for name in ("Tabac du Carrefour", "Carrefours", "Utopia", "Magasin inconnu", "", None):
            self.assertIsNone(self.match(name), name)

    def test_the_longest_name_wins(self):
        self.assertEqual(self.match("Carrefour Bio Lyon"), 5)
        self.assertEqual(self.match("Carrefour City Lyon"), 4)


class ShopChainTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        # Not every table: SQLite has no ARRAY type
        Base.metadata.create_all(engine, tables=[Base.metadata.tables[name] for name in (
            "users", "brands", "product_categories", "interesting_products", "products", "checkings",
            "retail_chains", "product_retail_chains", "shops", "shop_reviews", "scan_events",
            "product_not_found_reports", "product_found_reports",
        )])
        self.db = Session(engine, autoflush=False)
        self.addCleanup(self.db.close)
        self.biocoop = self.save(RetailChain(), "Biocoop")

    def save(self, chain, name, aliases=None):
        return retail_chain_crud.save(self.db, chain, name=name, aliases=aliases)

    def shop(self, name):
        return shop_crud.create(self.db, ShopCreate(name=name, latitude=48, longitude=2))

    def test_a_new_shop_gets_its_chain(self):
        self.assertEqual(self.shop("Biocoop Aquarius").retail_chain_id, self.biocoop.id)
        self.assertIsNone(self.shop("Épicerie du coin").retail_chain_id)

    def test_a_corrected_name_corrects_the_chain(self):
        shop = self.shop("Bicoop")
        shop_crud.update(self.db, shop, ShopUpdate(name="Biocoop"))
        self.assertEqual(shop.retail_chain_id, self.biocoop.id)

    def test_a_chosen_chain_is_kept(self):
        shop = self.shop("Le Pois Chiche")
        shop_crud.update(self.db, shop, ShopUpdate(name="Le Pois Chiche", retail_chain_id=self.biocoop.id))
        shop_crud.update(self.db, shop, ShopUpdate(name="Le Pois Chiche Lyon"))
        self.save(RetailChain(), "Le Pois Chiche")
        self.db.refresh(shop)
        self.assertEqual(shop.retail_chain_id, self.biocoop.id)

    def test_shops_follow_the_names_of_the_chains(self):
        shop = self.shop("Satoriz Voiron")
        chain = self.save(RetailChain(), "Satoriz")
        self.db.refresh(shop)
        self.assertEqual(shop.retail_chain_id, chain.id)
        # A name added by mistake, then removed
        other = self.shop("Bio Planet")
        self.save(chain, "Satoriz", ["Bio Planet"])
        self.db.refresh(other)
        self.assertEqual(other.retail_chain_id, chain.id)
        self.save(chain, "Satoriz", [])
        self.db.refresh(other)
        self.assertIsNone(other.retail_chain_id)

    def test_editing_only_the_name_keeps_the_aliases(self):
        self.save(self.biocoop, "Biocoop", ["Biocop"])
        self.save(self.biocoop, "Biocoop France")
        self.assertEqual(self.biocoop.aliases, ["Biocop"])

    def test_the_list_counts_shops_and_products(self):
        self.shop("Biocoop A")
        deleted = self.shop("Biocoop B")
        shop_crud.soft_delete(self.db, deleted)
        product = Product(ean="1")
        self.db.add(product)
        self.db.flush()
        self.db.execute(product_retail_chains.insert().values(
            product_id=product.id, retail_chain_id=self.biocoop.id))
        [chain] = retail_chain_crud.get_all_with_counts(self.db)
        self.assertEqual((chain.shop_count, chain.product_count), (1, 1))


if __name__ == "__main__":
    unittest.main()
