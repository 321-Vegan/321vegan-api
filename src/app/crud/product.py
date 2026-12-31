import enum
import unicodedata
from datetime import datetime, timezone
from typing import List, Optional, Sequence, Tuple
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload
from app.log import get_logger
from app.crud.base import CRUDRepository
from app.crud.filters import buildQueryFilters
from app.models.brand import Brand
from app.models.product import Product, ProductStatus
from app.models.product_category import ProductCategory
from app.models.product_edit import ProductEdit
from app.models.product_lock import ProductLock
from app.models.retail_chain import RetailChain
from app.models.user import User
from app.schemas.product import ProductBrandAnswerFile, ProductCatalogUpdate, ProductCreate, ProductFile, ProductUpdate

log = get_logger(__name__)

# Fields recorded in the product history (last_modified_by is the author)
HISTORY_FIELDS = (
    "ean", "name", "description", "problem_description", "brand_id",
    "status", "product_type", "biodynamic", "state",
    "has_non_vegan_old_receipe", "image", "brand_answer",
    "interesting_product_id", "category_id", "is_bio", "featured_photo", "date_deleted",
)

# What a creation sets. A deleted product posted again takes them from the
# post, or their default, as if it were created anew.
RESTORED_FIELDS = (
    "name", "description", "problem_description", "brand_id", "status",
    "product_type", "biodynamic", "state", "has_non_vegan_old_receipe",
    "interesting_product_id", "created_from_off", "last_modified_by", "category_id", "is_bio",
)

NOT_DELETED = Product.date_deleted.is_(None)


def _json_value(value):
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _column_default(field: str):
    default = Product.__table__.c[field].default
    return default.arg if default is not None and default.is_scalar else None


def _snapshot(product: Product) -> dict:
    return {field: _json_value(getattr(product, field)) for field in HISTORY_FIELDS}


def _plain_text(column):
    """The SQL text without case nor accents, compared to _plain_words()."""
    text = func.replace(func.lower(column), "œ", "oe")
    return func.translate(text, "àáâäãåçèéêëìíîïñòóôöõùúûüÿ’", "aaaaaaceeeeiiiinooooouuuuy'")


def _plain_words(term: str) -> list[str]:
    decomposed = unicodedata.normalize("NFKD", term.lower().replace("œ", "oe").replace("’", "'"))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).split()


def catalog_missing_clause(missing: str):
    """
    Builds a SQL clause finding the alternatives (the vegan products filed in
    a category) that still lack information.

    Parameters:
        missing (str): "bio" (organic or not), "retail_chains", or "any" of the
            two or of the featured photo, which a product filed before it
            became vegan may lack.

    Returns:
        The SQL clause.
    """
    lacks = {"bio": Product.is_bio.is_(None), "retail_chains": ~Product.retail_chains.any()}
    no_photo = func.coalesce(func.trim(Product.featured_photo), "") == ""
    return and_(
        Product.category_id.is_not(None),
        Product.status == ProductStatus.VEGAN,
        or_(no_photo, *lacks.values()) if missing == "any" else lacks[missing],
    )


class InvalidProductAssignment(ValueError):
    pass


def _validate_category_assignment(
    db: Session, category_id: int, featured_photo: str | None, status: ProductStatus | str | None,
) -> None:
    # Any product can have a category. A vegan one becomes an alternative, shown with its photo.
    if status == ProductStatus.VEGAN and not (featured_photo or "").strip():
        raise InvalidProductAssignment("Upload a featured photo before assigning a category to a vegan product.")
    category = db.execute(
        select(ProductCategory.id)
        .where(ProductCategory.id == category_id)
        .with_for_update(read=True)
    ).one_or_none()
    if category is None:
        raise InvalidProductAssignment(f"Unknown product category ID: {category_id}")


def _get_retail_chains(db: Session, ids: list[int]) -> list[RetailChain]:
    if not ids:
        return []
    chains = db.scalars(select(RetailChain).where(RetailChain.id.in_(ids)).order_by(RetailChain.id)).all()
    missing = set(ids).difference(chain.id for chain in chains)
    if missing:
        raise InvalidProductAssignment(f"Unknown retail chain IDs: {sorted(missing)}")
    return list(chains)


def _brand_name(db: Session, brand_id: Optional[int]) -> Optional[str]:
    brand = db.get(Brand, brand_id) if brand_id is not None else None
    return brand.name if brand else None


def _add_history(
    db: Session, product: Product, before: dict, after: dict, user: User | None
) -> None:
    """
    Add the change between two snapshots to the session, limited to the
    fields that really changed. A brand is recorded with its name so that the
    history stays readable.
    """
    is_creation = not before
    changed = [field for field in after
               if before.get(field) != after.get(field)]
    if not changed:
        return
    before = {} if is_creation else {
        field: before.get(field) for field in changed}
    after = {field: after.get(field) for field in changed}
    if "brand_id" in changed:
        if not is_creation:
            before["brand_name"] = _brand_name(db, before["brand_id"])
        after["brand_name"] = _brand_name(db, after["brand_id"])
    db.add(ProductEdit(
        product=product,
        user_id=user.id if user else None,
        before=before,
        after=after,
    ))


def brand_contact_clause(contact: str):
    """
    Builds a SQL clause filtering products on how their brand can be contacted.

    Mirrors Brand.root_email / Brand.root_contact_form_url: a brand without its
    own email or contact form inherits its parent's, at any depth.

    Parameters:
        contact (str): "email" (an email is available), "form" (a contact form
            is available) or "none" (neither, products without a brand included).

    Returns:
        The SQLAlchemy clause to filter Product queries with.
    """
    brands = Brand.__table__
    # Every brand paired with itself and each of its ancestors.
    # UNION (not UNION ALL) ends the recursion even if parents form a cycle.
    lineage = select(
        brands.c.id.label("brand_id"),
        brands.c.id.label("ancestor_id"),
    ).cte("brand_lineage", recursive=True)
    lineage = lineage.union(
        select(lineage.c.brand_id, brands.c.parent_id)
        .select_from(lineage.join(brands, brands.c.id == lineage.c.ancestor_id))
        .where(brands.c.parent_id.is_not(None))
    )
    ancestor = brands.alias("contact_ancestor")

    def lineage_has(column_name: str):
        column = ancestor.c[column_name]
        return (
            select(lineage.c.brand_id)
            .select_from(lineage.join(ancestor, ancestor.c.id == lineage.c.ancestor_id))
            .where(
                lineage.c.brand_id == Product.brand_id,
                column.is_not(None),
                column != "",
            )
            .exists()
        )

    if contact == "email":
        return lineage_has("email")
    if contact == "form":
        return lineage_has("contact_form_url")
    if contact == "none":
        return ~or_(lineage_has("email"), lineage_has("contact_form_url"))
    raise ValueError(f"Unknown brand contact filter: {contact}")


class ProductCRUDRepository(CRUDRepository):
    """Products CRUD. Every read leaves soft-deleted products out."""

    def _query(self, db: Session):
        return super()._query(db).filter(NOT_DELETED).options(selectinload(Product.retail_chains))

    def count(self, db: Session, *args, **kwargs) -> int:
        return super().count(db, *args, date_deleted__isnull=True, **kwargs)

    def get_one(self, db: Session, *args, **kwargs) -> Optional[Product]:
        return super().get_one(db, NOT_DELETED, *args, **kwargs)

    def get_by_id(self, db: Session, id: int) -> Optional[Product]:
        return self.get_one(db, self._model.id == id)

    def search(
        self, db: Session, term: str, *, skip: int = 0, limit: int = 100, clauses: Sequence = (), **filters,
    ) -> Tuple[List[Product], int]:
        """
        Find products by barcode, or by words that are all in their name or
        their brand's name, whatever the case and the accents. The names
        starting with the term come first, then the shortest ones.

        Parameters:
            db (Session): The database session.
            term (str): What the user typed.
            skip (int): Number of records to skip.
            limit (int): Maximum number of records to retrieve.
            clauses (Sequence): Extra SQLAlchemy filter clauses.
            **filters: Additional filters forwarded to buildQueryFilters.

        Returns:
            Tuple[List[Product], int]: The products of the page and the total count.
        """
        query = buildQueryFilters(Product, self._query(db), filters).filter(*clauses)
        name = _plain_text(Product.name)
        words = _plain_words(term)
        digits = "".join(words)
        order = ()
        if digits.isdecimal() and len(digits) >= 6:
            # A barcode may be stored with or without its leading zeros
            query = query.filter(Product.ean.contains(digits.lstrip("0")))
        else:
            for word in words:
                brands = select(Brand.id).where(_plain_text(Brand.name).contains(word, autoescape=True))
                query = query.filter(or_(name.contains(word, autoescape=True), Product.brand_id.in_(brands)))
            order = (name.startswith(" ".join(words), autoescape=True).desc().nulls_last(), func.length(Product.name))
        return query.order_by(*order, Product.id).offset(skip).limit(limit).all(), query.count()

    def get_for_update(self, db: Session, id: int) -> Optional[Product]:
        return db.query(Product).filter(Product.id == id, NOT_DELETED).with_for_update().first()

    def get_product_by_ean(self, db: Session, ean: str) -> Optional[Product]:
        """
        Get a product by ean.

        Parameters:
            db (Session): The database session.
            ean (str): The ean of the product.

        Returns:
            Optional[Product]: The product found by ean, or None if not found.
        """
        return self.get_one(db, self._model.ean == ean)

    def create(
        self, db: Session, obj_create: ProductCreate, user: User | None
    ) -> Product:
        """Create a new record with owner in the database. A soft-deleted
        product with the same EAN is brought back instead (see _restore).

        Parameters:
            db (Session): The database session.
            obj_create (CreateModelType): The data for creating the new record.
            It's a pydantic BaseModel
            user (User): the owner of the record.

        Returns:
            ORMModel: The newly created (or restored) record.
        """
        log.debug(
            "creating record for %s with data %s and owner %d",
            self._model.__name__,
            obj_create.model_dump(),
            user.id if user is not None else 0
        )
        obj_create_data = obj_create.model_dump(
            exclude_none=True, exclude_unset=True, exclude_defaults=True,
            exclude={"user_id", "retail_chain_ids"}
        )
        if user:
            obj_create_data['last_modified_by'] = user.id
        deleted = db.query(self._model).filter(
            self._model.ean == obj_create.ean,
            self._model.date_deleted.is_not(None),
        ).with_for_update().first()
        if obj_create.category_id is not None:
            _validate_category_assignment(
                db, obj_create.category_id, deleted.featured_photo if deleted else None, obj_create.status)
        chains = _get_retail_chains(db, obj_create.retail_chain_ids)
        if deleted is not None:
            db_obj = self._restore(db, deleted, obj_create_data, chains, user)
        else:
            db_obj = self._model(**obj_create_data, retail_chains=chains)
            db.add(db_obj)
            # Only record supplied values before column defaults are applied.
            initial = {
                field: _json_value(obj_create_data[field])
                for field in HISTORY_FIELDS if obj_create_data.get(field) is not None
            }
            if chains:
                initial["retail_chain_ids"] = [chain.id for chain in chains]
            _add_history(db, db_obj, {}, initial, user)

        if user:
            user.nb_products_sent = (user.nb_products_sent or 0) + 1
            db.add(user)
        db.commit()
        db.refresh(db_obj)
        if user:
            db.refresh(user)
        return db_obj

    def _restore(
        self, db: Session, product: Product, data: dict, chains: list[RetailChain], user: User | None
    ) -> Product:
        """
        Bring a soft-deleted product back for a new post of its EAN, as if it
        were created anew: the post's values, the creation defaults for the
        rest (so it's moderated again). Its id, history, checkings, reviews
        and photos are kept. Not committed.

        Parameters:
            db (Session): The database session.
            product (Product): The soft-deleted product.
            data (dict): The posted values, as given to a creation.
            chains (list[RetailChain]): The newly assigned retail chains.
            user (User | None): The author of the post.

        Returns:
            Product: The restored product.
        """
        before = _snapshot(product)
        for field in RESTORED_FIELDS:
            setattr(product, field, data.get(field, _column_default(field)))
        for field in ("image", "brand_answer"):
            if field in data:
                setattr(product, field, data[field])
        product.date_deleted = None
        product.created_at = datetime.now()
        db.add(product)
        after = _snapshot(product)
        if chains:
            product.retail_chains = chains
            before["retail_chain_ids"] = []
            after["retail_chain_ids"] = [chain.id for chain in chains]
        _add_history(db, product, before, after, user)
        return product

    def soft_delete(self, db: Session, product: Product, user: User) -> Product:
        """
        Soft-deletes a product: it's left out of every read (app export
        included) but its row stays, with its history, checkings, reviews and
        photos, until its EAN is posted again. It leaves the alternatives of
        its interesting product, and its validation lock is released.

        Parameters:
            db (Session): The database session.
            product (Product): The product to soft-delete.
            user (User): The user deleting it.

        Returns:
            Product: The soft-deleted product.
        """
        before = _snapshot(product)
        product.date_deleted = datetime.now(timezone.utc)
        product.interesting_product_id = None
        product.category_id = None
        product.last_modified_by = user.id
        db.add(product)
        after = _snapshot(product)
        if product.retail_chains:
            before["retail_chain_ids"] = [chain.id for chain in product.retail_chains]
            product.retail_chains = []
            after["retail_chain_ids"] = []
        _add_history(db, product, before, after, user)
        db.query(ProductLock).filter(
            ProductLock.product_id == product.id
        ).delete(synchronize_session=False)
        db.commit()
        db.refresh(product)
        return product

    def update(
        self,
        db: Session,
        db_obj: Product,
        obj_update: ProductUpdate | ProductCatalogUpdate | ProductFile | ProductBrandAnswerFile,
        user: User,
        increment_modified: bool = True,
    ) -> Product:
        """
        Updates a record in the database.

        Parameters:
            db (Session): The database session.
            db_obj (Product): The database object to be updated.
            obj_update (UpdateModelType): The updated data for the object
                - it's a pydantic BaseModel.
            user (User): the updater of the record.

        Returns:
            Product: The updated database object.
        """
        log.debug(
            "updating record for %s with data %s and owner %d",
            self._model.__name__,
            obj_update.model_dump(),
            user.id
        )
        obj_update_data = obj_update.model_dump(exclude_unset=True)
        chain_ids = obj_update_data.pop("retail_chain_ids", None)
        category_id = obj_update_data.get("category_id")
        # Sent back unchanged with other edits: nothing is assigned
        if category_id is not None and category_id != db_obj.category_id:
            _validate_category_assignment(
                db, category_id, db_obj.featured_photo, obj_update_data.get("status", db_obj.status))
        obj_update_data['last_modified_by'] = user.id
        before = _snapshot(db_obj)
        chains = _get_retail_chains(db, chain_ids) if chain_ids is not None else None
        for field, value in obj_update_data.items():
            setattr(db_obj, field, value)
        db.add(db_obj)
        after = _snapshot(db_obj)
        if chains is not None:
            before["retail_chain_ids"] = [chain.id for chain in db_obj.retail_chains]
            db_obj.retail_chains = chains
            after["retail_chain_ids"] = [chain.id for chain in chains]
        _add_history(db, db_obj, before, after, user)

        if increment_modified:
            user.nb_products_modified = (
                user.nb_products_modified or 0) + 1
        db.commit()
        db.refresh(db_obj)
        db.refresh(user)
        return db_obj

    def clear_categories(self, db: Session, products: list[Product], user: User) -> None:
        """Record each reassignment within the caller's category deletion transaction."""
        for product in products:
            _add_history(db, product, {"category_id": product.category_id}, {"category_id": None}, user)
            product.category_id = None
            product.last_modified_by = user.id
        if products:
            user.nb_products_modified = func.coalesce(User.nb_products_modified, 0) + len(products)

    def get_history(self, db: Session, product_id: int) -> List[ProductEdit]:
        """
        Get the creation and the changes of a product, newest first.

        Parameters:
            db (Session): The database session.
            product_id (int): The product ID.

        Returns:
            List[ProductEdit]: The product history.
        """
        return db.query(ProductEdit).filter(
            ProductEdit.product_id == product_id
        ).order_by(ProductEdit.created_at.desc(), ProductEdit.id.desc()).all()


product_crud = ProductCRUDRepository(model=Product)
