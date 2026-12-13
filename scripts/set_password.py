"""Set the password of an existing account in the real database.

Run it from the project folder with the Firebase key in reach, the same way
as create_demo_data.py:

    FIREBASE_CREDENTIALS_PATH=~/path/to/key.json .venv/bin/python scripts/set_password.py admin@mealbridge.demo

It asks for the new password without showing it. It can also be given after
the email, though the shell then keeps it in its history.
"""
import getpass
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

import models  # noqa: E402


def main():
    if len(sys.argv) not in (2, 3):
        sys.exit("Usage: scripts/set_password.py <email> [new password]")
    email = sys.argv[1]
    user = models.find_by_email(email)
    if user is None:
        sys.exit(f"No account with the email {email}.")
    password = sys.argv[2] if len(sys.argv) == 3 else getpass.getpass("New password: ")
    if len(password) < 8:
        sys.exit("The password must be at least 8 characters long, as on the sign-up form.")
    models.set_password(user["uid"], password)
    print(f"Password changed for {user['email']}. Log in at https://mealbridge2026.vercel.app/login")


if __name__ == "__main__":
    main()
