import pathlib
import tempfile

from django.template import Context, Template
from django.test import SimpleTestCase, override_settings

from kukansite.settings import base
from kukansite.storage import fingerprint


class VersionedStaticFilesTest(SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = pathlib.Path(folder.name) / 'a.css'
        settings = override_settings(STATIC_ROOT=folder.name, STATIC_URL=base.STATIC_URL, STORAGES={
            'staticfiles': {'BACKEND': 'kukansite.storage.VersionedStaticFilesStorage'}})
        settings.enable()
        self.addCleanup(settings.disable)
        fingerprint.cache_clear()
        self.addCleanup(fingerprint.cache_clear)

    def address(self, text=None):
        if text is not None:
            self.file.write_text(text)
            fingerprint.cache_clear()  # a restart, which every update brings
        return Template("{% load static %}{% static 'a.css' %}").render(Context())

    def test_the_address_changes_with_the_content(self):
        first = self.address('one')
        self.assertRegex(first, r'^/static/a\.css\?v=[0-9a-f]{10}$')
        self.assertNotEqual(self.address('two'), first)
        self.assertEqual(self.address('one'), first)

    def test_a_missing_file_does_not_break_the_page(self):
        self.assertEqual(self.address(), '/static/a.css')
