from django.conf import settings


def get_client_ip(request) -> str:
    """
    The address django-ratelimit counts requests against.

    Behind a reverse proxy REMOTE_ADDR is the proxy, so every user would share one limit.
    Each proxy appends the address it received the request from to X-Forwarded-For, so the
    client is TRUSTED_PROXY_COUNT entries from the right. Anything further left was sent by
    the client itself and can be forged.
    """
    hops = settings.TRUSTED_PROXY_COUNT
    if hops > 0:
        forwarded = [part.strip() for part in request.META.get('HTTP_X_FORWARDED_FOR', '').split(',') if part.strip()]
        if len(forwarded) >= hops:
            return forwarded[-hops]
    return request.META['REMOTE_ADDR']
