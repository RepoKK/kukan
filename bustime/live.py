"""Where the 新宿駅西口-bound 白61 buses are, and when they reach 花園町.

Two sources, joined on the vehicle number:

- Toei's open data (GTFS-Realtime, CC BY 4.0) says which stop every bus passed
  last, and when. It has no arrival prediction.
- The tobus.jp approach page carries a predicted arrival, to the second, in an
  HTML comment beside each bus, but only for the last few stops.

The prediction is used where there is one. For buses further away, or when
tobus.jp is down, the arrival is estimated from the timetable: the time the bus
passed its last stop plus the scheduled time from there.

The feed is also the slower of the two to notice that a bus has passed a stop,
by half a minute or so. So the bus is where the source that has it nearer says.

The feed's trip numbers are not always right: see `scheduled_runs`.
"""
import datetime as dt
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import requests
from django.core.cache import cache
from google.transit import gtfs_realtime_pb2
from lxml import html

from . import schedule

logger = logging.getLogger(__name__)

JST = ZoneInfo('Asia/Tokyo')

POSITIONS_URL = 'https://api-public.odpt.org/api/v4/gtfs/realtime/ToeiBus'
APPROACH_URL = 'https://tobus.jp/blsys/navi?LCD=&VCD=cresultrsi&ECD=aprslt&slst=1235'
TIMEOUT = 5

# A bus that has reported nothing for this long and that Toei does not predict
# either is out of service or has lost its radio.
SILENT = dt.timedelta(minutes=15)

# How far ahead of its timetable a bus may be and still count as that run.
MOST_EARLY = 2  # minutes
# How long a bus that has gone from the tobus.jp page is still announced. Of
# five timed on 2026-12-27, each came 14 to 18 seconds after it went. The feed
# says so only some 30 seconds later.
ARRIVING = dt.timedelta(seconds=20)


class NoLiveData(Exception):
    """Neither source could be read."""


@dataclass(frozen=True)
class Position:
    stops_away: int
    passed_at: dt.datetime
    trip: str


@dataclass(frozen=True)
class Prediction:
    stops_away: int
    arrives: dt.datetime


@dataclass(frozen=True)
class Bus:
    stops_away: int  # to the last stop it passed: 1 for the one before 花園町
    arrives: dt.datetime
    scheduled: dt.datetime | None = None
    passed_at: dt.datetime | None = None
    passed: str = ''
    imminent: bool = False

    @property
    def stops_between(self):
        """The N of `N停前`: 0 once it has passed the stop before 花園町."""
        return self.stops_away - 1

    @property
    def minutes_late(self):
        # Whole minutes, cut off as the clock time beside it is.
        return (self.arrives - self.scheduled) // dt.timedelta(minutes=1) if self.scheduled else None

    @property
    def minutes_early(self):
        return -self.minutes_late


def parse_positions(content, stops):
    """{vehicle: Position} for the buses between 目白 and 花園町."""
    index = {stop_id: number for number, (stop_id, _) in enumerate(stops)}
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(content)
    return {
        bus.vehicle.id: Position(index[bus.stop_id],
                                 dt.datetime.fromtimestamp(bus.timestamp, JST), bus.trip.trip_id)
        for bus in (entity.vehicle for entity in feed.entity)
        if bus.trip.route_id == schedule.ROUTE and bus.stop_id in index
    }


def parse_predictions(content, now):
    """{vehicle: Prediction} from the tobus.jp approach page.

    The top row of each table alternates stops and the gaps between them, and
    a bus is shown in the gap it is in. The comment before that cell reads
    `carcode:H950 / arrPrearr:73324 / now:73023`, in seconds of the day.
    """
    tables = html.fromstring(content, parser=html.HTMLParser(encoding='utf-8')).find_class('appListTbl')
    if not tables:
        raise ValueError('no approach table on the tobus.jp page')
    predictions = {}
    for table in tables:
        cell, waiting = 0, []
        for node in next(table.iter('tr')):
            if node.tag is html.etree.Comment:
                if found := re.search(r'carcode:(\S+) / arrPrearr:(\d+) / now:(\d+)', node.text):
                    waiting.append(found)
                continue
            if '新宿駅西口行' in node.text_content():
                for car, arrives, page_time in (found.groups() for found in waiting):
                    predictions[car] = Prediction(
                        cell // 2 + 1, now + dt.timedelta(seconds=int(arrives) - int(page_time)))
            waiting = []
            cell += 1
    return predictions


def scheduled_runs(positions, trips, now):
    """{vehicle: scheduled minutes, as in the timetable}, and whether that is sure.

    On the evening of 2026-12-26 the feed gave every bus of the line the trip
    of the run before it. The 19:16 left on time, labelled 19:03, and a page
    that believed it showed everything a quarter of an hour late.

    So the buses are moved to later runs, all by the same number, as long as
    none of them would then be ahead of its timetable. If they really are all a
    whole interval late, this calls them punctual, and to somebody waiting they
    are: a bus comes at each time in the timetable.

    A bus that is alone may be either, and then it is not sure.
    """
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    options = {}
    for car, at in positions.items():
        if at.trip not in trips or at.stops_away >= len(trips[at.trip]) or now - at.passed_at >= SILENT:
            continue
        # Trip ids read pattern-direction-timetable-departure, for example
        # 44201-1-37-161-1820, where 37-161 is one of the Saturday timetables.
        day = at.trip.split('-')[2:4]
        options[car] = sorted(
            times for trip, times in trips.items()
            if trip.split('-')[2:4] == day and at.stops_away < len(times) and times[0] >= trips[at.trip][0])

    def fits(moved):
        return all(
            moved < len(runs)
            and (positions[car].passed_at - midnight) / dt.timedelta(minutes=1)
            >= runs[moved][positions[car].stops_away] - MOST_EARLY
            for car, runs in options.items())

    moved = 0
    while options and fits(moved + 1):
        moved += 1
    if len(options) == 1 and moved:
        return {car: runs[0] for car, runs in options.items()}, False
    return {car: runs[moved] for car, runs in options.items()}, True


def combine(positions, predictions, timetable, now, arrived=()):
    """The buses still to come, nearest first.

    `predictions` is None when tobus.jp could not be read, which is not the
    same as its listing no buses: Toei drops a bus from the page shortly
    before it arrives, and only then is it certainly imminent.
    """
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    names = [name for _, name in timetable['stops']]
    runs, sure = scheduled_runs(positions, timetable['trips'], now)
    buses = []
    for car, at in positions.items():
        times = runs.get(car)
        scheduled = midnight + dt.timedelta(minutes=times[0]) if times and sure else None
        predicted = (predictions or {}).get(car)
        if at.stops_away == 0 or car in arrived:
            continue
        if predicted:
            arrives = predicted.arrives
        elif times:
            arrives = at.passed_at + dt.timedelta(minutes=times[0] - times[at.stops_away])
            # It cannot be here before it has covered the stops in between.
            arrives = max(arrives, now + dt.timedelta(minutes=at.stops_away - 1))
        else:
            continue
        stops_away, passed_at = at.stops_away, at.passed_at
        if predicted and predicted.stops_away < stops_away:
            # The page does not say when it passed that stop.
            stops_away, passed_at = predicted.stops_away, None
        buses.append(Bus(stops_away, arrives, scheduled, passed_at, names[stops_away],
                         imminent=at.stops_away == 1 and predictions is not None and not predicted))
    buses += [Bus(p.stops_away, p.arrives, passed=names[p.stops_away])
              for car, p in (predictions or {}).items() if car not in positions]
    return sorted(buses, key=lambda bus: (bus.stops_away, bus.arrives))


def find_arrived(positions, predictions, now):
    """The buses to stop announcing, though the feed still has them on the way."""
    arrived = set()
    for car, at in positions.items():
        if at.stops_away != 1 or car in (predictions or {}):
            continue
        key = f'bustime:missing:{car}:{at.passed_at.timestamp():.0f}'
        if predictions is not None:
            cache.add(key, now, 60 * 60)
        # Unknown if the page could not be read since the bus passed that stop.
        missing_since = cache.get(key)
        if missing_since and now - missing_since >= ARRIVING:
            arrived.add(car)
    return arrived


def get_buses():
    now = dt.datetime.now(JST)
    timetable = schedule.current()
    positions = predictions = None
    with ThreadPoolExecutor(2) as pool:
        feed, page = pool.submit(_fetch, POSITIONS_URL), pool.submit(_fetch, APPROACH_URL)
    try:
        positions = parse_positions(feed.result(), timetable['stops'])
    except Exception as e:
        logger.warning(f'Bus positions unavailable: {e}')
    try:
        predictions = parse_predictions(page.result(), now)
    except Exception as e:
        logger.warning(f'tobus.jp predictions unavailable: {e}')
    if positions is None and predictions is None:
        raise NoLiveData
    positions = positions or {}
    return combine(positions, predictions, timetable, now, find_arrived(positions, predictions, now))


def _fetch(url):
    response = requests.get(url, headers={'Cache-Control': 'max-age=0'}, timeout=TIMEOUT)
    response.raise_for_status()
    return response.content
