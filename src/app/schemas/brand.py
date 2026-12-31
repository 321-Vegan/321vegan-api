from pydantic import BaseModel, Field, field_validator, EmailStr
from fastapi import Query
from typing import List, Optional
from datetime import datetime, timezone


class BrandParent(BaseModel):
    id: int
    name: str


class Brand(BaseModel):
    id: int
    name: str
    email: Optional[EmailStr] = None
    root_email: Optional[EmailStr] = None
    contact_form_url: Optional[str] = None
    root_contact_form_url: Optional[str] = None
    boycott: Optional[bool] = False
    background: Optional[str] = None
    # Its own background, or else its closest ancestor's
    root_background: Optional[str] = None
    # The brand root_background comes from: the brand itself or an ancestor
    root_background_brand: Optional[BrandParent] = None
    parent: Optional[BrandParent] = None

    @field_validator('boycott', mode='before')
    @classmethod
    def set_boycott_default(cls, v):
        return False if v is None else v


class BrandBase(BaseModel):
    name: Optional[str] = None
    email: Optional[EmailStr] = None
    contact_form_url: Optional[str] = None
    parent_id: Optional[int] = None
    logo_path: Optional[str] = None
    boycott: Optional[bool] = False
    background: Optional[str] = None

    @field_validator('email', 'contact_form_url', 'background', mode='before')
    @classmethod
    def blank_as_none(cls, v):
        # Stored as NULL, so that the brand inherits its parent's
        if isinstance(v, str) and not v.strip():
            return None
        return v


class BrandCreate(BrandBase):
    pass


class BrandUpdate(BrandBase):
    pass


class BrandMerge(BaseModel):
    # The duplicate merged into the brand of the route, then deleted
    source_id: int


class BrandInDB(BrandBase):
    id: int
    created_at: datetime
    updated_at: datetime


class BrandOut(BaseModel):
    id: int
    created_at: datetime
    updated_at: datetime
    name: str
    email: Optional[EmailStr] = None
    root_email: Optional[EmailStr] = None
    contact_form_url: Optional[str] = None
    root_contact_form_url: Optional[str] = None
    logo_path: Optional[str] = None
    boycott: Optional[bool] = False
    parent: Optional[Brand] = None
    score: Optional[float] = None
    background: Optional[str] = None
    # Its own background, or else its closest ancestor's
    root_background: Optional[str] = None
    # The brand root_background comes from: the brand itself or an ancestor
    root_background_brand: Optional[BrandParent] = None

    @field_validator('boycott', mode='before')
    @classmethod
    def set_boycott_default(cls, v):
        return False if v is None else v

    class Config:
        from_attributes = True
        json_encoders = {
            datetime: lambda v: v.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f%z"),
        }


class BrandOutPaginated(BaseModel):
    items: List[BrandOut]
    total: int
    page: int
    size: int
    pages: int


class BrandFilters(BaseModel):
    name: Optional[str] = None
    name__ilike: Optional[str] = None
    name__contains: Optional[str] = None
    name__lookalike: Optional[str] = None
    name__in: Optional[List[str]] = Field(Query(None))
    name__iin: Optional[List[str]] = Field(Query(None))
    parent_id: Optional[int] = None
    parent___name__contains: Optional[str] = None
    parent___name__lookalike: Optional[str] = None
    boycott: Optional[bool] = None


class BrandLookalikeFilter(BaseModel):
    name: str = Field(Query(..., min_length=1))


class BrandEanSuggestion(BrandOut):
    # The number of the brand's products sharing the EAN prefix
    product_count: int
    # The EAN prefix length the suggestion matched on
    prefix_length: int
