#!/usr/bin/env python3
"""Pull a Gmail inbox over IMAP and write each new message as a .txt file.

Run manually. Configuration is read from a .env file sitting next to this
script (see .env.example). All three of these MUST be set, either in .env
or as real environment variables (real env wins over .env):

    GMAIL_USER             - the Gmail address
    GMAIL_APP_PASSWORD     - a Google "App Password" (NOT your normal password)
                             https://myaccount.google.com/apppasswords
    ROBOMOTHER_INBOX_DIR   - directory where exported .txt files are written

The script tracks already-exported messages by Message-ID in a local JSON
state file, so re-running is safe and only writes new messages. The mailbox
is opened read-only, so nothing in Gmail is modified (no flags, no labels).
"""

from __future__ import annotations

import argparse
import email
import email.policy
import hashlib
import imaplib
import json
import os
import re
import sys
from datetime import timezone
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from pathlib import Path

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993
DEFAULT_ENV_FILE = Path(__file__).resolve().parent / ".env"


def load_dotenv(path: Path) -> bool:
    """Populate os.environ from a KEY=VALUE file. Real env vars are not overwritten.

    Supports: blank lines, # comments, optional `export ` prefix, and single-
    or double-quoted values. Returns True if the file was found and read.
    """
    if not path.exists():
        return False
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value
    return True


def decode_str(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def get_plain_body(msg) -> str:
    """Return the message's plain-text body, falling back to stripped HTML."""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() != "text/plain":
                continue
            if "attachment" in (part.get("Content-Disposition") or "").lower():
                continue
            return _part_text(part)
        for part in msg.walk():
            if part.get_content_type() != "text/html":
                continue
            if "attachment" in (part.get("Content-Disposition") or "").lower():
                continue
            html = _part_text(part)
            return re.sub(r"<[^>]+>", "", html)
        return ""
    return _part_text(msg)


def _part_text(part) -> str:
    try:
        return part.get_content()
    except Exception:
        payload = part.get_payload(decode=True) or b""
        charset = part.get_content_charset() or "utf-8"
        return payload.decode(charset, errors="replace")


def list_attachments(msg) -> list[str]:
    if not msg.is_multipart():
        return []
    names: list[str] = []
    for part in msg.walk():
        disposition = (part.get("Content-Disposition") or "").lower()
        filename = part.get_filename()
        if filename and ("attachment" in disposition or "inline" in disposition or part.get_content_maintype() != "text"):
            names.append(decode_str(filename))
    return names


def sanitize_for_filename(value: str, max_len: int = 60) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._-")
    return cleaned[:max_len] or "msg"


def message_id_for(msg) -> str:
    mid = msg.get("Message-ID") or msg.get("Message-Id")
    if mid:
        return mid.strip()
    raw = "|".join([
        msg.get("Subject") or "",
        msg.get("Date") or "",
        msg.get("From") or "",
    ])
    return "synth-" + hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()


def load_state(path: Path) -> set[str]:
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text())
        return set(data.get("processed", []))
    except Exception as e:
        print(f"WARNING: state file {path} unreadable ({e}); starting fresh.", file=sys.stderr)
        return set()


def save_state(path: Path, processed: set[str]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps({"processed": sorted(processed)}, indent=2))
    tmp.replace(path)


def build_filename(msg, mid: str) -> str:
    date_hdr = msg.get("Date")
    ts = "no-date"
    if date_hdr:
        try:
            dt = parsedate_to_datetime(date_hdr)
            if dt is not None:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ts = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
        except Exception:
            pass
    subj_slug = sanitize_for_filename(decode_str(msg.get("Subject")), max_len=40)
    mid_slug = sanitize_for_filename(mid.strip("<>"), max_len=40)
    return f"{ts}__{subj_slug}__{mid_slug}.txt"


def write_message(out_dir: Path, msg) -> Path:
    mid = message_id_for(msg)
    filename = build_filename(msg, mid)
    path = out_dir / filename

    headers = [
        ("From", decode_str(msg.get("From"))),
        ("To", decode_str(msg.get("To"))),
    ]
    cc = decode_str(msg.get("Cc"))
    if cc:
        headers.append(("Cc", cc))
    headers.extend([
        ("Subject", decode_str(msg.get("Subject"))),
        ("Date", msg.get("Date") or ""),
        ("Message-ID", mid),
    ])
    attachments = list_attachments(msg)
    if attachments:
        headers.append(("Attachments", ", ".join(attachments)))

    body = (get_plain_body(msg) or "").rstrip() + "\n"
    rendered = "\n".join(f"{k}: {v}" for k, v in headers) + "\n\n" + body
    path.write_text(rendered, encoding="utf-8")
    return path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--env-file",
        default=str(DEFAULT_ENV_FILE),
        help=f"Path to .env file (default: {DEFAULT_ENV_FILE}).",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Override ROBOMOTHER_INBOX_DIR for this run.",
    )
    parser.add_argument(
        "--state-file",
        default=None,
        help="Override ROBOMOTHER_STATE_FILE for this run (default: ./state.json next to the script).",
    )
    parser.add_argument(
        "--mailbox",
        default="INBOX",
        help='IMAP folder to scan (default: "INBOX"). Use "[Gmail]/All Mail" for the full archive.',
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Stop after writing this many new messages (useful for first-run testing).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Connect and report what would be written, but don't write files or update state.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    env_path = Path(args.env_file).expanduser().resolve()
    loaded = load_dotenv(env_path)
    if not loaded and env_path == DEFAULT_ENV_FILE.resolve():
        print(
            f"WARNING: no .env file at {env_path}. Copy .env.example to .env and fill it in.",
            file=sys.stderr,
        )

    user = os.environ.get("GMAIL_USER")
    pw = os.environ.get("GMAIL_APP_PASSWORD")
    inbox_dir = args.output_dir or os.environ.get("ROBOMOTHER_INBOX_DIR")

    missing = [
        name for name, val in (
            ("GMAIL_USER", user),
            ("GMAIL_APP_PASSWORD", pw),
            ("ROBOMOTHER_INBOX_DIR", inbox_dir),
        ) if not val
    ]
    if missing:
        print(
            "ERROR: missing required setting(s): " + ", ".join(missing)
            + f". Set them in {env_path} (see .env.example) or as environment variables.",
            file=sys.stderr,
        )
        return 2

    state_file = args.state_file or os.environ.get("ROBOMOTHER_STATE_FILE") or str(Path(__file__).resolve().parent / "state.json")

    out_dir = Path(inbox_dir).expanduser().resolve()
    state_path = Path(state_file).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    state_path.parent.mkdir(parents=True, exist_ok=True)

    processed = load_state(state_path)
    print(f"Connecting to {IMAP_HOST} as {user} (state has {len(processed)} known messages)...")

    written = 0
    skipped_already = 0
    fetch_failures = 0

    with imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT) as M:
        try:
            M.login(user, pw)
        except imaplib.IMAP4.error as e:
            print(f"ERROR: IMAP login failed: {e}", file=sys.stderr)
            print("Confirm GMAIL_APP_PASSWORD is a Google App Password, not your account password.", file=sys.stderr)
            return 3

        typ, _ = M.select(args.mailbox, readonly=True)
        if typ != "OK":
            print(f"ERROR: cannot select mailbox {args.mailbox!r}", file=sys.stderr)
            return 3

        typ, data = M.uid("SEARCH", None, "ALL")
        if typ != "OK":
            print("ERROR: IMAP SEARCH failed", file=sys.stderr)
            return 3
        uids = data[0].split() if data and data[0] else []
        print(f"Found {len(uids)} messages in {args.mailbox!r}.")

        for uid in uids:
            if args.limit is not None and written >= args.limit:
                break
            typ, msg_data = M.uid("FETCH", uid, "(RFC822)")
            if typ != "OK" or not msg_data or not msg_data[0]:
                fetch_failures += 1
                print(f"  skip uid={uid.decode()} (fetch failed)", file=sys.stderr)
                continue
            raw = msg_data[0][1]
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            mid = message_id_for(msg)
            if mid in processed:
                skipped_already += 1
                continue
            subject = decode_str(msg.get("Subject")) or "(no subject)"
            if args.dry_run:
                print(f"  [dry-run] would write: {subject!r} (mid={mid})")
            else:
                path = write_message(out_dir, msg)
                processed.add(mid)
                print(f"  wrote {path.name}")
            written += 1

        if not args.dry_run and written > 0:
            save_state(state_path, processed)

    verb = "would write" if args.dry_run else "wrote"
    print(
        f"Done. {verb} {written} new messages; "
        f"skipped {skipped_already} already-processed; "
        f"{fetch_failures} fetch failures."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
