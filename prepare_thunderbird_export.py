"""Create an isolated, inbound-only Thunderbird diagnostic profile before OAuth login."""

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROFILE = ROOT / ".runtime" / "thunderbird-yahoo-export-v2"
HOST = "export.imap.mail.yahoo.com"
ACCOUNT_SCRIPT = """
tell application id "com.apple.mail"
    set matching to every account whose server name is "imap.mail.yahoo.com"
    if (count matching) is not 1 then error "Expected one Yahoo account"
    set addresses to email addresses of item 1 of matching
    if (count addresses) is not 1 then error "Expected one address"
    return item 1 of addresses
end tell
"""


def seed_preferences(address):
    if not re.fullmatch(r"[^\s@]+@(?:yahoo\.com(?:\.tw)?|ymail\.com)", address, re.I):
        raise ValueError("Expected a Yahoo mailbox address")
    return {
        "mail.account.account1.server": "server1",
        "mail.account.account2.server": "server2",
        "mail.accountmanager.accounts": "account1,account2",
        "mail.accountmanager.defaultaccount": "account1",
        "mail.accountmanager.localfoldersserver": "server2",
        "mail.server.server1.type": "imap",
        "mail.server.server1.hostname": HOST,
        "mail.server.server1.name": "Yahoo export diagnostic",
        "mail.server.server1.userName": address,
        "mail.server.server1.port": 993,
        "mail.server.server1.socketType": 3,
        "mail.server.server1.authMethod": 10,
        "mail.server.server1.login_at_startup": True,
        "mail.server.server1.check_new_mail": False,
        "mail.server.server1.using_subscription": False,
        "mail.server.server1.offline_download": False,
        "mail.server.server2.type": "none",
        "mail.server.server2.hostname": "Local Folders",
        "mail.server.server2.name": "Local Folders",
        "mail.server.server2.userName": "nobody",
        "mailnews.mark_message_read.auto": False,
    }


def main():
    if PROFILE.exists():
        raise ValueError("Existing diagnostic profile retained; initialization skipped")
    result = subprocess.run(
        ["/usr/bin/osascript", "-e", ACCOUNT_SCRIPT], capture_output=True, text=True, timeout=20
    )
    if result.returncode:
        raise ValueError("Could not identify the existing Yahoo Mail account")
    data = seed_preferences(result.stdout.strip())
    PROFILE.mkdir(mode=0o700)
    with (PROFILE / "prefs.js").open("x", encoding="utf-8") as f:
        for key, value in data.items():
            f.write(f"user_pref({json.dumps(key)}, {json.dumps(value)});\n")
    with (PROFILE / "user.js").open("x", encoding="utf-8") as f:
        f.write('user_pref("mailnews.mark_message_read.auto", false);\n')
    print(f"Incoming-only profile prepared for {HOST}:993 / TLS / OAuth2.")


if __name__ == "__main__":
    try:
        main()
    except ValueError as error:
        print(error, file=sys.stderr)
        sys.exit(1)
    except (OSError, subprocess.TimeoutExpired):
        print("Could not create the diagnostic profile.", file=sys.stderr)
        sys.exit(1)
