import json
import logging

from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Max
from django.http import JsonResponse
from django.utils.crypto import constant_time_compare
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.views.decorators.vary import vary_on_headers
from django.views.generic import DetailView, ListView

from .models import Restaurant, Visit, normalise
from .sync import SyncError, replace_all

logger = logging.getLogger(__name__)


# Two answers under one address: without Vary, Back shows the bare rows that
# htmx fetched last.
@method_decorator(vary_on_headers('HX-Request'), name='dispatch')
class VisitList(LoginRequiredMixin, ListView):
    """Every visit, newest first, or those holding every word of `?q=`.

    One page: a row is a line, and there are about a hundred a year.
    """
    template_name = 'brunch/list.html'
    context_object_name = 'visits'

    def get_queryset(self):
        qry = Visit.objects.select_related('restaurant').order_by('-date', '-pk')
        # split() after normalise(), which turns a full-width space into ' '.
        for word in normalise(self.request.GET.get('q', '')).split():
            qry = qry.filter(search_text__contains=word)
        return qry

    def get_template_names(self):
        # htmx asks for the whole page when it restores one from the history.
        if self.request.htmx and not self.request.htmx.history_restore_request:
            return ['brunch/_visits.html']
        return [self.template_name]

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            q=self.request.GET.get('q', '').strip(),
            synced_at=Restaurant.objects.aggregate(at=Max('synced_at'))['at'], **kwargs)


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
