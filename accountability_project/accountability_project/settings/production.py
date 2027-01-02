"""
Production settings. Everything that differs per deployment comes from environment
variables; see env.production.example at the repository root.
"""
import os

from django.core.exceptions import ImproperlyConfigured

from .base import *


def _require(name):
    value = os.environ.get(name)
    if not value:
        raise ImproperlyConfigured(f'Set the {name} environment variable.')
    return value


def _list(value):
    return [item.strip() for item in value.split(',') if item.strip()]


DEBUG = False

# No fallback: starting with a publicly known key would be worse than not starting.
SECRET_KEY = _require('SECRET_KEY')

ALLOWED_HOSTS = _list(_require('ALLOWED_HOSTS'))

# Only the listed origins may call the API from a browser or WebView.
# https://localhost is where the Android app is served from.
CORS_ALLOW_ALL_ORIGINS = False
CORS_ALLOWED_ORIGINS = _list(os.environ.get('CORS_ALLOWED_ORIGINS', 'https://localhost'))
CORS_ALLOWED_ORIGIN_REGEXES = []

# TLS ends at the host's proxy, which tells Django the original scheme in this header.
# Only safe behind a proxy that sets (and overwrites) it.
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True

# Rate limits by IP must count the client, not the proxy (see accountability_project/client_ip.py).
TRUSTED_PROXY_COUNT = int(os.environ.get('TRUSTED_PROXY_COUNT', '1'))
RATELIMIT_IP_META_KEY = 'accountability_project.client_ip.get_client_ip'


# Database
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases
# DB_ prefixed: most hosts set PORT for the web server, and shells set USER and HOST.
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': _require('DB_NAME'),
        'USER': _require('DB_USER'),
        'PASSWORD': _require('DB_PASSWORD'),
        'HOST': _require('DB_HOST'),
        'PORT': os.environ.get('DB_PORT', '5432'),
    }
}


# Cache backend — Redis (used by django-ratelimit, shared by all workers)
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.redis.RedisCache',
        'LOCATION': _require('REDIS_URL'),
    }
}


# Static files (admin and API docs), served by WhiteNoise because DEBUG is off.
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR.parent / 'staticfiles'
_after_security = MIDDLEWARE.index('django.middleware.security.SecurityMiddleware') + 1
MIDDLEWARE = [
    *MIDDLEWARE[:_after_security],
    'whitenoise.middleware.WhiteNoiseMiddleware',
    *MIDDLEWARE[_after_security:],
]


# Without this, unhandled errors are not written anywhere when DEBUG is off.
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': os.environ.get('LOG_LEVEL', 'INFO'),
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}
