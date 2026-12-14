from django.apps import AppConfig


class PostOfficeConfig(AppConfig):
    """Pavilion's side of Post Office, Hamlet's messaging app: it connects to Pavilion from its own Settings, an admin
    approves here, and Post Office hands Pavilion a building key (Post Office's INTEGRATION.md §0)."""
    name = "post_office"
    default_auto_field = "django.db.models.BigAutoField"
