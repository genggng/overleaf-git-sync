"""Command-line interface for ol."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ol_ce_sync import __version__
from ol_ce_sync.auth import (
    check_session,
    load_auth_session,
    login_with_password,
    session_from_cookie_header,
)
from ol_ce_sync.config import ensure_gitignore_entry, load_config
from ol_ce_sync.errors import OlSyncError
from ol_ce_sync.sync_engine import SyncEngine


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ol")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subcommands = parser.add_subparsers(dest="command", required=True)

    init = subcommands.add_parser("init", help="initialize sync metadata")
    init.add_argument("--host", help="override the Overleaf host from the saved login session")
    init.add_argument("--project-id", required=True)
    init.add_argument("--project-name", default="overleaf-project")
    init.add_argument("--backend", default="http", choices=["http", "pyoverleaf"])
    init.add_argument("--force", action="store_true")
    init.add_argument("--insecure", action="store_true", help="disable TLS verification")
    init.add_argument(
        "--keep-config",
        action="store_true",
        help="keep an existing .ol-sync/config.toml instead of overwriting it",
    )

    pull = subcommands.add_parser("pull", help="import latest remote snapshot and stage it")
    pull.add_argument("--wait", action="store_true")

    recover = subcommands.add_parser("recover", help="recover an interrupted push through Git")
    recover.add_argument("--wait", action="store_true")

    push = subcommands.add_parser("push", help="apply committed local changes to Overleaf")
    push.add_argument("--dry-run", action="store_true")
    push.add_argument(
        "--fast",
        action="store_true",
        help="skip freshness import but require the live remote to match the saved baseline",
    )
    push.add_argument("--wait", action="store_true")

    status = subcommands.add_parser("status", help="show local sync status")
    status.add_argument(
        "--json",
        action="store_true",
        help="emit a stable machine-readable status object",
    )

    verify = subcommands.add_parser("verify", help="compare local state with remote snapshot")
    verify.add_argument("--allow-diff", action="store_true")
    verify.add_argument("--wait", action="store_true")

    auth = subcommands.add_parser("auth", help="manage Overleaf HTTP auth session")
    auth_subcommands = auth.add_subparsers(dest="auth_command", required=True)

    login = auth_subcommands.add_parser("login", help="save an Overleaf login session")
    login.add_argument("--host", help="Overleaf base URL, e.g. http://localhost")
    login.add_argument("--profile", default="default")
    login.add_argument("--session-file", help="path to session JSON file")
    login.add_argument("--email", help="Overleaf email for password login")
    login.add_argument("--password", help="Overleaf password; prompts if omitted with --email")
    login.add_argument(
        "--password-stdin",
        action="store_true",
        help="read the Overleaf password from standard input",
    )
    login.add_argument("--cookie", help='raw Cookie header, e.g. "sharelatex.sid=..."')
    login.add_argument(
        "--cookie-stdin",
        action="store_true",
        help="read the raw Cookie header from standard input",
    )
    login.add_argument("--insecure", action="store_true", help="disable TLS verification")

    auth_status = auth_subcommands.add_parser("status", help="check saved Overleaf session")
    auth_status.add_argument("--host", help="override Overleaf base URL")
    auth_status.add_argument("--session-file", help="path to session JSON file")
    auth_status.add_argument("--insecure", action="store_true", help="disable TLS verification")

    logout = auth_subcommands.add_parser("logout", help="delete saved Overleaf session")
    logout.add_argument("--session-file", help="path to session JSON file")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    engine = SyncEngine(Path.cwd())
    try:
        if args.command == "init":
            engine.init(
                host=_init_host_from_args(args),
                project_id=args.project_id,
                project_name=args.project_name,
                backend_type=args.backend,
                ssl_verify=_init_ssl_verify_from_args(args),
                force=args.force,
                overwrite_config=not args.keep_config,
            )
        elif args.command == "pull":
            engine.pull(wait=args.wait)
        elif args.command == "push":
            engine.push(
                dry_run=True if args.dry_run else None,
                fast=args.fast,
                wait=args.wait,
            )
        elif args.command == "recover":
            engine.recover(wait=args.wait)
        elif args.command == "status":
            if args.json:
                print(json.dumps(engine.status_data(), ensure_ascii=False, sort_keys=True))
            else:
                engine.status()
        elif args.command == "verify":
            engine.verify(allow_diff=args.allow_diff, wait=args.wait)
        elif args.command == "auth":
            handle_auth(args)
        else:
            parser.error(f"unknown command: {args.command}")
        return 0
    except OlSyncError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"Unexpected failure: {exc}", file=sys.stderr)
        return 1
    finally:
        engine.close()


def _config_or_none():
    try:
        return load_config(Path.cwd())
    except OlSyncError:
        return None


def _session_file_from_args(args) -> Path:
    if args.session_file:
        return Path(args.session_file)
    config = _config_or_none()
    if config is not None:
        return config.resolve_repo_path(config.auth.session_file)
    return Path.cwd() / ".ol-sync" / "session.json"


def _host_from_args(args) -> str:
    if getattr(args, "host", None):
        return args.host
    config = _config_or_none()
    if config is not None:
        return config.project.host
    raise OlSyncError("Missing --host and no .ol-sync/config.toml was found.")


def _init_host_from_args(args) -> str:
    if getattr(args, "host", None):
        return args.host
    config = _config_or_none()
    if config is not None:
        return config.project.host
    session_file = Path.cwd() / ".ol-sync" / "session.json"
    try:
        return load_auth_session(session_file).host
    except OlSyncError as exc:
        raise OlSyncError(
            "Missing --host and no saved login session was found. "
            "Run `ol auth login` first or pass --host."
        ) from exc


def _init_ssl_verify_from_args(args) -> bool:
    if args.insecure:
        return False
    session_file = Path.cwd() / ".ol-sync" / "session.json"
    try:
        return load_auth_session(session_file).ssl_verify
    except OlSyncError:
        return True


def _read_secret_from_stdin(label: str) -> str:
    value = sys.stdin.read().rstrip("\r\n")
    if not value:
        raise OlSyncError(f"No {label} was provided on standard input.")
    return value


def _ensure_session_is_ignored(session_file: Path) -> None:
    repo = Path.cwd().resolve()
    try:
        relative = session_file.resolve().relative_to(repo)
    except ValueError:
        return
    entry = ".ol-sync/" if relative.parts[:1] == (".ol-sync",) else f"/{relative.as_posix()}"
    ensure_gitignore_entry(repo, entry)


def handle_auth(args) -> None:
    session_file = _session_file_from_args(args)
    if args.auth_command == "login":
        cookie_modes = int(bool(args.cookie)) + int(bool(args.cookie_stdin))
        if cookie_modes > 1:
            raise OlSyncError("Use only one cookie input method.")
        if bool(args.email) == bool(cookie_modes):
            raise OlSyncError("Use exactly one login method: --email or --cookie.")
        if args.password and args.password_stdin:
            raise OlSyncError("Use only one password input method.")
        host = _host_from_args(args)
        ssl_verify = not args.insecure
        if cookie_modes:
            cookie = args.cookie or _read_secret_from_stdin("Cookie header")
            if args.cookie:
                print(
                    "warning: --cookie can expose credentials in shell history; "
                    "prefer --cookie-stdin.",
                    file=sys.stderr,
                )
            auth_session = session_from_cookie_header(
                host,
                args.profile,
                cookie,
                ssl_verify=ssl_verify,
            )
        else:
            password = args.password
            if args.password_stdin:
                password = _read_secret_from_stdin("password")
            elif args.password:
                print(
                    "warning: --password can expose credentials in process listings; "
                    "prefer the prompt or --password-stdin.",
                    file=sys.stderr,
                )
            auth_session = login_with_password(
                host=host,
                profile=args.profile,
                email=args.email,
                password=password,
                ssl_verify=ssl_verify,
            )
        _ensure_session_is_ignored(session_file)
        auth_session.save(session_file)
        print(f"Saved Overleaf session to {session_file}")
        return

    if args.auth_command == "status":
        try:
            host = _host_from_args(args)
        except OlSyncError:
            host = load_auth_session(session_file).host
        auth_session = load_auth_session(session_file, expected_host=host)
        ssl_verify = False if args.insecure else auth_session.ssl_verify
        session = auth_session.build_requests_session(ssl_verify=ssl_verify)
        status = check_session(host=host, session=session)
        if status.logged_in:
            identity = status.email or status.user_id or "unknown user"
            print(f"Logged in to {host} as {identity}")
        else:
            raise OlSyncError(f"Not logged in to {host}: {status.error}")
        return

    if args.auth_command == "logout":
        if session_file.exists():
            session_file.unlink()
            print(f"Deleted Overleaf session {session_file}")
        else:
            print(f"No Overleaf session found at {session_file}")
        return

    raise OlSyncError(f"Unknown auth command: {args.auth_command}")


if __name__ == "__main__":
    raise SystemExit(main())
