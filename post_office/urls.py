"""Post Office's fixed addresses (its INTEGRATION.md §0), included at the site root."""
from django.urls import path

from . import push, views

urlpatterns = [
    path(".well-known/post-office", views.discovery, name="post_office_discovery"),
    path("post-office/authorize", views.authorize, name="post_office_authorize"),
    path("post-office/v1/token", views.token, name="post_office_token"),
    path("post-office/v1/push", push.receive, name="post_office_push"),
]
