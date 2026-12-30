import json
from datetime import datetime, timezone
from typing import Optional

import appstoreserverlibrary.api_client
import appstoreserverlibrary.signed_data_verifier
import requests
from appstoreserverlibrary.api_client import AppStoreServerAPIClient
from appstoreserverlibrary.models.Environment import Environment
from appstoreserverlibrary.models.Status import Status as AppleStatus
from appstoreserverlibrary.signed_data_verifier import SignedDataVerifier
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from sqlalchemy.orm import Session

from app.config import settings
from app.crud.subscription import subscription_crud
from app.models.subscription import (
    PREMIUM_STATUSES,
    Subscription,
    SubscriptionPlatform,
    SubscriptionStatus,
    SubscriptionEventType,
)
from app.log import get_logger

log = get_logger(__name__)

# Apple's per-subscription status (GetAllSubscriptionStatuses) mapped to ours.
APPLE_STATUS_MAP = {
    AppleStatus.ACTIVE: SubscriptionStatus.ACTIVE,
    AppleStatus.EXPIRED: SubscriptionStatus.EXPIRED,
    AppleStatus.BILLING_RETRY: SubscriptionStatus.GRACE_PERIOD,
    AppleStatus.BILLING_GRACE_PERIOD: SubscriptionStatus.GRACE_PERIOD,
    AppleStatus.REVOKED: SubscriptionStatus.CANCELLED,
}

# Google's subscriptionState (subscriptionsv2.get) mapped to ours. CANCELED
# means auto-renew is off but the subscriber keeps access until expiry, so it
# still maps to ACTIVE -- same semantics as Apple's DID_CHANGE_RENEWAL_STATUS.
GOOGLE_STATE_MAP = {
    "SUBSCRIPTION_STATE_ACTIVE": SubscriptionStatus.ACTIVE,
    "SUBSCRIPTION_STATE_CANCELED": SubscriptionStatus.ACTIVE,
    "SUBSCRIPTION_STATE_IN_GRACE_PERIOD": SubscriptionStatus.GRACE_PERIOD,
    "SUBSCRIPTION_STATE_ON_HOLD": SubscriptionStatus.GRACE_PERIOD,
    "SUBSCRIPTION_STATE_PAUSED": SubscriptionStatus.PAUSED,
    "SUBSCRIPTION_STATE_EXPIRED": SubscriptionStatus.EXPIRED,
}

# Event logged when /verify updates a subscription we already know, by the
# status the store now reports for it.
STATUS_EVENT_TYPES = {
    SubscriptionStatus.ACTIVE: SubscriptionEventType.RENEWAL,
    SubscriptionStatus.GRACE_PERIOD: SubscriptionEventType.GRACE_PERIOD,
    SubscriptionStatus.PAUSED: SubscriptionEventType.PAUSED,
    SubscriptionStatus.EXPIRED: SubscriptionEventType.EXPIRY,
    SubscriptionStatus.CANCELLED: SubscriptionEventType.REFUND,
}

# A drift in expires_at smaller than this is not worth flagging (clock/rounding noise).
DIAGNOSTICS_EXPIRY_DRIFT_TOLERANCE_SECONDS = 60

# Google API responses that mean "this token/product isn't a valid purchase" --
# permanent, retrying won't help.
GOOGLE_INVALID_TOKEN_STATUSES = {400, 404}


APPLE_HTTP_TIMEOUT_SECONDS = 15


class _RequestsWithDefaultTimeout:
    """
    Stand-in for the `requests` module inside Apple's library. Its HTTP
    calls (App Store Server API requests and certificate OCSP checks) set
    no timeout and it exposes no setting for one, so a single stuck
    connection would block a webhook, /verify or a whole diagnostics run
    indefinitely.
    """

    def __getattr__(self, name):
        return getattr(requests, name)

    @staticmethod
    def request(*args, **kwargs):
        kwargs.setdefault("timeout", APPLE_HTTP_TIMEOUT_SECONDS)
        return requests.request(*args, **kwargs)

    @staticmethod
    def post(*args, **kwargs):
        kwargs.setdefault("timeout", APPLE_HTTP_TIMEOUT_SECONDS)
        return requests.post(*args, **kwargs)


appstoreserverlibrary.api_client.requests = _RequestsWithDefaultTimeout()
appstoreserverlibrary.signed_data_verifier.requests = _RequestsWithDefaultTimeout()


def _is_network_error(exc: Optional[BaseException]) -> bool:
    """Whether exc was caused by a failed HTTP call (Apple's library wraps those)."""
    while exc is not None:
        if isinstance(exc, requests.RequestException):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _from_apple_ms(timestamp_ms: Optional[int]) -> Optional[datetime]:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc) if timestamp_ms else None


class GoogleVerificationTransientError(Exception):
    """
    Google Play verification failed for a reason that may resolve on retry
    (auth/permission errors, network issues, Google-side 5xx) -- as opposed
    to the purchase token itself being invalid.
    """


class SubscriptionService:
    """Service for handling in-app purchase subscription verification and webhooks."""

    # ──────────────────────────────────────────────
    # Apple App Store Server API v2
    # ──────────────────────────────────────────────

    def verify_apple_transaction(self, transaction_id: str) -> Optional[dict]:
        """
        Verify a transaction with Apple App Store Server API v2.
        Tries production first, falls back to sandbox if it fails.

        Returns decoded transaction info dict or None if invalid.
        """
        result = self._try_apple_verification(transaction_id, Environment.PRODUCTION)
        if result:
            return result

        log.info("Apple production verification failed, trying sandbox...")
        result = self._try_apple_verification(transaction_id, Environment.SANDBOX)
        if result:
            return result

        log.error(f"Apple transaction verification failed for both environments: transaction_id={transaction_id}")
        return None

    def _try_apple_verification(self, transaction_id: str, environment) -> Optional[dict]:
        """
        Attempt Apple transaction verification against a specific environment.

        The returned status/expiry/product describe the subscription as it is
        now, not the transaction the client sent: that one may be long
        expired (a restore replays the whole purchase history), and trusting
        it would mark a lapsed subscription active again.
        """
        try:
            private_key = self._read_apple_private_key()
            if not private_key:
                log.error("Apple private key not configured")
                return None

            client = self._apple_client(private_key, environment)
            transaction_info = client.get_transaction_info(transaction_id)

            verifier = self._apple_verifier(self._load_apple_root_certificates(), environment)
            decoded = verifier.verify_and_decode_signed_transaction(
                transaction_info.signedTransactionInfo
            )
        except Exception as e:
            log.warning(f"Apple verification failed ({environment}): {str(e)}")
            return None

        latest = self._get_apple_latest_transaction(client, verifier, decoded.originalTransactionId)
        if latest:
            transaction, status = latest["transaction"], latest["status"]
        else:
            log.warning(
                f"Apple subscription status unavailable for {decoded.originalTransactionId}, "
                "falling back to the verified transaction's own dates"
            )
            transaction, status = decoded, self._apple_status_from_transaction(decoded)

        return {
            "original_transaction_id": decoded.originalTransactionId,
            "transaction_id": transaction.transactionId,
            "product_id": transaction.productId,
            "expires_date": _from_apple_ms(transaction.expiresDate),
            "status": status,
            "raw": {"signedTransactionInfo": transaction_info.signedTransactionInfo},
        }

    def _get_apple_latest_transaction(
        self, client: AppStoreServerAPIClient, verifier: SignedDataVerifier, original_transaction_id: str,
    ) -> Optional[dict]:
        """
        Apple's current status and latest transaction for one subscription
        (GetAllSubscriptionStatuses), or None if Apple doesn't return it in
        this client's environment.
        """
        try:
            response = client.get_all_subscription_statuses(original_transaction_id)
        except Exception as e:
            log.debug(f"get_all_subscription_statuses failed for {original_transaction_id}: {e}")
            return None

        for group in response.data or []:
            for item in group.lastTransactions or []:
                if item.originalTransactionId != original_transaction_id:
                    continue
                try:
                    decoded = verifier.verify_and_decode_signed_transaction(item.signedTransactionInfo)
                except Exception as e:
                    log.debug(f"could not decode transaction for {original_transaction_id}: {e}")
                    continue
                return {
                    "transaction": decoded,
                    "status": APPLE_STATUS_MAP.get(item.status) or self._apple_status_from_transaction(decoded),
                    "raw_status": item.status.name if item.status else None,
                }
        return None

    @staticmethod
    def _apple_status_from_transaction(transaction) -> SubscriptionStatus:
        """Best guess at a subscription's status from one of its transactions alone."""
        if transaction.revocationDate:
            return SubscriptionStatus.CANCELLED
        expires_at = _from_apple_ms(transaction.expiresDate)
        if expires_at and expires_at <= datetime.now(timezone.utc):
            return SubscriptionStatus.EXPIRED
        return SubscriptionStatus.ACTIVE

    def process_apple_webhook(self, signed_payload: str, db: Session) -> bool:
        """
        Process an Apple App Store Server Notification V2.
        The payload is a signed JWS that we decode and verify.

        Returns False for a notification we understood but have nothing to
        do with (unverifiable signature, unknown subscription) — the caller
        should still ack these with 200, retrying wouldn't help. Raises on
        unexpected/infra failures (e.g. a DB timeout) so the caller can
        return a non-2xx and let Apple retry delivery instead of the event
        being silently dropped.
        """
        original_tx_id = None
        try:
            notification = None
            network_error = None
            root_certs = self._load_apple_root_certificates()
            for environment in (Environment.PRODUCTION, Environment.SANDBOX):
                try:
                    verifier = self._apple_verifier(root_certs, environment)
                    notification = verifier.verify_and_decode_notification(signed_payload)
                    break
                except Exception as e:
                    if _is_network_error(e):
                        network_error = e
                    continue

            if not notification:
                if network_error:
                    # Apple was unreachable for the certificate check: not
                    # a bad signature, so fail and let Apple retry delivery.
                    raise network_error
                log.error("Apple webhook: could not verify notification in any environment")
                return False
            notification_type = notification.notificationType
            transaction_info = verifier.verify_and_decode_signed_transaction(
                notification.data.signedTransactionInfo
            )

            original_tx_id = transaction_info.originalTransactionId
            log.info(f"Apple webhook: processing {notification_type} for original_transaction_id={original_tx_id}")
            subscription = subscription_crud.get_by_original_transaction_id(db, original_tx_id)
            if not subscription:
                log.warning(f"Apple webhook: subscription not found for {original_tx_id}")
                return False

            # Idempotency: skip if we already processed this exact
            # notification delivery. Keyed on Apple's notificationUUID
            # (unique per delivery), not transactionId -- Apple reuses the
            # same transactionId across different notification types when
            # no new transaction occurred (e.g. EXPIRED carries the prior
            # DID_RENEW's transactionId), so keying on transactionId caused
            # those follow-up notifications to be misdetected as duplicates
            # and silently skipped, leaving status stuck at ACTIVE forever.
            incoming_notification_uuid = notification.notificationUUID
            if subscription.last_notification_uuid == incoming_notification_uuid:
                log.info(f"Apple webhook: already processed notification {incoming_notification_uuid}, skipping")
                return True

            event_type, new_status = self._map_apple_notification(
                notification_type, getattr(notification, "subtype", None)
            )

            if new_status:
                subscription_crud.update_status(
                    db, subscription, new_status,
                    expires_at=_from_apple_ms(transaction_info.expiresDate),
                    transaction_id=transaction_info.transactionId,
                    # Upgrades/downgrades within the group keep the same
                    # originalTransactionId but change the product.
                    product_id=transaction_info.productId,
                )

            if event_type:
                subscription_crud.create_event(
                    db, subscription.id, event_type,
                    platform_event_data={
                        "notification_type": notification_type,
                        "subtype": getattr(notification, "subtype", None),
                    },
                )

            subscription.last_notification_uuid = incoming_notification_uuid
            db.add(subscription)
            db.commit()

            return True

        except Exception as e:
            log.error(
                f"Apple webhook processing failed (original_transaction_id={original_tx_id}): {str(e)}"
            )
            raise

    # ──────────────────────────────────────────────
    # Google Play Developer API
    # ──────────────────────────────────────────────

    # Kept for the life of the process: the credentials hold the OAuth
    # token (valid ~1h, refreshed automatically when it expires), which
    # would otherwise be fetched again before every single Google call.
    _google_credentials = None

    @classmethod
    def _build_android_publisher_service(cls):
        if cls._google_credentials is None:
            cls._google_credentials = service_account.Credentials.from_service_account_file(
                settings.GOOGLE_SERVICE_ACCOUNT_PATH,
                scopes=["https://www.googleapis.com/auth/androidpublisher"],
            )
        # A fresh client each call (cheap: the API description ships with
        # the library) since its HTTP connection isn't thread-safe.
        return build("androidpublisher", "v3", credentials=cls._google_credentials)

    def acknowledge_google_purchase(self, purchase_token: str, product_id: str) -> bool:
        """
        Acknowledge a Google Play subscription purchase. Google auto-refunds
        and revokes any subscription left unacknowledged for 3 days, so this
        must run once per initial purchase (renewals don't need it again).

        Best-effort: acknowledging an already-acknowledged purchase errors
        on Google's side, so failures here are logged, not raised -- this
        must never block the surrounding verification flow, which is the
        part that actually matters if this call fails.
        """
        try:
            service = self._build_android_publisher_service()
            service.purchases().subscriptions().acknowledge(
                packageName=settings.GOOGLE_PLAY_PACKAGE_NAME,
                subscriptionId=product_id,
                token=purchase_token,
                body={},
            ).execute()
            return True
        except Exception as e:
            log.warning(f"Google purchase acknowledgement failed (may already be acknowledged): {str(e)}")
            return False

    def verify_google_purchase(self, purchase_token: str, product_id: str) -> Optional[dict]:
        """
        Verify a subscription purchase with Google Play Developer API.
        Uses google-api-python-client with a service account.

        Returns subscription info dict, or None if Google says the token/
        product itself is invalid. Raises GoogleVerificationTransientError
        for auth/permission/network/5xx failures, since those may resolve
        on retry (e.g. during a Play Console developer account transfer)
        and callers on a retryable path (the RTDN webhook) should not treat
        them the same as a genuinely invalid purchase.
        """
        try:
            service = self._build_android_publisher_service()

            result = service.purchases().subscriptionsv2().get(
                packageName=settings.GOOGLE_PLAY_PACKAGE_NAME,
                token=purchase_token,
            ).execute()

            # The line item carries the expiry and the product actually
            # subscribed to (which changes on an upgrade/downgrade).
            line_item = (result.get("lineItems") or [{}])[0]
            expiry_str = line_item.get("expiryTime")
            expiry_time = (
                datetime.fromisoformat(expiry_str.replace("Z", "+00:00")) if expiry_str else None
            )

            state = result.get("subscriptionState")
            status = GOOGLE_STATE_MAP.get(state)
            if status is None:
                log.warning(f"Google purchase in unhandled state {state}")

            # Set when this purchase replaces an earlier one (upgrade,
            # downgrade, resubscribe): the earlier purchase's token.
            linked_token = result.get("linkedPurchaseToken")

            return {
                "original_transaction_id": linked_token or purchase_token,
                "linked_purchase_token": linked_token,
                "purchase_token": purchase_token,
                "product_id": line_item.get("productId") or product_id,
                "expires_date": expiry_time,
                "subscription_state": state,
                "status": status,
                "raw": result,
            }

        except HttpError as e:
            status_code = e.resp.status if e.resp else None
            if status_code in GOOGLE_INVALID_TOKEN_STATUSES:
                log.error(f"Google purchase verification failed (invalid token): {str(e)}")
                return None
            log.error(f"Google purchase verification failed (transient, status={status_code}): {str(e)}")
            raise GoogleVerificationTransientError(str(e)) from e
        except Exception as e:
            log.error(f"Google purchase verification failed (transient): {str(e)}")
            raise GoogleVerificationTransientError(str(e)) from e

    def process_google_webhook(self, message_data: dict, db: Session) -> bool:
        """
        Process a Google Real-Time Developer Notification.
        message_data is the decoded Pub/Sub message data.

        Returns False for a notification we understood but have nothing to
        do with (no purchase token, unknown subscription) — the caller
        should still ack these with 200. Raises on unexpected/infra
        failures so the caller can return a non-2xx and let Google retry
        instead of the event being silently dropped.
        """
        original_tx_id = None
        try:
            notification = message_data.get("subscriptionNotification")
            if not notification:
                log.warning("Google webhook: no subscriptionNotification in payload")
                return False

            purchase_token = notification.get("purchaseToken")
            notification_type = notification.get("notificationType")

            # Call Google API to get current subscription state
            product_id = notification.get("subscriptionId", "")
            verified = self.verify_google_purchase(purchase_token, product_id)
            if not verified:
                log.error("Google webhook: could not verify purchase token")
                return False

            original_tx_id = verified["original_transaction_id"]
            log.info(f"Google webhook: processing notification_type={notification_type} for original_transaction_id={original_tx_id}")
            subscription, is_current = self._find_google_subscription(
                db, purchase_token, verified.get("linked_purchase_token")
            )
            if not subscription:
                log.warning(f"Google webhook: subscription not found for {original_tx_id}")
                return False
            if not is_current:
                log.info(
                    f"Google webhook: token replaced by a newer purchase on subscription_id={subscription.id}, "
                    f"ignoring notification_type={notification_type}"
                )
                return True

            # Status comes from Google's live state, not from the notification
            # type: Pub/Sub may redeliver or reorder messages, and a late
            # RENEWED must not bring back a subscription Google now reports
            # as expired. Replays therefore leave the status as it should be.
            subscription_crud.update_status(
                db, subscription, verified.get("status"),
                expires_at=verified.get("expires_date"),
                product_id=verified.get("product_id"),
                purchase_token=purchase_token,
            )

            event_type = self._map_google_notification(notification_type)
            if event_type:
                subscription_crud.create_event(
                    db, subscription.id, event_type,
                    platform_event_data={"notification_type": notification_type, "raw": verified.get("raw")},
                )

            return True

        except Exception as e:
            log.error(
                f"Google webhook processing failed (original_transaction_id={original_tx_id}): {str(e)}"
            )
            raise

    @staticmethod
    def _find_google_subscription(
        db: Session, purchase_token: str, linked_token: Optional[str],
    ) -> tuple[Optional[Subscription], bool]:
        """
        Find the subscription a Google purchase token belongs to.

        An upgrade, downgrade or resubscribe creates a new token whose
        linkedPurchaseToken is the previous one, and the row then moves on
        to the new token. Returns (subscription, is_current): is_current is
        False when the row has already moved past this token, so its (now
        expired) state must not overwrite the row's.
        """
        subscription = subscription_crud.get_by_purchase_token(db, purchase_token)
        if subscription:
            return subscription, True
        if linked_token:
            # Successor of the token the row currently holds.
            subscription = subscription_crud.get_by_purchase_token(db, linked_token)
            if subscription:
                return subscription, True
        for key in (linked_token, purchase_token):
            if not key:
                continue
            subscription = subscription_crud.get_by_original_transaction_id(db, key)
            if subscription:
                # The row started from this chain but now holds another token.
                return subscription, subscription.purchase_token is None
        return None, False

    # ──────────────────────────────────────────────
    # Shared verification flow
    # ──────────────────────────────────────────────

    def process_verification(
        self,
        db: Session,
        user_id: int,
        platform: str,
        transaction_id: Optional[str],
        purchase_token: Optional[str],
        product_id: str,
    ) -> Optional[Subscription]:
        """
        Main verification flow called from the /subscriptions/verify endpoint.
        Validates with Apple/Google, upserts subscription, logs event, grants badge.

        A live subscription recorded on another account moves to user_id:
        only the store account that paid can restore it, so this is the same
        person on a new account. It is on one account at a time.
        """
        if platform == SubscriptionPlatform.APPLE:
            if not transaction_id:
                log.error("Apple verification requires transaction_id")
                return None
            verified = self.verify_apple_transaction(transaction_id)
        elif platform == SubscriptionPlatform.GOOGLE:
            if not purchase_token:
                # Client-input issue (e.g. a stuck pending-receipt retry with
                # an empty token), not a server fault -- warning keeps this
                # out of Sentry's error tracker instead of paging on noise.
                log.warning("Google verification requires purchase_token")
                return None
            try:
                verified = self.verify_google_purchase(purchase_token, product_id)
            except GoogleVerificationTransientError:
                return None
        else:
            log.error(f"Unknown platform: {platform}")
            return None

        if not verified:
            log.error(
                f"Verification failed for user_id={user_id}, platform={platform}, "
                f"transaction_id={transaction_id}, purchase_token={purchase_token}"
            )
            return None

        original_tx_id = verified["original_transaction_id"]
        # What the store reports now -- a restored purchase can be long
        # expired or refunded. None only for a Google state we don't map.
        store_status = verified.get("status")

        if platform == SubscriptionPlatform.GOOGLE:
            subscription, is_current = self._find_google_subscription(
                db, verified["purchase_token"], verified.get("linked_purchase_token")
            )
        else:
            subscription = subscription_crud.get_by_original_transaction_id(db, original_tx_id)
            is_current = True

        event_type = None
        if subscription and not is_current:
            log.info(
                f"Verification: purchase token replaced by a newer purchase on "
                f"subscription_id={subscription.id}, leaving it unchanged"
            )
        elif subscription:
            if subscription.user_id != user_id and store_status in PREMIUM_STATUSES:
                log.info(
                    f"Verification: moving subscription_id={subscription.id} "
                    f"from user_id={subscription.user_id} to user_id={user_id}"
                )
                subscription.user_id = user_id  # committed by update_status
            subscription_crud.update_status(
                db, subscription, store_status,
                expires_at=verified.get("expires_date"),
                transaction_id=verified.get("transaction_id"),
                product_id=verified.get("product_id"),
                purchase_token=verified.get("purchase_token"),
            )
            event_type = STATUS_EVENT_TYPES[subscription.status]
        else:
            subscription = Subscription(
                user_id=user_id,
                platform=platform,
                original_transaction_id=original_tx_id,
                transaction_id=verified.get("transaction_id"),
                purchase_token=verified.get("purchase_token"),
                product_id=verified.get("product_id") or product_id,
                status=store_status or SubscriptionStatus.EXPIRED,
                expires_at=verified.get("expires_date"),
            )
            db.add(subscription)
            db.commit()
            db.refresh(subscription)
            event_type = SubscriptionEventType.INITIAL_PURCHASE

        if platform == SubscriptionPlatform.GOOGLE:
            self.acknowledge_google_purchase(
                verified.get("purchase_token"), verified.get("product_id") or product_id
            )

        if event_type:
            subscription_crud.create_event(
                db, subscription.id, event_type,
                platform_event_data=verified.get("raw"),
            )

        # Grant permanent supporter badge
        subscription_crud.grant_supporter_badge(db, user_id)

        log.info(
            f"Verification succeeded for user_id={user_id}, subscription_id={subscription.id}, "
            f"platform={platform}, status={subscription.status}, expires_at={subscription.expires_at}"
        )
        return subscription

    # ──────────────────────────────────────────────
    # Diagnostics (admin)
    # ──────────────────────────────────────────────

    def run_subscription_diagnostics(
        self, db: Session,
        platform: Optional[SubscriptionPlatform] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
    ) -> list[dict]:
        """
        Compare active/grace_period subscriptions against the platform's
        live, authoritative status and report drift. Read-only -- does not
        write any corrections, just reports.

        One external API call per subscription, so this is meant to be
        triggered on demand by an admin, not run on a hot path or scheduled
        at high frequency. Pass `platform` and/or `limit`/`offset` to page
        through in batches at real subscriber counts -- unfiltered, a full
        run can take minutes and risk the request itself timing out.
        Ordered by id so limit/offset paging is stable across calls.

        Limitation: Apple's and Google's APIs only let us look up a
        purchase we already know the identifier for. A purchase that
        exists on their side but was never recorded in our DB at all (e.g.
        a missed initial notification with no matching /verify call) is
        invisible to this check.
        """
        query = db.query(Subscription).filter(
            Subscription.status.in_([SubscriptionStatus.ACTIVE, SubscriptionStatus.GRACE_PERIOD])
        ).order_by(Subscription.id)
        if platform is not None:
            query = query.filter(Subscription.platform == platform)
        if offset is not None:
            query = query.offset(offset)
        if limit is not None:
            query = query.limit(limit)
        candidates = query.all()

        # Release the DB connection back to the pool before the external
        # API loop below: everything we need from `candidates` is already
        # loaded, and each iteration can take a while (Apple verification
        # includes an online OCSP check)
        db.close()

        # One Apple client/verifier per environment for the whole run: the
        # verifier caches its certificate (OCSP) checks for 15 minutes, so
        # reusing it saves two calls to Apple per subscription.
        apple_contexts = None
        issues = []
        for sub in candidates:
            if sub.platform == SubscriptionPlatform.APPLE:
                if apple_contexts is None:
                    apple_contexts = self._apple_contexts()
                live = self._get_apple_live_status(sub.original_transaction_id, apple_contexts)
            elif sub.platform == SubscriptionPlatform.GOOGLE:
                if not sub.purchase_token:
                    issues.append(self._diagnostic_issue(sub, "missing_purchase_token"))
                    continue
                live = self._get_google_live_status(sub.purchase_token, sub.product_id)
            else:
                continue

            if live is None:
                issues.append(self._diagnostic_issue(sub, "could_not_verify"))
                continue

            status_drift = live["status"] is not None and live["status"] != sub.status
            expiry_drift = (
                live["expires_at"] is not None and sub.expires_at is not None and
                abs((live["expires_at"].replace(tzinfo=None) - sub.expires_at).total_seconds())
                > DIAGNOSTICS_EXPIRY_DRIFT_TOLERANCE_SECONDS
            )

            if status_drift or expiry_drift:
                issues.append(self._diagnostic_issue(
                    sub,
                    "status_drift" if status_drift else "expiry_drift",
                    live_status=live["status"].value if live["status"] else live["raw_status"],
                    live_expires_at=live["expires_at"],
                ))

        return issues

    @staticmethod
    def _diagnostic_issue(
        sub: Subscription, issue: str,
        live_status: Optional[str] = None, live_expires_at: Optional[datetime] = None,
    ) -> dict:
        return {
            "subscription_id": sub.id,
            "user_id": sub.user_id,
            "platform": sub.platform.value,
            "original_transaction_id": sub.original_transaction_id,
            "issue": issue,
            "local_status": sub.status.value,
            "local_expires_at": sub.expires_at.isoformat() if sub.expires_at else None,
            "live_status": live_status,
            "live_expires_at": live_expires_at.isoformat() if live_expires_at else None,
        }

    def _apple_contexts(self) -> list[tuple[AppStoreServerAPIClient, SignedDataVerifier]]:
        """(client, verifier) for PRODUCTION then SANDBOX; empty without a private key."""
        private_key = self._read_apple_private_key()
        if not private_key:
            return []
        root_certs = self._load_apple_root_certificates()
        return [
            (self._apple_client(private_key, environment), self._apple_verifier(root_certs, environment))
            for environment in (Environment.PRODUCTION, Environment.SANDBOX)
        ]

    def _get_apple_live_status(
        self, original_transaction_id: str,
        apple_contexts: list[tuple[AppStoreServerAPIClient, SignedDataVerifier]],
    ) -> Optional[dict]:
        """Apple's current status for one subscription, trying PRODUCTION then SANDBOX."""
        for client, verifier in apple_contexts:
            latest = self._get_apple_latest_transaction(client, verifier, original_transaction_id)
            if latest:
                return {
                    "status": latest["status"],
                    "raw_status": latest["raw_status"],
                    "expires_at": _from_apple_ms(latest["transaction"].expiresDate),
                }
        return None

    def _get_google_live_status(self, purchase_token: str, product_id: str) -> Optional[dict]:
        try:
            verified = self.verify_google_purchase(purchase_token, product_id)
        except GoogleVerificationTransientError:
            return None
        if not verified:
            return None
        return {
            "status": verified.get("status"),
            "raw_status": verified.get("subscription_state"),
            "expires_at": verified.get("expires_date"),
        }

    # ──────────────────────────────────────────────
    # Helpers
    # ──────────────────────────────────────────────

    @staticmethod
    def _apple_client(private_key: bytes, environment) -> AppStoreServerAPIClient:
        return AppStoreServerAPIClient(
            signing_key=private_key,
            key_id=settings.APPLE_KEY_ID,
            issuer_id=settings.APPLE_ISSUER_ID,
            bundle_id=settings.APPLE_BUNDLE_ID,
            environment=environment,
        )

    @staticmethod
    def _apple_verifier(root_certs: list[bytes], environment) -> SignedDataVerifier:
        return SignedDataVerifier(
            root_certificates=root_certs,
            enable_online_checks=True,
            environment=environment,
            bundle_id=settings.APPLE_BUNDLE_ID,
            app_apple_id=settings.APPLE_APP_ID,
        )

    def _read_apple_private_key(self) -> Optional[bytes]:
        try:
            with open(settings.APPLE_PRIVATE_KEY_PATH, "rb") as f:
                return f.read()
        except Exception as e:
            log.error(f"Could not read Apple private key: {str(e)}")
            return None

    def _load_apple_root_certificates(self) -> list[bytes]:
        try:
            with open(settings.APPLE_ROOT_CA_CERT_PATH, "rb") as f:
                return [f.read()]
        except Exception as e:
            log.error(f"Could not read Apple root CA certificate: {str(e)}")
            return []

    @staticmethod
    def _map_apple_notification(
        notification_type: str, subtype: Optional[str] = None
    ) -> tuple[Optional[SubscriptionEventType], Optional[SubscriptionStatus]]:
        """Map Apple notification type to our event type and subscription status."""
        # Handle DID_CHANGE_RENEWAL_STATUS subtypes
        if notification_type == "DID_CHANGE_RENEWAL_STATUS":
            if subtype == "AUTO_RENEW_ENABLED":
                return (SubscriptionEventType.RENEWAL, None)
            elif subtype == "AUTO_RENEW_DISABLED":
                return (SubscriptionEventType.CANCELLATION, None)
            return (None, None)

        mapping = {
            "DID_RENEW": (SubscriptionEventType.RENEWAL, SubscriptionStatus.ACTIVE),
            "EXPIRED": (SubscriptionEventType.EXPIRY, SubscriptionStatus.EXPIRED),
            "GRACE_PERIOD_EXPIRED": (SubscriptionEventType.EXPIRY, SubscriptionStatus.EXPIRED),
            "DID_FAIL_TO_RENEW": (SubscriptionEventType.GRACE_PERIOD, SubscriptionStatus.GRACE_PERIOD),
            "REFUND": (SubscriptionEventType.REFUND, SubscriptionStatus.CANCELLED),
            "SUBSCRIBED": (SubscriptionEventType.INITIAL_PURCHASE, SubscriptionStatus.ACTIVE),
        }
        return mapping.get(notification_type, (None, None))

    @staticmethod
    def _map_google_notification(notification_type: int) -> Optional[SubscriptionEventType]:
        """
        Map Google RTDN notification type (int) to the event we log. The
        status itself is taken from Google's live subscriptionState, not
        from the notification type (see process_google_webhook).
        """
        # Google notification types: https://developer.android.com/google/play/billing/rtdn-reference
        mapping = {
            1: SubscriptionEventType.RENEWAL,           # SUBSCRIPTION_RECOVERED
            2: SubscriptionEventType.RENEWAL,           # SUBSCRIPTION_RENEWED
            3: SubscriptionEventType.CANCELLATION,      # SUBSCRIPTION_CANCELED (still active until period end)
            4: SubscriptionEventType.INITIAL_PURCHASE,  # SUBSCRIPTION_PURCHASED
            5: SubscriptionEventType.GRACE_PERIOD,      # SUBSCRIPTION_ON_HOLD
            6: SubscriptionEventType.GRACE_PERIOD,      # SUBSCRIPTION_IN_GRACE_PERIOD
            7: SubscriptionEventType.RENEWAL,           # SUBSCRIPTION_RESTARTED
            10: SubscriptionEventType.PAUSED,           # SUBSCRIPTION_PAUSED
            11: SubscriptionEventType.PAUSED,           # SUBSCRIPTION_PAUSE_SCHEDULE_CHANGED
            12: SubscriptionEventType.REFUND,           # SUBSCRIPTION_REVOKED
            13: SubscriptionEventType.EXPIRY,           # SUBSCRIPTION_EXPIRED
        }
        return mapping.get(notification_type)


subscription_service = SubscriptionService()
