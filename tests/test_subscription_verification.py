"""Subscription verification and webhooks, with Apple/Google APIs faked (no network)."""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import appstoreserverlibrary.signed_data_verifier
import requests
from appstoreserverlibrary.api_client import AppStoreServerAPIClient
from appstoreserverlibrary.models.Status import Status as AppleStatus
from appstoreserverlibrary.signed_data_verifier import VerificationException, VerificationStatus
from google.oauth2 import service_account
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.crud.subscription import subscription_crud
from app.database.base_class import Base
from app.models import Subscription, SubscriptionEvent, User
from app.models.subscription import SubscriptionEventType, SubscriptionPlatform, SubscriptionStatus
from app.services.subscription_service import APPLE_HTTP_TIMEOUT_SECONDS, subscription_service as service

NOW = datetime.now(timezone.utc)
PAST = NOW - timedelta(days=30)
FUTURE = NOW + timedelta(days=30)


def ms(dt):
    return int(dt.timestamp() * 1000)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class SubscriptionTestCase(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
        )
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine, tables=[
            User.__table__, Subscription.__table__, SubscriptionEvent.__table__,
        ])
        self.db = Session(engine, autoflush=False)
        self.addCleanup(self.db.close)
        self.user = User(nickname="owner", email="owner@example.com", password="test", is_active=True)
        self.db.add(self.user)
        self.db.commit()

    def switch_account(self):
        """Go on as the same person signed in to a new account; returns the old one."""
        old = self.user
        self.user = User(nickname="new", email="new@example.com", password="test", is_active=True)
        self.db.add(self.user)
        self.db.commit()
        return old

    def add_subscription(self, **fields):
        subscription = Subscription(user_id=self.user.id, **fields)
        self.db.add(subscription)
        self.db.commit()
        return subscription

    def events(self, subscription):
        return [
            e.event_type for e in
            self.db.query(SubscriptionEvent).filter_by(subscription_id=subscription.id).order_by(SubscriptionEvent.id)
        ]


class AppleVerificationTests(SubscriptionTestCase):
    """Signed payloads are faked as plain keys into self.transactions."""

    def setUp(self):
        super().setUp()
        self.transactions = {}
        self.statuses = None  # (AppleStatus, signed key of the latest transaction) or None = API failure

        self.client = mock.Mock()
        self.client.get_transaction_info.side_effect = lambda tx_id: SimpleNamespace(signedTransactionInfo=tx_id)
        self.client.get_all_subscription_statuses.side_effect = self.fake_statuses
        self.verifier = mock.Mock()
        self.verifier.verify_and_decode_signed_transaction.side_effect = self.transactions.__getitem__

        self.patched = {}
        for target, value in (
            ("_read_apple_private_key", b"key"),
            ("_load_apple_root_certificates", [b"cert"]),
            ("_apple_client", self.client),
            ("_apple_verifier", self.verifier),
        ):
            patcher = mock.patch.object(type(service), target, return_value=value)
            self.patched[target] = patcher.start()
            self.addCleanup(patcher.stop)

    def fake_statuses(self, original_transaction_id):
        if self.statuses is None:
            raise RuntimeError("Apple unavailable")
        status, latest = self.statuses
        item = SimpleNamespace(
            status=status, originalTransactionId=original_transaction_id, signedTransactionInfo=latest,
        )
        return SimpleNamespace(data=[SimpleNamespace(lastTransactions=[item])])

    def transaction(self, tx_id, expires, product="supporter_monthly", revoked=False):
        self.transactions[tx_id] = SimpleNamespace(
            originalTransactionId="orig-1", transactionId=tx_id, productId=product,
            expiresDate=ms(expires), revocationDate=ms(NOW) if revoked else None,
        )

    def verify(self, tx_id):
        return service.process_verification(
            self.db, self.user.id, SubscriptionPlatform.APPLE,
            transaction_id=tx_id, purchase_token=None, product_id="supporter_monthly",
        )

    def test_restoring_an_expired_subscription_does_not_reactivate_it(self):
        existing = self.add_subscription(
            platform=SubscriptionPlatform.APPLE, original_transaction_id="orig-1",
            product_id="supporter_monthly", status=SubscriptionStatus.EXPIRED, expires_at=PAST,
        )
        self.transaction("tx-old", PAST)
        self.statuses = (AppleStatus.EXPIRED, "tx-old")

        subscription = self.verify("tx-old")

        self.assertEqual(subscription.id, existing.id)
        self.assertEqual(subscription.status, SubscriptionStatus.EXPIRED)
        self.assertEqual(self.events(subscription), [SubscriptionEventType.EXPIRY])
        self.assertFalse(self.user.is_premium)

    def test_old_transaction_takes_latest_state_from_apple(self):
        # A restore replays old transactions; Apple's status endpoint knows
        # the subscription has since renewed onto a higher tier.
        self.transaction("tx-old", PAST)
        self.transaction("tx-latest", FUTURE, product="supporter_tier1_monthly")
        self.statuses = (AppleStatus.ACTIVE, "tx-latest")

        subscription = self.verify("tx-old")

        self.assertEqual(subscription.status, SubscriptionStatus.ACTIVE)
        self.assertEqual(subscription.transaction_id, "tx-latest")
        self.assertEqual(subscription.product_id, "supporter_tier1_monthly")
        self.assertLess(abs(subscription.expires_at - FUTURE.replace(tzinfo=None)), timedelta(seconds=1))
        self.assertEqual(self.user.supporter, 1)

    def test_restoring_on_another_account_moves_a_live_subscription(self):
        self.transaction("tx-1", FUTURE)
        self.statuses = (AppleStatus.ACTIVE, "tx-1")
        subscription = self.verify("tx-1")
        old = self.switch_account()

        self.assertEqual(self.verify("tx-1").id, subscription.id)

        self.assertEqual(self.db.query(Subscription).count(), 1)
        self.assertEqual(subscription.user_id, self.user.id)
        self.assertTrue(self.user.is_premium)
        self.assertFalse(old.is_premium)

    def test_restoring_on_another_account_leaves_an_expired_subscription(self):
        self.transaction("tx-1", PAST)
        self.statuses = (AppleStatus.EXPIRED, "tx-1")
        subscription = self.verify("tx-1")
        old = self.switch_account()

        self.verify("tx-1")

        self.assertEqual(subscription.user_id, old.id)

    def test_falls_back_to_transaction_dates_when_status_unavailable(self):
        self.statuses = None
        for tx_id, expires, revoked, expected in (
            ("tx-expired", PAST, False, SubscriptionStatus.EXPIRED),
            ("tx-refunded", FUTURE, True, SubscriptionStatus.CANCELLED),
            ("tx-current", FUTURE, False, SubscriptionStatus.ACTIVE),
        ):
            with self.subTest(tx_id=tx_id):
                self.transaction(tx_id, expires, revoked=revoked)
                self.assertEqual(self.verify(tx_id).status, expected)

    def test_diagnostics_reuses_one_apple_verifier_per_run(self):
        # The verifier caches its OCSP checks: a new one per subscription
        # meant two extra calls to Apple each time.
        for i in range(3):
            self.add_subscription(
                platform=SubscriptionPlatform.APPLE, original_transaction_id=f"orig-{i}",
                product_id="supporter_monthly", status=SubscriptionStatus.ACTIVE,
                expires_at=FUTURE.replace(tzinfo=None),
            )
        self.transaction("tx-latest", FUTURE)
        self.statuses = (AppleStatus.ACTIVE, "tx-latest")

        issues = service.run_subscription_diagnostics(self.db)

        self.assertEqual(issues, [])
        self.assertEqual(self.client.get_all_subscription_statuses.call_count, 3)
        self.assertEqual(self.patched["_apple_verifier"].call_count, 2)  # production + sandbox
        self.assertEqual(self.patched["_apple_client"].call_count, 2)

    def test_webhook_retried_when_apple_unreachable_but_not_on_bad_signature(self):
        def unreachable(_payload):
            try:
                raise requests.Timeout("ocsp.apple.com")
            except requests.Timeout as e:
                raise VerificationException(VerificationStatus.VERIFICATION_FAILURE) from e

        self.verifier.verify_and_decode_notification.side_effect = unreachable
        with self.assertRaises(VerificationException):
            service.process_apple_webhook("payload", self.db)

        self.verifier.verify_and_decode_notification.side_effect = VerificationException(
            VerificationStatus.VERIFICATION_FAILURE
        )
        self.assertFalse(service.process_apple_webhook("payload", self.db))


class NetworkSetupTests(unittest.TestCase):
    def test_apple_library_http_calls_get_a_default_timeout(self):
        # The constructor needs a real signing key; the HTTP call doesn't.
        client = AppStoreServerAPIClient.__new__(AppStoreServerAPIClient)
        with mock.patch.object(requests, "request") as sent:
            client._execute_request("GET", "https://example.com", {}, {}, None)
        self.assertEqual(sent.call_args.kwargs["timeout"], APPLE_HTTP_TIMEOUT_SECONDS)

        with mock.patch.object(requests, "post") as sent:
            appstoreserverlibrary.signed_data_verifier.requests.post("https://ocsp.example.com", data=b"")
        self.assertEqual(sent.call_args.kwargs["timeout"], APPLE_HTTP_TIMEOUT_SECONDS)

    def test_google_credentials_loaded_once_per_process(self):
        cls = type(service)
        cls._google_credentials = None
        self.addCleanup(setattr, cls, "_google_credentials", None)
        with mock.patch.object(service_account.Credentials, "from_service_account_file") as load, \
                mock.patch("app.services.subscription_service.build") as build:
            cls._build_android_publisher_service()
            cls._build_android_publisher_service()
        self.assertEqual(load.call_count, 1)
        self.assertEqual(build.call_count, 2)


class GoogleTests(SubscriptionTestCase):
    def setUp(self):
        super().setUp()
        self.purchases = {}  # token -> subscriptionsv2 response
        publisher = mock.MagicMock()
        publisher.purchases().subscriptionsv2().get.side_effect = (
            lambda packageName, token: mock.Mock(execute=lambda: self.purchases[token])
        )
        patcher = mock.patch.object(type(service), "_build_android_publisher_service", return_value=publisher)
        patcher.start()
        self.addCleanup(patcher.stop)

    def purchase(self, token, state="SUBSCRIPTION_STATE_ACTIVE", expires=FUTURE,
                 product="supporter_monthly", linked=None):
        self.purchases[token] = {
            "subscriptionState": state,
            "lineItems": [{"productId": product, "expiryTime": iso(expires)}],
            **({"linkedPurchaseToken": linked} if linked else {}),
        }

    def verify(self, token, product="supporter_monthly"):
        return service.process_verification(
            self.db, self.user.id, SubscriptionPlatform.GOOGLE,
            transaction_id=None, purchase_token=token, product_id=product,
        )

    def webhook(self, token, notification_type):
        return service.process_google_webhook({"subscriptionNotification": {
            "purchaseToken": token, "notificationType": notification_type, "subscriptionId": "supporter_monthly",
        }}, self.db)

    def test_verifying_an_expired_token_does_not_mark_it_active(self):
        self.purchase("tok-A", state="SUBSCRIPTION_STATE_EXPIRED", expires=PAST)
        self.assertEqual(self.verify("tok-A").status, SubscriptionStatus.EXPIRED)

    def test_upgrade_chain_stays_on_one_row_with_current_token_and_product(self):
        self.purchase("tok-A")
        first = self.verify("tok-A")

        self.purchase("tok-A", state="SUBSCRIPTION_STATE_EXPIRED", expires=PAST)
        self.purchase("tok-B", product="supporter_tier1_monthly", linked="tok-A")
        self.verify("tok-B", product="supporter_tier1_monthly")

        self.purchase("tok-B", state="SUBSCRIPTION_STATE_EXPIRED", expires=PAST)
        self.purchase("tok-C", product="supporter_tier2_monthly", linked="tok-B")
        self.verify("tok-C", product="supporter_tier2_monthly")

        self.assertEqual(self.db.query(Subscription).count(), 1)
        self.db.refresh(first)
        self.assertEqual(first.purchase_token, "tok-C")
        self.assertEqual(first.product_id, "supporter_tier2_monthly")
        self.assertEqual(first.status, SubscriptionStatus.ACTIVE)

    def test_restoring_on_another_account_moves_a_live_subscription(self):
        self.purchase("tok-A")
        subscription = self.verify("tok-A")
        old = self.switch_account()
        # A newer, expired subscription must not hide the one moved here.
        self.purchase("tok-own", state="SUBSCRIPTION_STATE_EXPIRED", expires=PAST)
        self.verify("tok-own")

        self.verify("tok-A")

        self.assertEqual(subscription.user_id, self.user.id)
        self.assertEqual(subscription_crud.get_by_user_id(self.db, self.user.id).id, subscription.id)
        self.assertTrue(self.user.is_premium)
        self.assertIsNone(subscription_crud.get_by_user_id(self.db, old.id))
        self.assertFalse(old.is_premium)

    def test_replaced_token_on_another_account_does_not_move_the_subscription(self):
        self.purchase("tok-A")
        subscription = self.verify("tok-A")
        self.purchase("tok-A", state="SUBSCRIPTION_STATE_EXPIRED", expires=PAST)
        self.purchase("tok-B", linked="tok-A")
        self.verify("tok-B")
        old = self.switch_account()

        self.verify("tok-A")

        self.assertEqual(subscription.user_id, old.id)

    def test_webhook_does_not_move_the_subscription(self):
        self.purchase("tok-A")
        subscription = self.verify("tok-A")
        old = self.switch_account()

        self.webhook("tok-A", 2)

        self.db.refresh(subscription)
        self.assertEqual(subscription.user_id, old.id)

    def test_late_notification_for_replaced_token_is_ignored(self):
        self.purchase("tok-A")
        subscription = self.verify("tok-A")
        self.purchase("tok-A", state="SUBSCRIPTION_STATE_EXPIRED", expires=PAST)
        self.purchase("tok-B", linked="tok-A")
        self.verify("tok-B")

        # Google expires the replaced purchase and notifies for it.
        self.assertTrue(self.webhook("tok-A", 13))

        self.db.refresh(subscription)
        self.assertEqual(subscription.purchase_token, "tok-B")
        self.assertEqual(subscription.status, SubscriptionStatus.ACTIVE)

    def test_stale_token_verified_after_upgrade_leaves_row_unchanged(self):
        self.purchase("tok-A")
        self.verify("tok-A")
        self.purchase("tok-A", state="SUBSCRIPTION_STATE_EXPIRED", expires=PAST)
        self.purchase("tok-B", linked="tok-A")
        self.verify("tok-B")

        subscription = self.verify("tok-A")  # e.g. a stuck pending receipt

        self.assertEqual(subscription.purchase_token, "tok-B")
        self.assertEqual(subscription.status, SubscriptionStatus.ACTIVE)

    def test_webhook_status_comes_from_live_state_not_notification_type(self):
        self.purchase("tok-A")
        subscription = self.verify("tok-A")
        self.purchase("tok-A", state="SUBSCRIPTION_STATE_EXPIRED", expires=PAST)

        self.webhook("tok-A", 13)  # EXPIRED
        self.webhook("tok-A", 2)   # RENEWED, redelivered late

        self.db.refresh(subscription)
        self.assertEqual(subscription.status, SubscriptionStatus.EXPIRED)
        self.assertEqual(
            self.events(subscription),
            [SubscriptionEventType.INITIAL_PURCHASE, SubscriptionEventType.EXPIRY, SubscriptionEventType.RENEWAL],
        )

    def test_webhook_picks_up_new_token_before_client_verifies_it(self):
        self.purchase("tok-A")
        subscription = self.verify("tok-A")
        self.purchase("tok-B", product="supporter_tier1_monthly", linked="tok-A")

        self.assertTrue(self.webhook("tok-B", 4))  # PURCHASED

        self.db.refresh(subscription)
        self.assertEqual(subscription.purchase_token, "tok-B")
        self.assertEqual(subscription.product_id, "supporter_tier1_monthly")
