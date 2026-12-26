"""The 白61 timetable by trip, which keeps itself up to date.

The live feed names each bus's trip but not its times. Those are in Toei's
GTFS file, which is republished every night. The first poll of the 花園町 page
each day fetches it in the background; until that is done, or if it fails, the
previous copy stays in use. There is nothing to run by hand and no cron job.

`data/shiro61.json` is only the starting copy for a new database.

A schedule is `{'stops': [[id, name], ...], 'trips': {id: [minute, ...]}}`:
the stops up to 花園町, nearest first, and for each trip the scheduled minute of
the day at each of them, in the same order.
"""
import collections
import csv
import datetime as dt
import functools
import io
import json
import logging
import pathlib
import tempfile
import threading
import zipfile

import requests
from django.db import connection
from django.db.models import Q
from django.utils import timezone

from .models import BusSchedule

logger = logging.getLogger(__name__)

URL = 'https://api-public.odpt.org/api/v4/files/Toei/data/ToeiBus-GTFS.zip'
ROUTE = '122'  # 白６１
STOP = '1235-01'  # 花園町, towards 新宿駅西口
STOPS_KEPT = 21  # back to 目白駅前, about half an hour
FEWEST_TRIPS = 100  # there are over 500; far fewer means the file has changed

# Toei publishes at about 03:10 and the first bus is after 06:00.
PUBLISHED = dt.timedelta(hours=4)
RETRY = dt.timedelta(hours=1)


@functools.cache
def starting_copy():
    return json.loads((pathlib.Path(__file__).parent / 'data' / 'shiro61.json').read_text(encoding='utf-8'))


def current():
    data = BusSchedule.objects.filter(pk=1).values_list('data', flat=True).first()
    return data or starting_copy()


def refresh_if_due():
    """Start a refresh unless today's file is in, or was tried within the hour."""
    now = timezone.now()
    row, _ = BusSchedule.objects.get_or_create(pk=1)
    if row.fetched_at and _edition(row.fetched_at) == _edition(now):
        return
    # One UPDATE, so that only one of several simultaneous polls gets to start.
    if BusSchedule.objects.filter(Q(attempted_at=None) | Q(attempted_at__lt=now - RETRY), pk=1).update(
            attempted_at=now):
        threading.Thread(target=_refresh_in_thread, daemon=True).start()


def _edition(moment):
    return timezone.localdate(moment - PUBLISHED, dt.timezone(dt.timedelta(hours=9)))


def _refresh_in_thread():
    try:
        refresh()
    except Exception as e:
        logger.warning(f'Bus timetable not refreshed, keeping the previous one: {e}')
    finally:
        connection.close()


def refresh():
    with tempfile.TemporaryFile() as file:
        with requests.get(URL, stream=True, timeout=30) as response:
            response.raise_for_status()
            for chunk in response.iter_content(1 << 16):
                file.write(chunk)
        data = read_gtfs(file)
    BusSchedule.objects.filter(pk=1).update(data=data, fetched_at=timezone.now())
    logger.info(f"Bus timetable refreshed: {len(data['trips'])} trips")


def read_gtfs(file):
    with zipfile.ZipFile(file) as archive:
        names = {row['stop_id']: row['stop_name'] for row in _rows(archive, 'stops.txt')}
        calls = {row['trip_id']: [] for row in _rows(archive, 'trips.txt') if row['route_id'] == ROUTE}
        # 90 MB, nearly all of it other routes: read line by line, and only
        # the lines that matter are parsed.
        with archive.open('stop_times.txt') as raw:
            header = next(csv.reader([raw.readline().decode('utf-8-sig')]))
            trip, stop, order, time = (header.index(name) for name in (
                'trip_id', 'stop_id', 'stop_sequence', 'arrival_time'))
            wanted = {trip_id.encode() for trip_id in calls}
            for line in raw:
                if line.split(b',', trip + 1)[trip].strip(b'"') in wanted:
                    cells = next(csv.reader([line.decode()]))
                    hours, minutes, _ = cells[time].split(':')
                    calls[cells[trip]].append((int(cells[order]), cells[stop], int(hours) * 60 + int(minutes)))

    trips, paths = {}, collections.Counter()
    for trip_id, stops in calls.items():
        stops = sorted(stops)
        ids = [stop_id for _, stop_id, _ in stops]
        if STOP in ids:
            kept = stops[:ids.index(STOP) + 1][::-1][:STOPS_KEPT]
            path = tuple(stop_id for _, stop_id, _ in kept)
            trips[trip_id] = path, [minute for *_, minute in kept]
            paths[path] += 1
    if len(trips) < FEWEST_TRIPS:
        raise ValueError(f'only {len(trips)} trips to 花園町 in the file')

    main = paths.most_common(1)[0][0]
    return {
        'stops': [[stop_id, names[stop_id]] for stop_id in main],
        # A trip that came another way would be read against the wrong stops.
        'trips': {trip_id: times for trip_id, (path, times) in trips.items() if path == main[:len(path)]},
    }


def _rows(archive, name):
    return csv.DictReader(io.TextIOWrapper(archive.open(name), 'utf-8-sig'))
