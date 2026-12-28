import offline_test_env  # noqa: F401  (must precede app imports)
import importlib
import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


os.environ["DISABLE_BACKGROUND_THREADS"] = "1"

website_app = importlib.import_module("website_app")


class StartupPromptTestCase(unittest.TestCase):
    def test_run_startup_questions_uses_defaults_when_non_interactive(self):
        # Clear PORT/HOST/LOG_LEVEL so the non-interactive branch returns the
        # in-code defaults instead of whatever the surrounding env happens to
        # set. patch.dict with clear=False merges; we drop the keys we care
        # about by passing an explicit removal dict via a clean context.
        env_overrides = {
            k: v
            for k, v in os.environ.items()
            if k not in {"PORT", "HOST", "LOG_LEVEL"}
        }
        with patch.dict(os.environ, env_overrides, clear=True), patch(
            "website_app.sys.stdin.isatty", return_value=False
        ), patch(
            "website_app.sys.stdout.isatty",
            return_value=False,
        ), patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PORT", None)
            options = website_app.run_startup_questions()

        self.assertEqual(options["console_level"], "INFO")
        self.assertTrue(options["show_request_logs"])
        self.assertTrue(options["warm_cache"])
        self.assertEqual(options["host"], "0.0.0.0")
        self.assertEqual(options["port"], 5000)
        self.assertTrue(options["show_startup_summary"])

    def test_run_startup_questions_reads_port_env(self):
        with patch("website_app.sys.stdin.isatty", return_value=False), patch(
            "website_app.sys.stdout.isatty",
            return_value=False,
        ), patch.dict(os.environ, {"PORT": "8080"}):
            options = website_app.run_startup_questions()

        self.assertEqual(options["port"], 8080)

    def test_run_startup_questions_reads_interactive_answers(self):
        answers = iter(["debug", "n", "y", "y", "5050", "n"])
        with patch("website_app.sys.stdin.isatty", return_value=True), patch(
            "website_app.sys.stdout.isatty",
            return_value=True,
        ), patch("builtins.input", side_effect=lambda _prompt: next(answers)):
            options = website_app.run_startup_questions()

        self.assertEqual(options["console_level"], "DEBUG")
        self.assertFalse(options["show_request_logs"])
        self.assertTrue(options["warm_cache"])
        self.assertEqual(options["host"], "127.0.0.1")
        self.assertEqual(options["port"], 5050)
        self.assertFalse(options["show_startup_summary"])

    def test_prompt_port_retries_until_valid(self):
        answers = iter(["abc", "70000", "5055"])
        with patch("builtins.input", side_effect=lambda _prompt: next(answers)):
            port = website_app._prompt_port(5000)

        self.assertEqual(port, 5055)

    def test_prompt_yes_no_uses_default_on_blank(self):
        with patch("builtins.input", return_value=""):
            self.assertTrue(website_app._prompt_yes_no("Show logs", True))

    def test_prompt_choice_retries_until_valid(self):
        answers = iter(["loud", "quiet"])
        with patch("builtins.input", side_effect=lambda _prompt: next(answers)):
            choice = website_app._prompt_choice(
                "Choose level",
                "normal",
                {"quiet": "WARNING", "normal": "INFO", "debug": "DEBUG"},
            )

        self.assertEqual(choice, "quiet")


class WarmPropertyCacheTestCase(unittest.TestCase):
    def test_returns_true_on_successful_refresh(self):
        properties = MagicMock()
        services = SimpleNamespace(properties=properties)
        self.assertTrue(website_app.warm_property_cache(services))
        properties.refresh_cache.assert_called_once_with()

    def test_returns_false_and_logs_when_refresh_raises(self):
        from somewheria_app.services.properties import UpstreamUnavailable

        properties = MagicMock()
        properties.refresh_cache.side_effect = UpstreamUnavailable("upstream down")
        services = SimpleNamespace(properties=properties)
        with patch.object(website_app.logger, "warning") as mock_warning:
            result = website_app.warm_property_cache(services)
        # The dev server must still come up on a brief upstream blip; a crash
        # here would have stopped ``app.run`` from binding, and an admin
        # bringing the site up during an AWS incident would have had to
        # disable warm-up and retry.
        self.assertFalse(result)
        mock_warning.assert_called_once()
        self.assertIn(
            "Property cache warm-up failed",
            mock_warning.call_args.args[0],
        )

    def test_swallows_generic_exceptions_too(self):
        properties = MagicMock()
        properties.refresh_cache.side_effect = RuntimeError("something else")
        services = SimpleNamespace(properties=properties)
        with patch.object(website_app.logger, "warning"):
            self.assertFalse(website_app.warm_property_cache(services))


if __name__ == "__main__":
    unittest.main()
