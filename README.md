# Page Change Detector

`webwatch.py` is a lightweight CLI tool that monitors web pages for visible-text updates and HTTP header changes. It stores the latest snapshot in SQLite and can print unified diffs.

## Table of Contents

- [Features](#features)
- [Prerequisites](#prerequisites)
- [Installation](#installation)
- [Usage](#usage)
- [CLI options](#cli-options)
- [Safety and behavior](#safety-and-behavior)
- [Status and exit codes](#status-and-exit-codes)
- [Troubleshooting](#troubleshooting)

## Features

- **Normalized text monitoring:** Ignores scripts, styles, metadata, SVG, templates, and common hidden elements while preserving line-oriented text for readable diffs.
- **Header monitoring:** Detects changes to `Content-Type` and `Content-Length`. `ETag` and `Last-Modified` are saved but don't count as changes on their own.
- **Conditional requests:** Reuses saved `ETag` and `Last-Modified` values to avoid downloading unchanged pages.
- **Single and batch processing:** Monitor one URL or URLs in the first column of a CSV file.
- **Unified diffs:** Use `--diff` to inspect header and text changes.
- **Local storage:** Uses SQLite and requires no external database service.

## Prerequisites

- Python 3.8 or newer
- Network access to the public HTTP(S) pages you want to monitor
- The `requests` and `beautifulsoup4` packages

## Installation

Install the dependencies into a project-local virtual environment. This works with Homebrew and other "externally managed" Python installations, which block system-wide `pip install`.

1. Create and activate a virtual environment in the project folder:

   ```bash
   python3 -m venv .venv          # creates .venv/ (already ignored by git)
   source .venv/bin/activate      # use this Python for the current shell
   ```

2. Install the dependencies:

   ```bash
   python3 -m pip install -r requirements.txt   # installs requests and beautifulsoup4
   ```

3. Make the script executable:

   ```bash
   chmod +x webwatch.py
   ```

4. Confirm that the command is available:

   ```bash
   ./webwatch.py --help
   ```

You don't need to activate the environment to run the script. If the dependencies are missing from the Python that launched it, `./webwatch.py` automatically re-runs itself with `.venv/bin/python`. You can also call that interpreter directly:

```bash
.venv/bin/python webwatch.py --csv urls.csv
```

## Usage

### Monitor one URL

The first run creates a snapshot. Later runs compare the current response with it:

```bash
./webwatch.py --url https://example.com
```

### Display changes

Use `--diff` to print unified diffs:

```bash
./webwatch.py --url https://example.com --diff
```

Example output:

```text
[MODIFIED  ] https://example.com/

  --- Visible Content Differences ---
  --- previous_content
  +++ current_content
  @@ -1 +1 @@
  -Registration deadline: August 20, 2026
  +Registration deadline: September 1, 2026
------------------------------------------------------------
```

### Check URLs from a CSV file

Put one URL in the first column of each row:

```csv
https://example.com/about
https://example.com/pricing
https://example.com/terms
```

Run the batch:

```bash
./webwatch.py --csv urls.csv
```

Header rows named `url`, `urls`, `link`, or `links` are skipped automatically.

### Choose a database and safety limits

Snapshots are stored in `snapshots.db` in the current directory by default:

```bash
./webwatch.py \
  --csv urls.csv \
  --db /path/to/custom_snapshots.db \
  --max-response-bytes 5242880 \
  --timeout 20
```

This example uses a 5 MiB decompressed response limit and a 20-second overall timeout per URL.

## CLI options

| Flag | Argument | Description |
| --- | --- | --- |
| `-u`, `--url` | `<string>` | URL to inspect. |
| `-c`, `--csv` | `<path>` | CSV file containing URLs in its first column. |
| `--diff` | — | Print unified diffs when a modification is detected. |
| `--ignore-content-length` | — | Ignore `Content-Length` changes when detecting modifications. |
| `--db` | `<path>` | SQLite database path. Default: `snapshots.db`. |
| `--max-response-bytes` | `<integer>` | Maximum decompressed response size. Default: 10 MiB. |
| `--timeout` | `<seconds>` | Overall timeout per URL. Default: 30 seconds. |
| `-h`, `--help` | — | Show command-line help. |

## Safety and behavior

- Only `http` and `https` URLs are accepted.
- URLs containing embedded credentials are rejected and credentials are not printed in errors.
- Hostnames and every redirect target must resolve to public addresses. Loopback, private, link-local, reserved, and other non-public targets are rejected.
- Redirects are followed manually, with a maximum of five redirects.
- Responses are streamed and limited to 10 MiB by default. The limit applies after decompression.
- Only text-like response types are processed. Other content types are reported as errors.
- URL fragments are discarded because they are not sent to the server. Common URL variations are normalized, and redirect aliases are stored to avoid duplicate snapshots.
- `ETag` and `Last-Modified` are cache validators, not change signals. Many sites behind load balancers or CDNs return different values on every request, so `webwatch.py` uses them only for conditional requests and ignores their differences when comparing.
- A change to `Content-Type` or `Content-Length` alone counts as `MODIFIED`. `Content-Length` can change when a server changes compression or transfer details even if the text is unchanged; pass `--ignore-content-length` to exclude it from detection.
- Text extraction is an approximation of browser-visible text. It does not execute JavaScript or evaluate external CSS.
- A successful `200` response is treated as page content. Site-specific bot or challenge pages cannot be reliably distinguished from legitimate HTML, so review unexpected diffs before accepting them as a new baseline.

The processing flow is:

```mermaid
flowchart TD
    A[Read URL] --> B[Normalize and validate]
    B --> C[Conditional HTTP request]
    C --> D{Response valid and bounded?}
    D -- No --> E[Report error; keep snapshot]
    D -- Yes --> F[Extract text and headers]
    F --> G[Compare with SQLite snapshot]
    G --> H[Print status and optional diff]
    H --> I[Save current snapshot]
```

## Status and exit codes

- `[NEW]` — First successful snapshot for the URL.
- `[UNCHANGED]` — Text and tracked headers match the saved snapshot.
- `[MODIFIED]` — Text or tracked headers changed.
- `[ERROR]` — Invalid URL, blocked network target, timeout, HTTP error, unsupported content, or malformed snapshot.
- Exit code `0` means every processed URL succeeded. Exit code `1` means at least one URL or the CSV/database operation failed.

## Troubleshooting

### `error: externally-managed-environment` or `Missing dependency`

Your system Python blocks global package installs (PEP 668), or the project's `.venv` folder doesn't exist or is missing packages. Follow [Installation](#installation) to create `.venv` and install `requirements.txt` into it.

### `only http and https URLs are supported`

Use a complete HTTP(S) URL. For example, use `https://example.com:8443` instead of a custom protocol.

### `private, local, or reserved network targets are not allowed`

`webwatch.py` intentionally blocks localhost, private network ranges, link-local addresses, and cloud metadata endpoints. Use a publicly reachable monitoring endpoint if the page must be checked externally.

### Repeated modifications from headers

Run with `--diff` to identify the changing header. `ETag` and `Last-Modified` are already ignored for detection. If `Content-Length` keeps changing while the visible text stays the same, pass `--ignore-content-length`.

### A page is unexpectedly empty or different

The tool does not run JavaScript and does not render external CSS. Check whether the content is server-rendered, then review the response's content type and the diff before updating the baseline.
