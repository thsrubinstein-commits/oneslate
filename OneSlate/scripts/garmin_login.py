# /// script
# requires-python = ">=3.12"
# dependencies = ["garminconnect==0.3.23"]
# ///
"""
Sign in to Garmin once, on your own computer, for the "Garmin daily run" job.

    uv run garmin_login.py        (uv: https://docs.astral.sh/uv)

Your password goes to Garmin and nowhere else, and it is not saved. You get back one line of
text to paste into the GitHub secret GARMIN_LOGIN. Treat it like a password: anyone who has
it can get into your Garmin account.
"""

import getpass
import sys

from garminconnect import Garmin


def main():
    email = input("Garmin email: ").strip()
    password = getpass.getpass("Garmin password (it stays hidden as you type): ")
    api = Garmin(email, password, prompt_mfa=lambda: input("Code Garmin just sent you: ").strip())
    try:
        api.login()
    except Exception as e:  # noqa: BLE001
        sys.exit(f"\nThat didn't work: {e}")
    if not api.client.di_refresh_token:
        sys.exit("\nSigned in, but Garmin didn't give a login that can renew itself. Try again later.")
    print("\nSigned in. Copy the whole line below into the GitHub secret GARMIN_LOGIN,")
    print("then close this window. Don't send it to anyone or paste it in a chat.\n")
    print(api.client.dumps())


if __name__ == "__main__":
    main()
