"""Static file addresses that change when the file does."""
import functools
import hashlib
import pathlib

from django.contrib.staticfiles.storage import StaticFilesStorage


@functools.cache
def fingerprint(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()[:10]


class VersionedStaticFilesStorage(StaticFilesStorage):
    """Adds `?v=<fingerprint>`, so an update reaches a browser at once.

    Browsers may keep a static file for an hour (deploy/kukanjiten-httpd.conf)
    and otherwise combine a new page with the old styles. Not Django's
    ManifestStaticFilesStorage: that fails the whole page when one file is
    missing, this only leaves out the version.
    """

    def url(self, name):
        url = super().url(name)
        try:
            return f'{url}?v={fingerprint(self.path(name))}'
        except OSError:
            return url
