from http import HTTPStatus

from django.http import HttpResponse
from django.test import RequestFactory, TestCase, modify_settings, override_settings
from multidb.pinning import this_thread_is_pinned

from accounts.models import User

from .middleware import ad_sandbox_middleware


class MiddlewareTest(TestCase):
    @override_settings(ALLOWED_HOSTS=["bustimes.org"])
    def test_health_check(self):
        response = self.client.get("/")
        # host header check is not allowed
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

        response = self.client.get("/up")
        # host header check is bypassed
        self.assertContains(response, "up!")

    def test_404_fallback(self):
        response = self.client.get("/static/css/style.p00p4nt5.css")
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)
        self.assertEqual(
            response.headers["cache-control"],
            "max-age=0, no-cache, no-store, must-revalidate, private",
        )

    def test_404_no_fallback(self):
        response = self.client.get("/static/css/poo.p00p4nt5.css")
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)
        self.assertEqual(
            response.headers["cache-control"],
            "max-age=0, no-cache, no-store, must-revalidate, private",
        )

    def test_ad_sandbox(self):
        user = User.objects.create(username="josh")

        # not logged in, or not a superuser
        for _ in range(2):
            csp = self.client.get("/map").headers["Content-Security-Policy"]
            self.assertIn("object-src 'self'", csp)
            self.assertNotIn("sandbox", csp)
            self.client.force_login(user)

        user.is_superuser = True
        user.save(update_fields=["is_superuser"])

        for path in ("/", "/map"):
            with self.subTest(path=path):
                csp = self.client.get(path).headers["Content-Security-Policy"]
                self.assertIn("object-src 'self'", csp)
                self.assertIn("; sandbox allow-forms ", csp)
                self.assertIn(" allow-scripts ", csp)
                self.assertNotIn("allow-downloads", csp)

        # pages without ads, and things that aren't pages
        for path in ("/contact", "/accounts/register/", "/admin/login/", "/robots.txt"):
            with self.subTest(path=path):
                csp = self.client.get(path).headers["Content-Security-Policy"]
                self.assertIn("object-src 'self'", csp)
                self.assertNotIn("sandbox", csp)

    def test_ad_sandbox_cdn_cache(self):
        request = RequestFactory().get("/trips/1")
        request.user = User(is_superuser=True)

        response = ad_sandbox_middleware(lambda _: HttpResponse())(request)
        self.assertIn("sandbox", response._csp_config)

        response = ad_sandbox_middleware(
            lambda _: HttpResponse(headers={"CDN-Cache-Control": "public"})
        )(request)
        self.assertFalse(hasattr(response, "_csp_config"))

    @modify_settings(
        MIDDLEWARE={
            "append": "busstops.middleware.pin_db_middleware",
        }
    )
    def test_pin_db(self):
        self.assertFalse(this_thread_is_pinned())

        self.client.get("/admin/login/")
        self.assertTrue(this_thread_is_pinned())

        self.client.get("/")
        self.assertFalse(this_thread_is_pinned())
