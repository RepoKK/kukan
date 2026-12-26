"""Replacing the ブランチ tables with what the PC sent.

The payload is GDash's two files as they are on disk, column names included:

    {"restaurants": [{"RestaurantId": 1, "Restaurant": ..., ...}, ...],
     "visits": [{"Date": "2026-12-19", "RestaurantId": 1, ...}, ...]}

`tools/push_brunch.py` is the sender.
"""
import datetime as dt
import re

from django.db import transaction
from django.utils import timezone

from .models import Restaurant, Visit, normalise

DIRECTIONS_PREFIX = 'Directions_from_'


class SyncError(ValueError):
    """The payload cannot be used. The tables were left as they were."""


def replace_all(payload):
    """Replace both tables. Returns the counts, and the rows it left out.

    A row GDash has not finished with (no id yet, no name, no date) is left out
    and reported rather than refused: one half-typed row should not hold back
    every other change.
    """
    skipped = []
    restaurants = read_restaurants(rows_of(payload, 'restaurants'), skipped)
    if not restaurants:
        raise SyncError('no usable restaurants; keeping the current data')
    visits = read_visits(rows_of(payload, 'visits'), restaurants, skipped)

    with transaction.atomic():
        Visit.objects.all().delete()
        Restaurant.objects.all().delete()
        Restaurant.objects.bulk_create(restaurants.values())
        Visit.objects.bulk_create(visits)

    return {'restaurants': len(restaurants), 'visits': len(visits), 'skipped': skipped}


def rows_of(payload, key):
    rows = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise SyncError(f'"{key}" must be a list of objects')
    return rows


def read_restaurants(rows, skipped):
    now = timezone.now()
    restaurants = {}
    for number, row in enumerate(rows, 1):
        pk, name = row.get('RestaurantId'), text(row, 'Restaurant')
        if type(pk) is not int or not name:
            skipped.append(f'restaurant row {number}: no id or no name')
            continue
        if pk in restaurants:
            raise SyncError(f'RestaurantId {pk} is used twice')
        restaurant = Restaurant(
            id=pk, name=name, synced_at=now,
            place=text(row, 'Place'), store=text(row, 'Store'),
            genre=text(row, 'Genre'), address=text(row, 'Address'),
            opening_hours=text(row, 'OpeningHours'), notes=text(row, 'Notes'),
            url=web_url(text(row, 'Url')), map_url=web_url(text(row, 'MapUrl')),
            photo=web_url(text(row, 'Photo')),
            directions={column.removeprefix(DIRECTIONS_PREFIX): text(row, column)
                        for column in row
                        if column.startswith(DIRECTIONS_PREFIX) and text(row, column)})
        restaurant.search_text = search_text(
            restaurant.name, restaurant.place, restaurant.store,
            restaurant.genre, restaurant.address, restaurant.notes)
        restaurants[pk] = restaurant
    return restaurants


def read_visits(rows, restaurants, skipped):
    visits = []
    for number, row in enumerate(rows, 1):
        try:
            date = dt.date.fromisoformat(text(row, 'Date'))
        except ValueError:
            skipped.append(f'visit row {number}: no valid date')
            continue
        pk = row.get('RestaurantId')
        restaurant = restaurants.get(pk) if type(pk) is int else None
        if restaurant is None:
            skipped.append(f'visit row {number} ({date}): unknown restaurant')
            continue
        visit = Visit(restaurant=restaurant, date=date,
                      kind=text(row, 'Type'), comment=text(row, 'Comment'))
        visit.search_text = search_text(
            restaurant.search_text, visit.kind, visit.comment)
        visits.append(visit)
    return visits


def text(row, column):
    value = row.get(column)
    return '' if value is None else str(value).strip()


def search_text(*parts):
    # One field per line, so a search term cannot match across two of them.
    return normalise('\n'.join(part for part in parts if part))


def web_url(value):
    """An address safe to put in an href, or ''.

    Some are recorded without a scheme ("herbs-gift.com"), which a browser
    would take as a page of this site.
    """
    if not value:
        return ''
    if not re.match(r'[a-z][\w+.-]*://', value, re.I):
        value = 'https://' + value
    return value if value.lower().startswith(('http://', 'https://')) else ''
