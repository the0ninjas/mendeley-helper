# Mendeley Folder → Excel Automation

Automates pulling metadata for new papers added to a specific Mendeley folder and appending them to an Excel file, with deduplication. Uses the Mendeley REST API per the OpenAPI docs: [Mendeley API OpenAPI](https://api.mendeley.com/apidocs/openapi).

## Features

- Polls a target Mendeley folder and detects newly added documents
- Fetches full metadata and normalizes it into consistent columns
- Appends to Excel with deduplication (by DOI, fallback MendeleyID)
- Robust token refresh, retries/backoff, and safe writes

## Requirements

- Python 3.9+
- A Mendeley API app (client id/secret)
- Network access to `https://api.mendeley.com`

Install dependencies:

```bash
pip install -r requirements.txt
# or on Windows with py launcher:
py -m pip install -r requirements.txt
```

## Configuration

For open-source users, copy the template and edit your local config. The template is safe to commit; your real config is ignored by Git.

```bash
cp config/settings.template.json config/settings.json
# on Windows PowerShell
Copy-Item config/settings.template.json config/settings.json
```

Edit `config/settings.json`:

- `client_id`: your Mendeley app client id
- `client_secret`: your Mendeley app client secret
- `redirect_uri`: e.g. `http://localhost:53682/callback` (must match your app settings)
- `target_group_id`: optional; set when the folder is inside a group (preferred)
- `target_group_name`: optional; if `target_group_id` is not set, resolve by name
- `target_folder_id`: optional; if set, preferred over `target_folder_name`
- `target_folder_name`: name of the folder to watch (e.g. `To Read`)
- `excel_path`: path to the output Excel file
- `sheet_name`: Excel sheet name (default `Papers`)
- `poll_interval_seconds`: how often to poll (default `60`)
- `refresh_token`: will be filled after auth setup

Example:

```json
{
  "client_id": "YOUR_CLIENT_ID",
  "client_secret": "YOUR_CLIENT_SECRET",
  "redirect_uri": "http://localhost:53682/callback",
  "target_group_id": "",
  "target_group_name": "My Research Group",
  "target_folder_id": "",
  "target_folder_name": "To Read",
  "excel_path": "C:/path/to/mendeley_library.xlsx",
  "sheet_name": "Papers",
  "poll_interval_seconds": 60,
  "refresh_token": ""
}
```

## Create a Mendeley application (client id/secret)

Follow these steps to obtain your credentials. See the official walk-through for general API usage and auth context: [Mendeley API Walk-through](https://dev.mendeley.com/getting_started/walk_through.html).

1. Sign in to the Mendeley Developer portal.
2. Create a new application, give it a recognizable name (e.g., "Mendeley Folder to Excel").
3. Set the Redirect URI to your local callback used by this tool:
   - Generic: `http://localhost:<port>/callback`
   - Example (used by this repo): `http://localhost:53682/callback`
4. Save and copy the `client_id` and `client_secret`.
5. Place them into `config/settings.json` using the template above.

Notes:
- Keep `client_secret` private; do not commit it. This repo’s `.gitignore` excludes `config/settings.json`.
- The script will perform OAuth and persist the `refresh_token` locally after setup.

## One-time OAuth Setup

This captures the `refresh_token` for unattended use.

```bash
python scripts/mendeley_to_excel.py --setup-auth
# or
py scripts\mendeley_to_excel.py --setup-auth
```

- A browser window will open. Sign in and approve access.
- On success, the `refresh_token` is persisted into `config/settings.json`.

## Run the Poller

```bash
python scripts/mendeley_to_excel.py --run --log-level INFO
# or
py scripts\mendeley_to_excel.py --run --log-level INFO
```

Behavior:
- Runs once on-demand:
  - If `target_group_id`/`target_group_name` set, resolves the group first
  - Resolves `target_folder_id` (preferred) or `target_folder_name` to a folder id
  - Lists documents in the folder, compares with `data/state.json`
  - Fetches metadata for new documents and appends rows to the Excel file
  - Updates `data/state.json` with seen ids and timestamp

Continuous mode (optional):

```bash
python scripts/mendeley_to_excel.py --run-loop --log-level INFO
# or
py scripts\mendeley_to_excel.py --run-loop --log-level INFO
```

Stop with Ctrl+C (the script exits cleanly and saves state).

## Excel Schema & Dedup

Columns (in order):

- Title, Authors, Year, DOI, Journal, URL, Abstract, Tags, MendeleyID, Folder, DateAdded

- Folder column shows the full path from the selected root (e.g., `MyLibrary/Intervention`). If a document exists in multiple subfolders, paths are joined with ` ; `.

Deduplication:

- Primary: DOI (case-insensitive, normalized)
- Fallback: MendeleyID, when DOI is missing

## Windows Task Scheduler (Optional)

To run automatically at logon:

1. Open Task Scheduler → Create Task
2. General: Name “Mendeley to Excel”
3. Triggers: “At log on”
4. Actions:
   - Program/script: `C:\Windows\py.exe` (or your Python path)
   - Add arguments: `scripts\mendeley_to_excel.py --run --log-level INFO`
   - Start in: your repo folder (e.g., `C:\path\to\mendeley-helper`)
5. Save

## Troubleshooting

- 401 Unauthorized: ensure `client_id`, `client_secret`, and run `--setup-auth` again
- 429 Too Many Requests: the script backs off automatically; reduce poll frequency if frequent
- Folder not found: verify `target_folder_name` exactly matches. If inside a group, set `target_group_id` (preferred) or `target_group_name`.
- Excel locked: close the workbook while the script writes, or let it run unattended
- SSL/Proxy issues: ensure your environment can reach `https://api.mendeley.com`

## Notes

- The script uses `Accept: application/vnd.mendeley-document.1+json` for documents and follows pagination via `Link` headers per the API.
- API reference: [Mendeley API OpenAPI](https://api.mendeley.com/apidocs/openapi)

## Project Layout

- `scripts/mendeley_to_excel.py`: main script
- `config/settings.json`: configuration (contains secrets; kept private by `.gitignore`)
- `config/settings.template.json`: safe template you can commit and copy locally
- `data/state.json`: checkpoint of seen docs and last check time
- `requirements.txt`: dependencies

## Security / Secrets

- Do not commit `config/settings.json` or any access tokens.
- The `.gitignore` provided ignores `config/settings.json`, `data/state.json`, and Excel files (`*.xlsx`).
- Review Mendeley API terms before distribution or production use.

## License

Choose and add a license file (e.g., MIT or Apache-2.0) before publishing.


