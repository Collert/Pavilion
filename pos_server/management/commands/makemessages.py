"""makemessages that also finds the JavaScript strings wrapped in our `t()` helper.

Many scripts define `const t = (text) => gettext(text);` and call `t("…")`; xgettext only knows `gettext`, so
those strings never reached djangojs.po. Run as usual: `manage.py makemessages -d djangojs -l uk`.

It also never looks inside a virtualenv or node_modules (Django's own templates there stopped xgettext) or the
vendored scripts in static/vendor (whose minified code calls a `t()` of its own).
"""
from django.core.management.commands import makemessages


SKIP = ["venv", "node_modules", "static/vendor"]


class Command(makemessages.Command):
    def handle(self, *args, **options):
        options["ignore_patterns"] = list(options.get("ignore_patterns") or []) + SKIP
        if options.get("domain") == "djangojs":
            self.xgettext_options = self.xgettext_options + ["--keyword=t"]
        return super().handle(*args, **options)
