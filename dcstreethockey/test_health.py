"""Tests for the health check page that Render and the post-deploy check use."""

import os
from unittest import mock

from django.db import OperationalError
from django.test import TestCase, override_settings
from django.urls import reverse


class HealthCheckTest(TestCase):
    def test_answers_ok_when_the_database_answers(self):
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        data = response.json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["database"], "ok")

    def test_answers_with_and_without_the_trailing_slash(self):
        # A redirect would count as healthy on Render, so neither form may
        # redirect.
        for path in ("/healthz", "/healthz/"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)

    def test_url_name_reverses_to_the_page(self):
        self.assertEqual(reverse("healthz"), "/healthz")

    def test_reports_the_commit_render_deployed(self):
        with mock.patch.dict(os.environ, {"RENDER_GIT_COMMIT": "abc123"}):
            data = self.client.get("/healthz").json()
        self.assertEqual(data["commit"], "abc123")

    def test_commit_is_blank_outside_render(self):
        env = {k: v for k, v in os.environ.items() if k != "RENDER_GIT_COMMIT"}
        with mock.patch.dict(os.environ, env, clear=True):
            data = self.client.get("/healthz").json()
        self.assertEqual(data["commit"], "")

    def test_answers_503_when_the_database_is_down(self):
        broken = mock.MagicMock()
        broken.cursor.side_effect = OperationalError("connection refused secret")
        with mock.patch("dcstreethockey.health.connection", broken):
            with self.assertLogs("dcstreethockey.health", level="ERROR") as logs:
                response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 503)
        data = response.json()
        self.assertEqual(data["status"], "error")
        self.assertEqual(data["database"], "unavailable")
        # The error text stays in the log, never on the public page.
        self.assertNotIn("secret", response.content.decode())
        self.assertIn("connection refused secret", "\n".join(logs.output))

    def test_answers_503_when_the_query_fails(self):
        cursor = mock.MagicMock()
        cursor.__enter__.return_value.execute.side_effect = OperationalError("x")
        broken = mock.MagicMock()
        broken.cursor.return_value = cursor
        with mock.patch("dcstreethockey.health.connection", broken):
            with self.assertLogs("dcstreethockey.health", level="ERROR"):
                response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 503)

    def test_is_never_cached(self):
        response = self.client.get("/healthz")
        self.assertIn("no-cache", response["Cache-Control"])
        self.assertIn("max-age=0", response["Cache-Control"])

    def test_head_is_allowed(self):
        self.assertEqual(self.client.head("/healthz").status_code, 200)

    def test_post_is_refused(self):
        self.assertEqual(self.client.post("/healthz").status_code, 405)

    @override_settings(SECURE_SSL_REDIRECT=True)
    def test_is_left_out_of_the_https_redirect(self):
        # Render calls the page over plain HTTP. Other pages still redirect.
        self.assertEqual(self.client.get("/").status_code, 301)
        for path in ("/healthz", "/healthz/"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)
