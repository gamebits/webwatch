# Page Change Detector

A lightweight CLI tool to monitor web pages for visible content updates and HTTP header modifications. It stores snapshots in a local SQLite database, compares incoming fetches against previous states, and outputs status updates or unified diffs.

---

## Features

* **Visible Text Extraction:** Strips scripts, styling, meta tags, and markup to track actual textual content changes without false positives from dynamic nonces or tokens.
* **HTTP Header Tracking:** Monitors key caching and date headers (`Last-Modified`, `ETag`, `Content-Length`, `Content-Type`).
* **Single & Batch Processing:** Process a single URL or a full CSV list.
* **Diff Output:** Inspect exact line-by-line additions and deletions for text and headers with the `--diff` flag.
* **Local SQLite Storage:** Self-contained database requiring zero external database services.

---

## Installation

### 1. Requirements
* Python 3.8+
* `requests`
* `beautifulsoup4`

### 2. Install Dependencies

```bash
pip install requests beautifulsoup4
```

### 3. Make the Script Executable

```bash
chmod +x pagechange.py
```

---

## Usage

### Monitor a Single URL

Save a new snapshot or check status against the existing snapshot:

```bash
./pagechange.py -u https://example.com
```

Output if unchanged:
```text
[UNCHANGED ] https://example.com
```

Output if modified:
```text
[MODIFIED  ] https://example.com
```

### Display Diffs

Pass `--diff` to print unified diffs whenever a page or header change is detected:

```bash
./pagechange.py -u https://example.com --diff
```

Example diff output:
```text
[MODIFIED  ] https://example.com

  --- Header Differences ---
  --- previous_headers
  +++ current_headers
  @@ -1,4 +1,4 @@
   {
  -  "etag": "\"610214-4f23b\"",
  +  "etag": "\"610214-4f25c\"",
     "last-modified": "Wed, 21 Aug 2026 12:00:00 GMT"
   }

  --- Visible Content Differences ---
  --- previous_content
  +++ current_content
  @@ -4,3 +4,3 @@
   Welcome to our website.
  -Registration deadline: August 20, 2026
  +Registration deadline: September 01, 2026
   Contact us for more details.
------------------------------------------------------------
```

### Batch Check via CSV

Pass a CSV file containing URLs in the first column:

```bash
./pagechange.py -c urls.csv
```

Example `urls.csv`:
```csv
https://example.com/about
https://example.com/pricing
https://example.com/terms
```

*(Note: Header rows named `url`, `urls`, `link`, or `links` are automatically skipped.)*

### Custom Database Path

By default, data is saved to `snapshots.db` in the working directory. Specify a custom location using `--db`:

```bash
./pagechange.py -c urls.csv --db /path/to/custom_snapshots.db
```

---

## CLI Options Reference

| Flag | Argument | Description |
| :--- | :--- | :--- |
| `-u`, `--url` | `<string>` | Target single URL to inspect. |
| `-c`, `--csv` | `<path>` | Path to CSV file containing a single column of URLs. |
| `--diff` | *None* | Output line-by-line unified diffs when modifications are detected. |
| `--db` | `<path>` | Path to SQLite database file *(default: `snapshots.db`)*. |
| `-h`, `--help` | *None* | Show command-line help message and exit. |

---

## Status Indicators

* `[NEW       ]` First time processing the URL; initial snapshot created.
* `[UNCHANGED ]` Visible content and monitored headers match the saved snapshot.
* `[MODIFIED  ]` Content or tracked headers have changed since the last check.
* `[ERROR     ]` Network issue, timeout, HTTP error, or invalid URL.
