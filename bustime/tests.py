"""Tests for the bustime scraper.

`bustime/views.py` and `bustime/live.py` read tobus.jp, markup nobody here
controls, and Toei's open data.

The pages are recorded under `fixtures/Web/` as raw HTML rather than as pickled
`requests.Response` objects (the older `FixWebKukan` style). A pickle carries
the library's own class layout, so it stops loading the moment `requests` is
upgraded — precisely when these tests need to run. Raw HTML has no such
coupling.

Times are frozen because the module compares against `datetime.now()`; without
that these tests would pass or fail depending on the hour they ran.
"""
import datetime as dt
import io
import os
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, Mock, patch

from django.core.cache import cache
from django.test import Client, TestCase
from django.urls import reverse
from freezegun import freeze_time
from google.transit import gtfs_realtime_pb2

from bustime import live, schedule
from bustime.shared_lookup import shared_lookup

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), 'fixtures', 'Web')

# The stop/line/direction the site actually asks for, from BusTimeMain.
SHINJUKU = ('新宿駅西口', '白６１', '練馬駅・練馬車庫前')

# Departures on the recorded weekday timetable.
WHOLE_DAY = 95


def load_page(name):
    with open(os.path.join(FIXTURE_DIR, name), 'rb') as f:
        return f.read()


class GetBusTimeTest(TestCase):
    """`get_bus_time` parses a timetable page into future departures.

    The recorded page is a 平日 (weekday) timetable and contains all three
    diagrams — 平日, 土曜, 休日 — as separate tables. The function picks one by
    reading which diagram is in service from the page text, so these tests
    exercise the selection as well as the parsing.
    """

    def setUp(self):
        self.page = load_page('timetable_shinjuku.html')

    def get_times(self, jst_wall_clock, station_args=SHINJUKU):
        """Freeze at the given *Tokyo* wall-clock time.

        The argument is a JST wall clock because that is what the timetable is
        published in and what these assertions reason about. It is converted to
        a real instant before freezing, so the test does not depend on the
        host's timezone — this suite runs on a UTC-clocked container and the
        production box is on JST.
        """
        frozen = dt.datetime.fromisoformat(f'{jst_wall_clock}+09:00')
        from bustime.views import get_bus_time
        with freeze_time(frozen), \
                patch('bustime.views.urllib.request.urlopen') as urlopen:
            urlopen.return_value.read.return_value = self.page
            return get_bus_time('http://example.invalid/', *station_args)

    def test_returns_departures_after_now(self):
        times = self.get_times('2026-07-28 10:00:00')
        self.assertTrue(times, 'no departures parsed from the timetable')
        self.assertTrue(all(t > dt.datetime(2026, 7, 28, 10, 0,
                                            tzinfo=t.tzinfo)
                            for t in times))

    def test_first_departure_is_the_next_one(self):
        times = self.get_times('2026-07-28 10:00:00')
        self.assertEqual(times[0].strftime('%H:%M'), '10:08')

    def test_departures_are_timezone_aware_jst(self):
        """The values go to the template as epoch seconds; a naive datetime
        would be interpreted as UTC and shift every time by nine hours."""
        times = self.get_times('2026-07-28 10:00:00')
        self.assertIsNotNone(times[0].tzinfo)
        self.assertEqual(times[0].utcoffset(), dt.timedelta(hours=9))

    def test_earlier_in_the_day_returns_more_departures(self):
        early = self.get_times('2026-07-28 05:00:00')
        late = self.get_times('2026-07-28 20:00:00')
        self.assertGreater(len(early), len(late))

    def test_the_whole_day_matches_the_recorded_timetable(self):
        times = self.get_times('2026-07-28 00:00:00')
        self.assertEqual(len(times), WHOLE_DAY)
        self.assertEqual(times, sorted(times))

    def test_after_last_bus_returns_empty(self):
        self.assertEqual(self.get_times('2026-07-28 23:59:00'), [])

    def test_all_departures_are_today(self):
        """`dt.date.today()` is combined with the timetable's hour and minute,
        so a timetable row past midnight would land on the wrong day. Recorded
        page has no such row; this pins that assumption."""
        times = self.get_times('2026-07-28 05:00:00')
        self.assertTrue(all(t.date() == dt.date(2026, 7, 28) for t in times))

    def test_result_depends_on_the_instant_not_the_host_clock(self):
        """The same moment, written in two timezones, must give one answer.

        `get_bus_time` used to do `datetime.now().replace(tzinfo=JST)`, which
        takes the host's wall clock and merely relabels it. That is correct
        only when the host is already on JST — production is, this container
        and CI are not, so the page listed buses that had already departed.

        Freezing the same instant as 10:00+09:00 and as 01:00Z is the cheapest
        way to state that the host's zone must not matter.
        """
        from bustime.views import get_bus_time

        def times_at(frozen):
            with freeze_time(frozen), \
                    patch('bustime.views.urllib.request.urlopen') as urlopen:
                urlopen.return_value.read.return_value = self.page
                return get_bus_time('http://example.invalid/', *SHINJUKU)

        as_jst = times_at(dt.datetime.fromisoformat('2026-07-28 10:00:00+09:00'))
        as_utc = times_at(dt.datetime.fromisoformat('2026-07-28 01:00:00+00:00'))
        self.assertEqual(as_jst, as_utc)
        self.assertTrue(as_jst)

    def test_a_long_diagram_name_is_read_whole(self):
        """1月1日 runs on 臨時休日ダイヤ, which used to be read as 休日."""
        self.page = self.page.replace('平日ダイヤ</a>で運行'.encode(), '臨時休日ダイヤ</a>で運行'.encode())
        self.assertEqual(self.get_times('2026-07-28 10:00:00'), [])
        self.page = self.page.replace('（平日）'.encode(), '（臨時休日）'.encode())
        self.assertEqual(self.get_times('2026-07-28 10:00:00')[0].strftime('%H:%M'), '10:08')

    def test_unknown_station_returns_empty(self):
        """No header matches, so nothing is collected — quietly."""
        times = self.get_times('2026-07-28 10:00:00',
                               ('存在しない停留所', '白６１', '練馬駅・練馬車庫前'))
        self.assertEqual(times, [])

    def test_header_match_depends_on_a_non_breaking_space(self):
        """GUARD, not a behaviour test.

        `get_bus_time` compares the table header against an f-string that
        contains a literal U+00A0 between '】' and the line name, because that
        is what tobus.jp emits (`&nbsp;`).

        The character is invisible in an editor. Reformatting that line,
        running a whitespace-normalising linter over it, or retyping it would
        replace it with U+0020, the header would stop matching, and the page
        would render an empty timetable with no error anywhere. Stage 3 adds
        ruff, which makes that a live risk.

        If this fails, restore the U+00A0 rather than changing the assertion.
        """
        import inspect

        from bustime import views
        source = inspect.getsource(views.get_bus_time)
        self.assertIn('】\xa0{line}', source,
                      'the U+00A0 in the header comparison has been replaced; '
                      'the timetable will silently come back empty')


def feed(*buses):
    """A GTFS-Realtime feed of (vehicle, trip, stop, passed at) buses."""
    message = gtfs_realtime_pb2.FeedMessage()
    message.header.gtfs_realtime_version = '2.0'
    for car, trip, stop, passed in buses:
        entity = message.entity.add(id=car)
        entity.vehicle.vehicle.id = car
        entity.vehicle.trip.trip_id = trip
        entity.vehicle.trip.route_id = '122'
        entity.vehicle.stop_id = stop
        entity.vehicle.timestamp = int(at(passed).timestamp())
    return message.SerializeToString()


def at(clock):
    return dt.datetime.fromisoformat(f'2026-12-26 {clock}+09:00')


# What Toei published on Saturday 2026-12-26 at 12:53:49, with the tobus.jp page
# recorded in the same minute. The 12:50 was late, and passed at 12:55:57.
NOW = '12:53:49'
LATE = ('H951', '44201-1-37-161-1200', '0103-02', '12:53:11')
SECOND = ('G743', '44201-1-37-161-1210', '0102-02', '12:53:28')
THIRD = ('K254', '44201-1-37-161-1220', '0176-01', '12:52:21')


# The same evening at 19:09:29, when the feed was one run behind for every bus.
EVENING = [('H951', '44201-1-37-161-1820', '1566-02', '19:07:50'),
           ('M425', '44201-1-37-161-1834', '1529-15', '19:08:56')]


class LiveBusesTest(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def get_buses(self, positions=(LATE, SECOND, THIRD), page='realtime_hanazono_two_buses.html', now=NOW):
        """None for a source stands for one that cannot be reached."""
        def get(url, **kwargs):
            content = (positions if positions is None else feed(*positions)) if url == live.POSITIONS_URL else (
                page if page is None or isinstance(page, bytes) else load_page(page))
            if content is None:
                raise OSError('unreachable')
            return Mock(content=content)
        with freeze_time(at(now)), patch('bustime.live.requests.get', side_effect=get):
            return live.get_buses()

    def test_nearest_first_with_toeis_predictions(self):
        first, second, third = self.get_buses()
        # The page was written at 12:53:49 (now:46429) and predicts 46500, 46902.
        self.assertEqual(first.arrives, at('12:55:00'))
        self.assertEqual(second.arrives, at('13:01:42'))
        self.assertEqual((first.passed, first.stops_away), ('市ヶ谷富久町', 1))
        self.assertEqual((second.passed, second.stops_away), ('市谷仲之町交差点', 3))
        self.assertEqual((first.scheduled, first.minutes_late), (at('12:50:00'), 5))
        # Too far for the page, so 12:52:21 plus the 19 scheduled minutes.
        self.assertEqual((third.passed, third.arrives), ('江戸川橋', at('13:11:21')))

    def test_a_bus_a_stop_away_is_not_yet_imminent(self):
        """It used to say まもなく as soon as the last stop was passed, minutes early."""
        self.assertFalse(self.get_buses()[0].imminent)

    def test_the_page_drops_a_bus_just_before_it_arrives(self):
        bus = ('X001', *LATE[1:])
        self.assertTrue(self.get_buses([bus])[0].imminent)
        self.assertFalse(self.get_buses([bus], page=None)[0].imminent)

    def test_a_bus_is_not_announced_for_long_after_the_page_dropped_it(self):
        """It has come by then, but the feed says so only half a minute later."""
        def stops_away(now, page=b'<table class="appListTbl"><tr><td></td></tr></table>'):
            return [bus.stops_away for bus in self.get_buses([LATE, SECOND], page, now)]
        self.assertEqual(stops_away('12:53:50', page=None), [1, 3])
        self.assertEqual(stops_away('12:54:00'), [1, 3])
        self.assertEqual(stops_away('12:54:19'), [1, 3])
        self.assertEqual(stops_away('12:54:20'), [3])
        self.assertEqual(stops_away('12:54:30', page=None), [3])

    def test_a_bus_that_has_passed_is_gone_even_if_the_page_still_lists_it(self):
        self.assertEqual([bus.stops_away for bus in self.get_buses([(*LATE[:2], '1235-01', NOW), SECOND])], [3])

    def test_without_toeis_page_arrivals_are_estimated(self):
        first, second, _ = self.get_buses(page=None)
        self.assertEqual(first.arrives, at('12:54:11'))
        self.assertEqual(second.arrives, at('13:01:28'))

    def test_an_estimate_leaves_time_for_the_stops_in_between(self):
        bus = self.get_buses([('X001', SECOND[1], SECOND[2], '12:45:00')], page=None)[0]
        self.assertEqual(bus.arrives, at('12:55:49'))

    def test_the_page_may_see_a_bus_pass_a_stop_before_the_feed_does(self):
        behind = ('H951', LATE[1], '0028-01', '12:51:04')
        first = self.get_buses([behind, SECOND])[0]
        self.assertEqual((first.stops_away, first.passed, first.passed_at), (1, '市ヶ谷富久町', None))
        self.assertEqual((first.arrives, first.scheduled), (at('12:55:00'), at('12:50:00')))
        self.assertFalse(first.imminent)

    def test_without_positions_the_page_alone_is_enough(self):
        first, second = self.get_buses(positions=None)
        self.assertEqual((first.stops_away, first.arrives, first.scheduled), (1, at('12:55:00'), None))
        self.assertEqual(second.stops_away, 3)

    def test_a_trip_missing_from_the_schedule_keeps_its_prediction(self):
        """On the day of a timetable revision, until the new file is in."""
        buses = self.get_buses([('H951', 'new-trip', *LATE[2:]), ('K254', 'new-trip-2', *THIRD[2:])], page=(
            load_page('realtime_hanazono_two_buses.html')))
        self.assertEqual([(bus.stops_away, bus.scheduled) for bus in buses], [(1, None), (3, None)])
        self.assertIsNone(buses[0].minutes_late)

    def test_trip_numbers_that_lag_one_run_behind(self):
        """What the feed said that evening. The second is the 19:35, on time."""
        first, second = self.get_buses(EVENING, page=None, now='19:09:29')
        self.assertEqual((first.scheduled, first.minutes_late), (at('19:19:00'), 4))
        self.assertEqual((second.scheduled, second.minutes_late), (at('19:35:00'), 0))

    def test_one_late_bus_among_punctual_ones_stays_late(self):
        late = (*THIRD[:3], '13:01:21')
        punctual = ('X002', '44201-1-37-161-1240', EVENING[1][2], '13:00:30')
        first, second = self.get_buses([late, punctual], page=None, now='13:01:30')
        self.assertEqual((first.scheduled, first.minutes_late), (at('13:10:00'), 10))
        self.assertEqual((second.scheduled, second.minutes_late), (at('13:30:00'), 0))

    def test_a_lone_bus_that_fits_two_runs_shows_no_schedule(self):
        bus = self.get_buses(EVENING[:1], page=None, now='19:09:29')[0]
        self.assertIsNone(bus.scheduled)
        self.assertEqual(bus.arrives, at('19:23:50'))

    def test_a_lone_bus_that_fits_one_run_keeps_it(self):
        self.assertEqual(self.get_buses([LATE])[0].scheduled, at('12:50:00'))

    def test_a_silent_bus_is_ignored(self):
        self.assertEqual(self.get_buses([('X001', *SECOND[1:3], '12:30:00')], page=None), [])

    def test_buses_the_other_way_are_ignored(self):
        """The recorded page also lists one for 練馬車庫前."""
        self.assertEqual(len(self.get_buses(positions=())), 2)

    def test_a_page_without_the_table_is_a_failure_not_an_empty_road(self):
        self.assertFalse(self.get_buses([('X001', *LATE[1:])], page=b'<html><p>maintenance</p></html>')[0].imminent)

    def test_neither_source(self):
        with self.assertRaises(live.NoLiveData):
            self.get_buses(positions=None, page=None)


def gtfs(trips=120, minute=0):
    """A small GTFS file: `trips` buses over three stops, and another route."""
    stops = ['0028-01', '0103-02', '1235-01', '0490-01']
    calls = [f'T{n},{n // 60 + 6:02}:{n % 60:02}:00,x,{stop},{order}'
             for n in range(minute, minute + trips) for order, stop in enumerate(stops, 1)]
    file = io.BytesIO()
    with zipfile.ZipFile(file, 'w') as archive:
        archive.writestr('stops.txt', '\ufeffstop_id,stop_name\n0028-01,曙橋\n0103-02,市ヶ谷富久町\n'
                                      '1235-01,花園町\n0490-01,新宿一丁目北\n0999-01,他\n')
        archive.writestr('trips.txt', 'route_id,trip_id\n099,OTHER\n122,ODD\n' + ''.join(
            f'122,T{n}\n' for n in range(minute, minute + trips)))
        archive.writestr('stop_times.txt', '\n'.join([
            'trip_id,arrival_time,departure_time,stop_id,stop_sequence', 'OTHER,07:00:00,x,1235-01,1',
            'ODD,07:00:00,x,0999-01,1', 'ODD,07:05:00,x,1235-01,2', *calls]) + '\n')
    file.seek(0)
    return file


class ScheduleTest(TestCase):
    def test_reading_the_gtfs_file(self):
        data = schedule.read_gtfs(gtfs())
        self.assertEqual(data['stops'], [['1235-01', '花園町'], ['0103-02', '市ヶ谷富久町'], ['0028-01', '曙橋']])
        self.assertEqual(data['trips']['T61'], [7 * 60 + 1] * 3)
        self.assertEqual(len(data['trips']), 120)
        self.assertNotIn('ODD', data['trips'], 'a trip by another way')

    def test_a_file_that_makes_no_sense_is_refused(self):
        with self.assertRaises(ValueError):
            schedule.read_gtfs(gtfs(trips=5))

    def test_the_starting_copy(self):
        data = schedule.current()
        self.assertEqual([name for _, name in data['stops'][:3]], ['花園町', '市ヶ谷富久町', '曙橋'])
        self.assertEqual(data['trips'][LATE[1]][0], 12 * 60 + 50)

    def poll(self, moment, file=None):
        """One poll of the page, with the background thread run in place."""
        def run(target, daemon):
            return Mock(start=target)
        response = MagicMock()
        response.__enter__.return_value = response
        response.iter_content.return_value = [(file or gtfs()).getvalue()]
        response.raise_for_status.side_effect = OSError('down') if file is False else None
        with freeze_time(dt.datetime.fromisoformat(f'{moment}+09:00')), \
                patch('bustime.schedule.threading.Thread', side_effect=run), \
                patch('bustime.schedule.connection'), \
                patch('bustime.schedule.requests.get', return_value=response) as get:
            schedule.refresh_if_due()
        return get.called

    def test_fetched_once_a_day(self):
        self.assertTrue(self.poll('2026-12-26 08:00:00'))
        self.assertIn('T5', schedule.current()['trips'])
        self.assertFalse(self.poll('2026-12-26 23:00:00'))
        self.assertFalse(self.poll('2026-12-27 02:00:00'), 'before the new file is out')
        self.assertTrue(self.poll('2026-12-27 04:01:00', gtfs(minute=200)))
        self.assertNotIn('T5', schedule.current()['trips'])

    def test_a_failure_keeps_the_old_copy_and_waits_an_hour(self):
        self.poll('2026-12-26 08:00:00')
        self.assertTrue(self.poll('2026-12-27 08:00:00', False))
        self.assertIn('T5', schedule.current()['trips'])
        self.assertFalse(self.poll('2026-12-27 08:30:00'))
        self.assertTrue(self.poll('2026-12-27 09:01:00'))


class BusTimeMainViewTest(TestCase):
    """The page itself. Public — no login — which is asserted in
    kukan.tests_access_control."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = Client()
        self.page = load_page('timetable_shinjuku.html')

    def get_page(self, jst_wall_clock='2026-07-28 10:00:00', **params):
        """As GetBusTimeTest.get_times: the time is a Tokyo wall clock."""
        frozen = dt.datetime.fromisoformat(f'{jst_wall_clock}+09:00')
        with freeze_time(frozen), \
                patch('bustime.views.urllib.request.urlopen') as urlopen:
            urlopen.return_value.read.return_value = self.page
            return self.client.get(reverse('bustime:bustime_main'), params)

    def test_renders_without_login(self):
        response = self.get_page()
        self.assertEqual(response.status_code, 200)

    def test_defaults_to_shinjuku(self):
        context = self.get_page().context
        self.assertEqual(context['busStopMain']['name'], '新宿駅西口')
        self.assertEqual(context['busStopOther']['name'], '花園町')

    def test_station_parameter_swaps_the_two_stops(self):
        context = self.get_page(station='花園町').context
        self.assertEqual(context['busStopMain']['name'], '花園町')
        self.assertEqual(context['busStopOther']['name'], '新宿駅西口')

    def test_colour_classes_follow_the_selected_stop(self):
        """Shinjuku is info/success; the reverse direction swaps them."""
        context = self.get_page().context
        self.assertEqual(context['busStopMain']['class'], 'is-info')
        self.assertEqual(context['busStopOther']['class'], 'is-success')

        context = self.get_page(station='花園町').context
        self.assertEqual(context['busStopMain']['class'], 'is-success')
        self.assertEqual(context['busStopOther']['class'], 'is-info')

    def test_each_direction_requests_its_own_timetable_url(self):
        for station, expected in [('新宿駅西口', 'slst=702'),
                                  ('花園町', 'slst=1235')]:
            frozen = dt.datetime.fromisoformat('2026-07-28 10:00:00+09:00')
            with self.subTest(station=station), freeze_time(frozen), \
                        patch('bustime.views.urllib.request.urlopen') as m:
                m.return_value.read.return_value = self.page
                self.client.get(reverse('bustime:bustime_main'),
                                {'station': station})
                self.assertIn(expected, m.call_args[0][0])

    def test_hot_day_is_true_in_summer(self):
        """Drives a hot-weather warning; the window is July to September."""
        self.assertIs(self.get_page('2026-07-28 10:00:00').context['hot_day'],
                      True)

    def test_hot_day_is_false_in_winter(self):
        self.assertIs(self.get_page('2026-01-15 10:00:00').context['hot_day'],
                      False)

    def test_hot_day_boundaries(self):
        """`6 < month < 10`: June is out, July in, September in, October out."""
        for date, expected in [('2026-06-30', False), ('2026-07-01', True),
                               ('2026-09-30', True), ('2026-10-01', False)]:
            with self.subTest(date=date):
                context = self.get_page(f'{date} 10:00:00').context
                self.assertIs(context['hot_day'], expected)

    def test_departures_reach_the_template_as_epoch_milliseconds(self):
        response = self.get_page()
        self.assertTrue(response.context['list_times'])
        self.assertEqual(
            response.context['departure_times_ms'],
            [int(t.timestamp() * 1000) for t in response.context['list_times']])
        self.assertContains(response, 'id="bus-times"')

    def test_only_hanazono_polls_the_realtime_feed(self):
        """The Vue page expressed this by never starting the poller on the
        other stop; here the polling element is simply not rendered."""
        self.assertFalse(self.get_page().context['has_realtime'])
        self.assertNotContains(self.get_page(), 'every 10s')

        hanazono = self.get_page(station='花園町')
        self.assertTrue(hanazono.context['has_realtime'])
        self.assertContains(hanazono, 'every 10s')
        self.assertContains(hanazono, '/bustime/get_time_to_next_hana/')

    def test_no_vue_remains(self):
        content = self.get_page().content.decode()
        self.assertNotIn('v-for', content)
        self.assertNotIn('v-bind', content)
        self.assertNotIn('[[', content)
        self.assertNotIn('node_modules', content)


class RealtimeFragmentTest(TestCase):
    """`get_time_to_next_hana` renders HTML for htmx to swap in."""

    FIRST = live.Bus(1, at('12:55:00'), at('12:50:00'), at('12:53:11'), '市ヶ谷富久町')
    SECOND = live.Bus(3, at('13:01:42'), at('13:00:00'), at('12:53:28'), '市谷仲之町交差点')

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        refresh = patch('bustime.schedule.refresh_if_due')
        self.refresh = refresh.start()
        self.addCleanup(refresh.stop)

    def get_fragment(self, *buses, **kwargs):
        with patch('bustime.live.get_buses', return_value=list(buses), **kwargs) as self.get_buses:
            response = self.client.get(reverse('bustime:get_time_to_next_hana'))
        self.assertEqual(response.status_code, 200)
        return response

    def test_two_buses(self):
        response = self.get_fragment(self.FIRST, self.SECOND, self.SECOND)
        self.assertContains(response, '頃', count=1)
        self.assertContains(response, '定刻 12:50')
        self.assertNotContains(response, '13:00')
        self.assertContains(response, '5分遅れ')
        self.assertContains(response, 'mdi-bus', count=2)
        # Plain digits: the number is read by JavaScript.
        self.assertContains(response, f"countdown({int(at('12:55:00').timestamp() * 1000)})")

    def test_only_the_next_bus_has_details(self):
        response = self.get_fragment(self.FIRST, self.SECOND)
        self.assertContains(response, '市ヶ谷富久町')
        self.assertNotContains(response, '市谷仲之町交差点')

    def test_the_last_stop_before_ours_stands_out(self):
        response = self.get_fragment(self.FIRST)
        self.assertContains(response, 'is-near')
        self.assertContains(response, '0停前')
        cache.clear()
        response = self.get_fragment(self.SECOND)
        self.assertNotContains(response, 'is-near')
        self.assertContains(response, '2停前')

    def test_a_second_bus_beyond_the_bar_has_no_icon(self):
        far = live.Bus(11, at('13:11:21'), at('13:10:00'), at('12:52:21'))
        self.assertContains(self.get_fragment(self.FIRST, far), 'mdi-bus', count=1)
        cache.clear()
        self.assertContains(self.get_fragment(far), 'left: 0%')

    def test_early_and_on_time(self):
        early = live.Bus(1, at('12:58:00'), at('13:00:00'))
        self.assertContains(self.get_fragment(early), '2分早い')
        cache.clear()
        on_time = self.get_fragment(live.Bus(1, at('13:00:10'), at('13:00:00')))
        self.assertNotContains(on_time, '分遅れ')
        self.assertNotContains(on_time, '分早い')

    def test_a_bus_without_a_schedule(self):
        self.assertNotContains(self.get_fragment(live.Bus(1, at('12:55:00'))), '定刻')

    def test_no_bus_shows_the_no_info_message(self):
        self.assertContains(self.get_fragment(), '該当なし')

    def test_an_outage_says_so_rather_than_a_500(self):
        self.assertContains(self.get_fragment(side_effect=live.NoLiveData), 'リアルタイム情報を取得できません')

    def test_polls_share_one_lookup(self):
        self.get_fragment(self.FIRST)
        self.get_fragment(self.SECOND)
        self.get_buses.assert_not_called()
        self.refresh.assert_called_once()

    def test_the_fragment_is_not_a_whole_page(self):
        self.assertNotContains(self.get_fragment(self.FIRST), '<html')


class TimetablePageTest(TestCase):
    """The page is public, and tobus.jp may be slow or down."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def get_page(self, station='新宿駅西口', **urlopen):
        with patch('bustime.views.urllib.request.urlopen', **urlopen) as self.urlopen:
            return self.client.get(reverse('bustime:bustime_main'), {'station': station})

    def test_tobus_down_is_said_and_remembered(self):
        with self.assertLogs('bustime.views', 'WARNING') as logs:
            self.assertContains(self.get_page(side_effect=TimeoutError), '時刻表を取得できません')
        self.assertEqual(logs.records[0].levelname, 'WARNING')
        self.assertContains(self.get_page(side_effect=TimeoutError), '時刻表を取得できません')
        self.urlopen.assert_not_called()

    def test_a_maintenance_page_is_not_a_crash(self):
        with self.assertLogs('bustime.views', 'WARNING'):
            response = self.get_page(return_value=io.BytesIO('<p>メンテナンス中</p>'.encode()))
        self.assertContains(response, '時刻表を取得できません')

    def test_visitors_share_one_request_with_a_time_limit(self):
        content = load_page('timetable_shinjuku.html')
        response = self.get_page(return_value=io.BytesIO(content))
        self.assertNotContains(response, '時刻表を取得できません')
        self.assertIn('timeout', self.urlopen.call_args.kwargs)
        self.get_page()
        self.urlopen.assert_not_called()
        # The other stop has a page of its own.
        self.get_page('花園町', return_value=io.BytesIO(content))
        self.urlopen.assert_called_once()

    def test_any_other_station_is_the_default(self):
        self.assertContains(self.get_page('<b>どこか', side_effect=TimeoutError), '新宿駅西口')
        self.assertFalse(self.get_page('<b>どこか').context['has_realtime'])

    def test_missing_live_data_is_remembered(self):
        url = reverse('bustime:get_time_to_next_hana')
        with patch('bustime.live.get_buses', side_effect=live.NoLiveData) as get_buses, \
                patch('bustime.schedule.refresh_if_due'):
            self.client.get(url)
            self.assertTrue(self.client.get(url).context['down'])
        get_buses.assert_called_once()


class SharedLookupTest(TestCase):
    """However slow Toei is, one visitor waits for it and not the whole site."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_who_comes_during_a_lookup_gets_the_previous_answer(self):
        started, go_on = threading.Event(), threading.Event()

        def slow():
            started.set()
            go_on.wait(10)
            return 'new'

        self.assertEqual(shared_lookup('test', 9, lambda: 'old'), 'old')
        cache.delete('test')
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(shared_lookup, 'test', 9, slow)
            started.wait(10)
            self.assertEqual(shared_lookup('test', 9, self.fail), 'old')
            go_on.set()
            self.assertEqual(first.result(), 'new')
        self.assertEqual(shared_lookup('test', 9, self.fail), 'new')

    def test_a_failed_lookup_lets_the_next_one_try(self):
        with self.assertRaises(ZeroDivisionError):
            shared_lookup('test', 9, lambda: 1 / 0)
        self.assertEqual(shared_lookup('test', 9, lambda: 'new'), 'new')

    def test_the_two_sources_are_read_at_the_same_time(self):
        both = threading.Barrier(2, timeout=10)

        def fetch(_url):
            both.wait()
            raise OSError('down')

        with patch('bustime.live._fetch', fetch), self.assertLogs('bustime.live', 'WARNING'), \
                self.assertRaises(live.NoLiveData):
            live.get_buses()
        self.assertFalse(both.broken)
