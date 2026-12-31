from pathlib import Path
from typing import List, Optional, Tuple

from fastapi import APIRouter, Form, Depends, HTTPException, Query, UploadFile, status, File
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, lazyload, load_only

from app.routes.dependencies import get_current_active_user, get_current_active_user_or_client, get_pagination_params, get_sort_by_params, RoleChecker
from app.routes.dependencies import include_unpublished_categories
from app.crud.product_category import category_visibility_clauses
from app.crud import product_category_crud, product_crud
from app.database.db import get_db
from app.log import get_logger
from app.models import InterestingProduct, Product, ProductCategory, User
from app.schemas.product_category import ProductCategoryDeletionPreview, ProductCategoryOut, ProductCategoryUpdate, ProductCategoryOutPaginated, ProductCategoryFilters
from app.services.file_service import file_service

log = get_logger(__name__)

router = APIRouter()


@router.get(
    "/",
    response_model=List[Optional[ProductCategoryOut]],
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(get_current_active_user_or_client)]
)
def fetch_all_product_categories(
    db: Session = Depends(get_db), include_unpublished: bool = Depends(include_unpublished_categories),
) -> List[Optional[ProductCategoryOut]]:
    """
    Fetch all product categories.

    This function fetches all product categories from the database.

    Parameters:
        db (Session): The database session.

    Returns:
        List[Optional[ProductCategoryOut]]: The list of product categories fetched from the database.
    """
    return product_category_crud.get_all(db, clauses=category_visibility_clauses(ProductCategory.id, include_unpublished))


@router.get(
    "/search",
    response_model=Optional[ProductCategoryOutPaginated],
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(get_current_active_user_or_client)]
)
def fetch_paginated_product_categories(
    db: Session = Depends(get_db),
    pagination_params: Tuple[int, int] = Depends(get_pagination_params),
    orderby_params: Tuple[str, bool] = Depends(get_sort_by_params),
    filter_params: ProductCategoryFilters = Depends(),
    include_unpublished: bool = Depends(include_unpublished_categories),
) -> Optional[ProductCategoryOutPaginated]:
    """
    Fetch many product categories with pagination.

    Parameters:
        db (Session): The database session.
        pagination_params (Tuple[int, int]): The pagination parameters (skip, limit).
        orderby_params (Tuple[str, bool]): The order by parameters (sortby, descending).

    Returns:
        ProductCategoryOutPaginated: The list of product categories with pagination data.
    """
    page, size = pagination_params
    sortby, descending = orderby_params
    categories, total = product_category_crud.get_many(
        db,
        skip=page,
        limit=size,
        order_by=sortby,
        descending=descending,
        clauses=category_visibility_clauses(ProductCategory.id, include_unpublished),
        **filter_params.model_dump(exclude_none=True)
    )
    pages = (total + size - 1) // size
    return {
        "items": categories,
        "total": total,
        "page": page,
        "size": size,
        "pages": pages
    }


@router.get(
    "/root",
    response_model=List[Optional[ProductCategoryOut]],
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(get_current_active_user_or_client)]
)
def fetch_root_categories(
    db: Session = Depends(get_db), include_unpublished: bool = Depends(include_unpublished_categories),
) -> List[Optional[ProductCategoryOut]]:
    """
    Fetch all root categories (categories without parent).

    Parameters:
        db (Session): The database session.

    Returns:
        List[Optional[ProductCategoryOut]]: The list of root categories.
    """
    return product_category_crud.get_root_categories(db, include_unpublished=include_unpublished)


@router.get(
    "/{id}",
    response_model=Optional[ProductCategoryOut],
    status_code=status.HTTP_200_OK,
)
def fetch_product_category_by_id(
    id: int, db: Session = Depends(get_db), include_unpublished: bool = Depends(include_unpublished_categories),
) -> ProductCategoryOut:
    """
    Fetches a product category by its ID.

    Parameters:
        id (int): The ID of the product category.
        db (Session): The database session.

    Returns:
        ProductCategoryOut: The fetched product category.

    Raises:
        HTTPException: If the product category is not found.
    """
    visibility = category_visibility_clauses(ProductCategory.id, include_unpublished)
    category = product_category_crud.get_one(db, ProductCategory.id == id, *visibility)
    if category is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product category with id {id} not found",
        )
    return category


@router.get(
    "/{id}/children",
    response_model=List[Optional[ProductCategoryOut]],
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(get_current_active_user_or_client)]
)
def fetch_category_children(
    id: int, db: Session = Depends(get_db), include_unpublished: bool = Depends(include_unpublished_categories),
) -> List[Optional[ProductCategoryOut]]:
    """
    Fetches all child categories of a given category.

    Parameters:
        id (int): The ID of the parent category.
        db (Session): The database session.

    Returns:
        List[Optional[ProductCategoryOut]]: The list of child categories.

    Raises:
        HTTPException: If the parent category is not found.
    """
    visibility = category_visibility_clauses(ProductCategory.id, include_unpublished)
    parent = product_category_crud.get_one(db, ProductCategory.id == id, *visibility)
    if parent is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product category with id {id} not found",
        )
    return product_category_crud.get_children(db, id, include_unpublished=include_unpublished)


def _delete_unused_category_image(db: Session, path: str | None) -> None:
    # Older category records could supply an existing image path in JSON.
    if path and Path(path).parent == file_service.product_categories_dir:
        if db.query(ProductCategory.id).filter_by(image=path).first() is None:
            file_service.delete_image(path)


def _save_category_with_image(db: Session, category: ProductCategory, file: UploadFile) -> ProductCategory:
    old_path = category.image
    new_path = file_service.save_category_image(file)
    try:
        category.image = new_path
        db.add(category)
        db.commit()
    except Exception:
        db.rollback()
        file_service.delete_image(new_path)
        raise
    _delete_unused_category_image(db, old_path)
    return category


@router.post(
    "/",
    response_model=ProductCategoryOut,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
    response_model_exclude_unset=True,
    dependencies=[Depends(RoleChecker(["contributor", "admin"]))]
)
def create_product_category(
    name: str = Form(..., min_length=1, max_length=255),
    file: UploadFile = File(..., description="Category image (JPG, PNG or WebP, max 5 MB)"),
    parent_category_id: int | None = Form(None),
    is_published: bool = Form(False, description="Visible in the app when every parent is also published."),
    db: Session = Depends(get_db),
):
    """Create a category with its image. Supply a parent ID to create a subcategory."""
    if parent_category_id is not None and db.get(ProductCategory, parent_category_id) is None:
        raise HTTPException(status_code=400, detail=f"Product category with id {parent_category_id} does not exist")
    category = ProductCategory(name=name, parent_category_id=parent_category_id, is_published=is_published)
    try:
        return _save_category_with_image(db, category, file)
    except IntegrityError as e:
        error_message = str(e.orig)
        if "unique constraint" in error_message.lower() and "name" in error_message.lower():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Product category with name {name} already exists",
            ) from e
        elif "foreign key constraint" in error_message.lower() and "parent_category_id" in error_message.lower():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Product category with id {parent_category_id} does not exist",
            ) from e
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Data integrity error: {error_message}",
            ) from e


@router.put(
    "/{id}",
    response_model=ProductCategoryOut,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(RoleChecker(["contributor", "admin"]))]
)
def update_product_category(
    id: int,
    category_update: ProductCategoryUpdate,
    db: Session = Depends(get_db),
    active_user: User = Depends(get_current_active_user),
):
    """
    Update a product category by its ID.

    Parameters:
        id (int): The ID of the product category to be updated.
        category_update (ProductCategoryUpdate): The updated category data.
        db (Session): The database session.
        active_user (User): The current active user.

    Returns:
        ProductCategoryOut: The updated product category.

    Raises:
        HTTPException: If the product category does not exist.
        HTTPException: If there is an error updating the category.
    """
    category = db.get(ProductCategory, id, with_for_update=True)
    if category is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product category with id {id} not found",
        )

    try:
        if not (category.image or "").strip():
            raise HTTPException(status_code=409, detail="Upload an image before editing this category.")
        if "image" in category_update.model_fields_set and category_update.image != category.image:
            raise HTTPException(status_code=409, detail="Use the upload endpoint to replace the category image.")
        if "parent_category_id" in category_update.model_fields_set:
            parent_id = category_update.parent_category_id
            if parent_id is None and category.parent_category_id is not None:
                if db.query(Product.id).filter_by(category_id=id).first():
                    raise HTTPException(status_code=409, detail="A subcategory assigned to products must keep a parent.")
            seen = {id}
            while parent_id is not None:
                if parent_id in seen:
                    raise HTTPException(status_code=400, detail="A category cannot be its own ancestor.")
                seen.add(parent_id)
                parent = db.get(ProductCategory, parent_id, with_for_update={"read": True})
                if parent is None:
                    raise HTTPException(status_code=400, detail=f"Parent category with id {parent_id} does not exist")
                parent_id = parent.parent_category_id

        # Check if new name already exists (if name is being updated)
        if category_update.name and category_update.name != category.name:
            existing = product_category_crud.get_by_name(
                db, category_update.name)
            if existing:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Product category with name '{category_update.name}' already exists",
                )

        category = product_category_crud.update(db, category, category_update)
    except HTTPException:
        raise
    except IntegrityError as e:
        error_message = str(e.orig)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Data integrity error: {error_message}",
        ) from e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Couldn't update product category with id {id}. Error: {str(e)}",
        ) from e
    return category


def _category_deletion_scope(db: Session, category_id: int, *, lock: bool = False):
    category = db.get(ProductCategory, category_id, with_for_update=lock)
    if category is None:
        raise HTTPException(status_code=404, detail=f"Product category with id {category_id} not found.")
    # Direct children become roots. Lock them on delete to prevent new assignments.
    children = db.query(ProductCategory.id).filter_by(parent_category_id=category_id)
    if lock:
        children = children.order_by(ProductCategory.id).with_for_update()
    child_ids = [child.id for child in children]
    products = db.query(Product).filter(Product.category_id.in_([category_id, *child_ids]))
    has_interesting = db.query(db.query(InterestingProduct.id).filter_by(category_id=category_id).exists()).scalar()
    return category, len(child_ids), products, has_interesting


@router.get("/{id}/deletion-preview", response_model=ProductCategoryDeletionPreview,
            dependencies=[Depends(RoleChecker(["admin"]))])
def preview_product_category_deletion(id: int, db: Session = Depends(get_db)):
    _, child_count, products, has_interesting = _category_deletion_scope(db, id)
    return ProductCategoryDeletionPreview(affected_product_count=products.count(), child_category_count=child_count,
                                         has_interesting_products=has_interesting)


@router.delete("/{id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(RoleChecker(["admin"]))])
def delete_product_category(
    id: int,
    expected_product_count: int = Query(0, ge=0, description="Number of regular products confirmed for uncategorization."),
    expected_child_count: int | None = Query(None, ge=0, description="Number of direct children shown in the preview."),
    db: Session = Depends(get_db),
    active_user: User = Depends(get_current_active_user),
):
    """Delete this category and clear the confirmed regular product assignments in one transaction."""
    try:
        category, child_count, products, has_interesting = _category_deletion_scope(db, id, lock=True)
        if has_interesting:
            raise HTTPException(status_code=409, detail="Reassign this category's interesting products before deletion.")
        # A concurrent editor may already hold a product lock while waiting on a category.
        affected = (products.options(lazyload("*"), load_only(Product.id, Product.category_id))
                    .order_by(Product.id).with_for_update(nowait=True).all())
        if len(affected) != expected_product_count or (expected_child_count is not None and child_count != expected_child_count):
            raise HTTPException(status_code=409, detail="Review the current category deletion preview before confirming.")
        image_path = category.image
        product_crud.clear_categories(db, affected, active_user)
        db.flush()
        product_category_crud.delete(db, category)
    except OperationalError as e:
        db.rollback()
        if e.orig.pgcode in ("55P03", "40P01"):  # lock unavailable or deadlock
            raise HTTPException(status_code=409, detail="Category assignments are being edited. Review the preview again.") from e
        raise
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(status_code=409, detail="Product category is still in use") from e
    _delete_unused_category_image(db, image_path)


@router.post("/{category_id}/upload-image", response_model=ProductCategoryOut, status_code=status.HTTP_200_OK, dependencies=[Depends(RoleChecker(["contributor", "admin"]))])
def upload_product_category_image(
    *,
    db: Session = Depends(get_db),
    category_id: int,
    file: UploadFile = File(...,
                            description="Category image (JPG, PNG, WebP max 5MB)")
):
    """Replace a category image, or supply the first image for an existing category."""
    category = db.get(ProductCategory, category_id, with_for_update=True)
    if category is None:
        raise HTTPException(status_code=404, detail=f"Product category with id {category_id} not found")
    return _save_category_with_image(db, category, file)


@router.delete("/{category_id}/image", status_code=409, deprecated=True,
               dependencies=[Depends(RoleChecker(["contributor", "admin"]))])
def delete_product_category_image(category_id: int, db: Session = Depends(get_db)):
    """Category images are required. Use the upload endpoint to replace one."""
    if db.get(ProductCategory, category_id) is None:
        raise HTTPException(status_code=404, detail=f"Product category with id {category_id} not found")
    raise HTTPException(status_code=409, detail="A category image is required. Upload a replacement image.")
