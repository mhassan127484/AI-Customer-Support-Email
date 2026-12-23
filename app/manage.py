"""User accounts, from the command line: python -m app.manage --help"""
import argparse
import getpass
import re
import sys
from urllib.parse import quote

from . import auth, db

MIN_PASSWORD = 12


def _ask_password() -> str:
    password = getpass.getpass("New password: ")
    if len(password) < MIN_PASSWORD:
        sys.exit(f"Use at least {MIN_PASSWORD} characters.")
    if password != getpass.getpass("Repeat password: "):
        sys.exit("The passwords do not match.")
    return password


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m app.manage", description="Manage dashboard users")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="show all users")
    for name, text in {
        "create": "add a user",
        "set-role": "change a user's role",
        "set-password": "change a password",
        "enable-2fa": "ask this user for an authenticator code at sign-in",
        "disable-2fa": "stop asking for a code",
        "disable": "block a user",
        "enable": "unblock a user",
    }.items():
        command = commands.add_parser(name, help=text)
        command.add_argument("username")
        if name in ("create", "set-role"):
            command.add_argument("--role", choices=["admin", "reviewer", "viewer"], required=True)
    args = parser.parse_args(argv)

    db.init_db()
    if args.command == "list":
        for u in db.list_users():
            state = "active" if u["is_active"] else "disabled"
            print(f"{u['username']}  {u['role']}  {state}  2FA {'on' if u['two_factor'] else 'off'}")
        return

    exists = db.get_user_by_username(args.username) is not None
    if args.command == "create":
        if not re.fullmatch(r"[A-Za-z0-9._@-]{2,50}", args.username):
            sys.exit("Use 2 to 50 letters, digits, dots, dashes, underscores or @.")
        if exists:
            sys.exit("That username already exists.")
        db.create_user(args.username, auth.hash_password(_ask_password()), args.role)
        print("User created.")
        return
    if not exists:
        sys.exit("No such user.")

    if args.command == "set-password":
        db.update_user_password(args.username, auth.hash_password(_ask_password()))
    elif args.command == "set-role":
        db.update_user(args.username, role=args.role)
    elif args.command == "enable-2fa":
        secret = auth.new_totp_secret()
        print("Add this key to an authenticator app (time based, 6 digits):\n")
        print(f"  {secret}\n")
        print(f"  otpauth://totp/Healtence:{quote(args.username)}?secret={secret}&issuer=Healtence\n")
        code = input("Code shown by the app now: ").strip()
        if not auth.matching_totp_step(secret, code):
            sys.exit("That code does not match. Nothing was changed.")
        db.update_user(args.username, totp_secret=secret, totp_last_step=None)
    elif args.command == "disable-2fa":
        db.update_user(args.username, totp_secret=None, totp_last_step=None)
    else:
        db.update_user(args.username, is_active=1 if args.command == "enable" else 0)
    print("Done. The user has been signed out everywhere.")


if __name__ == "__main__":
    main()
