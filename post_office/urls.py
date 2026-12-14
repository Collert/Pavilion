"""Post Office's fixed addresses (its INTEGRATION.md §0), included at the site root."""
from django.urls import path

from . import views

urlpatterns = [
    path(".well-known/post-office", views.discovery, name="post_office_discovery"),
    path("post-office/authorize", views.authorize, name="post_office_authorize"),
    path("post-office/v1/token", views.token, name="post_office_token"),
]
