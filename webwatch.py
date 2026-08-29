#!/usr/bin/env python3
"""CLI tool to monitor visible web page text and HTTP header modifications."""

import argparse
import csv
import difflib
import json
import os
import sqlite3
import sys
from urllib.parse import urlparse
import requests
from bs4 import BeautifulSoup

DB_NAME = "snapshots.db"


def init_db(db_path: str = DB_NAME) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS snapshots (
                url TEXT PRIMARY KEY,
                last_checked TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                headers_json TEXT,
                visible_text TEXT
            )
            """
        )
    return conn


def extract_visible_text(html: str) -> str:
    """Extract clean, normalized visible text by stripping non-content tags."""
    soup = BeautifulSoup(html, "html.parser")
    for element in soup(["script", "style", "head", "title", "meta", "noscript", "svg"]):
        element.extract()
    text = soup.get_text(separator="\n")
    # Normalize consecutive empty lines
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def extract_tracked_headers(headers: requests.structures.CaseInsensitiveDict) -> dict:
    """Filter headers relevant to content modification."""
    tracked_keys = ["last-modified", "etag", "content-length", "content-type"]
    return {k: headers[k] for k in tracked_keys if k in headers}


def fetch_url(url: str):
    """Fetch URL and return status code, relevant headers, and visible text."""
    if not urlparse(url).scheme:
        url = "https://" + url

    try:
        response = requests.get(url, timeout=15)
        response.raise_for_status()
        headers = extract_tracked_headers(response.headers)
        visible_text = extract_visible_text(response.text)
        return True, url, headers, visible_text, None
    except Exception as e:
        return False, url, {}, "", str(e)


def process_url(conn: sqlite3.Connection, url: str, show_diff: bool = False):
    success, normalized_url, headers, text, error = fetch_url(url)

    if not success:
        print(f"[{'ERROR':<10}] {url} -> {error}")
        return

    cursor = conn.cursor()
    cursor.execute("SELECT headers_json, visible_text FROM snapshots WHERE url = ?", (normalized_url,))
    row = cursor.fetchone()

    headers_str = json.dumps(headers, sort_keys=True, indent=2)

    if row is None:
        # First-time snapshot
        with conn:
            conn.execute(
                """
                INSERT INTO snapshots (url, last_checked, headers_json, visible_text)
                VALUES (?, CURRENT_TIMESTAMP, ?, ?)
                """,
                (normalized_url, headers_str, text),
            )
        print(f"[{'NEW':<10}] {normalized_url} (Snapshot created)")
        return

    old_headers_str, old_text = row
    old_headers = json.loads(old_headers_str) if old_headers_str else {}

    headers_changed = headers != old_headers
    text_changed = text != old_text

    if not headers_changed and not text_changed:
        print(f"[{'UNCHANGED':<10}] {normalized_url}")
        with conn:
            conn.execute("UPDATE snapshots SET last_checked = CURRENT_TIMESTAMP WHERE url = ?", (normalized_url,))
        return

    # Page has modified
    status_label = "MODIFIED"
    print(f"[{status_label:<10}] {normalized_url}")

    if show_diff:
        if headers_changed:
            print("\n  --- Header Differences ---")
            header_diff = difflib.unified_diff(
                old_headers_str.splitlines(keepends=True),
                headers_str.splitlines(keepends=True),
                fromfile="previous_headers",
                tofile="current_headers",
            )
            print("  " + "".join(header_diff).replace("\n", "\n  "))

        if text_changed:
            print("\n  --- Visible Content Differences ---")
            text_diff = difflib.unified_diff(
                old_text.splitlines(keepends=True),
                text.splitlines(keepends=True),
                fromfile="previous_content",
                tofile="current_content",
                n=2,
            )
            print("  " + "".join(text_diff).replace("\n", "\n  "))
        print("-" * 60)

    # Update to newest snapshot
    with conn:
        conn.execute(
            """
            UPDATE snapshots 
            SET last_checked = CURRENT_TIMESTAMP, headers_json = ?, visible_text = ?
            WHERE url = ?
            """,
            (headers_str, text, normalized_url),
        )


def main():
    parser = argparse.ArgumentParser(description="Track visible web page modifications and header changes.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("-u", "--url", help="Single URL to monitor")
    group.add_argument("-c", "--csv", help="Path to CSV file containing a single column of URLs")

    parser.add_argument("--diff", action="store_true", help="Display unified diff of changes if modified")
    parser.add_argument("--db", default=DB_NAME, help=f"Custom SQLite database path (default: {DB_NAME})")

    args = parser.parse_args()
    conn = init_db(args.db)

    try:
        if args.url:
            process_url(conn, args.url.strip(), show_diff=args.diff)
        elif args.csv:
            if not os.path.isfile(args.csv):
                print(f"Error: CSV file '{args.csv}' not found.", file=sys.stderr)
                sys.exit(1)

            with open(args.csv, mode="r", encoding="utf-8-sig") as f:
                reader = csv.reader(f)
                for row in reader:
                    if row and row[0].strip():
                        target_url = row[0].strip()
                        if target_url.lower() in ("url", "urls", "link", "links"):
                            continue  # Skip common single-column headers
                        process_url(conn, target_url, show_diff=args.diff)
    finally:
        conn.close()


if __name__ == "__main__":
    main()