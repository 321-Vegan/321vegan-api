import re
import unicodedata
from typing import Callable, Iterable, Optional

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.crud.base import CRUDRepository
from app.models.product import Product
from app.models.retail_chain import RetailChain, product_retail_chains
from app.models.shop import Shop

# Said before the name of the chain: "Supermarché Match", "Centre Commercial E.Leclerc"
GENERIC_PREFIXES = ("centre commercial", "supermarche", "hypermarche", "magasin")

ChainMatcher = Callable[[Optional[str]], Optional[int]]


def normalize_shop_name(name: str) -> str:
    """Lowercase words without accents nor punctuation: "Monop’ Daily" → "monop daily"."""
    decomposed = unicodedata.normalize("NFKD", name.lower().replace("œ", "oe"))
    letters = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(re.findall(r"[a-z0-9]+", letters))


def build_chain_matcher(chains: Iterable[RetailChain]) -> ChainMatcher:
    """
    Build the function giving the chain id of a shop name, or None.

    A name belongs to a chain when it starts with the chain's name or one of
    its aliases, as whole words ("Carrefour City Lyon", but not "Tabac du
    Carrefour"). The longest alias wins.
    """
    chain_ids = {}
    for chain in chains:
        for alias in (chain.name, *(chain.aliases or [])):
            if normalized := normalize_shop_name(alias):
                chain_ids.setdefault(normalized, chain.id)
    aliases = sorted(chain_ids, key=len, reverse=True)

    def match(name: Optional[str]) -> Optional[int]:
        normalized = normalize_shop_name(name or "")
        candidates = [normalized]
        for prefix in GENERIC_PREFIXES:
            if normalized.startswith(prefix + " "):
                candidates.append(normalized[len(prefix) + 1:])
        for alias in aliases:
            if any(c == alias or c.startswith(alias + " ") for c in candidates):
                return chain_ids[alias]
        return None

    return match


class RetailChainCRUDRepository(CRUDRepository):
    def matcher(self, db: Session) -> ChainMatcher:
        return build_chain_matcher(db.scalars(select(RetailChain).order_by(RetailChain.id)).all())

    def get_all_with_counts(self, db: Session) -> list[RetailChain]:
        """All chains by name, with the number of shops and products linked to each."""
        shop_counts = dict(db.execute(
            select(Shop.retail_chain_id, func.count())
            .where(Shop.retail_chain_id.is_not(None), Shop.date_deleted.is_(None))
            .group_by(Shop.retail_chain_id)
        ).all())
        product_counts = dict(db.execute(
            select(product_retail_chains.c.retail_chain_id, func.count())
            .join(Product, Product.id == product_retail_chains.c.product_id)
            .where(Product.date_deleted.is_(None))
            .group_by(product_retail_chains.c.retail_chain_id)
        ).all())
        chains = db.scalars(select(RetailChain).order_by(func.lower(RetailChain.name))).all()
        for chain in chains:
            chain.shop_count = shop_counts.get(chain.id, 0)
            chain.product_count = product_counts.get(chain.id, 0)
        return list(chains)

    def save(self, db: Session, chain: RetailChain, *, name: str, aliases: Optional[list[str]]) -> RetailChain:
        """
        Create or edit a chain, and link the shops to it in the same transaction.

        Only the shops still on their automatic chain (or on none, when their
        name matched none) follow the new names: a chain chosen by a moderator
        is kept.
        """
        before = self.matcher(db)
        chain.name = name
        if aliases is not None:
            chain.aliases = aliases
        db.add(chain)
        db.flush()
        after = self.matcher(db)

        moves: dict[Optional[int], list[int]] = {}
        for shop_id, shop_name, current in db.execute(select(Shop.id, Shop.name, Shop.retail_chain_id)):
            target = after(shop_name)
            if current == before(shop_name) and target != current:
                moves.setdefault(target, []).append(shop_id)
        for target, shop_ids in moves.items():
            db.execute(
                update(Shop).where(Shop.id.in_(shop_ids)).values(retail_chain_id=target)
                .execution_options(synchronize_session=False)
            )
        db.commit()
        return chain


retail_chain_crud = RetailChainCRUDRepository(model=RetailChain)
