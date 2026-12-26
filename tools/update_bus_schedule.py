"""Rebuild bustime/data/shiro61.json from Toei's open data (GTFS).

    python tools/update_bus_schedule.py [path/to/ToeiBus-GTFS.zip]

Without a path it downloads the current file. Run it on a PC, not the server,
when Toei revises the 白61 timetable (改正日 on the tobus.jp timetable page) and
commit the result. An out-of-date file does no harm: the page then shows
Toei's own predictions without the 定刻 and the delay.

The file lists the stops up to 花園町, nearest first, and for each trip the
scheduled minute of the day at each of them, in the same order.
"""
import collections
import csv
import io
import json
import pathlib
import sys
import urllib.request
import zipfile

URL = 'https://api-public.odpt.org/api/v4/files/Toei/data/ToeiBus-GTFS.zip'
ROUTE = '122'  # 白６１
STOP = '1235-01'  # 花園町, towards 新宿駅西口
STOPS_KEPT = 21  # back to 目白駅前, about half an hour
TARGET = pathlib.Path(__file__).resolve().parent.parent / 'bustime' / 'data' / 'shiro61.json'


def main():
    source = sys.argv[1] if len(sys.argv) > 1 else io.BytesIO(urllib.request.urlopen(URL, timeout=120).read())
    with zipfile.ZipFile(source) as archive:
        def rows(name):
            return csv.DictReader(io.TextIOWrapper(archive.open(name), 'utf-8-sig'))

        version = next(rows('feed_info.txt'))['feed_version']
        names = {row['stop_id']: row['stop_name'] for row in rows('stops.txt')}
        trips = {row['trip_id']: [] for row in rows('trips.txt') if row['route_id'] == ROUTE}
        for row in rows('stop_times.txt'):
            if row['trip_id'] in trips:
                hours, minutes, _ = row['arrival_time'].split(':')
                trips[row['trip_id']].append(
                    (int(row['stop_sequence']), row['stop_id'], int(hours) * 60 + int(minutes)))

    schedule, paths = {}, collections.Counter()
    for trip_id, calls in trips.items():
        calls = sorted(calls)
        ids = [stop_id for _, stop_id, _ in calls]
        if STOP in ids:
            kept = calls[:ids.index(STOP) + 1][::-1][:STOPS_KEPT]
            schedule[trip_id] = [minute for *_, minute in kept]
            paths[tuple(stop_id for _, stop_id, _ in kept)] += 1

    stops = paths.most_common(1)[0][0]
    # A trip that takes another way there would be read against the wrong stops.
    for path in paths:
        if path != stops[:len(path)]:
            sys.exit(f'Not all trips share one path to 花園町: {path}')

    lines = ',\n'.join(f'  {json.dumps(trip)}: {json.dumps(times, separators=(",", ":"))}'
                       for trip, times in sorted(schedule.items()))
    stop_lines = ',\n'.join('  ' + json.dumps([stop, names[stop]], ensure_ascii=False) for stop in stops)
    TARGET.write_text(f'{{"version": "{version}",\n"stops": [\n{stop_lines}\n],\n"trips": {{\n{lines}\n}}}}\n',
                      encoding='utf-8', newline='\n')
    print(f'{TARGET.name}: {len(stops)} stops, {len(schedule)} trips, version {version}')


if __name__ == '__main__':
    main()
