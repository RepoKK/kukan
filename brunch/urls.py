from django.urls import path

from . import views

app_name = 'brunch'
urlpatterns = [
    path('', views.VisitList.as_view(), name='visit_list'),
    path('restaurants/', views.RestaurantList.as_view(), name='restaurant_list'),
    path('restaurant/<int:pk>/', views.RestaurantDetail.as_view(), name='restaurant_detail'),
    path('sync/', views.sync, name='sync'),
]
