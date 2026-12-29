import re
from http import HTTPStatus

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.http import HttpResponse
from django.utils.cache import add_never_cache_headers
from whitenoise.middleware import WhiteNoiseMiddleware

from buses.context_processors import can_have_ads


class HealthCheckMiddleware:
    # middleware, not a view, to bypass ALLOWED_HOSTS check

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path == "/up":
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            cache.get("up")
            return HttpResponse("up!")

        response = self.get_response(request)
        response.headers.setdefault("Permissions-Policy", settings.PERMISSIONS_POLICY)
        if settings.REPORTING_ENDPOINTS:
            response.headers.setdefault(
                "Reporting-Endpoints", settings.REPORTING_ENDPOINTS
            )
        return response


class WhiteNoiseWithFallbackMiddleware(WhiteNoiseMiddleware):
    def immutable_file_test(self, path, url):
        # ensure that cache-control headers are added
        # for files with hashes added by parcel e.g. "dist/js/BigMap.19ec75b5.js"
        if re.match(r"^.+\.[0-9a-f]{8,12}\..+$", url):
            return True
        return super().immutable_file_test(path, url)

    # https://github.com/evansd/whitenoise/issues/245
    def __call__(self, request):
        response = super().__call__(request)
        if response.status_code == HTTPStatus.NOT_FOUND and request.path.startswith(
            self.static_prefix
        ):
            add_never_cache_headers(response)
        return response


def ad_sandbox_middleware(get_response):
    """Add a CSP sandbox to pages which may have ads,
    to stop third-party iframes from triggering downloads.

    Only for superusers, for now, while we see whether it breaks anything

    Must come after ContentSecurityPolicyMiddleware in settings.MIDDLEWARE
    """

    csp = {**settings.SECURE_CSP, "sandbox": settings.AD_SANDBOX}

    def middleware(request):
        response = get_response(request)
        if (
            response.headers.get("Content-Type", "").startswith("text/html")
            and not request.path.startswith(("/admin/", "/api/"))
            and can_have_ads(request.path)
            and not hasattr(response, "_csp_config")
            # (there's no request.user if an earlier middleware returned a response)
            and hasattr(request, "user")
            and request.user.is_superuser
            # don't let the CDN serve a superuser's sandboxed page to everyone
            and "CDN-Cache-Control" not in response.headers
        ):
            response._csp_config = csp
        return response

    return middleware


def pin_db_middleware(get_response):
    from multidb.pinning import pin_this_thread, unpin_this_thread

    def middleware(request):
        if (
            request.method == "POST"
            or request.path.startswith("/admin/")
            or request.path.startswith("/accounts/")
            or "/edit" in request.path
        ):
            pin_this_thread()
        else:
            unpin_this_thread()
        return get_response(request)

    return middleware
