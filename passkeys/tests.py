"""Passkeys, with a device made of a few lines of Python."""
import hashlib
import json
import struct

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from freezegun import freeze_time
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url

from kukan.login_limit import MAX_FAILURES
from passkeys.models import Passkey

ORIGIN = 'http://testserver'
PRESENT, VERIFIED, HAS_KEY = 0x01, 0x04, 0x40


class Device:
    """Holds one passkey and answers challenges like a phone would."""

    def __init__(self, origin=ORIGIN, credential_id=b'credential-1', flags=PRESENT | VERIFIED):
        self.origin, self.credential_id, self.flags = origin, credential_id, flags
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.sign_count = 0

    def client_data(self, kind, options):
        return json.dumps({'type': f'webauthn.{kind}', 'challenge': options['challenge'],
                           'origin': self.origin}).encode()

    def data(self, rp_id, extra=b'', flags=0):
        return (hashlib.sha256(rp_id.encode()).digest() + bytes([self.flags | flags])
                + struct.pack('>I', self.sign_count) + extra)

    def answer(self, **response):
        text = bytes_to_base64url(self.credential_id)
        return {'id': text, 'rawId': text, 'type': 'public-key',
                'response': {name: bytes_to_base64url(value) for name, value in response.items()}}

    def create(self, options):
        point = self.key.public_key().public_numbers()
        public_key = cbor2.dumps({1: 2, 3: -7, -1: 1,
                                  -2: point.x.to_bytes(32, 'big'), -3: point.y.to_bytes(32, 'big')})
        extra = bytes(16) + struct.pack('>H', len(self.credential_id)) + self.credential_id + public_key
        attestation = {'fmt': 'none', 'attStmt': {},
                       'authData': self.data(options['rp']['id'], extra, HAS_KEY)}
        return self.answer(clientDataJSON=self.client_data('create', options),
                           attestationObject=cbor2.dumps(attestation))

    def get(self, options):
        client_data, data = self.client_data('get', options), self.data(options['rpId'])
        signature = self.key.sign(data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        return self.answer(clientDataJSON=client_data, authenticatorData=data, signature=signature)


class PasskeyTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.fred = User.objects.create_user('fred', password='right')
        cls.other = User.objects.create_user('other', password='other')

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def post(self, name, data=None, client=None):
        return (client or self.client).post(
            reverse(f'passkeys:{name}'), data or {}, content_type='application/json')

    def add(self, device, client, name='電話', password='right'):
        begin = self.post('begin_add', {'password': password}, client)
        self.assertEqual(begin.status_code, 200, begin.content)
        return self.post('finish_add', {'name': name, 'credential': device.create(begin.json())}, client)

    def added(self, user=None, **kwargs):
        """A device whose passkey is on the site."""
        device, client = Device(**kwargs), Client()
        client.force_login(user or self.fred)
        self.assertEqual(self.add(device, client, password='right' if user is None else 'other').status_code, 200)
        return device

    def log_in(self, device, client=None, **data):
        begin = self.post('begin_login', client=client)
        return self.post('finish_login', {'credential': device.get(begin.json()), **data}, client)

    def assertRefused(self, response, status=400):
        self.assertEqual(response.status_code, status)
        self.assertTrue(response.json()['error'])

    def assertLoggedOut(self, client=None):
        self.assertNotIn('_auth_user_id', (client or self.client).session)


class LoginTest(PasskeyTestCase):
    def test_logs_in_without_a_password(self):
        response = self.log_in(self.added())
        self.assertEqual(response.json(), {'url': '/'})
        self.assertEqual(self.client.session['_auth_user_id'], str(self.fred.pk))
        self.assertIsNotNone(Passkey.objects.get().last_used_at)

    def test_goes_on_to_the_page_that_asked(self):
        device = self.added()
        self.assertEqual(self.log_in(device, next='/kanji/list/').json()['url'], '/kanji/list/')

    def test_never_goes_on_to_another_site(self):
        device = self.added()
        for url in ('https://evil.example/', '//evil.example/', 'javascript:alert(1)', None, 5):
            with self.subTest(url=url):
                self.assertEqual(self.log_in(device, next=url).json()['url'], '/')

    def test_an_unknown_passkey_is_refused(self):
        self.assertRefused(self.log_in(Device()))
        self.assertLoggedOut()

    def test_another_key_with_the_same_id_is_refused(self):
        self.added()
        self.assertRefused(self.log_in(Device()))
        self.assertLoggedOut()

    def test_an_answer_made_for_another_site_is_refused(self):
        device = self.added()
        device.origin = 'https://evil.example'
        self.assertRefused(self.log_in(device))
        self.assertLoggedOut()

    def test_the_device_must_have_checked_who_holds_it(self):
        device = self.added()
        device.flags = PRESENT
        self.assertRefused(self.log_in(device))
        self.assertLoggedOut()

    def test_a_copied_device_is_refused(self):
        """Its counter is behind."""
        device = self.added()
        device.sign_count = 5
        self.assertEqual(self.log_in(device).status_code, 200)
        self.client.logout()
        device.sign_count = 4
        self.assertRefused(self.log_in(device))
        self.assertLoggedOut()

    def test_an_answer_works_once(self):
        device = self.added()
        credential = device.get(self.post('begin_login').json())
        cookie = self.client.cookies['passkey_challenge'].value
        self.assertEqual(self.post('finish_login', {'credential': credential}).status_code, 200)
        thief = Client()
        thief.cookies['passkey_challenge'] = cookie
        self.assertRefused(self.post('finish_login', {'credential': credential}, thief))
        self.assertLoggedOut(thief)

    def test_an_answer_is_tied_to_the_browser_that_asked(self):
        credential = self.added().get(self.post('begin_login').json())
        thief = Client()
        self.post('begin_login', client=thief)
        self.assertRefused(self.post('finish_login', {'credential': credential}, thief))
        self.assertLoggedOut(thief)

    def test_a_challenge_runs_out(self):
        device = self.added()
        with freeze_time('2026-12-28 10:00'):
            credential = device.get(self.post('begin_login').json())
        with freeze_time('2026-12-28 10:06'):
            self.assertRefused(self.post('finish_login', {'credential': credential}))
        self.assertLoggedOut()

    def test_a_challenge_for_adding_does_not_log_in(self):
        device = self.added()
        client = Client()
        client.force_login(self.other)
        options = self.post('begin_add', {'password': 'other'}, client).json()
        credential = device.get({'challenge': options['challenge'], 'rpId': 'testserver'})
        self.assertRefused(self.post('finish_login', {'credential': credential}, client))

    def test_a_disabled_account_stays_out(self):
        device = self.added()
        User.objects.filter(pk=self.fred.pk).update(is_active=False)
        self.assertRefused(self.log_in(device))
        self.assertLoggedOut()

    def test_nonsense_is_refused_without_an_error(self):
        device = self.added()
        good = device.get(self.post('begin_login').json())
        for data in ({}, {'credential': 'x'}, {'credential': []}, {'credential': {'id': good['id']}},
                     {'credential': {**good, 'response': {}}},
                     {'credential': {**good, 'response': {**good['response'], 'authenticatorData': 'AA'}}},
                     {'credential': {**good, 'response': {**good['response'], 'clientDataJSON': '*'}}},
                     {'credential': {**good, 'response': {**good['response'], 'signature': 'AAAA'}}}):
            with self.subTest(data=data):
                self.assertRefused(self.post('finish_login', data))
        for body in ('', '[]', '"x"', '{', b'\xff'):
            with self.subTest(body=body):
                self.assertRefused(self.client.post(
                    reverse('passkeys:finish_login'), body, content_type='application/json'))
        self.assertLoggedOut()

    def test_asking_for_a_challenge_leaves_no_session(self):
        self.post('begin_login')
        self.assertEqual(Session.objects.count(), 0)

    def test_works_while_the_password_is_blocked(self):
        """A passkey cannot be guessed, so guessing must not lock its owner out."""
        device = self.added()
        for _ in range(MAX_FAILURES):
            self.client.post(reverse('login'), {'username': 'fred', 'password': 'wrong'})
        self.assertEqual(self.log_in(device).status_code, 200)

    def test_needs_the_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(self.post('begin_login', client=client).status_code, 403)
        self.assertEqual(self.post('finish_login', client=client).status_code, 403)

    def test_the_login_page_offers_both_ways(self):
        response = self.client.get(reverse('login'))
        self.assertContains(response, 'パスキーでログイン')
        self.assertContains(response, 'name="password"')

    @override_settings(ALLOWED_HOSTS=['kukanjiten.com'])
    def test_the_challenge_cookie_is_protected(self):
        response = self.client.post(reverse('passkeys:begin_login'), secure=True,
                                    headers={'Host': 'kukanjiten.com'})
        self.assertEqual(response.json()['rpId'], 'kukanjiten.com')
        cookie = response.cookies['passkey_challenge']
        self.assertTrue(cookie['secure'] and cookie['httponly'])
        self.assertEqual(cookie['samesite'], 'Strict')


class ManageTest(PasskeyTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.fred)

    def test_an_added_passkey_is_listed(self):
        self.assertEqual(self.add(Device(), self.client, '<b>電話').json(), {'url': '/passkeys/'})
        response = self.client.get(reverse('passkeys:list'))
        self.assertContains(response, '&lt;b&gt;電話')
        self.assertNotContains(response, '<b>電話')

    def test_adding_needs_the_password(self):
        for password in ('wrong', '', 'other'):
            with self.subTest(password=password):
                response = self.post('begin_add', {'password': password})
                self.assertRefused(response, 403)
                self.assertNotIn('passkey_challenge', response.cookies)

    def test_guessing_that_password_is_limited(self):
        for _ in range(MAX_FAILURES):
            self.post('begin_add', {'password': 'wrong'})
        self.assertRefused(self.post('begin_add', {'password': 'right'}), 403)

    @override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.PBKDF2PasswordHasher',
                                         'django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher'])
    def test_a_password_stored_the_old_way_does_not_end_the_session(self):
        """Checking it stores it anew, and a session is tied to what is stored."""
        old = make_password('right', hasher='pbkdf2_sha1')
        User.objects.filter(pk=self.fred.pk).update(password=old)
        self.client.force_login(User.objects.get(pk=self.fred.pk))
        self.assertEqual(self.add(Device(), self.client).status_code, 200)
        self.assertEqual(self.client.get(reverse('passkeys:list')).status_code, 200)
        self.assertNotEqual(User.objects.get(pk=self.fred.pk).password, old)

    def test_a_challenge_of_another_user_does_not_count(self):
        options = self.post('begin_add', {'password': 'right'}).json()
        self.client.force_login(self.other)
        self.assertRefused(self.post('finish_add', {'credential': Device().create(options)}))
        self.assertFalse(Passkey.objects.exists())

    def test_the_same_passkey_is_added_once(self):
        device = Device()
        self.add(device, self.client)
        self.assertRefused(self.add(device, self.client))
        self.assertEqual(Passkey.objects.count(), 1)

    def test_the_device_is_told_what_is_already_there(self):
        device = Device()
        self.add(device, self.client)
        options = self.post('begin_add', {'password': 'right'}).json()
        self.assertEqual([base64url_to_bytes(item['id']) for item in options['excludeCredentials']],
                         [device.credential_id])

    def test_a_missing_name_gets_one_and_a_long_one_is_cut(self):
        self.add(Device(credential_id=b'1'), self.client, ' ')
        self.add(Device(credential_id=b'2'), self.client, 'x' * 200)
        self.assertEqual([p.name for p in Passkey.objects.all()], ['パスキー', 'x' * 50])

    def test_a_removed_passkey_no_longer_logs_in(self):
        device = self.added()
        response = self.client.post(reverse('passkeys:remove', args=[Passkey.objects.get().pk]), follow=True)
        self.assertContains(response, '削除しました')
        self.assertRefused(self.log_in(device, Client()))

    def test_nobody_sees_or_removes_somebody_elses(self):
        self.added(self.other)
        self.assertNotContains(self.client.get(reverse('passkeys:list')), '電話')
        response = self.client.post(reverse('passkeys:remove', args=[Passkey.objects.get().pk]))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(Passkey.objects.exists())


class StayLoggedInTest(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user('fred'))

    def visit(self, when):
        with freeze_time(when):
            return self.client.get(reverse('passkeys:list'))

    def test_a_visit_starts_the_ninety_days_again(self):
        self.visit('2027-01-01')
        self.assertEqual(self.visit('2027-03-25').status_code, 200)
        self.assertEqual(self.visit('2027-06-15').status_code, 200)

    def test_ninety_days_without_a_visit_end_it(self):
        self.visit('2027-01-01')
        self.assertEqual(self.visit('2027-04-05').status_code, 302)

    def test_it_is_written_once_a_day(self):
        self.assertIn('sessionid', self.visit('2027-01-01 10:00').cookies)
        self.assertNotIn('sessionid', self.visit('2027-01-01 20:00').cookies)
        self.assertIn('sessionid', self.visit('2027-01-02 10:01').cookies)
