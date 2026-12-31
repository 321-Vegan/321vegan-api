from typing import Optional
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.crud.base import CRUDRepository
from app.models.product_category import ProductCategory


def category_visibility_clauses(category_id_column, include_unpublished: bool):
    """Public reads follow published links from a root, at any depth."""
    if include_unpublished:
        return ()
    categories = ProductCategory.__table__
    published = select(categories.c.id).where(
        categories.c.parent_category_id.is_(None), categories.c.is_published
    ).cte("published_categories", recursive=True)
    published = published.union_all(
        select(categories.c.id)
        .join(published, categories.c.parent_category_id == published.c.id)
        .where(categories.c.is_published)
    )
    return (category_id_column.in_(select(published.c.id)),)


class ProductCategoryCRUDRepository(CRUDRepository):
    def get_by_name(self, db: Session, name: str) -> Optional[ProductCategory]:
        """
        Get a product category by name.

        Parameters:
            db (Session): The database session.
            name (str): The name of the category.

        Returns:
            Optional[ProductCategory]: The category found by name, or None if not found.
        """
        return self.get_one(db, self._model.name == name)

    def get_children(self, db: Session, category_id: int, *, include_unpublished: bool = False) -> list[ProductCategory]:
        visibility = category_visibility_clauses(ProductCategory.id, include_unpublished)
        return self.get_all(db, clauses=(ProductCategory.parent_category_id == category_id, *visibility))

    def get_root_categories(self, db: Session, *, include_unpublished: bool = False) -> list[ProductCategory]:
        visibility = category_visibility_clauses(ProductCategory.id, include_unpublished)
        return self.get_all(db, clauses=(ProductCategory.parent_category_id.is_(None), *visibility))


product_category_crud = ProductCategoryCRUDRepository(model=ProductCategory)
