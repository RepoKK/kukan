"""A read-only copy of GDash's ブランチ・外食 tables.

The originals are two JSON files on the PC that GDash edits. Every sync
(`brunch/sync.py`) replaces both tables whole, so nothing here is worth editing
by hand: the next sync would overwrite it.
"""
import re
import unicodedata
from urllib.parse import urlencode, urlsplit

from django.db import models
from django.urls import reverse

import kukan.jautils as jau

IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.avif', '.bmp', '.svg')


def normalise(text):
    """Fold the spellings a search should not have to care about.

    Full- and half-width, upper and lower case, katakana and hiragana: たかの
    finds タカノ, and cafe finds ＣＡＦＥ.
    """
    return unicodedata.normalize('NFKC', text).lower().translate(jau.kat2hir)


class Restaurant(models.Model):
    # GDash's RestaurantId, kept so that links survive a sync.
    id = models.IntegerField(primary_key=True)
    name = models.CharField(max_length=200, verbose_name='店名')
    place = models.CharField(max_length=100, blank=True, verbose_name='場所')
    store = models.CharField(max_length=200, blank=True, verbose_name='店舗')
    genre = models.CharField(max_length=100, blank=True, verbose_name='ジャンル')
    address = models.TextField(blank=True, verbose_name='住所')
    opening_hours = models.TextField(blank=True, verbose_name='営業時間')
    notes = models.TextField(blank=True, verbose_name='メモ')
    url = models.TextField(blank=True, verbose_name='ウェブサイト')
    map_url = models.TextField(blank=True, verbose_name='地図')
    photo = models.TextField(blank=True, verbose_name='写真')
    # {station: route}, one entry per Directions_from_<station> column.
    directions = models.JSONField(default=dict, blank=True, verbose_name='行き方')
    search_text = models.TextField(blank=True, editable=False)
    synced_at = models.DateTimeField(verbose_name='更新')

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse('brunch:restaurant_detail', args=[self.pk])

    @property
    def location(self):
        return '・'.join(part for part in (self.place, self.store) if part)

    @property
    def maps_link(self):
        """The recorded map, or a search for the name when there is none."""
        if self.map_url:
            return self.map_url
        query = ' '.join(part for part in (self.name, self.place, self.store) if part)
        return 'https://www.google.com/maps/search/?' + urlencode({'api': 1, 'query': query})

    @property
    def photo_image(self):
        """`photo` when it is an image. Most hold a web page, which an <img>
        would show as a broken picture."""
        path = urlsplit(self.photo).path.lower()
        return self.photo if path.endswith(IMAGE_EXTENSIONS) else ''

    @property
    def routes(self):
        """`directions`, split up for display.

        A route is stored as "station/line/direction/car → station/line/...".
        """
        return [
            {'origin': origin,
             'legs': [[part.strip() for part in re.split(r'[/／]', leg) if part.strip()]
                      for leg in re.split(r'→|➡️?|⇒|=>|->|▶|»', route) if leg.strip()]}
            for origin, route in self.directions.items()
        ]


class Visit(models.Model):
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, verbose_name='店名')
    date = models.DateField(verbose_name='日付')
    kind = models.CharField(max_length=50, blank=True, verbose_name='種類')
    comment = models.TextField(blank=True, verbose_name='コメント')
    search_text = models.TextField(blank=True, editable=False)

    def __str__(self):
        return f'{self.date} {self.restaurant}'

    @property
    def comment_lines(self):
        """`comment` with a line for each part and each sentence.

        お：…；ぐ：… is what each of two people had. Some have ・ or 、 before the
        second name instead of ；. The dot of 3.5 or of ... ends no sentence.
        """
        text = re.sub(r'[;；]|[・、](?=[おぐ][：:])', '\n', self.comment)
        text = re.sub(r'[。．｡]++[」』）)]*+|(?<!\.)\.[」』）)]*+(?=\s|[^\x00-\x7f])', r'\g<0>\n', text)
        return '\n'.join(line.strip() for line in text.splitlines() if line.strip())
