import os
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from runtime_metadata import install_runtime_metadata
from sylvie_telemetry import install_sylvie_telemetry


VALID_SHA = "0123456789abcdef0123456789abcdef01234567"
ENVIRONMENT = "staging"
BUILD_TIMESTAMP = "2026-12-25T15:35:13.143Z"


class RuntimeMetadataTests(unittest.TestCase):
    def valid_environ(self):
        return {
            "LOKIAI_BUILD_SHA": VALID_SHA,
            "SYLVIE_ENVIRONMENT": ENVIRONMENT,
            "LOKIAI_BUILD_TIMESTAMP": BUILD_TIMESTAMP,
            "SYLVIE_OWNERSHIP_CHALLENGES": (
                "  alpha-challenge, beta-challenge  "
            ),
        }

    def request(self, environ, path):
        app = FastAPI()
        install_runtime_metadata(app, environ=environ)
        with TestClient(app) as client:
            return client.get(path, follow_redirects=False)

    def assert_version_unavailable(self, environ):
        response = self.request(environ, "/version")
        self.assertEqual(response.status_code, 503)
        payload = response.json()
        self.assertIsInstance(payload, dict)
        for field in ("sha", "environment", "built_at"):
            self.assertNotIn(field, payload)
        self.assertNotIn(VALID_SHA, response.text)

    def test_version_is_public_non_redirecting_and_metadata_only(self):
        response = self.request(self.valid_environ(), "/version")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("authorization", response.request.headers)
        self.assertEqual(
            response.headers["content-type"].split(";", 1)[0],
            "application/json",
        )
        self.assertLess(len(response.content), 8 * 1024)
        self.assertEqual(
            response.json(),
            {
                "sha": VALID_SHA,
                "environment": ENVIRONMENT,
                "built_at": BUILD_TIMESTAMP,
            },
        )

        payload = response.json()
        self.assertRegex(payload["sha"], r"^[0-9a-f]{40}$")
        forbidden_fields = {
            "token",
            "key",
            "workspace",
            "origin",
            "diagnostic",
            "diagnostics",
        }
        self.assertTrue(forbidden_fields.isdisjoint(payload))

    def test_version_omits_optional_build_timestamp(self):
        environ = self.valid_environ()
        del environ["LOKIAI_BUILD_TIMESTAMP"]

        response = self.request(environ, "/version")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"sha": VALID_SHA, "environment": ENVIRONMENT},
        )
        self.assertNotIn("built_at", response.json())

    def test_version_uses_each_supported_deploy_commit_variable(self):
        for source in (
            "RENDER_GIT_COMMIT",
            "VERCEL_GIT_COMMIT_SHA",
            "GITHUB_SHA",
        ):
            with self.subTest(source=source):
                environ = self.valid_environ()
                del environ["LOKIAI_BUILD_SHA"]
                environ[source] = VALID_SHA

                response = self.request(environ, "/version")

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["sha"], VALID_SHA)
                self.assertEqual(response.json()["environment"], ENVIRONMENT)

    def test_version_rejects_missing_or_invalid_required_identity(self):
        missing_commit = self.valid_environ()
        del missing_commit["LOKIAI_BUILD_SHA"]

        malformed_commit = self.valid_environ()
        malformed_commit["LOKIAI_BUILD_SHA"] = "not-a-git-commit"

        short_commit = self.valid_environ()
        short_commit["LOKIAI_BUILD_SHA"] = "a" * 39

        non_hex_commit = self.valid_environ()
        non_hex_commit["LOKIAI_BUILD_SHA"] = "g" * 40

        missing_environment = self.valid_environ()
        del missing_environment["SYLVIE_ENVIRONMENT"]

        blank_environment = self.valid_environ()
        blank_environment["SYLVIE_ENVIRONMENT"] = "   "

        cases = {
            "missing commit": missing_commit,
            "malformed commit": malformed_commit,
            "short commit": short_commit,
            "non-hex commit": non_hex_commit,
            "missing environment": missing_environment,
            "blank environment": blank_environment,
        }
        for label, environ in cases.items():
            with self.subTest(case=label):
                self.assert_version_unavailable(environ)

    def test_ownership_challenges_are_exact_and_unlisted_challenges_are_404(self):
        for challenge in ("alpha-challenge", "beta-challenge"):
            with self.subTest(challenge=challenge):
                response = self.request(
                    self.valid_environ(),
                    f"/.well-known/sylvie-verification/{challenge}",
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.headers["content-type"].split(";", 1)[0],
                    "text/plain",
                )
                self.assertIn(response.text, (challenge, f"{challenge}\n"))

        unlisted = self.request(
            self.valid_environ(),
            "/.well-known/sylvie-verification/not-a-configured-challenge",
        )
        self.assertEqual(unlisted.status_code, 404)

    def test_telemetry_startup_installs_public_routes_exactly_once(self):
        environ = self.valid_environ()
        with patch.dict(os.environ, environ, clear=False):
            app = FastAPI()
            sender = install_sylvie_telemetry(app)
            self.assertIs(install_sylvie_telemetry(app), sender)

            version_routes = [
                route
                for route in app.routes
                if getattr(route, "path", None) == "/version"
                and "GET" in (getattr(route, "methods", None) or set())
            ]
            self.assertEqual(len(version_routes), 1)

            with TestClient(app) as client:
                response = client.get("/version", follow_redirects=False)

            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.json(),
                {
                    "sha": VALID_SHA,
                    "environment": ENVIRONMENT,
                    "built_at": BUILD_TIMESTAMP,
                },
            )


if __name__ == "__main__":
    unittest.main()
