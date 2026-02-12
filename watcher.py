#!/usr/bin/env python3
"""Continuously watch GitHub issues and email alerts for newly opened bugs."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import smtplib
import ssl
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

GITHUB_API_BASE = "https://api.github.com"
GITHUB_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

STOP_REQUESTED = False


def request_stop(_: int, __: Any) -> None:
    global STOP_REQUESTED
    STOP_REQUESTED = True


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_github_timestamp(value: str) -> datetime:
    return datetime.strptime(value, GITHUB_TS_FORMAT).replace(tzinfo=timezone.utc)


def parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def load_dotenv(env_file: Path) -> None:
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, raw_value = stripped.split("=", 1)
        value = raw_value.strip()
        if value.startswith(("'", '"')) and value.endswith(("'", '"')) and len(value) >= 2:
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


@dataclass
class Config:
    repo: str
    label: str
    poll_interval_seconds: int
    max_pages: int
    state_file: Path
    github_token: str | None
    github_skip_ssl_verify: bool
    smtp_host: str
    smtp_port: int
    smtp_use_tls: bool
    smtp_use_ssl: bool
    smtp_skip_ssl_verify: bool
    smtp_username: str | None
    smtp_password: str | None
    email_from: str
    email_to: list[str]
    subject_prefix: str
    bootstrap_notify: bool
    once: bool
    log_level: str


@dataclass
class State:
    initialized: bool = False
    repo: str = ""
    label: str = ""
    baseline_utc: str = ""
    seen_issue_ids: set[int] = field(default_factory=set)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Watch a GitHub repository and email alerts when new open issues "
            "with a specific label appear."
        )
    )
    parser.add_argument("--env-file", type=Path, default=Path(".env"), help="Path to .env file.")
    parser.add_argument("--repo", help="GitHub repo in owner/name format.")
    parser.add_argument("--label", help="Issue label to monitor.")
    parser.add_argument("--poll-interval", type=int, help="Polling interval in seconds.")
    parser.add_argument("--max-pages", type=int, help="Max GitHub API pages to fetch per poll.")
    parser.add_argument("--state-file", type=Path, help="Path to persistent state file.")
    parser.add_argument("--github-token", help="GitHub personal access token.")
    parser.add_argument(
        "--github-skip-ssl-verify",
        dest="github_skip_ssl_verify",
        action="store_true",
        help="Disable SSL certificate verification for GitHub API requests.",
    )
    parser.add_argument(
        "--github-verify-ssl",
        dest="github_skip_ssl_verify",
        action="store_false",
        help="Enable SSL certificate verification for GitHub API requests.",
    )
    parser.set_defaults(github_skip_ssl_verify=None)

    parser.add_argument("--smtp-host", help="SMTP host.")
    parser.add_argument("--smtp-port", type=int, help="SMTP port.")
    parser.add_argument("--smtp-username", help="SMTP username.")
    parser.add_argument("--smtp-password", help="SMTP password.")
    parser.add_argument(
        "--smtp-use-tls",
        dest="smtp_use_tls",
        action="store_true",
        help="Enable STARTTLS (default true).",
    )
    parser.add_argument(
        "--smtp-no-tls",
        dest="smtp_use_tls",
        action="store_false",
        help="Disable STARTTLS.",
    )
    parser.set_defaults(smtp_use_tls=None)
    parser.add_argument(
        "--smtp-use-ssl",
        dest="smtp_use_ssl",
        action="store_true",
        help="Use implicit SSL SMTP (typically port 465).",
    )
    parser.add_argument(
        "--smtp-no-ssl",
        dest="smtp_use_ssl",
        action="store_false",
        help="Disable implicit SSL SMTP.",
    )
    parser.set_defaults(smtp_use_ssl=None)
    parser.add_argument(
        "--smtp-skip-ssl-verify",
        dest="smtp_skip_ssl_verify",
        action="store_true",
        help="Disable SSL certificate verification for SMTP TLS/SSL.",
    )
    parser.add_argument(
        "--smtp-verify-ssl",
        dest="smtp_skip_ssl_verify",
        action="store_false",
        help="Enable SSL certificate verification for SMTP TLS/SSL.",
    )
    parser.set_defaults(smtp_skip_ssl_verify=None)

    parser.add_argument("--email-from", help="From address.")
    parser.add_argument("--email-to", help="Comma-separated recipient addresses.")
    parser.add_argument("--subject-prefix", help="Email subject prefix.")
    parser.add_argument(
        "--bootstrap-notify",
        dest="bootstrap_notify",
        action="store_true",
        help="Notify for existing matching issues on the first run.",
    )
    parser.add_argument(
        "--no-bootstrap-notify",
        dest="bootstrap_notify",
        action="store_false",
        help="Do not notify on first run baseline.",
    )
    parser.set_defaults(bootstrap_notify=None)

    parser.add_argument("--once", action="store_true", help="Run one poll cycle and exit.")
    parser.add_argument("--log-level", help="Python logging level.")
    return parser


def pick(arg_value: Any, env_key: str, default: Any = None) -> Any:
    if arg_value not in (None, ""):
        return arg_value
    env_value = os.getenv(env_key)
    if env_value in (None, ""):
        return default
    return env_value


def validate_config(config: Config) -> None:
    errors: list[str] = []
    if "/" not in config.repo:
        errors.append("repo must be in owner/name format")
    if config.poll_interval_seconds < 10:
        errors.append("poll interval must be >= 10 seconds")
    if config.max_pages < 1:
        errors.append("max pages must be >= 1")
    if not config.smtp_host:
        errors.append("SMTP host is required")
    if not config.email_from:
        errors.append("EMAIL_FROM is required")
    if not config.email_to:
        errors.append("EMAIL_TO is required")
    if (config.smtp_username and not config.smtp_password) or (
        config.smtp_password and not config.smtp_username
    ):
        errors.append("both SMTP username and password must be set together")
    if errors:
        raise ValueError("; ".join(errors))


def build_config(args: argparse.Namespace) -> Config:
    load_dotenv(args.env_file)

    smtp_use_tls = (
        args.smtp_use_tls
        if args.smtp_use_tls is not None
        else parse_bool(os.getenv("SMTP_USE_TLS"), True)
    )
    smtp_use_ssl = (
        args.smtp_use_ssl
        if args.smtp_use_ssl is not None
        else parse_bool(os.getenv("SMTP_USE_SSL"), False)
    )
    if smtp_use_ssl:
        smtp_use_tls = False

    bootstrap_notify = (
        args.bootstrap_notify
        if args.bootstrap_notify is not None
        else parse_bool(os.getenv("BOOTSTRAP_NOTIFY"), False)
    )
    github_skip_ssl_verify = (
        args.github_skip_ssl_verify
        if args.github_skip_ssl_verify is not None
        else parse_bool(os.getenv("GITHUB_SKIP_SSL_VERIFY"), False)
    )
    smtp_skip_ssl_verify = (
        args.smtp_skip_ssl_verify
        if args.smtp_skip_ssl_verify is not None
        else parse_bool(os.getenv("SMTP_SKIP_SSL_VERIFY"), False)
    )

    email_to_value = pick(args.email_to, "EMAIL_TO", "")
    email_to = split_csv(email_to_value) if email_to_value else []

    config = Config(
        repo=str(pick(args.repo, "GITHUB_REPO", "langchain-ai/langchain")),
        label=str(pick(args.label, "ISSUE_LABEL", "bug")),
        poll_interval_seconds=int(pick(args.poll_interval, "POLL_INTERVAL_SECONDS", 60)),
        max_pages=int(pick(args.max_pages, "GITHUB_MAX_PAGES", 10)),
        state_file=Path(
            str(
                pick(
                    args.state_file,
                    "STATE_FILE",
                    ".state/langchain_bug_watcher_state.json",
                )
            )
        ),
        github_token=pick(args.github_token, "GITHUB_TOKEN"),
        github_skip_ssl_verify=github_skip_ssl_verify,
        smtp_host=str(pick(args.smtp_host, "SMTP_HOST", "")),
        smtp_port=int(pick(args.smtp_port, "SMTP_PORT", 587)),
        smtp_use_tls=smtp_use_tls,
        smtp_use_ssl=smtp_use_ssl,
        smtp_skip_ssl_verify=smtp_skip_ssl_verify,
        smtp_username=pick(args.smtp_username, "SMTP_USERNAME"),
        smtp_password=pick(args.smtp_password, "SMTP_PASSWORD"),
        email_from=str(pick(args.email_from, "EMAIL_FROM", "")),
        email_to=email_to,
        subject_prefix=str(pick(args.subject_prefix, "EMAIL_SUBJECT_PREFIX", "[LangChain Bug Alert]")),
        bootstrap_notify=bootstrap_notify,
        once=args.once,
        log_level=str(pick(args.log_level, "LOG_LEVEL", "INFO")).upper(),
    )
    validate_config(config)
    return config


def default_state(repo: str, label: str) -> State:
    return State(initialized=False, repo=repo, label=label, baseline_utc="", seen_issue_ids=set())


def load_state(path: Path, repo: str, label: str) -> State:
    if not path.exists():
        return default_state(repo, label)

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logging.warning("State file could not be parsed. Rebuilding baseline.")
        return default_state(repo, label)

    if raw.get("repo") != repo or raw.get("label") != label:
        logging.info("State repo/label changed. Rebuilding baseline.")
        return default_state(repo, label)

    seen_raw = raw.get("seen_issue_ids", [])
    seen_ids: set[int] = set()
    for item in seen_raw:
        try:
            seen_ids.add(int(item))
        except (TypeError, ValueError):
            continue

    return State(
        initialized=bool(raw.get("initialized", False)),
        repo=repo,
        label=label,
        baseline_utc=str(raw.get("baseline_utc", "")),
        seen_issue_ids=seen_ids,
    )


def save_state(path: Path, state: State) -> None:
    payload = {
        "initialized": state.initialized,
        "repo": state.repo,
        "label": state.label,
        "baseline_utc": state.baseline_utc,
        "seen_issue_ids": sorted(state.seen_issue_ids),
        "updated_at": utc_now_iso(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temp_path.replace(path)


def ssl_context(skip_verify: bool) -> ssl.SSLContext:
    context = ssl.create_default_context()
    if skip_verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def github_get_json(url: str, token: str | None, skip_ssl_verify: bool) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "langchain-bug-watcher/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = Request(url=url, headers=headers, method="GET")
    with urlopen(request, timeout=30, context=ssl_context(skip_ssl_verify)) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return json.loads(response.read().decode(charset))


def fetch_open_labeled_issues(config: Config) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for page in range(1, config.max_pages + 1):
        query = urlencode(
            {
                "state": "open",
                "labels": config.label,
                "sort": "created",
                "direction": "desc",
                "per_page": 100,
                "page": page,
            }
        )
        url = f"{GITHUB_API_BASE}/repos/{config.repo}/issues?{query}"
        page_items = github_get_json(url, config.github_token, config.github_skip_ssl_verify)

        if not isinstance(page_items, list):
            raise RuntimeError("Unexpected GitHub API response")

        issues_on_page = 0
        for item in page_items:
            if not isinstance(item, dict):
                continue
            if "pull_request" in item:
                continue
            issues.append(item)
            issues_on_page += 1

        if len(page_items) < 100:
            break

        # Safety: avoid needless traffic when no real issues were found on this page.
        if issues_on_page == 0:
            break

    issues.sort(key=lambda item: str(item.get("created_at", "")))
    return issues


def build_issue_email(config: Config, issue: dict[str, Any]) -> EmailMessage:
    number = issue.get("number", "?")
    title = str(issue.get("title", "(no title)"))
    url = str(issue.get("html_url", ""))
    created_at = str(issue.get("created_at", ""))
    author = issue.get("user", {}).get("login", "unknown") if isinstance(issue.get("user"), dict) else "unknown"
    labels = ", ".join(
        label.get("name", "")
        for label in issue.get("labels", [])
        if isinstance(label, dict) and label.get("name")
    )
    preview = str(issue.get("body", "")).strip().replace("\r", " ").replace("\n", " ")
    preview = preview[:300] + "..." if len(preview) > 300 else preview

    message = EmailMessage()
    message["Subject"] = f"{config.subject_prefix} #{number} {title}"
    message["From"] = config.email_from
    message["To"] = ", ".join(config.email_to)
    message.set_content(
        "\n".join(
            [
                f"New open '{config.label}' issue detected in {config.repo}",
                "",
                f"Issue: #{number} {title}",
                f"Author: {author}",
                f"Created: {created_at}",
                f"Labels: {labels or config.label}",
                f"URL: {url}",
                "",
                "Body preview:",
                preview or "(empty)",
            ]
        )
    )
    return message


def send_email(config: Config, message: EmailMessage) -> None:
    if config.smtp_use_ssl:
        context = ssl_context(config.smtp_skip_ssl_verify)
        with smtplib.SMTP_SSL(config.smtp_host, config.smtp_port, context=context, timeout=30) as server:
            if config.smtp_username and config.smtp_password:
                server.login(config.smtp_username, config.smtp_password)
            server.send_message(message)
        return

    with smtplib.SMTP(config.smtp_host, config.smtp_port, timeout=30) as server:
        server.ehlo()
        if config.smtp_use_tls:
            context = ssl_context(config.smtp_skip_ssl_verify)
            server.starttls(context=context)
            server.ehlo()
        if config.smtp_username and config.smtp_password:
            server.login(config.smtp_username, config.smtp_password)
        server.send_message(message)


def is_prebaseline_and_stale(issue: dict[str, Any], baseline_utc: str) -> bool:
    if not baseline_utc:
        return False
    created_at = issue.get("created_at")
    updated_at = issue.get("updated_at")
    if not isinstance(created_at, str) or not isinstance(updated_at, str):
        return False
    try:
        created_dt = parse_github_timestamp(created_at)
        updated_dt = parse_github_timestamp(updated_at)
        baseline_dt = parse_github_timestamp(baseline_utc)
    except ValueError:
        return False
    return created_dt <= baseline_dt and updated_dt <= baseline_dt


def process_poll_cycle(config: Config, state: State) -> None:
    issues = fetch_open_labeled_issues(config)
    if not state.initialized:
        state.initialized = True
        state.baseline_utc = utc_now_iso()
        for issue in issues:
            issue_id = issue.get("id")
            if isinstance(issue_id, int):
                state.seen_issue_ids.add(issue_id)
        logging.info(
            "Baseline created with %d open '%s' issues. Existing issues were skipped.",
            len(issues),
            config.label,
        )
        return

    unseen: list[dict[str, Any]] = []
    for issue in issues:
        issue_id = issue.get("id")
        if not isinstance(issue_id, int):
            continue
        if issue_id in state.seen_issue_ids:
            continue
        unseen.append(issue)

    if not unseen:
        logging.debug("No new open '%s' issues detected.", config.label)
        return

    sent = 0
    skipped_old = 0
    failed_issue_ids: set[int] = set()

    for issue in unseen:
        issue_id = issue.get("id")
        if not isinstance(issue_id, int):
            continue

        if not config.bootstrap_notify and is_prebaseline_and_stale(issue, state.baseline_utc):
            state.seen_issue_ids.add(issue_id)
            skipped_old += 1
            continue

        try:
            message = build_issue_email(config, issue)
            send_email(config, message)
            state.seen_issue_ids.add(issue_id)
            sent += 1
            logging.info("Email alert sent for issue #%s.", issue.get("number", "?"))
        except Exception as exc:  # noqa: BLE001
            failed_issue_ids.add(issue_id)
            logging.error("Failed to send alert for issue #%s: %s", issue.get("number", "?"), exc)

    # Mark all currently visible, non-failed issues as seen to avoid repeats.
    for issue in issues:
        issue_id = issue.get("id")
        if isinstance(issue_id, int) and issue_id not in failed_issue_ids:
            state.seen_issue_ids.add(issue_id)

    if skipped_old:
        logging.info("Skipped %d pre-baseline issue(s).", skipped_old)
    if sent:
        logging.info("Sent %d new issue alert(s).", sent)


def sleep_with_stop(seconds: int) -> None:
    end_time = time.monotonic() + seconds
    while not STOP_REQUESTED and time.monotonic() < end_time:
        time.sleep(0.25)


def run() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()

    try:
        config = build_config(args)
    except Exception as exc:  # noqa: BLE001
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    state = load_state(config.state_file, config.repo, config.label)

    logging.info(
        "Starting watcher for %s label=%s interval=%ss",
        config.repo,
        config.label,
        config.poll_interval_seconds,
    )

    while not STOP_REQUESTED:
        try:
            process_poll_cycle(config, state)
            save_state(config.state_file, state)
        except HTTPError as exc:
            logging.error("GitHub API HTTP error: %s", exc)
        except URLError as exc:
            logging.error("Network error: %s", exc)
        except Exception as exc:  # noqa: BLE001
            logging.exception("Unexpected error in watcher loop: %s", exc)

        if config.once:
            break
        sleep_with_stop(config.poll_interval_seconds)

    logging.info("Watcher stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(run())
