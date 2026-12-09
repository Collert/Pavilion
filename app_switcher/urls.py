from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="app_switcher_index"),
    path("downloads", views.downloads, name="app_downloads"),
]