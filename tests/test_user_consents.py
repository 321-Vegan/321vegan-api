"""Tests of the consents kept as proof: the terms (CGU) accepted and the
choice about news by email."""
import unittest
from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database.base_class import Base
from app.models import ApiClient, User, UserConsent
from app.models.user_consent import CURRENT_TERMS_VERSION, ConsentType
from app.routes.account import accept_terms, update_marketing_emails
from app.routes.user import create_user
from app.schemas.user import MarketingEmailsUpdate, UserCreate


class UserConsentsTestCase(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
        )
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            Base.metadata.create_all(connection, tables=[
                User.__table__, UserConsent.__table__,
            ])
        self.db = Session(engine)
        self.addCleanup(self.db.close)

    def register(self, **consents) -> User:
        return create_user(
            user_create=UserCreate(role="user", nickname="Camille",
                                   email="camille@test.fr", password="x",
                                   **consents),
            db=self.db,
            current_admin_or_client=ApiClient(),
        )

    def consents(self, user: User, consent_type: ConsentType):
        return self.db.query(UserConsent).filter(
            UserConsent.user_id == user.id,
            UserConsent.consent_type == consent_type,
        ).all()

    def test_registration_records_the_terms_and_emails_accepted(self):
        user = self.register(accept_terms=True, marketing_emails=True)
        self.assertTrue(user.terms_up_to_date)
        self.assertEqual(user.accepted_terms_version, CURRENT_TERMS_VERSION)
        self.assertTrue(user.marketing_emails)
        [terms] = self.consents(user, ConsentType.TERMS)
        self.assertTrue(terms.granted)
        self.assertIsNotNone(terms.created_at)

    def test_registration_without_them_from_an_older_app(self):
        user = self.register()
        self.assertFalse(user.terms_up_to_date)
        self.assertIsNone(user.accepted_terms_version)
        self.assertFalse(user.marketing_emails)
        self.assertEqual(self.db.query(UserConsent).count(), 0)

    def test_emails_are_not_tied_to_the_terms(self):
        user = self.register(accept_terms=True)
        self.assertTrue(user.terms_up_to_date)
        self.assertFalse(user.marketing_emails)
        self.assertEqual(self.consents(user, ConsentType.MARKETING_EMAILS), [])

    def test_accepting_the_terms_is_recorded_once(self):
        user = self.register()
        accept_terms(db=self.db, active_user=user)
        accept_terms(db=self.db, active_user=user)
        self.assertTrue(user.terms_up_to_date)
        self.assertEqual(len(self.consents(user, ConsentType.TERMS)), 1)

    def test_new_terms_must_be_accepted_again(self):
        user = self.register()
        self.db.add(UserConsent(user_id=user.id, consent_type=ConsentType.TERMS,
                                granted=True, version="2025-01-01",
                                created_at=datetime(2025, 1, 1)))
        self.db.commit()
        self.assertEqual(user.accepted_terms_version, "2025-01-01")
        self.assertFalse(user.terms_up_to_date)

        accept_terms(db=self.db, active_user=user)
        self.assertTrue(user.terms_up_to_date)
        # The old acceptance stays, as proof
        self.assertEqual(len(self.consents(user, ConsentType.TERMS)), 2)

    def test_emails_can_be_stopped_and_each_change_is_kept(self):
        user = self.register(accept_terms=True, marketing_emails=True)
        update_marketing_emails(MarketingEmailsUpdate(accepted=False),
                                db=self.db, active_user=user)
        self.assertFalse(user.marketing_emails)
        update_marketing_emails(MarketingEmailsUpdate(accepted=True),
                                db=self.db, active_user=user)
        self.assertTrue(user.marketing_emails)
        granted = [c.granted for c in self.consents(user, ConsentType.MARKETING_EMAILS)]
        self.assertEqual(granted, [True, False, True])

    def test_the_same_email_choice_adds_nothing(self):
        user = self.register()
        update_marketing_emails(MarketingEmailsUpdate(accepted=False),
                                db=self.db, active_user=user)
        self.assertEqual(self.consents(user, ConsentType.MARKETING_EMAILS), [])

    def test_the_user_row_gets_no_consent_columns(self):
        user = self.register(accept_terms=True, marketing_emails=True)
        columns = set(User.__table__.columns.keys())
        self.assertFalse({"accept_terms", "marketing_emails"} & columns)
        self.assertEqual(user.email, "camille@test.fr")


if __name__ == "__main__":
    unittest.main()
