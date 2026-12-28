import contextlib
import copy
import datetime as dt
import importlib.util
import io
import json
import pathlib
import re
import tempfile
import urllib.error
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.staticfiles import finders
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from brunch.models import Restaurant, Visit, normalise
from brunch.sync import SyncError, replace_all, web_url

KEY = 'the-key'

PAYLOAD = {
    'restaurants': [
        {'RestaurantId': 1, 'Restaurant': 'タカノ', 'Place': '新宿', 'Store': '高島屋',
         'Genre': 'フルーツパーラー', 'Address': '東京都渋谷区', 'OpeningHours': '11:00～21:00',
         'Notes': None, 'Url': 'takano.example', 'MapUrl': 'https://maps.example/1',
         'Photo': 'https://takano.example/menu',
         'Directions_from_新宿御苑前駅': '新宿御苑前駅/丸の内線/1号車 → 新宿駅/徒歩'},
        {'RestaurantId': 5, 'Restaurant': 'Good Morning Cafe', 'Place': '千駄ヶ谷', 'Store': None,
         'Genre': 'カフェ', 'Notes': 'テラス席', 'Photo': 'https://gmc.example/a.JPG?w=1'},
        {'RestaurantId': 9, 'Restaurant': '叙々苑', 'Place': '新宿', 'Genre': '焼肉'},
    ],
    'visits': [
        {'Date': '2026-01-10', 'RestaurantId': 1, 'Type': 'ブランチ', 'Comment': 'メロンパフェ'},
        {'Date': '2026-03-05', 'RestaurantId': 1, 'Type': 'デザート', 'Comment': None},
        {'Date': '2026-02-01', 'RestaurantId': 5, 'Type': 'ブランチ', 'Comment': '100% <b>beef</b>'},
    ],
}


def payload():
    return copy.deepcopy(PAYLOAD)


class ReplaceAllTest(TestCase):
    def test_loads_both_tables(self):
        result = replace_all(payload())

        self.assertEqual(result, {'restaurants': 3, 'visits': 3, 'skipped': []})
        takano = Restaurant.objects.get(pk=1)
        self.assertEqual((takano.name, takano.place, takano.store), ('タカノ', '新宿', '高島屋'))
        self.assertEqual(takano.notes, '')
        self.assertEqual(takano.directions, {'新宿御苑前駅': '新宿御苑前駅/丸の内線/1号車 → 新宿駅/徒歩'})
        self.assertEqual(Visit.objects.get(comment='メロンパフェ').date, dt.date(2026, 1, 10))

    def test_a_second_sync_replaces_the_first(self):
        replace_all(payload())
        new = payload()
        del new['restaurants'][2]
        new['restaurants'][0]['Restaurant'] = 'タカノ本店'
        new['visits'] = new['visits'][:1]

        replace_all(new)

        self.assertEqual(set(Restaurant.objects.values_list('pk', flat=True)), {1, 5})
        self.assertEqual(Restaurant.objects.get(pk=1).name, 'タカノ本店')
        self.assertEqual(Visit.objects.count(), 1)

    def test_unfinished_rows_are_left_out_and_reported(self):
        new = payload()
        new['restaurants'].append({'RestaurantId': None, 'Restaurant': '新しい店'})
        new['visits'] += [{'Date': None, 'RestaurantId': 1},
                          {'Date': '2026-04-01', 'RestaurantId': 77},
                          {'Date': '2026-04-02', 'RestaurantId': None}]

        result = replace_all(new)

        self.assertEqual((result['restaurants'], result['visits']), (3, 3))
        self.assertEqual(len(result['skipped']), 4)

    def test_an_unusable_payload_changes_nothing(self):
        replace_all(payload())
        duplicated = payload()
        duplicated['restaurants'].append(duplicated['restaurants'][0])
        for bad in [None, [], {}, {'restaurants': [], 'visits': []},
                    {'restaurants': PAYLOAD['restaurants']},
                    {'restaurants': ['x'], 'visits': []}, duplicated]:
            with self.subTest(payload=bad), self.assertRaises(SyncError):
                replace_all(bad)
        self.assertEqual((Restaurant.objects.count(), Visit.objects.count()), (3, 3))

    def test_only_web_addresses_become_links(self):
        self.assertEqual(web_url('herbs.example/menu'), 'https://herbs.example/menu')
        self.assertEqual(web_url('HTTP://a.example'), 'HTTP://a.example')
        self.assertEqual(web_url('javascript://a%0aalert(1)'), '')
        self.assertTrue(web_url('javascript:alert(1)').startswith('https://'))
        self.assertEqual(web_url(''), '')


@override_settings(BRUNCH_SYNC_KEY=KEY)
class SyncEndpointTest(TestCase):
    def setUp(self):
        # The sender has no session and no CSRF token.
        self.client = Client(enforce_csrf_checks=True)

    def post(self, body, key=KEY):
        headers = {} if key is None else {'X-Api-Key': key}
        return self.client.post(reverse('brunch:sync'), data=body,
                                content_type='application/json', headers=headers)

    def test_accepts_the_right_key(self):
        response = self.post(json.dumps(PAYLOAD))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'restaurants': 3, 'visits': 3, 'skipped': []})

    def test_refuses_any_other_key(self):
        for key in [None, '', 'wrong', 'キー']:
            with self.subTest(key=key):
                self.assertEqual(self.post(json.dumps(PAYLOAD), key).status_code, 403)
        self.assertFalse(Restaurant.objects.exists())

    @override_settings(BRUNCH_SYNC_KEY='')
    def test_an_empty_setting_does_not_open_the_endpoint(self):
        self.assertEqual(self.post(json.dumps(PAYLOAD), '').status_code, 403)

    def test_a_bad_body_is_a_400(self):
        for body in ['{"restaurants": [', b'\xff\xfe', '{}']:
            with self.subTest(body=body):
                response = self.post(body)
                self.assertEqual(response.status_code, 400)
                self.assertIn('error', response.json())

    def test_get_is_refused(self):
        self.assertEqual(self.client.get(reverse('brunch:sync')).status_code, 405)


class PagesTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        replace_all(payload())
        cls.user = User.objects.create_user('u', password='p')

    def setUp(self):
        self.client.force_login(self.user)

    def visits(self, q=''):
        response = self.client.get(reverse('brunch:visit_list'), {'q': q})
        return [str(visit.date) for visit in response.context['visits']]

    def test_visits_are_newest_first(self):
        self.assertEqual(self.visits(), ['2026-03-05', '2026-02-01', '2026-01-10'])

    def test_visits_are_grouped_by_month(self):
        response = self.client.get(reverse('brunch:visit_list'))
        for month in ['2026年3月', '2026年2月', '2026年1月']:
            self.assertContains(response, f'<h2>{month}</h2>', count=1, html=True)
        self.assertContains(response, '<time datetime="2026-02-01">1<span>日</span></time>', html=True)

    def test_every_meal_but_brunch_has_a_badge(self):
        Visit.objects.filter(date='2026-01-10').update(kind='<夜食>')
        response = self.client.get(reverse('brunch:visit_list'))
        self.assertContains(response, 'class="kind"', count=2)
        self.assertContains(response, 'aria-label="デザート"')
        self.assertContains(response, 'aria-label="&lt;夜食&gt;"')

    def test_an_opened_row_names_the_store_and_not_the_genre(self):
        response = self.client.get(reverse('brunch:visit_list'))
        self.assertContains(response, '<p class="small">高島屋</p>', count=2)
        self.assertContains(response, 'class="small"', count=2)  # none without a store
        self.assertNotContains(response, 'フルーツパーラー')

    def test_search_covers_the_visit_and_its_restaurant(self):
        for term, expected in [('メロン', ['2026-01-10']),
                               ('高島屋', ['2026-03-05', '2026-01-10']),
                               ('テラス', ['2026-02-01']),
                               ('デザート', ['2026-03-05']),
                               ('なし', [])]:
            with self.subTest(term=term):
                self.assertEqual(self.visits(term), expected)

    def test_search_ignores_kana_width_and_case(self):
        for term in ['たかの', 'タカノ', 'ﾀｶﾉ']:
            with self.subTest(term=term):
                self.assertEqual(self.visits(term), ['2026-03-05', '2026-01-10'])
        for term in ['cafe', 'ＣＡＦＥ', 'Morning']:
            with self.subTest(term=term):
                self.assertEqual(self.visits(term), ['2026-02-01'])

    def test_every_word_must_match(self):
        self.assertEqual(self.visits('新宿　メロン'), ['2026-01-10'])
        self.assertEqual(self.visits('新宿 カフェ'), [])

    def test_like_wildcards_are_plain_text(self):
        self.assertEqual(self.visits('100%'), ['2026-02-01'])
        self.assertEqual(self.visits('1_0'), [])

    def test_a_word_does_not_match_across_two_columns(self):
        self.assertEqual(self.visits('宿高'), [])

    def test_the_search_stays_in_the_box(self):
        response = self.client.get(reverse('brunch:visit_list'), {'q': '"メロン"'})
        self.assertContains(response, 'value="&quot;メロン&quot;"')
        self.assertContains(response, '結果ありません')

    def test_typing_fetches_only_the_rows(self):
        url = reverse('brunch:visit_list')
        rows = self.client.get(url, {'q': 'メロン'}, headers={'HX-Request': 'true'})
        self.assertNotContains(rows, '<html')
        self.assertContains(rows, '1件')
        self.assertIn('HX-Request', rows['Vary'])
        restored = self.client.get(url, headers={
            'HX-Request': 'true', 'HX-History-Restore-Request': 'true'})
        self.assertContains(restored, '<html')

    def test_a_comment_has_a_line_for_each_part(self):
        for comment, lines in [
                ('お：紅茶；ぐ：珈琲', 'お：紅茶\nぐ：珈琲'),
                ('お：紅茶・ぐ：珈琲', 'お：紅茶\nぐ：珈琲'),
                ('ぐ：珈琲、お：紅茶', 'ぐ：珈琲\nお：紅茶'),
                ('熱い; 甘い', '熱い\n甘い'),
                ('お：トースト・卵；', 'お：トースト\n卵'),
                ('熱い。甘い。', '熱い。\n甘い。'),
                ('熱い.甘い. Nice', '熱い.\n甘い.\nNice'),
                ('（熱い。）甘い', '（熱い。）\n甘い'),
                ('3.5点...かな', '3.5点...かな'),
                ('', '')]:
            with self.subTest(comment=comment):
                self.assertEqual(Visit(comment=comment).comment_lines, lines)
        Visit.objects.filter(comment='メロンパフェ').update(comment='お：<i>；ぐ：桃')
        for url in [reverse('brunch:visit_list'), reverse('brunch:restaurant_detail', args=[1])]:
            self.assertContains(self.client.get(url), 'お：&lt;i&gt;<br>ぐ：桃')

    def test_recorded_text_is_escaped(self):
        response = self.client.get(reverse('brunch:visit_list'))
        self.assertContains(response, '100% &lt;b&gt;beef&lt;/b&gt;')

    def test_the_list_links_to_the_details(self):
        self.assertContains(self.client.get(reverse('brunch:visit_list')),
                            'href="/brunch/restaurant/1/"')

    def test_the_pages_stand_apart_from_the_kanji_site(self):
        for url in [reverse('brunch:visit_list'),
                    reverse('brunch:restaurant_detail', args=[1])]:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertNotContains(response, 'navbar')
                self.assertNotContains(response, 'bulma')
                self.assertNotContains(response, 'images/favicon')
                self.assertContains(response, 'brunch/favicon')

    def test_the_app_manifest_fits_the_site(self):
        manifest_path = pathlib.Path(finders.find('brunch/favicon/manifest.json'))
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        self.assertEqual(manifest['start_url'], reverse('brunch:visit_list'))
        self.assertTrue(reverse('brunch:restaurant_detail', args=[1]).startswith(manifest['scope']))
        for icon in manifest['icons']:
            with self.subTest(icon=icon['src']):
                self.assertTrue((manifest_path.parent / icon['src']).is_file())

    def test_the_login_page_on_the_way_has_the_same_icons(self):
        response = Client().get(reverse('brunch:visit_list'), follow=True)
        self.assertContains(response, 'brunch/favicon/manifest.json')
        self.assertNotContains(response, 'images/favicon')
        self.assertContains(Client().get(reverse('login')), 'images/favicon/manifest.json')

    def test_every_static_file_the_pages_name_exists(self):
        html = self.client.get(reverse('brunch:visit_list')).content.decode()
        names = re.findall(r'/static/([^"?]+)', html)
        self.assertTrue(any(name.endswith('.woff2') for name in names))
        for name in names:
            with self.subTest(name=name):
                self.assertIsNotNone(finders.find(name))

    def test_details(self):
        response = self.client.get(reverse('brunch:restaurant_detail', args=[1]))
        self.assertContains(response, 'https://takano.example')
        self.assertContains(response, 'メロンパフェ')
        self.assertContains(response, '新宿御苑前駅からの行き方')
        self.assertEqual(response.context['restaurant'].routes[0]['legs'],
                         [['新宿御苑前駅', '丸の内線', '1号車'], ['新宿駅', '徒歩']])
        # `Photo` is a web page here, not a picture.
        self.assertNotContains(response, 'takano.example/menu')

    def test_details_with_little_recorded(self):
        response = self.client.get(reverse('brunch:restaurant_detail', args=[9]))
        self.assertContains(response, 'google.com/maps/search')
        self.assertContains(response, '結果ありません')

    def test_a_picture_is_shown(self):
        response = self.client.get(reverse('brunch:restaurant_detail', args=[5]))
        self.assertContains(response, 'src="https://gmc.example/a.JPG?w=1"')

    def test_an_unknown_restaurant_is_a_404(self):
        self.assertEqual(
            self.client.get(reverse('brunch:restaurant_detail', args=[404])).status_code, 404)

    def test_details_require_a_login(self):
        response = Client().get(reverse('brunch:restaurant_detail', args=[1]))
        self.assertIn('/login', response['Location'])


class NormaliseTest(SimpleTestCase):
    def test_folds_width_case_and_kana(self):
        self.assertEqual(normalise('ＣＡＦＥ　ﾊﾟﾌｪ'), 'cafe ぱふぇ')


class PushScriptTest(SimpleTestCase):
    """tools/push_brunch.py, up to the point where it opens a connection."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        path = pathlib.Path(settings.BASE_DIR) / 'tools' / 'push_brunch.py'
        spec = importlib.util.spec_from_file_location('push_brunch', path)
        cls.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.script)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        for name, rows in PAYLOAD.items():
            (self.dir / f'{name}.json').write_text(json.dumps(rows), encoding='utf-8')
        (self.dir / 'brunch_sync_key').write_text(KEY + '\n', encoding='utf-8')
        self.requests = []
        self.error = None
        self.output = io.StringIO()

    def urlopen(self, request, **kwargs):
        self.requests.append(request)
        if self.error:
            raise self.error
        return io.BytesIO(b'{"restaurants": 3, "visits": 3, "skipped": ["visit row 9: no valid date"]}')

    def run_script(self, *args, site='https://kukan.example'):
        with patch.dict('os.environ'), \
                patch.object(self.script.urllib.request, 'urlopen', self.urlopen), \
                contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output):
            self.script.os.environ.pop('BRUNCH_SYNC_KEY', None)
            return self.script.main([site, '--data-dir', str(self.dir),
                                     '--config-dir', str(self.dir), *args])

    def test_sends_both_files_with_the_key(self):
        self.assertEqual(self.run_script(), 0)
        request, = self.requests
        self.assertEqual(request.full_url, 'https://kukan.example/brunch/sync/')
        self.assertEqual(request.get_header('X-api-key'), KEY)
        self.assertEqual(json.loads(request.data), PAYLOAD)
        self.assertIn('visit row 9', self.output.getvalue())

    def test_sends_only_what_changed(self):
        self.run_script()
        self.run_script()
        self.assertEqual(len(self.requests), 1)
        self.run_script('--force')
        self.assertEqual(len(self.requests), 2)
        (self.dir / 'visits.json').write_text('[]', encoding='utf-8')
        self.run_script()
        self.assertEqual(len(self.requests), 3)

    def test_each_site_is_tracked_separately(self):
        self.run_script()
        self.run_script(site='https://localhost:8443')
        self.assertEqual(len(self.requests), 2)

    def test_a_failed_send_is_tried_again(self):
        self.error = urllib.error.HTTPError('u', 403, 'no', {}, io.BytesIO(b'wrong key'))
        self.assertEqual(self.run_script(), 1)
        self.error = urllib.error.URLError('down')
        self.assertEqual(self.run_script(), 1)
        self.error = None
        self.assertEqual(self.run_script(), 0)
        self.assertEqual(len(self.requests), 3)

    def test_a_half_written_file_is_not_sent(self):
        (self.dir / 'visits.json').write_text('[{"Date": "2026', encoding='utf-8')
        self.assertEqual(self.run_script(), 1)
        self.assertEqual(self.requests, [])

    def test_the_key_never_travels_unprotected(self):
        for site, *args in [('http://kukan.example',), ('https://kukan.example', '--insecure')]:
            with self.subTest(site=site), self.assertRaises(SystemExit):
                self.run_script(*args, site=site)
        self.assertEqual(self.requests, [])
