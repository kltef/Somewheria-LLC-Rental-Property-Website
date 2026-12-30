"""Route tests for the public repair-ticket submission (``POST /tickets/new``).

The endpoint is unauthenticated, so it is the one ticket route a stranger can
reach. These tests pin its contract: who may file, what happens to bad input,
how photos are attached, and where the submitter lands afterwards.
"""
import offline_test_env  # noqa: F401  (must precede app imports)

import os
import shutil
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image

os.environ["DISABLE_BACKGROUND_THREADS"] = "1"

from somewheria_app import create_app  # noqa: E402
from somewheria_app.services.tickets import MAX_TICKET_PHOTOS  # noqa: E402


def _png_bytes() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (8, 8), (200, 50, 50)).save(buffer, format="PNG")
    return buffer.getvalue()


class TicketSubmitRouteTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        self.services = self.app.extensions["somewheria_services"]
        # Keep tickets and their photos out of the working tree.
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.services.config.tickets_file = self.tmp / "tickets.json"
        self.services.config.ticket_upload_dir = self.tmp / "uploads"
        mail = patch.object(self.services.notifications, "send_email")
        self.send_email = mail.start()
        self.addCleanup(mail.stop)

    def login_as(self, role, email):
        with self.client.session_transaction() as session:
            session["user"] = {"id": f"{role}-id", "email": email, "name": "Pat", "role": role}

    def _form(self, **overrides):
        form = {"title": "Leaky faucet", "description": "Kitchen tap drips."}
        form.update(overrides)
        return form

    def _stored(self):
        return self.services.tickets.list_tickets()

    def test_anonymous_submission_saves_and_confirms(self):
        response = self.client.post("/tickets/new", data=self._form(contact="555-0100"))

        self.assertEqual(response.status_code, 200)
        tickets = self._stored()
        self.assertEqual(len(tickets), 1)
        self.assertEqual(tickets[0]["title"], "Leaky faucet")
        self.assertEqual(tickets[0]["submitted_by"], "")
        self.assertEqual(tickets[0]["contact"], "555-0100")
        # The confirmation page shows the short reference id.
        self.assertIn(tickets[0]["id"][:8].encode(), response.data)

    def test_logged_in_submission_redirects_to_the_ticket(self):
        self.login_as("renter", "Renter@Example.com")

        response = self.client.post("/tickets/new", data=self._form())

        tickets = self._stored()
        self.assertEqual(len(tickets), 1)
        self.assertEqual(tickets[0]["submitted_by"], "renter@example.com")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith(f"/tickets/{tickets[0]['id']}"))

    def test_admins_cannot_file_tickets(self):
        for role in ("admin", "high_admin"):
            self.login_as(role, f"{role}@example.com")
            response = self.client.post("/tickets/new", data=self._form())
            self.assertEqual(response.status_code, 403, role)
        self.assertEqual(self._stored(), [])

    def test_missing_title_or_description_rerenders_with_400(self):
        for form in (self._form(title=""), self._form(description="  ")):
            response = self.client.post("/tickets/new", data=form)
            self.assertEqual(response.status_code, 400)
            self.assertIn(b"Title and description are required.", response.data)
        self.assertEqual(self._stored(), [])

    def test_save_failure_rerenders_instead_of_confirming(self):
        with patch.object(self.services.storage, "save_json_file", return_value=False):
            response = self.client.post("/tickets/new", data=self._form())

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Could not save your ticket", response.data)
        self.send_email.assert_not_called()

    def test_unknown_property_id_is_dropped(self):
        response = self.client.post(
            "/tickets/new", data=self._form(property_id="<script>alert(1)</script>")
        )

        self.assertEqual(response.status_code, 200)
        ticket = self._stored()[0]
        self.assertEqual(ticket["property_id"], "")
        self.assertEqual(ticket["property_name"], "")

    def test_known_property_name_comes_from_the_cache(self):
        with patch.object(
            self.services.properties, "get_property_name", return_value="Maple House"
        ):
            self.client.post("/tickets/new", data=self._form(property_id="abc-123"))

        ticket = self._stored()[0]
        self.assertEqual(ticket["property_id"], "abc-123")
        self.assertEqual(ticket["property_name"], "Maple House")

    def test_photos_are_attached_up_to_the_limit(self):
        png = _png_bytes()
        photos = [(BytesIO(png), f"p{i}.png") for i in range(MAX_TICKET_PHOTOS + 2)]

        response = self.client.post(
            "/tickets/new",
            data={**self._form(), "photos": photos},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 200)
        ticket = self._stored()[0]
        self.assertEqual(len(ticket.get("photos") or []), MAX_TICKET_PHOTOS)

    def test_bad_photo_keeps_the_ticket(self):
        response = self.client.post(
            "/tickets/new",
            data={**self._form(), "photos": [(BytesIO(b"not an image"), "x.png")]},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 200)
        ticket = self._stored()[0]
        self.assertFalse(ticket.get("photos"))

    def test_unexpected_photo_error_is_reported_and_keeps_the_ticket(self):
        with patch.object(
            self.services.tickets, "add_photo", side_effect=OSError("disk gone")
        ), patch.object(self.services.notifications, "log_and_notify_error") as notify:
            response = self.client.post(
                "/tickets/new",
                data={**self._form(), "photos": [(BytesIO(_png_bytes()), "a.png")]},
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self._stored()), 1)
        notify.assert_called_once()


if __name__ == "__main__":
    unittest.main()
