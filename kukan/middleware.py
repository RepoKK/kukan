"""Project-wide middleware."""
import time

from django.conf import settings
from django_htmx.http import HttpResponseClientRedirect


class RenewSessionMiddleware:
    """Count SESSION_COOKIE_AGE from the last visit instead of from the login.

    Once a day at most: SESSION_SAVE_EVERY_REQUEST would write to the database
    on every page, and every ten seconds while the bus page is open.
    """
    INTERVAL = 24 * 60 * 60  # seconds

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if settings.SESSION_COOKIE_NAME in request.COOKIES and request.user.is_authenticated:
            now = int(time.time())
            if now - request.session.get('renewed_at', 0) >= self.INTERVAL:
                request.session['renewed_at'] = now  # saving it renews the cookie too
        return self.get_response(request)


class HtmxLoginRedirectMiddleware:
    """Turn a login redirect into an `HX-Redirect` for htmx requests.

    `LoginRequiredMiddleware` answers an unauthenticated request with a plain
    302 to `LOGIN_URL`. htmx follows a 302 itself and swaps the response body
    — the login page — into whatever element issued the request, rather than
    sending the browser there. `HX-Redirect` tells htmx to navigate instead.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if (getattr(request, 'htmx', False)
                and response.status_code == 302
                and response.url.startswith(settings.LOGIN_URL)):
            return HttpResponseClientRedirect(response.url)
        return response
