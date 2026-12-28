import offline_test_env  # noqa: F401  (must precede app imports)

import unittest
from unittest.mock import patch

from somewheria_app import create_app


class HoneypotTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        self.services = self.app.extensions["somewheria_services"]

    def test_filled_honeypot_sends_nothing(self):
        posts = [
            ("/contact", {"data": {"name": "a", "email": "a@example.com", "message": "m"}}),
            ("/report-issue", {"data": {"name": "a", "description": "d"}}),
            ("/property/abc/schedule", {"json": {"name": "a", "contact_info": "x"}}),
        ]
        for url, body in posts:
            next(iter(body.values()))["website"] = "http://spam.example"
            with patch.object(self.services.notifications, "send_email_async") as send, \
                    patch.object(self.services.appointments, "book") as book:
                response = self.client.post(url, **body)
            self.assertEqual(response.status_code, 200, url)
            send.assert_not_called()
            book.assert_not_called()

    def test_forms_include_the_honeypot(self):
        for url in ("/contact", "/report-issue"):
            self.assertIn(b'name="website"', self.client.get(url).data, url)


if __name__ == "__main__":
    unittest.main()
