"""
The Post Office this Pavilion is connected to (Post Office's INTEGRATION.md §0).

- PostOfficeConnection: at most one. Post Office's address, its API address and the building key it gave Pavilion,
  encrypted (payments/secrets.py) because Pavilion sends it on every call. A new connection replaces the old one.
- ConnectCode: the one-time code the consent page hands back to Post Office, traded once for the key (10 minutes).
- PushChoice: what a person ticked for one of Pavilion's push channels on Post Office's preferences page (push.py):
  off holds those notifications back on every device, the ones Pavilion sends itself too.
"""
import hashlib
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.db import models
from django.utils import timezone

CODE_MINUTES = 10


def hash_token(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


class PostOfficeConnection(models.Model):
    name = models.CharField(max_length=120, help_text="The organization's name in that Post Office")
    base_url = models.CharField(max_length=300, help_text="Post Office's address")
    api_url = models.CharField(max_length=300, help_text="Where Pavilion calls its API (…/api/v1/)")
    api_key = models.TextField(help_text="The building key, encrypted (payments/secrets.py)")
    push_secret = models.TextField(blank=True, help_text="The secret Post Office signs push deliveries with, encrypted")
    connected_at = models.DateTimeField(default=timezone.now)
    connected_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    def __str__(self):
        return f"{self.name} ({self.host})"

    @property
    def host(self) -> str:
        return urlsplit(self.api_url).netloc


class ConnectCode(models.Model):
    code_hash = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=120, blank=True, help_text="The organization's name Post Office sent")
    host = models.CharField(max_length=255, help_text="The host of the callback the admin approved")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    def save(self, *args, **kwargs):
        if not self.expires_at:
            self.expires_at = (self.created_at or timezone.now()) + timedelta(minutes=CODE_MINUTES)
        super().save(*args, **kwargs)


class PushChoice(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="post_office_push")
    audience = models.CharField(max_length=20, help_text="Pavilion's push channel: news, or updates (orders and events)")
    on = models.BooleanField(default=True, help_text="Their push box for it on Post Office's preferences page")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("user", "audience")]

    def __str__(self):
        return f"{self.user} · {self.audience}: {'on' if self.on else 'off'}"
