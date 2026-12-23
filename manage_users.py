#!/usr/bin/env python3
"""
Script to manage authorized users for the application
"""

import os
import sys
import tempfile
from pathlib import Path

from dotenv import load_dotenv

from somewheria_app.services.validation import is_valid_email

load_dotenv()

ENV_KEY = "AUTHORIZED_USERS"
ENV_FILE = Path(".env")

# What an empty AUTHORIZED_USERS list actually means. The login flow
# (``routes/auth_routes.google_callback``) still denies any account whose role
# resolves to "guest"; an empty list does NOT open the site to every Google
# account, which is what this script used to claim.
EMPTY_LIST_NOTE = (
    "   Only users with an approved role (approved renters, ADMIN_USERS, "
    "HIGH_ADMIN_USERS) can log in"
)


def _parse_users(raw_value: str) -> list[str]:
    """Split an AUTHORIZED_USERS value into normalized emails.

    Mirrors ``config._csv_env``: entries are stripped and lower-cased, because
    that is how the running app reads them. Surrounding quotes (``KEY="a,b"``,
    which python-dotenv accepts) are dropped so they don't end up glued to the
    first and last address.
    """
    value = raw_value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    users: list[str] = []
    for item in value.split(","):
        email = item.strip().lower()
        if email and email not in users:
            users.append(email)
    return users


def _find_user_line(lines: list[str]) -> int:
    for i, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].lstrip()
        if stripped.startswith(f"{ENV_KEY}="):
            return i
    return -1


def _line_value(line: str) -> str:
    return line.split("=", 1)[1]


def _read_env(env_file: Path) -> tuple[list[str], int, list[str]] | None:
    if not env_file.exists():
        print("❌ .env file not found!")
        return None
    with open(env_file, "r", encoding="utf-8") as f:
        lines = f.readlines()
    index = _find_user_line(lines)
    users = _parse_users(_line_value(lines[index])) if index >= 0 else []
    return lines, index, users


def _write_env(env_file: Path, lines: list[str]) -> None:
    # Write to a sibling temp file and rename over .env so an interrupted run
    # (Ctrl-C, full disk) can't leave a truncated .env holding the app's
    # secrets half-written.
    fd, tmp_name = tempfile.mkstemp(prefix=".env.", suffix=".tmp", dir=str(env_file.resolve().parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(lines)
        try:
            os.chmod(tmp_name, os.stat(env_file).st_mode & 0o777)
        except OSError:
            pass
        os.replace(tmp_name, env_file)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _set_users(lines: list[str], index: int, users: list[str]) -> None:
    new_line = f"{ENV_KEY}={','.join(users)}\n"
    if index >= 0:
        lines[index] = new_line
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(new_line)


def _normalize_email_arg(email: str) -> str | None:
    """Return the lower-cased address, or None if it isn't a single valid email.

    ``is_valid_email`` rejects whitespace and commas, which is what keeps an
    argument like ``"a@x.com\\nHIGH_ADMIN_USERS=b@x.com"`` from writing an extra
    line into .env, and ``"a@x.com,b@x.com"`` from adding two users at once.
    """
    normalized = email.strip().lower()
    if not is_valid_email(normalized):
        print(f"❌ {email!r} is not a valid email address")
        return None
    return normalized


def show_current_users():
    """Show currently authorized users"""
    authorized_users = _parse_users(os.getenv(ENV_KEY, ""))

    print("🔐 Current Authorized Users:")
    print("=" * 40)

    if not authorized_users:
        print("❌ No authorized users configured")
        print(EMPTY_LIST_NOTE)
    else:
        for i, email in enumerate(authorized_users, 1):
            print(f"{i}. {email}")

    print("=" * 40)


def add_user(email, env_file: Path = ENV_FILE) -> bool:
    """Add a user to the authorized list"""
    normalized = _normalize_email_arg(email)
    if normalized is None:
        return False
    state = _read_env(env_file)
    if state is None:
        return False
    lines, index, current_users = state

    if normalized in current_users:
        print(f"⚠️  User {normalized} is already authorized")
        return False

    current_users.append(normalized)
    _set_users(lines, index, current_users)
    _write_env(env_file, lines)

    print(f"✅ Added {normalized} to authorized users")
    print(f"Total authorized users: {len(current_users)}")
    return True


def remove_user(email, env_file: Path = ENV_FILE) -> bool:
    """Remove a user from the authorized list"""
    # No format validation here: removing must work even for a malformed
    # entry someone hand-typed into .env. Matching is case-insensitive like
    # the app's own lookup, so ``Alice@Example.com`` in the file is removed
    # by ``remove alice@example.com``.
    normalized = email.strip().lower()
    state = _read_env(env_file)
    if state is None:
        return False
    lines, index, current_users = state

    if not normalized or normalized not in current_users:
        print(f"⚠️  User {normalized} is not in the authorized list")
        return False

    current_users.remove(normalized)
    _set_users(lines, index, current_users)
    _write_env(env_file, lines)

    print(f"✅ Removed {normalized} from authorized users")
    print(f"Total authorized users: {len(current_users)}")
    return True


def clear_users(env_file: Path = ENV_FILE) -> bool:
    state = _read_env(env_file)
    if state is None:
        return False
    lines, index, _ = state
    if index >= 0:
        lines[index] = f"{ENV_KEY}=\n"
        _write_env(env_file, lines)

    print("✅ Cleared all authorized users")
    print(EMPTY_LIST_NOTE)
    return True


def main():
    if len(sys.argv) < 2:
        print("🔐 Authorized Users Management")
        print("=" * 40)
        print("Usage:")
        print("  python manage_users.py show                    - Show current users")
        print("  python manage_users.py add <email>            - Add a user")
        print("  python manage_users.py remove <email>         - Remove a user")
        print("  python manage_users.py clear                  - Clear all users")
        print()
        show_current_users()
        return

    command = sys.argv[1].lower()

    if command == 'show':
        show_current_users()

    elif command == 'add':
        if len(sys.argv) < 3:
            print("❌ Please provide an email address")
            return
        add_user(sys.argv[2])

    elif command == 'remove':
        if len(sys.argv) < 3:
            print("❌ Please provide an email address")
            return
        remove_user(sys.argv[2])

    elif command == 'clear':
        clear_users()

    else:
        print(f"❌ Unknown command: {command}")


if __name__ == "__main__":
    main()
