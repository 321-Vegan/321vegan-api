from pydantic import BaseModel, Field, model_validator
from fastapi import Query
from typing import List, Literal, Optional
from app.schemas.brand import Brand
from app.schemas.checking import CheckingOutForProduct
from app.schemas.retail_chain import RetailChainOut
from datetime import datetime, timezone


class Product(BaseModel):
    id: int
    ean: str
    name: Optional[str] = None


class ProductBase(BaseModel):
    ean: str = Field(..., min_length=1)
    name: Optional[str] = None
    description: Optional[str] = None
    problem_description: Optional[str] = None
    brand_id: Optional[int] = None
    status: Optional[str] = None
    product_type: Optional[str] = None
    biodynamic: Optional[bool] = None
    state: Optional[str] = None
    has_non_vegan_old_receipe: Optional[bool] = None
    last_modified_by: Optional[int] = None
    image: Optional[str] = None
    brand_answer: Optional[str] = None
    interesting_product_id: Optional[int] = None
    category_id: Optional[int] = Field(None, description="A Vegandex category ID, at any level. A vegan product is then an alternative and needs a featured photo first: create it uncategorized, upload the photo, then assign the category. Send null to clear the category.")
    is_bio: Optional[bool] = None
    retail_chain_ids: list[int] = Field(default_factory=list)


class ProductCreate(ProductBase):
    user_id: Optional[int] = None


class ProductUpdate(ProductBase):
    pass


class ProductCatalogUpdate(BaseModel, extra="forbid"):
    """What the alternatives need about a product, edited without resubmitting its barcode."""
    category_id: Optional[int] = None
    is_bio: Optional[bool] = None
    retail_chain_ids: list[int] = Field(default_factory=list)

    @model_validator(mode="after")
    def require_a_field(self):
        if not self.model_fields_set:
            raise ValueError("Nothing to update")
        return self


class ProductFile(BaseModel):
    image: Optional[str] = None
    featured_photo: Optional[str] = None


class ProductBrandAnswerFile(BaseModel):
    brand_answer: Optional[str] = None


class ProductInDB(ProductBase):
    id: int
    created_at: datetime
    updated_at: datetime
    created_from_off: bool


class ProductOut(BaseModel):
    id: int
    created_at: datetime
    updated_at: datetime
    ean: str
    name: Optional[str] = None
    description: Optional[str] = None
    problem_description: Optional[str] = None
    brand: Optional[Brand] = None
    status: str
    product_type: str
    biodynamic: bool
    state: str
    created_from_off: bool
    checkings: List[CheckingOutForProduct]
    has_non_vegan_old_receipe: Optional[bool] = None
    last_requested_on: Optional[datetime] = None
    last_requested_by: Optional[str] = None
    image: Optional[str] = None
    brand_answer: Optional[str] = None
    category_id: Optional[int] = None
    is_bio: Optional[bool] = None
    featured_photo: Optional[str] = None
    retail_chains: list[RetailChainOut] = Field(default_factory=list)

    class Config:
        from_attributes = True
        json_encoders = {
            datetime: lambda v: v.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f%z"),
        }


class ProductEditOut(BaseModel):
    """A product history entry: before is empty for the creation."""
    id: int
    product_id: int
    user_id: Optional[int] = None
    user_nickname: Optional[str] = None
    before: dict
    after: dict
    created_at: datetime

    class Config:
        from_attributes = True
        json_encoders = {
            datetime: lambda v: v.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f%z"),
        }


class ProductLockOut(BaseModel):
    """The contributor holding the validation lock of a product."""
    locked_by: str
    locked_at: datetime

    class Config:
        json_encoders = {
            datetime: lambda v: v.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f%z"),
        }


class ProductOutPaginated(BaseModel):
    items: List[ProductOut]
    total: int
    page: int
    size: int
    pages: int


class ProductOutCount(BaseModel):
    total: int


class ProductFilters(BaseModel):
    category_id: Optional[int] = None
    is_bio: Optional[bool] = None
    retail_chain_id: Optional[int] = None
    # The alternatives (vegan products filed in a category) with something to fill in
    catalog_missing: Optional[Literal["bio", "retail_chains", "any"]] = None
    # A barcode, or words of the name and the brand: the results are ranked
    search: Optional[str] = None
    ean: Optional[str] = None
    ean__ne: Optional[str] = None
    name: Optional[str] = None
    name__ilike: Optional[str] = None
    name__contains: Optional[str] = None
    brand: Optional[str] = None
    brand___name__contains: Optional[str] = None
    brand___name__lookalike: Optional[str] = None
    brand___id: Optional[str] = None
    status: Optional[str] = None
    product_type: Optional[str] = None
    product_type__in: Optional[List[str]] = Field(Query(None))
    state: Optional[str] = None
    state__in: Optional[List[str]] = Field(Query(None))
    created_at: Optional[str] = None
    created_at__gt: Optional[str] = None
    updated_at__gt: Optional[str] = None
    last_requested_by__contains: Optional[str] = None
    # How the brand (or a parent brand) can be contacted
    brand_contact: Optional[Literal["email", "form", "none"]] = None
