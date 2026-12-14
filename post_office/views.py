"""
Post Office's doors into Pavilion (Post Office's INTEGRATION.md §0):

- GET /.well-known/post-office: where to approve and where to send the key, public.
- /post-office/authorize: the consent page an admin who can edit the Email page approves in their browser.
- POST /post-office/v1/token: Post Office's server trades the one-time code, handing over the building key. No
  cookies or CSRF token; answers JSON (users/setup.py and pavilion/throttle.py leave these paths alone, the code is
  the proof).
"""
import json
import logging
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.http import HttpResponseRedirect, JsonResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import connections

logger = logging.getLogger(__name__)


def error(status, code, message):
    return JsonResponse({"error": {"code": code, "message": message}}, status=status)


@require_GET
def discovery(request):
    response = JsonResponse({"name": connections.instance_name(), "kind": connections.KIND,
                             "authorize_url": reverse("post_office_authorize"), "token_url": reverse("post_office_token")})
    response["Cache-Control"] = "no-store"
    return response


def _with_query(url, **params) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in params] + list(params.items())
    return urlunsplit(parts._replace(query=urlencode(query), fragment=""))


def authorize(request):
    """The consent page. Signed-out people sign in first and come back; it takes Email edit (users/access.py).
    Approve sends the browser back to Post Office with a one-time code, Cancel with access_denied."""
    from admin_portal.views import page
    from pos_server.devices import no_access, staff_required
    from users.access import can, can_page
    user = request.user
    if not (user.is_authenticated and user.is_staff):
        return staff_required(lambda r: None)(request)  # off to sign in, then back here
    if not can(user, "app.admin") or not can_page(user, "email", "edit"):
        return no_access(request, "app.admin")
    source = request.POST if request.method == "POST" else request.GET
    callback = connections.http_url(source.get("callback"))
    state, name = source.get("state", "")[:500], source.get("name", "").strip()[:120]
    if not callback:
        response = page(request, "post_office/authorize.html", "email", {"bad": True})
        response.status_code = 400
        return response
    if request.method == "POST":
        if request.POST.get("op") == "approve":
            code = connections.new_code(user, name, callback)
            return HttpResponseRedirect(_with_query(callback, code=code, state=state))
        return HttpResponseRedirect(_with_query(callback, error="access_denied", state=state))
    current = connections.connection()
    return page(request, "post_office/authorize.html", "email", {
        "callback": callback, "state": state, "name": name, "host": urlsplit(callback).netloc,
        "instance": connections.instance_name(), "replaces": current if current and current.host != urlsplit(callback).netloc else None})


@csrf_exempt
@require_POST
def token(request):
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return error(400, "invalid_request", "The request must be a JSON object.")
    api_url = connections.http_url(body.get("api_url"), 300)
    if not api_url or not str(body.get("api_key") or "").strip():
        return error(400, "invalid_request", "Send code, api_key and api_url.")
    try:
        connection = connections.redeem(body.get("code"), str(body["api_key"]).strip(), api_url,
                                        name=body.get("name"), base_url=body.get("post_office", ""))
    except connections.InvalidCode:
        return error(400, "invalid_code", "This code is wrong, was already used or has expired. Connect again from Post Office.")
    logger.info("Connected to Post Office at %s", connection.host)
    return JsonResponse({"name": connections.instance_name(), "kind": connections.KIND})
