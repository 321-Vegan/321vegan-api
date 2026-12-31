"""Link shops to their retail chain, with a first list of chains."""
import json
import re
import unicodedata

from alembic import op
import sqlalchemy as sa


revision = "c41f7a90d2e6"
down_revision = "fb63f84129c0"
branch_labels = None
depends_on = None

VEGAN_GROCERY = "Épicerie végane"

# Name of the chain: the other names its shops go by
CHAINS = {
    "Aldi": [],
    "Auchan": ["My Auchan"],
    "Bio c' Bon": [],
    "Biocoop": ["Biocop", "Bicoop", "Bio Coop"],
    "Carrefour": [],
    "Casino": ["Petit Casino", "Le Petit Casino", "Géant Casino", "Hyper Casino"],
    "Colruyt": ["Colryut"],
    "Coop": [],
    "Cora": [],
    "Delhaize": ["Proxy Delhaize", "AD Delhaize", "Shop & Go"],
    "E.Leclerc": ["Leclerc"],
    VEGAN_GROCERY: [],
    "Franprix": [],
    "G20": [],
    "Grand Frais": [],
    "Intermarché": ["Intermaché"],
    "L'Eau Vive": [],
    "La Vie Claire": [],
    "Les Comptoirs de la Bio": ["Comptoirs de la Bio"],
    "Lidl": [],
    "Magasins U": ["U", "Super U", "Hyper U", "U Express", "Utile", "U'tile", "Marché U", "Système U"],
    "Marcel & Fils": ["Marcel et Fils"],
    "Match": [],
    "Migros": [],
    "Monoprix": ["Monop'"],
    "Naturalia": [],
    "Naturéo": [],
    "Netto": [],
    "NOUS anti-gaspi": [],
    "Picard": [],
    "Proxi": [],
    "Satoriz": [],
    "So.bio": ["SoBio"],
    "Spar": [],
    "Vival": [],
}


# Frozen copy of app/crud/retail_chain.py, as it was for this migration
def _normalize(name: str) -> str:
    decomposed = unicodedata.normalize("NFKD", name.lower().replace("œ", "oe"))
    letters = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(re.findall(r"[a-z0-9]+", letters))


def _match(name: str, chain_ids: dict[str, int]) -> int | None:
    normalized = _normalize(name)
    candidates = [normalized]
    for prefix in ("centre commercial", "supermarche", "hypermarche", "magasin"):
        if normalized.startswith(prefix + " "):
            candidates.append(normalized[len(prefix) + 1:])
    for alias in sorted(chain_ids, key=len, reverse=True):
        if any(c == alias or c.startswith(alias + " ") for c in candidates):
            return chain_ids[alias]
    return None


def upgrade() -> None:
    op.add_column("retail_chains", sa.Column("aliases", sa.JSON(), nullable=False, server_default="[]"))
    op.add_column("shops", sa.Column("retail_chain_id", sa.Integer(), nullable=True))
    op.create_foreign_key("fk_shops_retail_chain_id", "shops", "retail_chains",
                          ["retail_chain_id"], ["id"], ondelete="SET NULL")
    op.create_index("ix_shops_retail_chain_id", "shops", ["retail_chain_id"])

    connection = op.get_bind()
    chain_ids = {}
    for name, aliases in CHAINS.items():
        # A chain already entered by hand is completed
        chain_id = connection.execute(sa.text("""
            INSERT INTO retail_chains (name, aliases) VALUES (:name, CAST(:aliases AS json))
            ON CONFLICT (lower(name)) DO UPDATE SET aliases = EXCLUDED.aliases
            RETURNING id
        """), {"name": name, "aliases": json.dumps(aliases, ensure_ascii=False)}).scalar_one()
        for alias in (name, *aliases):
            chain_ids.setdefault(_normalize(alias), chain_id)

    links = []
    for shop_id, name, shop_type in connection.execute(sa.text("SELECT id, name, shop_type FROM shops")).all():
        chain_id = _match(name, chain_ids)
        if chain_id is None and shop_type == "vegan":
            chain_id = chain_ids[_normalize(VEGAN_GROCERY)]
        if chain_id is not None:
            links.append({"shop_id": shop_id, "chain_id": chain_id})
    if links:
        connection.execute(sa.text("UPDATE shops SET retail_chain_id = :chain_id WHERE id = :shop_id"), links)


def downgrade() -> None:
    op.drop_index("ix_shops_retail_chain_id", table_name="shops")
    op.drop_constraint("fk_shops_retail_chain_id", "shops", type_="foreignkey")
    op.drop_column("shops", "retail_chain_id")
    # The chains themselves go with their table, in 74e6a9d02b13
    op.drop_column("retail_chains", "aliases")
