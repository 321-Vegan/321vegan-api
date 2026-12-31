from sqlalchemy import Column, ForeignKey, Index, Integer, String, Table, func

from app.database.base_class import Base


class RetailChain(Base):
    __tablename__ = "retail_chains"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)

    __table_args__ = (Index("uq_retail_chains_name_lower", func.lower(name), unique=True),)


product_retail_chains = Table(
    "product_retail_chains", Base.metadata,
    Column("product_id", Integer, ForeignKey("products.id", ondelete="CASCADE"), primary_key=True),
    Column("retail_chain_id", Integer, ForeignKey("retail_chains.id", ondelete="RESTRICT"),
           primary_key=True, index=True),
)
