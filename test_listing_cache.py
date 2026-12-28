import os
import time
import unittest
from unittest.mock import patch

os.environ["PROPERTIES_API_BASE_URL"] = "http://127.0.0.1:9"

from somewheria_app import create_app  # noqa: E402


class RefreshIfStaleTestCase(unittest.TestCase):
    def setUp(self):
        self.service = create_app().extensions["somewheria_services"].properties

    def run_with(self, cache, age):
        self.service.cache = cache
        self.service._last_refresh_monotonic = time.monotonic() - age
        with patch.object(self.service, "refresh_cache") as sync, \
                patch.object(self.service, "trigger_background_refresh") as background:
            self.service.refresh_if_stale()
        return sync.call_count, background.call_count

    def test_empty_cache_fetches_before_answering(self):
        self.assertEqual(self.run_with([], 0), (1, 0))

    def test_recent_cache_is_reused(self):
        self.assertEqual(self.run_with([{"id": "a"}], 10), (0, 0))

    def test_old_cache_is_served_and_refreshed_in_background(self):
        self.assertEqual(self.run_with([{"id": "a"}], 3600), (0, 1))


if __name__ == "__main__":
    unittest.main()
