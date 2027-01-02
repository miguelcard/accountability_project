"""
A Django user is created only when a guest chooses a username (or signs up through an invite with one),
never just because a Firebase token was seen. These tests go through the real FirebaseAuthentication with
Firebase itself mocked.
"""
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from firebase_admin import auth as firebase_auth
from rest_framework.test import APIClient

from Models.spaces.models import MAX_MEMBERS_PER_SPACE_FREE_TIER, PendingInvite, Space, SpaceRole
from Models.spaces.api.api import _user_or_firebase_uid_key
from Models.users.models import User

VERIFY = 'firebase.authentication.firebase_auth.verify_id_token'
GET_FIREBASE_USER = 'firebase.authentication.firebase_auth.get_user'


def token_for(uid: str, provider: str = 'anonymous', email: str = '') -> dict:
    return {'uid': uid, 'email': email, 'firebase': {'sign_in_provider': provider}}


TERMS = '2026-12-31'


class FirebaseGuestTestCase(TestCase):
    """Client whose requests carry a (mocked) Firebase token for `self.token`."""

    token = token_for('uid_guest')

    def setUp(self):
        verify = patch(VERIFY, side_effect=lambda *_a, **_k: self.token)
        get_user = patch(GET_FIREBASE_USER, return_value=MagicMock())  # the Firebase account exists
        verify.start()
        self.get_firebase_user = get_user.start()
        self.addCleanup(patch.stopall)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION='Bearer some-token')

    def assertNoUserCreated(self):
        self.assertEqual(User.objects.count(), 0)


class GuestWithoutProfileApiTests(FirebaseGuestTestCase):
    def test_reading_the_profile_reports_it_is_pending_and_creates_nothing(self):
        resp = self.client.get(reverse('user'))

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['profile_pending'])
        self.assertIsNone(resp.data['username'])
        self.assertTrue(resp.data['is_anonymous_firebase_user'])
        self.assertNoUserCreated()

    def test_any_number_of_guest_requests_leave_no_user_behind(self):
        for _ in range(3):
            self.client.get(reverse('user'))
            self.client.get(reverse('spaces'))
            self.client.get(reverse('user-xp-stats'))
        self.assertNoUserCreated()

    def test_other_endpoints_answer_username_required(self):
        for url in (reverse('spaces'), reverse('user-xp-stats'), reverse('spacerole-invite'), reverse('search-user')):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 403, url)
            self.assertEqual(resp.data['error']['code'], 'USERNAME_REQUIRED', url)
        self.assertNoUserCreated()

    def test_a_guest_without_a_profile_cannot_delete_an_account(self):
        resp = self.client.delete(reverse('user'))
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.data['error']['code'], 'USERNAME_REQUIRED')

    def test_username_availability_check_stays_reachable(self):
        resp = self.client.get(reverse('check-user-exists'), {'username': 'free_name'})
        self.assertEqual(resp.status_code, 200)
        self.assertNoUserCreated()

    def test_registered_firebase_account_without_a_row_is_pending_too(self):
        self.token = token_for('uid_reg', 'password', 'reg@test.com')
        resp = self.client.get(reverse('user'))
        self.assertTrue(resp.data['profile_pending'])
        self.assertEqual(resp.data['email'], 'reg@test.com')
        self.assertNoUserCreated()


class ChoosingAUsernameTests(FirebaseGuestTestCase):
    def _choose(self, username, terms_version=TERMS):
        body = {'username': username} if terms_version is None else {'username': username, 'terms_version': terms_version}
        return self.client.patch(reverse('user'), body, format='json')

    def test_accepting_the_terms_is_recorded(self):
        resp = self._choose('miggy')

        self.assertEqual(resp.data['terms_version'], TERMS)
        user = User.objects.get()
        self.assertEqual(user.terms_version.isoformat(), TERMS)
        self.assertIsNotNone(user.terms_accepted_at)

    def test_no_account_is_created_without_accepting_the_terms(self):
        for bad in (None, '', 'yes', True):
            with self.subTest(terms_version=bad):
                resp = self.client.patch(reverse('user'), {'username': 'miggy', 'terms_version': bad}, format='json')

                self.assertEqual(resp.status_code, 400)
                self.assertIn('terms_version', resp.data)
        self.assertEqual(self._choose('miggy', terms_version=None).status_code, 400)
        self.assertNoUserCreated()

    def test_an_existing_account_can_accept_newer_terms_but_not_go_back(self):
        self._choose('miggy')

        self.client.patch(reverse('user'), {'terms_version': '2027-05-01'}, format='json')
        accepted_at = User.objects.get().terms_accepted_at
        self.client.patch(reverse('user'), {'terms_version': '2020-01-01'}, format='json')

        user = User.objects.get()
        self.assertEqual(user.terms_version.isoformat(), '2027-05-01')
        self.assertEqual(user.terms_accepted_at, accepted_at)

    def test_a_suspended_account_is_refused(self):
        self._choose('miggy')
        User.objects.update(is_active=False)

        for url in (reverse('user'), reverse('spaces')):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 403, url)
            self.assertEqual(resp.data['error']['code'], 'ACCOUNT_SUSPENDED', url)

    def test_choosing_a_username_creates_the_user_with_it(self):
        resp = self._choose('MiGgY')

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['username'], 'miggy')
        user = User.objects.get()
        self.assertEqual(user.firebase_uid, 'uid_guest')
        self.assertEqual(user.username, 'miggy')
        self.assertTrue(user.is_anonymous_firebase_user)

    def test_after_choosing_the_profile_is_a_normal_one_and_other_endpoints_work(self):
        self._choose('miggy')

        profile = self.client.get(reverse('user'))
        self.assertEqual(profile.status_code, 200)
        self.assertNotIn('profile_pending', profile.data)
        self.assertEqual(profile.data['username'], 'miggy')
        self.assertEqual(self.client.get(reverse('spaces')).status_code, 200)

    def test_a_registered_account_keeps_its_email_and_flag(self):
        self.token = token_for('uid_reg', 'password', 'reg@test.com')
        self._choose('miggy')

        user = User.objects.get()
        self.assertEqual(user.email, 'reg@test.com')
        self.assertFalse(user.is_anonymous_firebase_user)

    def test_only_the_username_is_read_when_creating(self):
        self.client.patch(
            reverse('user'), {'username': 'miggy', 'terms_version': TERMS, 'email': 'evil@test.com', 'is_staff': True}, format='json'
        )
        user = User.objects.get()
        self.assertEqual(user.email, 'uid_guest@anonymous.firebase')
        self.assertFalse(user.is_staff)

    def test_invalid_usernames_are_refused_and_create_nothing(self):
        for bad in ('ab', 'has space', 'x' * 21, 'fb_sneaky', 'FB_Sneaky', '', None):
            resp = self._choose(bad)
            self.assertEqual(resp.status_code, 400, repr(bad))
            self.assertIn('username', resp.data, repr(bad))
        self.assertNoUserCreated()

    def test_a_username_that_is_taken_ignoring_case_is_refused_and_creates_nothing(self):
        User.objects.create(username='taken', email='t@test.com', firebase_uid='uid_other')

        resp = self._choose('TAKEN')

        self.assertEqual(resp.status_code, 400)
        self.assertIn('username', resp.data)
        self.assertEqual(User.objects.count(), 1)

    def test_sending_it_twice_does_not_duplicate_or_fail(self):
        self.assertEqual(self._choose('miggy').status_code, 200)
        self.assertEqual(self._choose('miggy').status_code, 200)
        self.assertEqual(User.objects.count(), 1)

    def test_an_email_already_owned_by_another_user_is_refused_and_creates_nothing(self):
        User.objects.create(username='owner', email='reg@test.com', firebase_uid='uid_owner')
        self.token = token_for('uid_reg', 'password', 'REG@test.com')

        resp = self._choose('miggy')

        self.assertEqual(resp.status_code, 400)
        self.assertIn('email', resp.data)
        self.assertEqual(User.objects.count(), 1)

    def test_the_token_of_a_deleted_firebase_account_cannot_create_a_user(self):
        self.get_firebase_user.side_effect = firebase_auth.UserNotFoundError('gone')

        resp = self._choose('miggy')

        # authentication failures answer 403 in this project (the authenticator sends no WWW-Authenticate header)
        self.assertEqual(resp.status_code, 403)
        self.assertIn('no longer exists', str(resp.data['detail']))
        self.assertNoUserCreated()

    def test_a_firebase_outage_does_not_stop_a_new_user_from_choosing_a_username(self):
        self.get_firebase_user.side_effect = Exception('firebase unreachable')
        self.assertEqual(self._choose('miggy').status_code, 200)
        self.assertEqual(User.objects.count(), 1)

    def test_existing_placeholder_users_can_still_change_their_username(self):
        User.objects.create(username='fb_uid_guest', email='uid_guest@anonymous.firebase',
                            firebase_uid='uid_guest', is_anonymous_firebase_user=True)

        resp = self._choose('miggy')

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(User.objects.get().username, 'miggy')


class InviteSignupCreatesTheUserTests(FirebaseGuestTestCase):
    """The invite link page registers an email on a guest session, then accepts the invite."""

    def setUp(self):
        super().setUp()
        self.admin = User.objects.create(username='host', email='host@test.com', firebase_uid='uid_host')
        self.space = Space.objects.create(creator=self.admin, name='Gym Crew')
        SpaceRole.objects.create(member=self.admin, space=self.space, role='admin')
        self.invite = PendingInvite.objects.create(email='invited@test.com', space=self.space, invited_by=self.admin)
        self.token = token_for('uid_invited', 'password', 'invited@test.com')
        self.accept_url = reverse('invite-accept')
        self.users_before = User.objects.count()

    def _accept(self, terms_version=TERMS, **extra):
        if terms_version is not None:
            extra['terms_version'] = terms_version
        return self.client.post(self.accept_url, {'token': str(self.invite.token), **extra}, format='json')

    def test_accepting_an_invite_as_a_new_person_needs_the_terms(self):
        resp = self._accept(username='newbie', terms_version=None)

        self.assertEqual(resp.status_code, 400)
        self.assertIn('terms_version', resp.data)
        self.assertEqual(User.objects.count(), self.users_before)
        self.invite.refresh_from_db()
        self.assertFalse(self.invite.accepted)

    def test_accepting_creates_the_user_with_the_chosen_username_and_joins_the_space(self):
        resp = self._accept(username='Newbie')

        self.assertEqual(resp.status_code, 201)
        user = User.objects.get(firebase_uid='uid_invited')
        self.assertEqual(user.username, 'newbie')
        self.assertEqual(user.email, 'invited@test.com')
        self.assertTrue(SpaceRole.objects.filter(member=user, space=self.space, role='member').exists())
        self.invite.refresh_from_db()
        self.assertTrue(self.invite.accepted)

    def test_the_invite_details_endpoint_is_reachable_by_the_guest_and_creates_nothing(self):
        resp = self.client.get(reverse('invite-details'), {'token': str(self.invite.token)})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(User.objects.count(), self.users_before)

    def test_a_missing_username_is_refused_and_nothing_is_created_or_accepted(self):
        resp = self._accept()

        self.assertEqual(resp.status_code, 400)
        self.assertIn('username', resp.data)
        self.assertEqual(User.objects.count(), self.users_before)
        self.invite.refresh_from_db()
        self.assertFalse(self.invite.accepted)

    def test_an_invalid_or_taken_username_is_refused_and_nothing_is_created(self):
        for bad in ('ab', 'fb_nope', 'HOST'):
            resp = self._accept(username=bad)
            self.assertEqual(resp.status_code, 400, bad)
            self.assertIn('username', resp.data, bad)
        self.assertEqual(User.objects.count(), self.users_before)
        self.invite.refresh_from_db()
        self.assertFalse(self.invite.accepted)

    def test_a_full_space_rolls_back_the_user_creation_too(self):
        for i in range(MAX_MEMBERS_PER_SPACE_FREE_TIER - 1):
            filler = User.objects.create(username=f'filler{i}', email=f'f{i}@test.com', firebase_uid=f'uid_f{i}')
            SpaceRole.objects.create(member=filler, space=self.space, role='member')
        users_before = User.objects.count()

        resp = self._accept(username='newbie')

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['error']['code'], 'SPACE_MEMBER_LIMIT_REACHED')
        self.assertEqual(User.objects.count(), users_before)
        self.invite.refresh_from_db()
        self.assertFalse(self.invite.accepted)

    def test_a_guest_who_has_not_registered_an_email_cannot_accept_and_creates_nothing(self):
        self.token = token_for('uid_still_anon', 'anonymous')
        resp = self._accept(username='newbie')
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(User.objects.count(), self.users_before)

    def test_an_invite_for_another_email_creates_nothing(self):
        self.token = token_for('uid_other', 'password', 'someone-else@test.com')
        resp = self._accept(username='newbie')
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(User.objects.count(), self.users_before)

    def test_an_expired_invite_creates_nothing(self):
        self.invite.expires_at = timezone.now() - timedelta(hours=1)
        self.invite.save()
        resp = self._accept(username='newbie')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(User.objects.count(), self.users_before)

    def test_a_user_that_already_exists_accepts_without_a_username(self):
        User.objects.create(username='already', email='invited@test.com', firebase_uid='uid_invited')
        resp = self._accept()
        self.assertEqual(resp.status_code, 201)


class RateLimitKeyForGuestsTests(TestCase):
    def test_guests_do_not_share_one_bucket(self):
        class FakeRequest:
            def __init__(self, user):
                self.user = user

        guest_a = User(firebase_uid='uid_a')
        guest_b = User(firebase_uid='uid_b')
        real = User.objects.create(username='real', email='r@test.com', firebase_uid='uid_real')

        self.assertNotEqual(_user_or_firebase_uid_key(None, FakeRequest(guest_a)), _user_or_firebase_uid_key(None, FakeRequest(guest_b)))
        self.assertEqual(_user_or_firebase_uid_key(None, FakeRequest(real)), str(real.pk))
