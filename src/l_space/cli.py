"""Tiny CLI: ``l-space import library.csv``, ``l-space ask "..."``, and a few exact queries."""

import argparse
import getpass
import sys
from pathlib import Path

from l_space.accounts import set_password
from l_space.ask.service import AskService, EmptyLibrary, ModelTimedOut, ModelUnavailable
from l_space.core.security import PasswordPolicyError, check_password_policy, hash_password
from l_space.core.settings import get_settings
from l_space.ingestion.loaders import InvalidLibraryFile
from l_space.ingestion.service import EmptyImport, import_ale_file
from l_space.library.backup import BackupError, backup_sqlite
from l_space.library.engine import get_engine
from l_space.library.migrate import migrate, prepare_database
from l_space.library.store import LibraryStore, UsernameTaken
from l_space.models.provider import from_settings, router_from_settings


def main() -> None:
    parser = argparse.ArgumentParser(prog="l-space")
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import", help="Import an ALE CSV export (adds, updates and removes books to match it)")
    imp.add_argument("csv", type=Path)
    imp.add_argument("--user", help="Import into this account (default: the first account)")
    imp.add_argument(
        "--allow-empty",
        action="store_true",
        help="Accept a file with no books, which empties the library",
    )
    ask = sub.add_parser("ask", help="Ask a question about your library (needs the Ollama model)")
    ask.add_argument("question")
    ask.add_argument("--show-plan", action="store_true", help="Also print the query plan and checks")
    migrate_cmd = sub.add_parser("migrate", help="Create or upgrade the database schema")
    migrate_cmd.add_argument(
        "--owner", help="Name of the account that takes over an existing library (first migration only)"
    )
    create = sub.add_parser("create-user", help="Add an account; asks for its password")
    create.add_argument("username")
    create.add_argument("--admin", action="store_true", help="Make it an administrator")
    setpw = sub.add_parser("set-password", help="Set or change an account's password (asks for it)")
    setpw.add_argument("username")
    backup = sub.add_parser(
        "backup", help="Write a consistent copy of the SQLite database (safe while the app runs)"
    )
    backup.add_argument("destination", type=Path, help="A new file; it must not exist yet")
    sub.add_parser("series-gaps", help="Numbered series where you own later books but not earlier ones")
    sub.add_parser("narrators", help="Narrators ranked by number of audiobooks")
    args = parser.parse_args()

    settings = get_settings()
    if args.command == "migrate":
        migrate(get_engine(settings), args.owner or settings.default_owner)
        print("Database is up to date")
        return
    if args.command == "backup":  # never migrates or creates anything: it only reads
        try:
            print(backup_sqlite(get_engine(settings), args.destination).summary())
        except BackupError as exc:
            sys.exit(str(exc))
        return
    try:
        prepare_database(settings)
    except RuntimeError as exc:
        sys.exit(str(exc))
    store = LibraryStore.from_settings(settings)
    if args.command == "create-user":
        password = _ask_new_password()
        try:
            user = store.create_user(
                args.username, is_admin=args.admin, password_hash=hash_password(password)
            )
        except (UsernameTaken, ValueError) as exc:
            sys.exit(f"Could not create the account: {exc}")
        print(f"Created {user.username}")
        return
    if args.command == "set-password":
        user = store.find_user(args.username)
        if user is None:
            sys.exit(f"No such account: {args.username}")
        set_password(store, user.id, _ask_new_password())
        print(f"Password set for {user.username}")
        return
    if args.command == "import":
        owner = store.find_user(args.user) if args.user else store.default_owner()
        if owner is None:
            sys.exit(f"No such account: {args.user}")
        try:
            with args.csv.open(newline="", encoding="utf-8-sig") as fh:
                result = import_ale_file(
                    store.for_user(owner.id), fh, allow_empty=args.allow_empty
                )
        except OSError as exc:
            sys.exit(f"Could not read {args.csv}: {exc.strerror}")
        except EmptyImport as exc:
            sys.exit(f"{exc}. To empty the library on purpose, use --allow-empty.")
        except InvalidLibraryFile as exc:
            sys.exit(f"{exc}. Nothing was changed.")
        print(f"Imported into {owner.username}: {result.summary()}")
        return
    library = store.for_user(store.default_owner().id)  # the other commands use the first account
    if args.command == "ask":
        writer = from_settings(settings)
        service = AskService(writer, router_from_settings(settings, writer))
        try:
            answer = service.run(library.user_id, library, args.question)
        except EmptyLibrary:
            sys.exit("The library is empty. Run: l-space import <csv>")
        except ModelTimedOut as exc:
            sys.exit(f"The language model did not answer in {settings.ollama_timeout:g} s ({exc.reason})")
        except ModelUnavailable as exc:
            sys.exit(f"Could not reach the language model at {settings.ollama_url}: {exc.__cause__}")
        print(answer.text)
        if args.show_plan:
            print("\n--- plan ---")
            print(answer.plan.model_dump_json(exclude_none=True, indent=2))
            print(
                f"grounded={answer.grounded} used_fallback={answer.used_fallback} "
                f"abstained={answer.abstained} timings_ms={answer.timings_ms}"
            )
            if answer.ungrounded_terms:
                print(f"ungrounded terms in the model's draft: {answer.ungrounded_terms}")
            if answer.router_error:
                print(f"router error: {answer.router_error}")
    elif args.command == "series-gaps":
        for row in library.series_gaps():
            print(f"{row['series']}: missing book(s) {', '.join(map(str, row['missing']))}")
    elif args.command == "narrators":
        for name, count in library.narrator_counts():
            print(f"{count:3d}  {name}")


def _ask_new_password() -> str:
    """Prompt twice, without echo. A password is never taken from the command line or the
    environment, where it would end up in shell history and process listings."""
    password = getpass.getpass("New password: ")
    try:
        check_password_policy(password)
    except PasswordPolicyError as exc:
        sys.exit(str(exc))
    if getpass.getpass("Repeat the password: ") != password:
        sys.exit("The passwords do not match")
    return password
