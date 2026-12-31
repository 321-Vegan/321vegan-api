from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.crud.base import CRUDRepository
from app.models.brand import Brand
from app.models.interesting_product import InterestingProduct
from app.models.product import Product
from app.models.scoring import BrandCriterionScore


class BrandCRUDRepository(CRUDRepository):
    def merge_into(self, db: Session, source: Brand, target: Brand) -> Optional[str]:
        """
        Merge a duplicate brand into the one kept, without committing.

        The target gets the products, interesting products, criterion scores
        and sub-brands of the source, and the details it lacks (email,
        contact form, logo, background, parent). It is boycotted if either
        brand was. The target keeps its own score for a criterion both have.
        The source is then deleted.

        Parameters:
            db (Session): The database session.
            source (Brand): The duplicate, deleted.
            target (Brand): The brand kept.

        Returns:
            Optional[str]: The logo of the source, to delete once committed,
                when the target keeps its own.
        """
        # The target's parent, or else the source's, unless it is one of the
        # two brands or below them: the hierarchy would loop
        target.parent = next(
            (
                parent
                for parent in (target.parent, source.parent)
                if parent is not None
                and target not in parent.lineage()
                and source not in parent.lineage()
            ),
            None,
        )
        for field in ("email", "contact_form_url", "background"):
            if not getattr(target, field) and getattr(source, field):
                setattr(target, field, getattr(source, field))
        target.boycott = bool(target.boycott or source.boycott)
        logo_to_delete = None
        if source.logo_path:
            if target.logo_path:
                logo_to_delete = source.logo_path
            else:
                target.logo_path = source.logo_path
        db.flush()

        # In bulk, as a brand can have thousands of products. Sub-brands too:
        # moved one by one, a sub-brand and the target swapping places would
        # be a circular dependency for the ORM
        db.query(Brand).filter(
            Brand.parent_id == source.id, Brand.id != target.id
        ).update({Brand.parent_id: target.id}, synchronize_session=False)
        db.query(Product).filter(Product.brand_id == source.id).update(
            {Product.brand_id: target.id}, synchronize_session=False
        )
        db.query(InterestingProduct).filter(
            InterestingProduct.brand_id == source.id
        ).update({InterestingProduct.brand_id: target.id}, synchronize_session=False)

        target_criteria = [
            criterion_id
            for (criterion_id,) in db.query(BrandCriterionScore.criterion_id).filter(
                BrandCriterionScore.brand_id == target.id
            )
        ]
        db.query(BrandCriterionScore).filter(
            BrandCriterionScore.brand_id == source.id,
            BrandCriterionScore.criterion_id.in_(target_criteria),
        ).delete(synchronize_session=False)
        db.query(BrandCriterionScore).filter(
            BrandCriterionScore.brand_id == source.id
        ).update({BrandCriterionScore.brand_id: target.id}, synchronize_session=False)

        # Not through db.delete: the ORM would unlink the products it still
        # has in memory for the source, though they now belong to the target
        db.query(Brand).filter(Brand.id == source.id).delete(synchronize_session=False)
        db.expunge(source)
        # The bulk changes above left the objects in memory out of date
        db.expire_all()
        return logo_to_delete

    def suggest_by_ean(
        self,
        db: Session,
        ean: str,
        min_prefix: int = 7,
        max_prefix: int = 10,
        limit: int = 5,
    ) -> list[tuple[Brand, int, int]]:
        """
        Suggest brands whose products share an EAN prefix with the given EAN.

        EAN prefixes are assigned by GS1 to companies, so products of the
        same company share one. Prefixes get shorter for bigger companies,
        so the longest matching prefix is tried first, then shorter ones
        down to min_prefix, and the first one with matches wins.

        EANs starting with 2 (prefixes 20-29) are reserved for in-store
        codes, unreliable for suggestions, so none are made for them.

        Parameters:
            db (Session): The database session.
            ean (str): The EAN to suggest brands for.
            min_prefix (int): The shortest EAN prefix to try.
            max_prefix (int): The longest EAN prefix to try.
            limit (int): The maximum number of suggestions.

        Returns:
            list[tuple[Brand, int, int]]: The brands with products sharing
                the EAN prefix, most products first, as tuples of the
                brand, its number of matching products and the prefix
                length that matched.
        """
        if ean[0] == "2":
            return []
        # range excludes the end: min_prefix - 1 so min_prefix is tried too
        for len_prefix in range(max_prefix, min_prefix - 1, -1):
            prefix = ean[:len_prefix]
            result = (
                db.query(Brand, func.count(Product.id).label("product_count"))
                .join(Product, Product.brand_id == Brand.id)
                .filter(Product.ean.like(prefix + "%"))
                .group_by(Brand.id)
                .order_by(func.count(Product.id).desc())
                .limit(limit)
                .all()
            )
            if result:
                return [
                    (brand, product_count, len_prefix)
                    for brand, product_count in result
                ]
        return []


brand_crud = BrandCRUDRepository(model=Brand)
