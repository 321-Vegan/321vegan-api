from typing import Optional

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
            (parent for parent in (target.parent, source.parent)
             if parent is not None
             and target not in parent.lineage()
             and source not in parent.lineage()),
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
            {Product.brand_id: target.id}, synchronize_session=False)
        db.query(InterestingProduct).filter(
            InterestingProduct.brand_id == source.id
        ).update({InterestingProduct.brand_id: target.id}, synchronize_session=False)

        target_criteria = [
            criterion_id for (criterion_id,) in db.query(
                BrandCriterionScore.criterion_id
            ).filter(BrandCriterionScore.brand_id == target.id)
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
        db.query(Brand).filter(Brand.id == source.id).delete(
            synchronize_session=False)
        db.expunge(source)
        # The bulk changes above left the objects in memory out of date
        db.expire_all()
        return logo_to_delete


brand_crud = BrandCRUDRepository(model=Brand)
