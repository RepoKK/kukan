"""Input that used to give an error page, and searches that lost part of it."""
import logging
from unittest.mock import patch

import requests
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from kukan.models import Example, ExMap, Kotowaza, Reading


class LoggedInTestCase(TestCase):
    fixtures = ['baseline', '閲', '覧']

    def setUp(self):
        self.client.force_login(User.objects.create_user('test_user'))
        self.etsu = Reading.objects.get(kanji='閲', reading='エツ')
        self.ran = Reading.objects.get(kanji='覧', reading='ラン')


class ExampleFormTest(LoggedInTestCase):
    def post(self, pk=None, **changes):
        data = {'word': '閲覧', 'word_native': '', 'word_variation': '', 'yomi': 'エツラン', 'yomi_native': '',
                'sentence': '', 'definition': '', 'definition2': '', 'ex_kind': 'KAKI', 'kotowaza': '',
                'reading_selected': f'{self.etsu.pk},{self.ran.pk}', **changes}
        url = reverse('kukan:example_update', args=[pk]) if pk else reverse('kukan:example_add')
        return self.client.post(url, data)

    def assertRefused(self, message, **kwargs):
        response = self.post(**kwargs)
        self.assertContains(response, message)

    def test_a_good_one_is_saved(self):
        self.assertEqual(self.post().status_code, 302)

    def test_words_that_cannot_be_saved(self):
        self.assertRefused('単語に漢字が含まれていない', word='あいさつ', reading_selected='')
        for changes in ({'word': ''}, {'word': '閲' * 21}, {'word_native': '閲' * 11}, {'sentence': '閲' * 301},
                        {'word': '閲覧・閲', 'yomi': 'abc', 'ex_kind': 'JUKUICHI'}, {'ex_kind': 'zz'}):
            with self.subTest(changes):
                self.assertRefused('is-danger', **changes)
        self.assertFalse(Example.objects.exists())

    def test_readings_that_cannot_be_saved(self):
        for selected in ('', ',', f'{self.etsu.pk}', f'{self.ran.pk},{self.etsu.pk}', '1,99999999', 'Ateji_覧,Ateji_閲',
                         'null,null'):
            with self.subTest(selected):
                self.assertRefused('is-danger', reading_selected=selected)
        self.assertFalse(Example.objects.exists())

    def joyo_example(self, word, map_order, **kwargs):
        example = Example.objects.create(word=word, is_joyo=True, **kwargs)
        ExMap.objects.create(example=example, kanji_id='覧', reading=self.ran, is_ateji=False,
                             in_joyo_list=True, map_order=map_order)
        return example

    def test_a_joyo_word_with_kana_in_front_can_be_saved(self):
        """お覧閲: the import numbered 覧 by its place in the word, not among the kanji."""
        example = self.joyo_example('お覧閲', 1)
        url = reverse('kukan:get_yomi')
        for _ in range(2):
            data = self.client.get(url, {'word': example.word, 'word_native': '', 'ex_id': example.pk}).json()
            self.assertEqual([kanji['joyo'] for kanji in data['reading_data']], [True, False])
            response = self.post(example.pk, word=example.word, reading_selected=f'{self.ran.pk},{self.etsu.pk}')
            self.assertEqual(response.status_code, 302)
            self.assertEqual(list(example.exmap_set.values_list('kanji', 'map_order', 'in_joyo_list')),
                             [('覧', 0, True), ('閲', 1, False)])

    def test_a_joyo_reading_cannot_be_changed(self):
        example = self.joyo_example('お覧', 1)
        self.assertRefused('常用漢字表の例', pk=example.pk, word='お覧', reading_selected='Ateji_覧')

    def test_the_readings_are_those_of_the_form_in_the_sentence(self):
        data = self.client.get(reverse('kukan:get_yomi'), {'word': '閲覧', 'word_native': '覧る', 'ex_id': ''}).json()
        self.assertEqual([kanji['kanji'] for kanji in data['reading_data']], ['覧'])


class KotowazaFormTest(LoggedInTestCase):
    url = '/kotowaza/add/'

    def test_the_add_page_adds(self):
        self.assertContains(self.client.get(self.url), 'name="furigana"')
        self.client.post(self.url, {'kotowaza': '閲', 'yomi': 'えつ', 'furigana': '[閲|えつ|f]', 'definition': ''})
        self.assertTrue(Kotowaza.objects.filter(kotowaza='閲').exists())

    def test_what_cannot_be_saved(self):
        for data in ({}, {'kotowaza': 'お閲', 'yomi': '', 'furigana': '[お閲|えつ|f]'}):
            with self.subTest(data):
                self.assertContains(self.client.post(self.url, data), 'is-danger')


class ListTest(LoggedInTestCase):
    def test_a_mistyped_filter_finds_nothing(self):
        for page, name, value in (('kukan:kanji_list', '画数', 'abc'), ('kukan:kanji_list', '例文数', '1~x'),
                                  ('kukan:example_list', '作成', 'foo'), ('kukan:example_list', '作成', '9999-12-31'),
                                  ('tempmon:session_list', 'Duration (min)', '9' * 20)):
            with self.subTest(name, value=value):
                response = self.client.get(reverse(page), {name: value})
                self.assertEqual(response.context['paginator'].count, 0)

    def test_the_number_of_examples_does_not_depend_on_the_reading_filter(self):
        example = Example.objects.create(word='閲', sentence='閲', is_joyo=False)
        ExMap.objects.create(example=example, kanji_id='閲', is_ateji=True, in_joyo_list=False, map_order=0)
        self.assertGreater(Reading.objects.filter(kanji='閲', reading_simple__contains='').count(), 1)
        response = self.client.get(reverse('kukan:kanji_list'), {'漢字': '閲', '読み': '_位含_読両_常全'})
        self.assertEqual([kanji.ex_num for kanji in response.context['object_list']], [1])

    def test_a_search_keeps_every_character(self):
        for button, name in (('kanji', '漢字'), ('yoji', '漢字'), ('example', '単語'), ('kotowaza', '諺')):
            with self.subTest(button):
                response = self.client.post(reverse('kukan:index'), {'search': '閲&覧#1', button: ''}, follow=True)
                self.assertEqual(response.context['request'].GET[name], '閲&覧#1')


class OtherPagesTest(LoggedInTestCase):
    def test_an_unknown_export_shows_the_page_again(self):
        for data in ({}, {'choice': 'bogus', 'profile': 'Fred'}):
            self.assertContains(self.client.post(reverse('kukan:export'), data), 'name="choice"')

    def test_no_word_has_no_similar_words(self):
        Example.objects.create(word='閲', is_joyo=False)
        self.assertEqual(self.client.get('/ajax/get_similar_word/').json()['info_similar_word'], [])

    @patch('kukan.onlinepedia.requests.get', side_effect=requests.ConnectTimeout)
    def test_the_dictionary_being_down_is_not_an_error(self, _get):
        with self.assertLogs('kukan.views', 'WARNING') as logs:
            data = self.client.get('/ajax/get_definition/', {'word': '閲覧', 'word_native': '', 'link': ''}).json()
        self.assertFalse(data['definition'] or data['candidates'])
        self.assertEqual(logs.records[0].levelname, 'WARNING')


class LoggingTest(TestCase):
    def test_the_playstation_library_does_not_log_its_tokens(self):
        self.assertFalse(logging.getLogger('psnawp').isEnabledFor(logging.INFO))

    def test_each_message_is_written_and_mailed_once(self):
        logger, handlers = logging.getLogger('kukan.views'), []
        while logger:
            handlers += [h for h in logger.handlers if h.name in ('default_file', 'mail_admins')]
            logger = logger.parent if logger.propagate else None
        self.assertEqual(len(handlers), len({h.name for h in handlers}))
