"""Access-control tests: what an anonymous caller is allowed to reach.

These exist because of a real bypass found while backfilling tests before the
dependency upgrades.

`AjaxList.dispatch` routed `?ajax=1` straight to `self.get_list` instead of to
`super().dispatch()`. `LoginRequiredMixin` does its work *in* `dispatch`, so
the ajax branch skipped the login check entirely. The HTML page redirected to
/login exactly as intended, which is why it went unnoticed: the only way to see
it was to request the JSON directly.

`AjaxList` is gone -- every list view is a `FilteredListView`, which has no
second dispatch path to get the check wrong on -- but the tests stay, aimed at
the htmx partial that replaced the JSON endpoint. The shape of the mistake
(one view, two entry points, the guard on only one of them) is what they
guard against, and that outlives the class it was found in.

The effect was that every list view — kanji, 四字熟語, 例文, 諺, test results,
and both tempmon lists — served its full contents to anonymous callers, with
working pagination, sorting and filtering. It was reproduced against the live
site before being fixed.

The tests below are deliberately blunt and assert on status codes rather than
on internals, so they keep working through the Vue-to-HTMX rewrite in Stage 10
and through the Django upgrade in Stage 6. Anything that is public is listed
explicitly, so making a view public becomes a visible edit to this file.
"""
from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse

# Views that are intentionally reachable without logging in. `bustime` is a
# personal bus timetable with no user data; the login and cert paths have to be
# reachable for anyone to log in at all.
PUBLIC_URL_NAMES = {
    'login',
    'logout',
    'bustime:bustime_main',
    'bustime:get_time_to_next_hana',
    # The sensor endpoint authenticates with a shared key in the body, not a
    # session. Covered in detail by tempmon.tests_api_contract.
    'tempmon:add_temp_point',
    # Also a shared key, sent by a script on the PC. Covered by brunch.tests.
    'brunch:sync',
    # Logging in with a passkey. Covered by passkeys.tests.
    'passkeys:begin_login',
    'passkeys:finish_login',
}

# Every list view, by URL name. All are FilteredListView subclasses.
LIST_VIEW_URLS = [
    'kukan:kanji_list',
    'kukan:yoji_list',
    'kukan:example_list',
    'kukan:kotowaza_list',
    'kukan:test_result_list',
    'tempmon:session_list',
    'tempmon:game_list',
    'brunch:visit_list',
    'brunch:restaurant_list',
]


class TestListViewRequiresLogin(TestCase):
    """The regression test for the bypass. One case per list view."""

    def setUp(self):
        self.client = Client()

    def assertRedirectsToLogin(self, response, url):
        self.assertEqual(
            response.status_code, 302,
            f'{url} served content to an anonymous caller')
        self.assertIn('/login', response['Location'])

    def assertHtmxRedirectsToLogin(self, response, url):
        """`HtmxLoginRedirectMiddleware` turns the 302 into an `HX-Redirect`
        header, because htmx would otherwise follow the redirect itself and
        swap the login page into the results table.

        That is a 200 by design -- `HttpResponseClientRedirect` has to be one
        for htmx to read the header at all -- so the status code says nothing
        here. What matters is the header, and that the body carries no rows.
        """
        self.assertIn('/login', response.get('HX-Redirect', ''),
                      f'{url} did not send an anonymous htmx caller to login')
        self.assertNotIn(b'<table', response.content,
                         f'{url} served a results table to an anonymous caller')
        self.assertNotIn(b'id="results"', response.content)

    def test_html_page_requires_login(self):
        for name in LIST_VIEW_URLS:
            with self.subTest(view=name):
                url = reverse(name)
                self.assertRedirectsToLogin(self.client.get(url), url)

    def test_htmx_partial_requires_login(self):
        """The modern shape of the bypass: `FilteredListView` branches on
        `request.htmx` to serve the bare results fragment instead of the
        page. It branches in `get_template_names`, well after the guard, but
        assert it rather than trust it."""
        for name in LIST_VIEW_URLS:
            with self.subTest(view=name):
                url = reverse(name)
                response = self.client.get(url, HTTP_HX_REQUEST='true')
                self.assertHtmxRedirectsToLogin(response, url)

    def test_legacy_ajax_parameter_is_not_a_way_back_in(self):
        """`?ajax=1` is now just an unrecognised query parameter. It must stay
        that way, and never resurrect a JSON body."""
        for name in LIST_VIEW_URLS:
            with self.subTest(view=name):
                url = reverse(name)
                response = self.client.get(url, {'ajax': '1'})
                self.assertRedirectsToLogin(response, url)
                self.assertNotEqual(response.get('Content-Type', ''),
                                    'application/json')

    def test_paging_and_sorting_require_login(self):
        """The bypass was fully featured; make sure no parameter combination
        finds a way back in."""
        for name in LIST_VIEW_URLS:
            with self.subTest(view=name):
                url = reverse(name)
                response = self.client.get(
                    url, {'page': '2', 'sort_by': 'pk'}, HTTP_HX_REQUEST='true')
                self.assertHtmxRedirectsToLogin(response, url)


class LogoutTest(TestCase):
    """Logout is POST-only from Django 5.0.

    A GET used to work and was what the navbar link did. Django deprecated it
    because a prefetching browser, a crawler, or an <img src> on another site
    could log the user out without them asking. The navbar is now a POST form
    with a CSRF token.
    """

    def setUp(self):
        User.objects.create_user('test_user', password='pwd')
        self.client = Client()
        self.client.login(username='test_user', password='pwd')

    def test_post_logs_out_and_redirects_to_login(self):
        response = self.client.post(reverse('logout'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login', response['Location'])
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_get_is_rejected(self):
        response = self.client.get(reverse('logout'))
        self.assertEqual(response.status_code, 405)

    def test_get_does_not_log_the_user_out(self):
        """The point of the change: a stray GET must leave the session alone."""
        self.client.get(reverse('logout'))
        self.assertIn('_auth_user_id', self.client.session)

    def test_next_page_is_the_login_view(self):
        """next_page now reaches LogoutView. It used to be passed as a URLconf
        extra-kwargs dict, which the view never read."""
        response = self.client.post(reverse('logout'))
        self.assertEqual(response['Location'], reverse('login'))

    def test_navbar_renders_a_post_form_with_a_csrf_token(self):
        response = self.client.get(reverse('kukan:index'))
        self.assertContains(response, f'action="{reverse("logout")}"')
        self.assertContains(response, 'csrfmiddlewaretoken')


class TestEveryNamedViewIsClassified(TestCase):
    """A view is either in PUBLIC_URL_NAMES or it redirects anonymous callers.

    This is the breadth-first net: a new view added during Stages 3-10 is
    caught here automatically, instead of relying on somebody remembering to
    write an access-control test for it.
    """

    # Placeholders tried, in order, for URLs that take a single argument. The
    # target need not exist: an unauthenticated caller must be redirected
    # before the view ever looks the object up, so a 404 is already a failure.
    PLACEHOLDER_ARGS = [1, '1', '閲']

    def get_checkable_urls(self):
        """Every named non-admin URL, with a reversed path.

        Parameterised URLs are included by substituting a placeholder
        argument. They were previously skipped, and that gap is not
        theoretical: it is why this sweep did not catch
        `tempmon:psn_npsso_update` — the form that sets the PlayStation npsso
        token — being reachable by anyone, on the live site.
        """
        from django.urls import get_resolver

        from kukan.management.commands.smoke_urls import iter_url_names

        for name in sorted(set(iter_url_names(get_resolver()))):
            if name.startswith('admin:'):
                continue
            url = self.reverse_with_placeholder(name)
            if url is not None:
                yield name, url

    def reverse_with_placeholder(self, name):
        """Reverse `name`, supplying a placeholder argument if it needs one."""
        from django.urls import NoReverseMatch

        try:
            return reverse(name)
        except NoReverseMatch:
            pass
        for arg in self.PLACEHOLDER_ARGS:
            try:
                return reverse(name, args=[arg])
            except NoReverseMatch:
                continue
        return None

    def test_non_public_views_redirect_anonymous_callers(self):
        client = Client(raise_request_exception=False)
        for name, url in self.get_checkable_urls():
            if name in PUBLIC_URL_NAMES:
                continue
            with self.subTest(view=name):
                response = client.get(url)
                self.assertEqual(
                    response.status_code, 302,
                    f'{name} ({url}) did not redirect an anonymous caller. '
                    f'If it is meant to be public, add it to '
                    f'PUBLIC_URL_NAMES with a reason.')
                self.assertIn('/login', response['Location'])

    def test_sweep_reaches_parameterised_urls(self):
        """Guards the guard.

        If placeholder substitution ever stops working, the sweep silently
        shrinks back to no-argument URLs and goes on passing while covering
        less. These three all take arguments, and psn_npsso_update is the one
        that was actually exposed.
        """
        covered = {name for name, _ in self.get_checkable_urls()}
        for name in ['tempmon:psn_npsso_update', 'kukan:kanji_detail',
                     'kukan:example_detail']:
            self.assertIn(name, covered)

    def test_public_list_is_accurate(self):
        """Guards against the allow-list rotting: every name in it must still
        resolve, so a renamed or deleted view cannot silently stay exempt."""
        reachable = {name for name, _ in self.get_checkable_urls()}
        stale = PUBLIC_URL_NAMES - reachable
        self.assertEqual(
            stale, set(),
            'PUBLIC_URL_NAMES lists URL names that no longer exist')
