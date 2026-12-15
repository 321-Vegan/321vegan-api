from sqlalchemy.orm import Session

from app.crud.base import CRUDRepository
from app.models.user import User
from app.models.user_consent import CURRENT_TERMS_VERSION, ConsentType, UserConsent


class UserConsentRepository(CRUDRepository):
    def _add(self, db: Session, user: User, consent_type: ConsentType,
             granted: bool, version=None) -> None:
        db.add(UserConsent(user_id=user.id, consent_type=consent_type,
                           granted=granted, version=version))
        db.commit()

    def accept_terms(self, db: Session, user: User) -> None:
        """Record that [user] accepted the terms in force, once."""
        if not user.terms_up_to_date:
            self._add(db, user, ConsentType.TERMS, True, CURRENT_TERMS_VERSION)

    def set_marketing_emails(self, db: Session, user: User, granted: bool) -> None:
        """Record [user]'s choice about news by email, when it changes."""
        if user.marketing_emails != granted:
            self._add(db, user, ConsentType.MARKETING_EMAILS, granted)


user_consent_crud = UserConsentRepository(model=UserConsent)
