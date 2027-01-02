"""
PATCH / PUT /api/v1/user/ may only change profile fields: everything else on the user is set by the server.
"""
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from Models.users.models import User


class ProtectedUserFieldsTests(TestCase):

    def setUp(self):
        self.user = User.objects.create(username='regular', email='regular@test.com', firebase_uid='uid_regular')
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _attempt(self, method):
        return getattr(self.client, method)(reverse('user'), {
            'username': 'regular',
            'is_staff': True,
            'is_superuser': True,
            'is_active': False,
            'email': 'someone.else@test.com',
            'firebase_uid': 'uid_someone_else',
            'is_anonymous_firebase_user': True,
            'terms_accepted_at': '2000-01-01T00:00:00Z',
        }, format='json')

    def test_a_user_cannot_give_themselves_privileges_or_change_identity_fields(self):
        for method in ('patch', 'put'):
            with self.subTest(method=method):
                self._attempt(method)

                self.user.refresh_from_db()
                self.assertFalse(self.user.is_staff)
                self.assertFalse(self.user.is_superuser)
                self.assertTrue(self.user.is_active)
                self.assertEqual(self.user.email, 'regular@test.com')
                self.assertEqual(self.user.firebase_uid, 'uid_regular')
                self.assertFalse(self.user.is_anonymous_firebase_user)
                self.assertIsNone(self.user.terms_accepted_at)

    def test_the_admin_api_stays_closed_after_the_attempt(self):
        self._attempt('patch')
        self.client.force_authenticate(user=User.objects.get(pk=self.user.pk))

        response = self.client.get('/api/v1/admin/users/')

        self.assertEqual(response.status_code, 403)

    def test_profile_fields_can_still_be_changed(self):
        response = self.client.patch(reverse('user'), {'name': 'New Name', 'about': 'Hi', 'avatar_seed': 'abc'}, format='json')

        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual((self.user.name, self.user.about, self.user.avatar_seed), ('New Name', 'Hi', 'abc'))
