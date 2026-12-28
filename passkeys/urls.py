from django.urls import path

from . import views

app_name = 'passkeys'
urlpatterns = [
    path('', views.passkey_list, name='list'),
    path('add/begin/', views.begin_add, name='begin_add'),
    path('add/finish/', views.finish_add, name='finish_add'),
    path('<int:pk>/remove/', views.remove, name='remove'),
    path('login/begin/', views.begin_login, name='begin_login'),
    path('login/finish/', views.finish_login, name='finish_login'),
]
