from pydantic import BaseModel, Field
from typing import List, Optional
from fastapi import Query
from datetime import datetime, timezone


class ProductCategory(BaseModel):
    id: int
    name: str
    is_published: bool
    category_tree: list[str] = []
    image: Optional[str] = None


class ProductCategoryBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    parent_category_id: Optional[int] = None
    image: Optional[str] = None


class ProductCategoryUpdate(BaseModel):
    is_published: bool = Field(default=False, description="Publish or unpublish this category. Omit to keep its current status.")
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    parent_category_id: Optional[int] = None
    image: Optional[str] = Field(None, description="Current image path. Use the upload endpoint to replace it.")


class ProductCategoryInDB(ProductCategoryBase):
    id: int
    is_published: bool
    created_at: datetime
    updated_at: datetime


class ProductCategoryOut(ProductCategoryInDB):
    parent: Optional[ProductCategory] = None
    parent_category_name: Optional[str] = None
    category_tree: list[str] = []
    image: Optional[str] = None

    class Config:
        from_attributes = True
        json_encoders = {
            datetime: lambda v: v.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f%z"),
        }


class ProductCategoryOutPaginated(BaseModel):
    items: list[ProductCategoryOut]
    total: int
    page: int
    size: int
    pages: int


class ProductCategoryDeletionPreview(BaseModel):
    affected_product_count: int
    child_category_count: int
    has_interesting_products: bool


class ProductCategoryFilters(BaseModel):
    name: Optional[str] = None
    name__ilike: Optional[str] = None
    name__contains: Optional[str] = None
    name__lookalike: Optional[str] = None
    name__in: Optional[List[str]] = Field(Query(None))
    name__iin: Optional[List[str]] = Field(Query(None))
    parent_category_id: Optional[int] = None
    parent___name__contains: Optional[str] = None
    parent___name__lookalike: Optional[str] = None
    created_at: Optional[str] = None
    created_at__gt: Optional[str] = None
