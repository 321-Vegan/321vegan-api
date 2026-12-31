from sqlalchemy import BigInteger, Boolean, CheckConstraint, Column, Integer, String, ForeignKey, DateTime, Table, false
from sqlalchemy.orm import relationship
from datetime import datetime
from app.database.base_class import Base


vegandex_cache_revision = Table(
    "vegandex_cache_revision", Base.metadata,
    Column("revision", BigInteger, primary_key=True, autoincrement=False),
)


class ProductCategory(Base):
    __tablename__ = "product_categories"
    __table_args__ = (
        CheckConstraint("image IS NOT NULL AND trim(image) <> ''", name="ck_product_categories_image_required"),
    )

    id = Column(Integer, primary_key=True, index=True)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)
    name = Column(String, nullable=False, unique=True, index=True)
    parent_category_id = Column(Integer, ForeignKey(
        "product_categories.id"), nullable=True)
    image = Column(String, nullable=True)
    is_published = Column(Boolean, nullable=False, server_default=false())

    # Self-referential relationship for hierarchical categories
    parent = relationship(
        "ProductCategory", back_populates="children", remote_side=[id])
    children = relationship("ProductCategory", back_populates="parent")

    # Relationship with interesting products
    interesting_products = relationship(
        "InterestingProduct", back_populates="category")

    @property
    def parent_category_name(self) -> str | None:
        """Get the parent category name if it exists"""
        return self.parent.name if self.parent else None

    @property
    def category_tree(self) -> list:
        """Get the full category tree from root to this category"""
        if self.parent:
            return self.parent.category_tree + [self.name]
        return [self.name]

    @property
    def nb_interesting_products(self) -> int:
        """Return the number of interesting_products made by the user"""
        return len(self.interesting_products) if self.interesting_products else 0
