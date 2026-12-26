import datetime as dt
import logging
import re
import urllib.request
from zoneinfo import ZoneInfo

from django.contrib.auth.decorators import login_not_required
from django.core.cache import cache
from django.shortcuts import render
from django.utils.decorators import method_decorator
from django.views.generic import TemplateView
from lxml import html

from . import live, schedule

# Every time in this module is a Tokyo wall-clock time: the timetable, the
# realtime feed and the "is it hot" window are all published in JST. The host's
# own clock is never the right reference — see the comments at each use.
JST = ZoneInfo('Asia/Tokyo')

CACHE_KEY = 'bustime:buses'
CACHE_SECONDS = 9
TIMETABLE_SECONDS = 60
TIMEOUT = 5  # seconds
BAR_STOPS = 8

logger = logging.getLogger(__name__)


def epoch_ms(moment):
    return int(moment.timestamp() * 1000)


def parse_page(content):
    # The encoding is given because the pages start with blank lines, and lxml
    # then misses the XML declaration that names it.
    return html.fromstring(content, parser=html.HTMLParser(encoding='utf-8'))


def row_texts(row):
    return [cell.text_content().strip() for cell in row.xpath('./td | ./th')]


def get_bus_time(url, station, line, direction):
    content = urllib.request.urlopen(url, timeout=TIMEOUT).read()
    page = content.decode()
    today_type = re.search('([^>]+)ダイヤ</a>で運行しております。',
                           page)[1]

    list_times = []

    for table in parse_page(content).iter('table'):
        header, *rows = [row_texts(row) for row in table.iter('tr')] or [[]]
        if header == ['時', f'【{station}】 {line} {direction}行（{today_type}）']:

            # now(tz), not now().replace(tzinfo=tz): the latter takes the
            # system-local wall clock and merely relabels it as JST. On a
            # UTC-clocked host that is nine hours early, so the page lists
            # buses that departed hours ago. Production happens to run on a
            # JST clock, which is why this was invisible there.
            now = dt.datetime.now(JST)

            for hour, *cells in filter(None, rows):
                for cell in cells:
                    # Some minutes carry a mark, and the rows are padded.
                    minute = re.sub('[^0-9]', '', cell)
                    if not minute:
                        continue
                    # The timetable is a JST wall clock, so the date it is
                    # combined with must be today *in Tokyo*, not the host's
                    # local date.
                    bus_time = dt.datetime.combine(
                        now.date(), dt.time(int(hour), int(minute)), tzinfo=JST)
                    if bus_time > now:
                        list_times.append(bus_time)
    return list_times


def get_timetable(*args):
    """get_bus_time(), or None while tobus.jp cannot be read.

    Anyone can open the page, and there are four threads for the whole site. So
    a failure is remembered as well: visitors must not each wait for a timeout.
    """
    key = f'bustime:timetable:{args[1]}'
    cached = cache.get(key)
    if cached is None:
        try:
            cached = {'times': get_bus_time(*args)}
        except Exception as e:
            logger.warning(f'tobus.jp timetable unavailable: {e}')
            cached = {'times': None}
        cache.set(key, cached, TIMETABLE_SECONDS)
    return cached['times']


# bustime is a personal bus timetable with no user data, and is deliberately
# reachable without logging in. LoginRequiredMiddleware denies by default, so
# that has to be stated rather than assumed.
@login_not_required
def get_time_to_next_hana(request):
    """The realtime panel, as an HTML fragment htmx polls every 10 seconds.

    A failure renders as a panel too. htmx leaves the previous fragment on
    screen after a 500, which here would be a countdown to a bus long gone.

    The short cache is for the sources: however many tabs are open, each is
    read at most once per poll interval.
    """
    cached = cache.get(CACHE_KEY)
    if cached is None:
        try:
            cached = live.get_buses(), False
        except live.NoLiveData:
            cached = [], True
        cache.set(CACHE_KEY, cached, CACHE_SECONDS)
        schedule.refresh_if_due()
    buses, down = cached
    bus = buses[0] if buses else None
    return render(request, 'bustime/_realtime.html', {
        'down': down,
        'bus': bus,
        'arrives_ms': bus and epoch_ms(bus.arrives),
        'passed_ms': bus and bus.passed_at and epoch_ms(bus.passed_at),
        'bar_stops': [index / (BAR_STOPS - 1) * 100 for index in range(BAR_STOPS)],
        # Each in the middle of the gap it is in. The first is held at the left
        # end while it is still further away than the bar; the second waits.
        'bar_buses': [max(0, (BAR_STOPS - 0.5 - shown.stops_away) / (BAR_STOPS - 1) * 100)
                      for shown in buses[:2] if shown is bus or shown.stops_away < BAR_STOPS],
    })


@method_decorator(login_not_required, name='dispatch')
class BusTimeMain(TemplateView):
    template_name = "bustime/bustime_main.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from_shinjuku = self.request.GET.get('station') != '花園町'
        stationMain = '新宿駅西口' if from_shinjuku else '花園町'
        stationOther = '花園町' if from_shinjuku else '新宿駅西口'

        if from_shinjuku:
            url = 'https://tobus.jp/blsys/navi?LCD=&VCD=cresultttbl&ECD=show' \
                  '&slst=702&pl=8&RTMCD=122&lrid=2&tgo=1'
            class_main = 'is-info'
            class_other = 'is-success'
        else:
            url = 'https://tobus.jp/blsys/navi?LCD=&VCD=cresultttbl&ECD=show' \
                  '&slst=1235&pl=1&RTMCD=122&lrid=1&tgo=1'
            class_main = 'is-success'
            class_other = 'is-info'

        line = '白６１'
        direction = '練馬駅・練馬車庫前' if from_shinjuku else '新宿駅西口'
        times = get_timetable(url, stationMain, line, direction)
        context['timetable_down'] = times is None
        context['list_times'] = times or []
        # Epoch milliseconds for the Alpine countdown, which needs to compare
        # departures against the *browser's* clock -- a JST-formatted string
        # would be a wall-clock time in an unstated zone.
        context['departure_times_ms'] = [
            epoch_ms(t) for t in context['list_times']]
        context['busStopMain'] = {'name': stationMain,
                                  'class': class_main}
        context['busStopOther'] = {'name': stationOther,
                                   'class': class_other}
        # Only 花園町 has a realtime feed; the Vue page expressed this by
        # simply never starting the poller on the other stop.
        context['has_realtime'] = stationMain == '花園町'
        # Tokyo's month, not the host's: on a UTC clock the last nine hours of
        # 30 September are still September locally but already October in JST.
        context['hot_day'] = 6 < dt.datetime.now(JST).month < 10
        return context

