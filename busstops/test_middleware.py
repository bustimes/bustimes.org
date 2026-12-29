from http import HTTPStatus

from django.test import TestCase, modify_settings, override_settings
from multidb.pinning import this_thread_is_pinned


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
        for path in ("/", "/map"):
            with self.subTest(path=path):
                csp = self.client.get(path).headers["Content-Security-Policy"]
                self.assertIn("object-src 'self'", csp)
                self.assertIn("; sandbox allow-forms ", csp)
                self.assertIn(" allow-scripts ", csp)
                self.assertNotIn("allow-downloads", csp)

        # pages without ads, and things that aren't pages
        for path in ("/contact", "/accounts/login/", "/admin/login/", "/robots.txt"):
            with self.subTest(path=path):
                csp = self.client.get(path).headers["Content-Security-Policy"]
                self.assertIn("object-src 'self'", csp)
                self.assertNotIn("sandbox", csp)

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
