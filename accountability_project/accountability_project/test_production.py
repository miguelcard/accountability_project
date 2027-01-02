import importlib
import os
import sys
from unittest import mock

from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory, SimpleTestCase, override_settings

from accountability_project.client_ip import get_client_ip

PRODUCTION = 'accountability_project.settings.production'

REQUIRED_ENV = {
    'SECRET_KEY': 'test-key',
    'ALLOWED_HOSTS': 'api.example.com, other.example.com',
    'DB_NAME': 'db',
    'DB_USER': 'user',
    'DB_PASSWORD': 'password',
    'DB_HOST': 'host',
    'REDIS_URL': 'redis://cache:6379/1',
}


def load_production(env):
    sys.modules.pop(PRODUCTION, None)
    with mock.patch.dict(os.environ, env, clear=True):
        return importlib.import_module(PRODUCTION)


class ProductionSettingsTests(SimpleTestCase):

    def test_locks_down_debug_origins_and_hosts(self):
        production = load_production(REQUIRED_ENV)

        self.assertFalse(production.DEBUG)
        self.assertFalse(production.CORS_ALLOW_ALL_ORIGINS)
        self.assertEqual(production.CORS_ALLOWED_ORIGINS, ['https://localhost'])
        self.assertEqual(production.ALLOWED_HOSTS, ['api.example.com', 'other.example.com'])

    def test_web_server_port_does_not_become_the_database_port(self):
        production = load_production({**REQUIRED_ENV, 'PORT': '10000'})

        self.assertEqual(production.DATABASES['default']['PORT'], '5432')

    def test_refuses_to_start_without_a_required_variable(self):
        for name in REQUIRED_ENV:
            with self.subTest(name=name), self.assertRaisesMessage(ImproperlyConfigured, name):
                load_production({key: value for key, value in REQUIRED_ENV.items() if key != name})


class ClientIpTests(SimpleTestCase):

    def client_ip(self, forwarded=None):
        extra = {'REMOTE_ADDR': '10.0.0.1'}
        if forwarded is not None:
            extra['HTTP_X_FORWARDED_FOR'] = forwarded
        return get_client_ip(RequestFactory().get('/', **extra))

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_ignores_addresses_the_client_sent_itself(self):
        self.assertEqual(self.client_ip('1.1.1.1, 203.0.113.7'), '203.0.113.7')

    @override_settings(TRUSTED_PROXY_COUNT=2)
    def test_skips_each_trusted_proxy(self):
        self.assertEqual(self.client_ip('203.0.113.7, 198.51.100.2'), '203.0.113.7')

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_falls_back_to_the_connection_address(self):
        self.assertEqual(self.client_ip(), '10.0.0.1')

    @override_settings(TRUSTED_PROXY_COUNT=0)
    def test_does_not_trust_the_header_without_a_proxy(self):
        self.assertEqual(self.client_ip('1.1.1.1'), '10.0.0.1')
