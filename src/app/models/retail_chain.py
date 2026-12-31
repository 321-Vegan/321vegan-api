from sqlalchemy import Column, ForeignKey, Index, Integer, JSON, String, Table, func

from app.database.base_class import Base


class RetailChain(Base):
    """A chain of shops (Biocoop, Carrefour...), whatever the format of the shop."""
    __tablename__ = "retail_chains"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    # Other names its shops go by ("Hyper U", "Utile"), to link them to the chain
    aliases = Column(JSON, nullable=False, default=list, server_default="[]")

    __table_args__ = (Index("uq_retail_chains_name_lower", func.lower(name), unique=True),)


product_retail_chains = Table(
    "product_retail_chains", Base.metadata,
    Column("product_id", Integer, ForeignKey("products.id", ondelete="CASCADE"), primary_key=True),
    Column("retail_chain_id", Integer, ForeignKey("retail_chains.id", ondelete="RESTRICT"),
           primary_key=True, index=True),
)
