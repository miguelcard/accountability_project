from unittest.mock import patch

from django.conf import settings
from django.test import RequestFactory, TestCase, override_settings
from firebase_admin.auth import InvalidIdTokenError
from rest_framework.exceptions import AuthenticationFailed

from Models.users.models import User
from firebase.authentication import FirebaseAuthentication


def make_decoded_token(uid: str, sign_in_provider: str, email: str = "") -> dict:
    """Builds a minimal Firebase decoded-token dict, shaped like what
    firebase_admin.auth.verify_id_token() returns."""
    return {
        "uid": uid,
        "email": email,
        "firebase": {"sign_in_provider": sign_in_provider},
    }


class GetOrCreateUserTests(TestCase):
    """
    Covers FirebaseAuthentication._get_or_create_user(), in particular the
    anonymous -> registered upgrade sync that happens after linkWithCredential()
    (frontend) results in the *same* firebase_uid being re-sent with a
    non-anonymous sign_in_provider.
    """

    def test_creates_new_anonymous_user(self):
        token = make_decoded_token("uid_new_anon", "anonymous")
        user = FirebaseAuthentication._get_or_create_user(token)

        self.assertEqual(user.firebase_uid, "uid_new_anon")
        self.assertTrue(user.is_anonymous_firebase_user)
        self.assertEqual(User.objects.filter(firebase_uid="uid_new_anon").count(), 1)

    def test_creates_new_non_anonymous_user(self):
        token = make_decoded_token("uid_new_named", "password", email="named@test.com")
        user = FirebaseAuthentication._get_or_create_user(token)

        self.assertFalse(user.is_anonymous_firebase_user)
        self.assertEqual(user.email, "named@test.com")

    def test_returning_anonymous_user_is_unchanged(self):
        # First sighting creates the anonymous user.
        token = make_decoded_token("uid_still_anon", "anonymous")
        FirebaseAuthentication._get_or_create_user(token)

        # Second request with the same anonymous token should not alter the user.
        user = FirebaseAuthentication._get_or_create_user(token)

        self.assertTrue(user.is_anonymous_firebase_user)
        self.assertEqual(user.email, "uid_still_anon@anonymous.firebase")

    def test_anonymous_user_upgrades_to_email_account_after_link(self):
        """
        Simulates the real invite flow:
        1. User signs in anonymously (uid X, sign_in_provider="anonymous").
        2. User calls linkWithEmail() on the frontend, which upgrades the SAME
           Firebase uid X to sign_in_provider="password" with a real email.
        3. The next authenticated request carries a decoded token for uid X with
           the new provider/email -> the Django User row must be upgraded in place
           (same PK, no duplicate row), so PendingInvite email-matching succeeds.
        """
        uid = "uid_link_flow"

        pre_link_token = make_decoded_token(uid, "anonymous")
        anon_user = FirebaseAuthentication._get_or_create_user(pre_link_token)
        self.assertTrue(anon_user.is_anonymous_firebase_user)
        original_pk = anon_user.pk

        post_link_token = make_decoded_token(uid, "password", email="upgraded@test.com")
        upgraded_user = FirebaseAuthentication._get_or_create_user(post_link_token)

        self.assertEqual(upgraded_user.pk, original_pk, "must upgrade the same row, not create a new one")
        self.assertFalse(upgraded_user.is_anonymous_firebase_user)
        self.assertEqual(upgraded_user.email, "upgraded@test.com")
        self.assertEqual(User.objects.filter(firebase_uid=uid).count(), 1)

    def test_upgrade_conflict_when_email_already_taken_keeps_user_anonymous(self):
        """
        If another Django user already owns the target email (e.g. a stale/duplicate
        registration), the upgrade must not crash and must leave the anonymous user
        as-is rather than raising an unhandled IntegrityError.
        """
        User.objects.create(
            username="existing_owner",
            email="taken@test.com",
            firebase_uid="uid_existing_owner",
        )

        uid = "uid_conflict"
        pre_link_token = make_decoded_token(uid, "anonymous")
        anon_user = FirebaseAuthentication._get_or_create_user(pre_link_token)
        self.assertTrue(anon_user.is_anonymous_firebase_user)

        post_link_token = make_decoded_token(uid, "password", email="taken@test.com")
        result_user = FirebaseAuthentication._get_or_create_user(post_link_token)

        result_user.refresh_from_db()
        self.assertTrue(result_user.is_anonymous_firebase_user)
        self.assertNotEqual(result_user.email, "taken@test.com")


    def test_concurrent_first_requests_do_not_fail_with_integrity_error(self):
        """
        A brand-new user fires several requests at once. If another request already created the
        row between our lookup and our insert, we must return that row instead of crashing.
        """
        token = make_decoded_token("uid_race", "anonymous")
        existing = FirebaseAuthentication._get_or_create_user(token)

        # Make the lookup miss (as if it ran before the other request committed), so the insert collides.
        with patch.object(User.objects, "get", side_effect=User.DoesNotExist):
            result = FirebaseAuthentication._get_or_create_user(token)

        self.assertEqual(result.pk, existing.pk)
        self.assertEqual(User.objects.filter(firebase_uid="uid_race").count(), 1)


class TokenVerificationTests(TestCase):
    """
    Regression test for "Invalid Firebase token." on the first request after a fresh sign-in: a token is valid
    from the second it is issued, so a server clock slightly behind Google's rejected it ("Token used too
    early") until the token aged a few seconds. firebase-admin has no tolerance unless it is asked for one.
    """

    VERIFY = "firebase.authentication.firebase_auth.verify_id_token"

    class OpenView:
        allow_provisional_user = True

    def _request(self):
        request = RequestFactory().get("/", HTTP_AUTHORIZATION="Bearer some-token")
        request.parser_context = {"view": self.OpenView()}
        return request

    @override_settings(FIREBASE_TOKEN_CLOCK_SKEW_SECONDS=17)
    def test_verifies_with_the_configured_clock_skew_tolerance(self):
        with patch(self.VERIFY, return_value=make_decoded_token("uid_skew", "anonymous")) as verify:
            FirebaseAuthentication().authenticate(self._request())

        verify.assert_called_once_with("some-token", clock_skew_seconds=17)

    def test_default_clock_skew_tolerance_is_not_zero(self):
        self.assertGreater(settings.FIREBASE_TOKEN_CLOCK_SKEW_SECONDS, 0)

    def test_invalid_token_is_refused_and_the_real_reason_is_logged(self):
        error = InvalidIdTokenError("Token used too early, 100 < 105.")

        with patch(self.VERIFY, side_effect=error), self.assertLogs("firebase.authentication", "WARNING") as logs:
            with self.assertRaises(AuthenticationFailed) as ctx:
                FirebaseAuthentication().authenticate(self._request())

        self.assertEqual(str(ctx.exception.detail), "Invalid Firebase token.")
        self.assertIn("Token used too early", logs.output[0])
