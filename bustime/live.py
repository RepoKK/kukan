"""Where the 新宿駅西口-bound 白61 buses are, and when they reach 花園町.

Two sources, joined on the vehicle number:

- Toei's open data (GTFS-Realtime, CC BY 4.0) says which stop every bus passed
  last, and when. It has no arrival prediction.
- The tobus.jp approach page carries a predicted arrival, to the second, in an
  HTML comment beside each bus, but only for the last few stops.

The prediction is used where there is one. For buses further away, or when
tobus.jp is down, the arrival is estimated from the timetable: the time the bus
passed its last stop plus the scheduled time from there.
"""
import datetime as dt
import json
import logging
import pathlib
import re
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import requests
from google.transit import gtfs_realtime_pb2
from lxml import html

logger = logging.getLogger(__name__)

JST = ZoneInfo('Asia/Tokyo')

POSITIONS_URL = 'https://api-public.odpt.org/api/v4/gtfs/realtime/ToeiBus'
APPROACH_URL = 'https://tobus.jp/blsys/navi?LCD=&VCD=cresultrsi&ECD=aprslt&slst=1235'
ROUTE = '122'  # 白６１
TIMEOUT = 5

# Rebuilt by tools/update_bus_schedule.py. Stops are nearest first, so an index
# is also the number of stops left; 0 is 花園町 itself.
_DATA = json.loads((pathlib.Path(__file__).parent / 'data' / 'shiro61.json').read_text(encoding='utf-8'))
STOP_NAMES = [name for _, name in _DATA['stops']]
STOP_INDEX = {stop_id: index for index, (stop_id, _) in enumerate(_DATA['stops'])}
TRIPS = _DATA['trips']

# A bus that has reported nothing for this long and that Toei does not predict
# either is out of service or has lost its radio.
SILENT = dt.timedelta(minutes=15)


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
    stops_away: int  # 1 once it has passed the stop before 花園町
    arrives: dt.datetime
    scheduled: dt.datetime | None = None
    passed_at: dt.datetime | None = None
    imminent: bool = False

    @property
    def passed(self):
        return STOP_NAMES[self.stops_away]

    @property
    def minutes_late(self):
        # Whole minutes, cut off as the clock time beside it is.
        return (self.arrives - self.scheduled) // dt.timedelta(minutes=1) if self.scheduled else None

    @property
    def minutes_early(self):
        return -self.minutes_late


def parse_positions(content):
    """{vehicle: Position} for the buses between 目白 and 花園町."""
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(content)
    return {
        bus.vehicle.id: Position(STOP_INDEX[bus.stop_id],
                                 dt.datetime.fromtimestamp(bus.timestamp, JST), bus.trip.trip_id)
        for bus in (entity.vehicle for entity in feed.entity)
        if bus.trip.route_id == ROUTE and bus.stop_id in STOP_INDEX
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


def combine(positions, predictions, now):
    """The buses still to come, nearest first.

    `predictions` is None when tobus.jp could not be read, which is not the
    same as its listing no buses: Toei drops a bus from the page about half a
    minute before it arrives, and only then is it certainly imminent.
    """
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    buses = []
    for car, at in positions.items():
        times = TRIPS.get(at.trip, [])
        timed = at.stops_away < len(times)
        scheduled = midnight + dt.timedelta(minutes=times[0]) if timed else None
        predicted = (predictions or {}).get(car)
        if at.stops_away == 0:
            continue
        if predicted:
            arrives = predicted.arrives
        elif timed and now - at.passed_at < SILENT:
            arrives = at.passed_at + dt.timedelta(minutes=times[0] - times[at.stops_away])
            # It cannot be here before it has covered the stops in between.
            arrives = max(arrives, now + dt.timedelta(minutes=at.stops_away - 1))
        else:
            continue
        buses.append(Bus(at.stops_away, arrives, scheduled, at.passed_at,
                         imminent=at.stops_away == 1 and predictions is not None and not predicted))
    buses += [Bus(p.stops_away, p.arrives) for car, p in predictions.items() if car not in positions] \
        if predictions else []
    return sorted(buses, key=lambda bus: (bus.stops_away, bus.arrives))


def get_buses():
    now = dt.datetime.now(JST)
    positions = predictions = None
    try:
        positions = parse_positions(_fetch(POSITIONS_URL))
    except Exception as e:
        logger.warning(f'Bus positions unavailable: {e}')
    try:
        predictions = parse_predictions(_fetch(APPROACH_URL), now)
    except Exception as e:
        logger.warning(f'tobus.jp predictions unavailable: {e}')
    if positions is None and predictions is None:
        raise NoLiveData
    return combine(positions or {}, predictions, now)


def _fetch(url):
    response = requests.get(url, headers={'Cache-Control': 'max-age=0'}, timeout=TIMEOUT)
    response.raise_for_status()
    return response.content
