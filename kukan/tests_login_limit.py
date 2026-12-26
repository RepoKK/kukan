"""The limit on password guessing, on both login pages."""
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from freezegun import freeze_time

from kukan.login_limit import MAX_FAILURES, WINDOW

BLOCKED = '一時的に受け付けていません'


class LoginLimitTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        User.objects.create_superuser('fred', password='right')

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def attempt(self, password='wrong', address='203.0.113.5', page='login'):
        return self.client.post(
            reverse(page), {'username': 'fred', 'password': password}, headers={'X-Forwarded-For': address})

    def fail(self, times=MAX_FAILURES, **kwargs):
        for _ in range(times):
            response = self.attempt(**kwargs)
        return response

    def test_a_wrong_password_says_so(self):
        response = self.attempt()
        self.assertContains(response, 'is-danger')
        self.assertNotContains(response, BLOCKED)

    def test_the_right_password_is_refused_after_too_many_failures(self):
        self.assertContains(self.fail(), BLOCKED)
        self.assertContains(self.attempt('right'), BLOCKED)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_one_failure_less_is_still_fine(self):
        self.fail(MAX_FAILURES - 1)
        self.assertEqual(self.attempt('right').status_code, 302)

    def test_the_admin_login_shares_the_limit(self):
        self.fail()
        self.assertContains(self.attempt('right', page='admin:login'), BLOCKED)

    def test_another_address_is_not_affected(self):
        self.fail()
        self.assertEqual(self.attempt('right', address='203.0.113.6').status_code, 302)

    def test_an_invented_address_in_front_does_not_help(self):
        for number in range(MAX_FAILURES):
            self.attempt(address=f'198.51.100.{number}, 203.0.113.5')
        self.assertContains(self.attempt('right'), BLOCKED)

    def test_ipv6_is_counted_per_network(self):
        for number in range(MAX_FAILURES):
            self.attempt(address=f'2001:db8::{number:x}')
        self.assertContains(self.attempt('right', address='2001:db8::ffff'), BLOCKED)
        self.assertEqual(self.attempt('right', address='2001:db8:0:1::1').status_code, 302)

    def test_it_ends_even_if_the_attempts_go_on(self):
        with freeze_time('2026-12-26 12:00:00') as clock:
            self.fail()
            clock.tick(WINDOW - 1)
            self.assertContains(self.attempt('right'), BLOCKED)
            clock.tick(2)
            self.assertEqual(self.attempt('right').status_code, 302)

    def test_logging_in_forgets_the_failures(self):
        self.fail(MAX_FAILURES - 1)
        self.attempt('right')
        self.client.logout()
        self.fail(MAX_FAILURES - 1)
        self.assertEqual(self.attempt('right').status_code, 302)
