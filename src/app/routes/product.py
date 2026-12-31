import time
from uuid import uuid4
from typing import Annotated, List, Literal, Optional, Tuple
from fastapi import APIRouter, Body, Depends, HTTPException, status, File, UploadFile
from fastapi.encoders import jsonable_encoder
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.routes.dependencies import get_current_active_user, get_pagination_params, get_sort_by_params, RoleChecker, get_current_active_user_or_client
from app.crud import product_crud, product_lock_crud
from app.crud.product import InvalidProductAssignment, brand_contact_clause, catalog_missing_clause
from app.crud.user import user_crud
from app.database.db import get_db
from app.log import get_logger
from app.models import ApiClient, Product, ProductLock, User
from app.models.product import ProductState, ProductStatus
from app.models.user import UserRole
from app.schemas.product import (
    ProductBrandAnswerFile, ProductCatalogUpdate, ProductCreate, ProductEditOut,
    ProductFile, ProductFilters, ProductLockOut, ProductOut, ProductOutCount,
    ProductOutPaginated, ProductUpdate,
)
from app.services.s3_file_manager import s3_file_manager

log = get_logger(__name__)

router = APIRouter()


def _product_filters(params: ProductFilters):
    filters = params.model_dump(exclude_none=True)
    if "retail_chain_id" in filters:
        filters["retail_chains___id"] = filters.pop("retail_chain_id")
    return filters


def product_for_app(product: Product) -> ProductOut:
    """The product as the mobile app reads it (API key, no user).

    The app only keeps a product whose state is in the SQLite export and
    shows any other one as unknown. A cosmetic to investigate is shown like
    a product waiting for the brand's reply: maybe vegan, to contact.
    """
    product_out = ProductOut.model_validate(product, from_attributes=True)
    if product.state != ProductState.TO_INVESTIGATE:
        return product_out
    return product_out.model_copy(update={
        "state": ProductState.NEED_CONTACT.value,
        "status": ProductStatus.MAYBE_VEGAN.value,
    })


def _lock_out(lock: ProductLock) -> ProductLockOut:
    return ProductLockOut(locked_by=lock.user.nickname, locked_at=lock.locked_at)


def allowed_state(
    caller: User | ApiClient,
    requested: Optional[str],
    current: Optional[ProductState] = None,
) -> Optional[str]:
    """
    The state a product may get from this caller: only an admin publishes.

    - an admin: the requested state;
    - a contributor (or a moderator): any state but PUBLISHED, which waits
      for the admin (WAITING_PUBLISH), as do edits to published products
      other than its category, organic label and retail chains;
    - anyone else (a user, an API client such as the app): CREATED, the
      product waits for verification.

    Parameters:
        caller (User | ApiClient): Who creates or updates the product.
        requested (Optional[str]): The state sent, None if there is none.
        current (Optional[ProductState]): The product's state, for an update.

    Returns:
        Optional[str]: The state to save, None to leave it as it is.
    """
    if isinstance(caller, User) and caller.is_admin():
        return requested
    if not (isinstance(caller, User) and caller.has_role(UserRole.CONTRIBUTOR)):
        return ProductState.CREATED.value
    if requested == ProductState.PUBLISHED or current == ProductState.PUBLISHED:
        return ProductState.WAITING_PUBLISH.value
    return requested


def _with_allowed_state(data, schema, caller, current=None):
    """The posted data with its state limited by allowed_state. Only the
    fields the client sent stay set, so an update doesn't clobber the others
    with defaults."""
    values = data.model_dump(exclude_unset=True)
    state = allowed_state(caller, values.get("state"), current)
    if state == values.get("state"):
        return data
    values["state"] = state
    return schema(**values)


CATALOG_FIELDS = set(ProductCatalogUpdate.model_fields)


def _catalog_only_update(product: Product, update: ProductUpdate) -> bool:
    """Whether only the category, the organic label or the retail chains change:
    they don't touch the vegan verdict, so they need no review. Echoed values
    are ignored."""
    if not CATALOG_FIELDS & update.model_fields_set:
        return False
    values = update.model_dump(exclude_unset=True, exclude={*CATALOG_FIELDS, "last_modified_by"})
    return all(getattr(product, field) == value for field, value in values.items())


def _lock_conflict(lock: ProductLock) -> HTTPException:
    """The 423 error for a product locked by another user, with the lock as detail"""
    return HTTPException(
        status_code=status.HTTP_423_LOCKED,
        detail=jsonable_encoder(_lock_out(lock)),
    )


def _product_for_edit(db: Session, id: int, user: User) -> Product:
    product = product_crud.get_for_update(db, id)
    if product is None:
        raise HTTPException(status_code=404, detail=f"Product with id {id} not found")
    lock = product_lock_crud.get_live_lock(db, product)
    if lock and lock.user_id != user.id:
        raise _lock_conflict(lock)
    return product


@router.get(
    "/", response_model=List[Optional[ProductOut]], status_code=status.HTTP_200_OK, dependencies=[Depends(get_current_active_user)]
)
def fetch_all_products(db: Session = Depends(get_db)) -> List[Optional[ProductOut]]:
    """
    Fetch all products.

    This function fetches all products from the
    database.

    Parameters:
        db (Session): The database session.

    Returns:
        List[Optional[ProductOut]]: The list of products fetched from the database.
    """
    return product_crud.get_all(db)


@router.get(
    "/count", response_model=Optional[ProductOutCount], status_code=status.HTTP_200_OK, dependencies=[Depends(get_current_active_user)]
)
def fetch_count_products(
    db: Session = Depends(get_db),
    filter_params: ProductFilters = Depends(),
) -> Optional[ProductOutCount]:
    """
    Fetch how many products.

    This function fetches total product count from the
    database based on the filters parameters.

    Parameters:
        db (Session): The database session.
        filter_params (ProductFilters): The filters parameters.

    Returns:
        Optional[ProductOutCount]: The total count of products fetched from the database with filter datas.
    """
    total = product_crud.count(db, **_product_filters(filter_params))
    return {
        "total": total
    }


@router.get(
    "/search", response_model=Optional[ProductOutPaginated], status_code=status.HTTP_200_OK, dependencies=[Depends(get_current_active_user)]
)
def fetch_paginated_products(
    db: Session = Depends(get_db),
    pagination_params: Tuple[int, int] = Depends(get_pagination_params),
    orderby_params: Tuple[str, bool] = Depends(get_sort_by_params),
    filter_params: ProductFilters = Depends(),
) -> Optional[ProductOutPaginated]:
    """
    Fetch a paginated list of products with optional filters.

    If the `brand___name__lookalike` filter is provided, products are ranked by similarity to the brand name
    (exact > prefix > contains > fuzzy) and the order by parameters are ignored.
    The `search` filter also ranks the products, see ProductCRUDRepository.search.
    All other filters are applied in the database query.

    Parameters:
        db (Session): The database session.
        pagination_params (Tuple[int, int]): The pagination parameters (skip, limit).
        orderby_params (Tuple[str, bool]): The order by parameters (sortby, descending).
        filter_params (ProductFilters): The filters to apply to the products.

    Returns:
        Optional[ProductOutPaginated]: A paginated list of products, including:
            - `items`: The list of products for the current page.
            - `total`: The total number of products after filtering.
            - `page`: The current page number.
            - `size`: The number of items per page.
            - `pages`: The total number of pages.
    """
    page, size = pagination_params
    sortby, descending = orderby_params

    filter_dict = _product_filters(filter_params)
    # `brand_contact` follows the brand hierarchy, so it needs its own SQL clause
    clauses = []
    if "brand_contact" in filter_dict:
        clauses.append(brand_contact_clause(filter_dict.pop("brand_contact")))
    if "catalog_missing" in filter_dict:
        clauses.append(catalog_missing_clause(filter_dict.pop("catalog_missing")))

    if "search" in filter_dict:
        products, total = product_crud.search(
            db, filter_dict.pop("search"), skip=page, limit=size, clauses=clauses, **filter_dict
        )
    # check if `brand___name__lookalike` is in query
    elif "brand___name__lookalike" in filter_dict:
        brand_name = filter_dict.pop("brand___name__lookalike")
        products, total = product_crud.get_many_ranked(
            db, 'brand___name', brand_name, skip=page, limit=size, clauses=clauses, **filter_dict
        )
    else:
        products, total = product_crud.get_many(
            db,
            skip=page,
            limit=size,
            order_by=sortby,
            descending=descending,
            clauses=clauses,
            **filter_dict
        )
    pages = (total + size - 1) // size
    return {
        "items": products,
        "total": total,
        "page": page,
        "size": size,
        "pages": pages
    }


@router.get(
    "/{id}",
    response_model=Optional[ProductOut],
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(get_current_active_user)]
)
def fetch_product_by_id(
    id: int, db: Session = Depends(get_db)
) -> ProductOut:
    """
    Fetches a product by its ID.

    Parameters:
        id (int): The ID of the product.
        db (Session): The database session.

    Returns:
        ProductOut: The fetched product.

    Raises:
        HTTPException: If the product is not found.
    """
    product = product_crud.get_one(db, Product.id == id)
    if product is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product with id {id} not found",
        )
    return product


@router.get(
    "/{id}/history",
    response_model=List[ProductEditOut],
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(RoleChecker(["contributor", "admin"]))]
)
def fetch_product_history(
    id: int, db: Session = Depends(get_db)
) -> List[ProductEditOut]:
    """
    Fetch the creation and the changes of a product, newest first
    (contributor or admin only).

    Parameters:
        id (int): The ID of the product.
        db (Session): The database session.

    Returns:
        List[ProductEditOut]: The product history.

    Raises:
        HTTPException: If the product is not found.
    """
    if product_crud.get_one(db, Product.id == id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product with id {id} not found",
        )
    return product_crud.get_history(db, id)


@router.get("/ean/{ean}", response_model=ProductOut, status_code=status.HTTP_200_OK)
def fetch_product_by_ean(
    ean: str,
    db: Session = Depends(get_db),
    caller: User | ApiClient = Depends(get_current_active_user_or_client),
):
    """
    Fetches a product from the database based on the provided ean.

    Parameters:
        ean (str): The ean of the product.
        db (Session, optional): The database session.
        Defaults to the result of calling `get_db`.

    Returns:
        ProductOut: The product object fetched from the database.

    Raises:
        HTTPException: If no product is found with the provided ean,
            an HTTP 404 Not Found exception is raised.
        HTTPException: If the user does not have enough
            permissions to access to this endpoint.
    """
    product = product_crud.get_product_by_ean(db, ean=ean)
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Product with ean {ean} not found"
        )
    if isinstance(caller, ApiClient):
        return product_for_app(product)
    return product


@router.post(
    "/",
    response_model=ProductOut,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
    response_model_exclude_unset=True,
    dependencies=[Depends(get_current_active_user_or_client)]
)
def create_product(
    product_create: Annotated[
        ProductCreate,
        Body(
            examples=[
                {
                    "ean": "1234567890",
                    "name": "Product name",
                    "description": "Long text description",
                    "problem_description": "Long text problem description",
                    "brand_id": 1,
                    "status": 'STATUS',
                    "biodynamic": False,
                    "state": 'STATE',
                    "has_non_vegan_old_receipe": True,
                }
            ]
        ),
    ],
    db: Session = Depends(get_db),
    current_user_or_client=Depends(get_current_active_user_or_client)
):
    """
    Create a product. If a deleted product has this EAN, it's brought back
    instead, with the posted values as if it were new (same id, its history
    and photos kept). The posted state is limited by the caller's role, see
    allowed_state.

    Parameters:
        product_create (ProductCreate): The product data to be created.
        db (Session, optional): The database session.
            Defaults to Depends(get_db).

    Returns:
        ProductOut: The created product.

    Raises:
        HTTPException: If a product with same ean provided exists.
        HTTPException: If a brand provided does not exists.
        HTTPException: If a category is provided by someone who isn't a contributor.
        HTTPException: If there is an error creating
            the product in the database.
    """
    if product_create.category_id is not None and not (
            isinstance(current_user_or_client, User)
            and (current_user_or_client.is_admin() or current_user_or_client.has_role(UserRole.CONTRIBUTOR))):
        raise HTTPException(status_code=403, detail="Only a contributor can assign a product category.")
    product_create = _with_allowed_state(
        product_create, ProductCreate, current_user_or_client)
    try:
        user = None
        if isinstance(current_user_or_client, User):
            user = current_user_or_client
        elif product_create.user_id is not None:
            user = user_crud.get_one(db, User.id == product_create.user_id)
        product = product_crud.create(db, product_create, user)

    except InvalidProductAssignment as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except IntegrityError as e:
        error_message = str(e.orig)
        if "unique constraint" in error_message.lower() and "ean" in error_message.lower():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Product with EAN {product_create.ean} already exists",
            ) from e
        elif "foreign key constraint" in error_message.lower() and "brand_id" in error_message.lower():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Brand with id {product_create.brand_id} does not exist",
            ) from e
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Data integrity error: {error_message}",
            ) from e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Couldn't create product. Error: {str(e)}",
        ) from e
    return product


@router.put(
    "/{id}",
    response_model=ProductOut,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(RoleChecker(["contributor", "admin"]))]
)
def update_product(
    id: int,
    product_update: ProductUpdate | ProductCatalogUpdate,
    db: Session = Depends(get_db),
    active_user: User = Depends(get_current_active_user),
):
    """
    Update a product by its ID. Editing its category, organic label or retail
    chains preserves the publication state when no other product details change.

    Parameters:
        id (int): The ID of the product to be updated.
        product_update: The updated product data, or just category_id, is_bio or retail_chain_ids.
        db (Session, optional): The database session.
            Defaults to Depends(get_db).

    Returns:
        ProductOut: The updated product.

    Raises:
        HTTPException: If the product does not exist or
            the user does not have enough permissions.
        HTTPException: If there is an error updating
            the product in the database.
    """
    product = _product_for_edit(db, id, active_user)
    if isinstance(product_update, ProductUpdate) and not _catalog_only_update(product, product_update):
        product_update = _with_allowed_state(
            product_update, ProductUpdate, active_user, product.state)
    try:
        product = product_crud.update(db, product, product_update, active_user)
        # The work is done: release the user's lock
        product_lock_crud.unlock(db, product, active_user)
    except InvalidProductAssignment as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except IntegrityError as e:
        error_message = str(e.orig)
        reason = error_message.lower()
        if isinstance(product_update, ProductUpdate) and "unique constraint" in reason and "ean" in reason:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Product with EAN {product_update.ean} already exists",
            ) from e
        elif isinstance(product_update, ProductUpdate) and "foreign key constraint" in reason and "brand_id" in reason:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Brand with id {product_update.brand_id} does not exist",
            ) from e
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Data integrity error: {error_message}",
            ) from e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Couldn't update product with id {id}. Error: {str(e)}",
        ) from e
    return product


@router.post(
    "/{id}/lock",
    response_model=ProductLockOut,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(RoleChecker(["contributor", "admin"]))]
)
def lock_product(
    id: int,
    db: Session = Depends(get_db),
    active_user: User = Depends(get_current_active_user),
):
    """
    Take or renew the validation lock of a product, so that two
    contributors don't work on it at the same time. The lock expires
    after PRODUCT_LOCK_DURATION without being renewed.

    Parameters:
        id (int): The ID of the product to lock.
        db (Session): The database session.

    Returns:
        ProductLockOut: The lock taken by the user.

    Raises:
        HTTPException: If the product is not found.
        HTTPException: If another user holds a live lock (423),
            with this lock as detail.
    """
    product = product_crud.get_one(db, Product.id == id)
    if product is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product with id {id} not found",
        )
    lock = product_lock_crud.lock(db, product, active_user)
    if lock.user_id != active_user.id:
        raise _lock_conflict(lock)
    return _lock_out(lock)


@router.delete(
    "/{id}/lock",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(RoleChecker(["contributor", "admin"]))]
)
def unlock_product(
    id: int,
    db: Session = Depends(get_db),
    active_user: User = Depends(get_current_active_user),
):
    """
    Release the validation lock of a product. Does nothing if the
    lock is held by another user.

    Parameters:
        id (int): The ID of the product to unlock.
        db (Session): The database session.

    Raises:
        HTTPException: If the product is not found.
    """
    product = product_crud.get_one(db, Product.id == id)
    if product is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product with id {id} not found",
        )
    product_lock_crud.unlock(db, product, active_user)


@router.delete("/{id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(RoleChecker(["contributor", "admin"]))])
def delete_product(
    id: int,
    db: Session = Depends(get_db),
    active_user: User = Depends(get_current_active_user),
):
    """
    Soft-deletes a product by its ID: it disappears everywhere (app export
    included) but is kept, with its history and photos. Posting its EAN
    again brings it back.

    Parameters:
        id (int): The ID of the product to delete.
        db (Session): The database session.

    Raises:
        HTTPException: If the product with the given ID is not found.
        HTTPException: If the user does not have enough
            permissions to delete the product.
        HTTPException: If there is an error while
            deleting the product from the database.
    """
    product = product_crud.get_for_update(db, id)
    if product is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product with id {id} not found. Cannot delete.",
        )

    try:
        # The photos are kept, for when the product comes back
        product_crud.soft_delete(db, product, active_user)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Couldn't delete product with id {id}. Error: {str(e)}",
        ) from e


PhotoField = Literal["image", "featured_photo"]


def _upload_product_photo(db: Session, id: int, field: PhotoField, file: UploadFile, user: User):
    product = _product_for_edit(db, id, user)

    try:
        old_image = getattr(product, field)
        if field == "featured_photo":
            key = f"products/featured/{product.id}/{uuid4().hex}"
        else:
            key = f"product_{product.id}_{product.ean}_{time.strftime('%Y%m%d_%H%M%S')}"
        filename = s3_file_manager.upload_image(key, file)
        updated_product = product_crud.update(
            db, product, ProductFile(**{field: filename}), user, increment_modified=False)
        if old_image:
            s3_file_manager.delete_file(old_image)
        return updated_product
    except Exception as e:
        if isinstance(e, HTTPException) and e.status_code < 500:
            raise
        log.exception("Failed to upload %s for product %s", field, id)
        raise HTTPException(status_code=500, detail="Could not save the product photo.") from e


def _delete_product_photo(db: Session, id: int, field: PhotoField, user: User):
    product = _product_for_edit(db, id, user)
    if field == "featured_photo" and product.category_id is not None and product.status == ProductStatus.VEGAN:
        raise HTTPException(status_code=409, detail="Clear the product category before removing its featured photo.")

    try:
        filename = getattr(product, field)
        product_crud.update(db, product, ProductFile(**{field: None}), user, increment_modified=False)
        if filename:
            s3_file_manager.delete_file(filename)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error deleting image: {str(e)}") from e


@router.post("/{id}/image", response_model=ProductOut)
def upload_product_image(
    id: int, file: UploadFile = File(..., description="Image (JPG, PNG, WebP max 5MB)"),
    db: Session = Depends(get_db), active_user: User = Depends(get_current_active_user),
):
    return _upload_product_photo(db, id, "image", file, active_user)


@router.delete("/{id}/image", status_code=204, dependencies=[Depends(RoleChecker(["contributor", "admin"]))])
def delete_product_image(
    id: int, db: Session = Depends(get_db), active_user: User = Depends(get_current_active_user),
):
    _delete_product_photo(db, id, "image", active_user)


@router.post("/{id}/featured-photo", response_model=ProductOut, dependencies=[Depends(RoleChecker(["contributor", "admin"]))])
def upload_product_featured_photo(
    id: int, file: UploadFile = File(..., description="Image (JPG, PNG, WebP max 5MB)"),
    db: Session = Depends(get_db), active_user: User = Depends(get_current_active_user),
):
    return _upload_product_photo(db, id, "featured_photo", file, active_user)


@router.delete("/{id}/featured-photo", status_code=204, dependencies=[Depends(RoleChecker(["contributor", "admin"]))])
def delete_product_featured_photo(
    id: int, db: Session = Depends(get_db), active_user: User = Depends(get_current_active_user),
):
    _delete_product_photo(db, id, "featured_photo", active_user)


@router.post("/{id}/brand-answer", response_model=ProductOut, status_code=status.HTTP_200_OK)
def upload_product_brand_answer(
    *,
    db: Session = Depends(get_db),
    id: int,
    file: UploadFile = File(...,
                            description="Image (JPG, PNG, WebP max 5MB)"),
    active_user: User = Depends(get_current_active_user),
):
    """
    Upload a brand answer photo for a product.

    id (int): The ID of the product to be updated.
    file (UploadFile): Image file (JPG, PNG, WebP, max 5MB)
    """
    # Check if the product exists
    product = product_crud.get_one(db, Product.id == id)
    if product is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product with id {id} not found. Cannot upload file.",
        )

    try:
        old_brand_answer = product.brand_answer
        # Save the file and get the path
        filename = s3_file_manager.upload_image(
            f"product_{product.id}_{product.ean}_brand_answer_{time.strftime('%Y%m%d_%H%M%S')}", file)

        # Update the product with the new brand answer path
        product_update = ProductBrandAnswerFile(brand_answer=filename)
        updated_product = product_crud.update(
            db, product, product_update, active_user, increment_modified=False)

        # Delete the physical old brand answer image if it exists
        if old_brand_answer:
            s3_file_manager.delete_file(old_brand_answer)

        return updated_product
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error uploading image: {str(e)}"
        ) from e


@router.delete("/{id}/brand-answer", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(RoleChecker(["contributor", "admin"]))])
def delete_product_brand_answer(
    *,
    db: Session = Depends(get_db),
    id: int,
    active_user: User = Depends(get_current_active_user),
):
    """
    Delete the brand answer photo of a product.

    id (int): The ID of the product to be updated.
    """

    # Check if the product exists
    product = product_crud.get_one(db, Product.id == id)
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product with id {id} not found"
        )

    try:
        # Delete the physical file if it exists
        if product.brand_answer:
            s3_file_manager.delete_file(product.brand_answer)

        # Update the product to remove the brand answer path
        product_update = ProductBrandAnswerFile(brand_answer=None)
        product_crud.update(db, product, product_update, active_user, increment_modified=False)

    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error deleting image: {str(e)}"
        ) from e
