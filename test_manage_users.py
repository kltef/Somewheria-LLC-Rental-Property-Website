import offline_test_env  # noqa: F401  (must precede app imports)
import contextlib
import io
import tempfile
import unittest
from pathlib import Path

import manage_users


class ManageUsersTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.env = Path(self._tmp.name) / ".env"

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, text):
        self.env.write_text(text, encoding="utf-8")

    def _read(self):
        return self.env.read_text(encoding="utf-8")

    def _quiet(self, fn, *args):
        with contextlib.redirect_stdout(io.StringIO()):
            return fn(*args, env_file=self.env)

    def test_add_appends_normalized_email(self):
        self._write("SECRET_KEY=x\nAUTHORIZED_USERS=a@example.com\n")
        self.assertTrue(self._quiet(manage_users.add_user, "  Bob@Example.com "))
        self.assertEqual(self._read(), "SECRET_KEY=x\nAUTHORIZED_USERS=a@example.com,bob@example.com\n")

    def test_add_creates_line_when_missing_and_file_lacks_trailing_newline(self):
        self._write("SECRET_KEY=x")
        self.assertTrue(self._quiet(manage_users.add_user, "bob@example.com"))
        self.assertEqual(self._read(), "SECRET_KEY=x\nAUTHORIZED_USERS=bob@example.com\n")

    def test_add_rejects_newline_injection(self):
        original = "AUTHORIZED_USERS=a@example.com\n"
        self._write(original)
        self.assertFalse(
            self._quiet(manage_users.add_user, "b@example.com\nHIGH_ADMIN_USERS=evil@example.com")
        )
        self.assertEqual(self._read(), original)
        self.assertNotIn("HIGH_ADMIN_USERS", self._read())

    def test_add_rejects_comma_separated_values(self):
        original = "AUTHORIZED_USERS=a@example.com\n"
        self._write(original)
        self.assertFalse(self._quiet(manage_users.add_user, "b@example.com,c@example.com"))
        self.assertEqual(self._read(), original)

    def test_add_is_case_insensitive_duplicate(self):
        original = "AUTHORIZED_USERS=Alice@Example.com\n"
        self._write(original)
        self.assertFalse(self._quiet(manage_users.add_user, "alice@example.com"))
        self.assertEqual(self._read(), original)

    def test_remove_matches_mixed_case_entry(self):
        self._write("AUTHORIZED_USERS=Alice@Example.com,bob@example.com\n")
        self.assertTrue(self._quiet(manage_users.remove_user, "alice@example.com"))
        self.assertEqual(self._read(), "AUTHORIZED_USERS=bob@example.com\n")

    def test_remove_handles_quoted_value(self):
        self._write('AUTHORIZED_USERS="alice@example.com,bob@example.com"\n')
        self.assertTrue(self._quiet(manage_users.remove_user, "bob@example.com"))
        self.assertEqual(self._read(), "AUTHORIZED_USERS=alice@example.com\n")

    def test_export_prefixed_line_is_updated_not_duplicated(self):
        self._write("export AUTHORIZED_USERS=alice@example.com\n")
        self.assertTrue(self._quiet(manage_users.add_user, "bob@example.com"))
        self.assertEqual(self._read().count("AUTHORIZED_USERS="), 1)
        self.assertIn("alice@example.com,bob@example.com", self._read())

    def test_remove_last_user_leaves_empty_value(self):
        self._write("AUTHORIZED_USERS=alice@example.com\n")
        self.assertTrue(self._quiet(manage_users.remove_user, "alice@example.com"))
        self.assertEqual(self._read(), "AUTHORIZED_USERS=\n")

    def test_missing_env_file_is_reported_not_created(self):
        self.assertFalse(self._quiet(manage_users.add_user, "bob@example.com"))
        self.assertFalse(self.env.exists())

    def test_clear_empties_list(self):
        self._write("A=1\nAUTHORIZED_USERS=alice@example.com\nB=2\n")
        self.assertTrue(self._quiet(manage_users.clear_users))
        self.assertEqual(self._read(), "A=1\nAUTHORIZED_USERS=\nB=2\n")

    def test_no_temp_files_left_behind(self):
        self._write("AUTHORIZED_USERS=\n")
        self._quiet(manage_users.add_user, "bob@example.com")
        self.assertEqual(sorted(p.name for p in self.env.parent.iterdir()), [".env"])


if __name__ == "__main__":
    unittest.main()
