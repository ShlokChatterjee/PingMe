"""`python -m pingme` command line."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pingme",
        description="PingMe: Moodle and course-email briefs for one UPEI student.",
    )
    parser.add_argument("--env-file", default=".env", help="path to the .env file")
    parser.add_argument("--config", default="config.yaml", help="path to config.yaml")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    sub.add_parser("run", help="start the scheduler (ingestion every few hours, briefs)")

    ingest = sub.add_parser("ingest", help="run ingestion")
    ingest.add_argument("--once", action="store_true", help="run one cycle and exit")

    brief = sub.add_parser("brief", help="build and send a brief now")
    brief.add_argument("kind", choices=["daily", "weekly"])
    brief.add_argument("--dry-run", action="store_true", help="print it instead of sending")

    relogin = sub.add_parser("relogin", help="open a visible browser to log in to Moodle")
    relogin.add_argument("--output", help="where to save the session file")

    sub.add_parser("senders", help="print the sender list for the Outlook redirect rule")

    allow = sub.add_parser("allowlist", help="manage extra relevant senders")
    allow_sub = allow.add_subparsers(dest="action", metavar="ACTION", required=True)
    add = allow_sub.add_parser("add", help="add an address or domain")
    add.add_argument("pattern", help="an address (prof@upei.ca) or a domain (upei.ca)")
    add.add_argument("--label", help="label shown in briefs, e.g. 'co-op office'")
    remove = allow_sub.add_parser("remove", help="remove an entry")
    remove.add_argument("pattern")
    allow_sub.add_parser("list", help="list entries")

    grades = sub.add_parser("grades", help="grade weights from course outlines")
    grades_sub = grades.add_subparsers(dest="action", metavar="ACTION", required=True)
    gimport = grades_sub.add_parser("import", help="extract and confirm grade weights")
    gimport.add_argument("--course", help="only this course")
    gimport.add_argument("--file", help="use this outline file instead of fetching")
    grades_sub.add_parser("show", help="show stored grade weights")

    chat = sub.add_parser("chat", help="ask questions about your courses")
    chat.add_argument("--redact", action="store_true", help="hide email bodies from the model")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    print(f"'{args.command}' is not implemented yet.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
