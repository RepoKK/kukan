import json
import logging

from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Count, Max
from django.http import JsonResponse
from django.utils.crypto import constant_time_compare
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.views.generic import DetailView

from kukan.filters import FFilter, FGenericCheckbox, FGenericDateRange
from kukan.listview import FilteredListView
from kukan.views import TableData

from .models import Restaurant, Visit, normalise
from .sync import SyncError, replace_all

logger = logging.getLogger(__name__)


class FSearch(FFilter):
    """Every word must appear somewhere in the row, in any column."""

    def __init__(self):
        super().__init__('検索', 'string')

    def add_to_query(self, flt, qry):
        # split() after normalise(), which turns a full-width space into ' '.
        for word in normalise(flt).split():
            qry = qry.filter(search_text__contains=word)
        return qry


class BrunchListView(FilteredListView):
    """A filtered list whose 検索 is a box on the page instead of a chip.

    The box belongs to the filter form through its `form` attribute, so the
    chips and the search always apply together.
    """
    template_name = 'brunch/list.html'
    paginate_by = 50
    search = FSearch()
    long_text_fields = ()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        label = self.search.label
        context['filters'] = [item for item in context['filters'] if item[0].label != label]
        for key in ('active_filter_labels', 'all_filter_labels'):
            context[key] = [item for item in context[key] if item != label]
        context['long_text_columns'] = [
            number for number, column in enumerate(context['columns'], 1)
            if column['field'] in self.long_text_fields]
        context['search_label'] = label
        context['search_value'] = self.request.GET.get(label, '')
        context['synced_at'] = Restaurant.objects.aggregate(at=Max('synced_at'))['at']
        return context


class VisitList(BrunchListView):
    model = Visit
    default_sort = '-date'
    long_text_fields = ('comment',)
    list_title = 'ブランチ・外食'
    filters = [
        BrunchListView.search,
        FGenericCheckbox('場所', 'restaurant__place', Visit, is_two_column=True),
        FGenericCheckbox('ジャンル', 'restaurant__genre', Visit),
        FGenericCheckbox('種類', 'kind', Visit),
        FGenericDateRange('日付', 'date'),
    ]
    table_data = TableData(Visit, [
        {'name': 'date', 'format': TableData.FieldProps.format_date},
        {'name': 'restaurant__name', 'label': '店名',
         'link': lambda visit: visit.restaurant.get_absolute_url().rstrip('/')},
        {'name': 'restaurant__place', 'label': '場所'},
        {'name': 'restaurant__store', 'label': '店舗'},
        'kind', 'comment',
    ])

    def get_queryset(self):
        # -pk: two visits on one day stay in a fixed order across pages.
        return super().get_queryset().select_related('restaurant').order_by(self.sort_by, '-pk')


class RestaurantList(BrunchListView):
    model = Restaurant
    default_sort = 'place'
    long_text_fields = ('opening_hours', 'notes')
    list_title = 'ブランチ・外食'
    filters = [
        BrunchListView.search,
        FGenericCheckbox('場所', 'place', Restaurant, is_two_column=True),
        FGenericCheckbox('ジャンル', 'genre', Restaurant),
    ]
    table_data = TableData(Restaurant, [
        {'name': 'name', 'link': lambda obj: obj.get_absolute_url().rstrip('/')},
        'place', 'store', 'genre',
        {'name': 'visit_count', 'label': '回数', 'type': 'numeric'},
        {'name': 'last_visit', 'label': '最終',
         'format': lambda date: TableData.FieldProps.format_date(date) if date else ''},
        'opening_hours', 'notes',
    ])

    def get_queryset(self):
        # Annotated here rather than in the parent's query, because the parent
        # orders by the column being sorted on, and two of them are annotations.
        qry = Restaurant.objects.annotate(visit_count=Count('visit'), last_visit=Max('visit__date'))
        for flt in self.filters:
            qry = flt.filter(self.request, qry)
        return qry.order_by(self.sort_by, 'name', 'pk')


class RestaurantDetail(LoginRequiredMixin, DetailView):
    model = Restaurant
    template_name = 'brunch/restaurant_detail.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['visits'] = self.object.visit_set.order_by('-date', '-pk')
        return context


# Called by a script on the PC, which has a key and no session.
@login_not_required
@csrf_exempt
@require_POST
def sync(request):
    key = settings.BRUNCH_SYNC_KEY
    if not key or not constant_time_compare(request.headers.get('X-Api-Key', ''), key):
        # A warning: errors are mailed, and anyone can send a wrong key.
        logger.warning('brunch sync refused: wrong key')
        return JsonResponse({'error': 'wrong key'}, status=403)
    try:
        result = replace_all(json.loads(request.body))
    except ValueError as e:  # SyncError, bad JSON and bad UTF-8 alike
        reason = str(e) if isinstance(e, SyncError) else 'the body is not valid JSON'
        logger.warning('brunch sync refused: %s', reason)
        return JsonResponse({'error': reason}, status=400)
    logger.info('brunch sync: %s', result)
    return JsonResponse(result)
