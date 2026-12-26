"""A limit on password guessing, for the site's login page and the admin's.

Failures are counted per address. After MAX_FAILURES within WINDOW, attempts
from that address are refused without looking at the password, until the window
that began with the first failure ends.

The count is in the cache, which is this process's memory: enough for the one
gunicorn worker, and a restart clears it.
"""
import contextlib
import ipaddress

from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.signals import user_logged_in, user_login_failed
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.dispatch import receiver

MAX_FAILURES = 10
WINDOW = 15 * 60  # seconds


def cache_key(request):
    # Apache appends the address it saw. Whatever is before that in the header
    # was sent by the visitor, and could be different every time.
    address = request.headers.get('X-Forwarded-For', '').rpartition(',')[2].strip()
    try:
        ip = ipaddress.ip_address(address or request.META.get('REMOTE_ADDR', ''))
    except ValueError:
        return 'login-failures:unknown'
    if ip.version == 6:  # one connection is given a whole /64
        ip = ipaddress.ip_network((ip, 64), strict=False).network_address
    return f'login-failures:{ip}'


def is_blocked(request):
    return cache.get(cache_key(request), 0) >= MAX_FAILURES


class LoginLimitBackend:
    """First in AUTHENTICATION_BACKENDS: PermissionDenied stops the others.

    No get_user(), so that it is never taken for the backend of a session.
    """

    def authenticate(self, request, **credentials):
        if request is not None and is_blocked(request):
            raise PermissionDenied


@receiver(user_login_failed)
def count_failure(sender, request=None, **kwargs):
    if request is not None:
        key = cache_key(request)
        cache.add(key, 0, WINDOW)
        with contextlib.suppress(ValueError):  # it expired in between
            cache.incr(key)


@receiver(user_logged_in)
def forget_failures(sender, request=None, **kwargs):
    if request is not None:
        cache.delete(cache_key(request))


class LimitedMixin:
    """Say so, or the right password looks wrong."""

    def get_invalid_login_error(self):
        if is_blocked(self.request):
            return ValidationError(
                f'ログインの失敗が続いたため、一時的に受け付けていません。'
                f'{WINDOW // 60}分ほど待ってからお試しください。',
                code='blocked')
        return super().get_invalid_login_error()


class LoginForm(LimitedMixin, AuthenticationForm):
    pass


class AdminLoginForm(LimitedMixin, AdminAuthenticationForm):
    pass
