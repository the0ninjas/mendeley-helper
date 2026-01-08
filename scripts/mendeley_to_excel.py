#!/usr/bin/env python3
import argparse
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Dict, Iterable, List, Optional, Set, Tuple

import pandas as pd
import requests
from dateutil import parser as dateparser


# API docs reference: https://api.mendeley.com/apidocs/openapi
MENDELEY_API_BASE = "https://api.mendeley.com"
OAUTH_AUTHORIZE_URL = f"{MENDELEY_API_BASE}/oauth/authorize"
OAUTH_TOKEN_URL = f"{MENDELEY_API_BASE}/oauth/token"

# Accept headers per API recommendations for documents endpoint
MENDELEY_DOCUMENT_ACCEPT = "application/vnd.mendeley-document.1+json"

DEFAULT_COLUMNS = [
    "Title",
    "Authors",
    "Year",
    "DOI",
    "Journal",
    "URL",
    "Abstract",
    "Tags",
    "MendeleyID",
    "Folder",
    "DateAdded",
]


def ensure_dirs():
    for d in ["config", "data", "scripts"]:
        os.makedirs(d, exist_ok=True)


def load_settings(path: str) -> Dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_settings(path: str, data: Dict) -> None:
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def load_state(path: str) -> Dict:
    if not os.path.exists(path):
        return {"seen_document_ids": [], "last_checked_at": None}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(path: str, state: Dict) -> None:
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, path)


class OAuthCallbackHandler(BaseHTTPRequestHandler):
    # Shared storage for the code
    authorization_code: Optional[str] = None
    error: Optional[str] = None

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        if "code" in params:
            OAuthCallbackHandler.authorization_code = params["code"][0]
            self._respond(200, "Authorization successful. You can close this window.")
        else:
            OAuthCallbackHandler.error = params.get("error", ["unknown_error"])[0]
            self._respond(400, f"Authorization failed: {OAuthCallbackHandler.error}")

    def log_message(self, format, *args):
        # Suppress server logs to stdout; rely on main logger
        logging.debug("OAuthCallbackHandler: " + format % args)

    def _respond(self, status: int, message: str):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(message.encode("utf-8"))


class MendeleyClient:
    def __init__(self, client_id: str, client_secret: str, redirect_uri: str, refresh_token: Optional[str] = None):
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.refresh_token = refresh_token
        self.access_token: Optional[str] = None
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "mendeley-helper/1.0"})

    def build_authorize_url(self, state: str = "state", scope: str = "all") -> str:
        params = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": scope,
            "state": state,
        }
        return f"{OAUTH_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"

    def exchange_code_for_tokens(self, code: str) -> Tuple[str, str]:
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }
        resp = self.session.post(OAUTH_TOKEN_URL, data=data, timeout=30)
        self._raise_for_status(resp)
        payload = resp.json()
        self.access_token = payload["access_token"]
        self.refresh_token = payload.get("refresh_token", self.refresh_token)
        return self.access_token, self.refresh_token

    def refresh_access_token(self) -> str:
        if not self.refresh_token:
            raise RuntimeError("Missing refresh_token; run --setup-auth first.")
        data = {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }
        resp = self.session.post(OAUTH_TOKEN_URL, data=data, timeout=30)
        self._raise_for_status(resp)
        payload = resp.json()
        self.access_token = payload["access_token"]
        self.refresh_token = payload.get("refresh_token", self.refresh_token)
        return self.access_token

    def _auth_headers(self) -> Dict[str, str]:
        if not self.access_token:
            # Attempt refresh on demand
            self.refresh_access_token()
        return {"Authorization": f"Bearer {self.access_token}"}

    def get(self, path: str, params: Optional[Dict] = None, headers: Optional[Dict] = None, accept: Optional[str] = None) -> requests.Response:
        url = f"{MENDELEY_API_BASE}{path}"
        req_headers = self._auth_headers().copy()
        if headers:
            req_headers.update(headers)
        if accept:
            req_headers["Accept"] = accept
        # Basic retry for transient errors and 429
        for attempt in range(5):
            resp = self.session.get(url, params=params, headers=req_headers, timeout=30)
            if resp.status_code in (429, 500, 502, 503, 504):
                wait = min(60, (2 ** attempt)) + (attempt * 0.1)
                logging.warning("GET %s -> %s; retrying in %.1fs", url, resp.status_code, wait)
                time.sleep(wait)
                continue
            if resp.status_code == 401:
                logging.info("Access token may be expired; refreshing...")
                self.refresh_access_token()
                req_headers = self._auth_headers().copy()
                if headers:
                    req_headers.update(headers)
                if accept:
                    req_headers["Accept"] = accept
                continue
            return resp
        return resp

    @staticmethod
    def _raise_for_status(resp: requests.Response):
        try:
            resp.raise_for_status()
        except requests.HTTPError as e:
            logging.error("HTTP error: %s; body=%s", e, resp.text[:1000])
            raise

    def paginate(self, path: str, params: Optional[Dict] = None, headers: Optional[Dict] = None, accept: Optional[str] = None) -> Iterable[Dict]:
        next_url = f"{MENDELEY_API_BASE}{path}"
        local_params = dict(params or {})
        req_headers = self._auth_headers().copy()
        if headers:
            req_headers.update(headers)
        if accept:
            req_headers["Accept"] = accept
        while next_url:
            for attempt in range(5):
                resp = self.session.get(next_url, params=local_params, headers=req_headers, timeout=30)
                if resp.status_code in (429, 500, 502, 503, 504):
                    wait = min(60, (2 ** attempt)) + (attempt * 0.1)
                    logging.warning("GET %s -> %s; retrying in %.1fs", next_url, resp.status_code, wait)
                    time.sleep(wait)
                    continue
                if resp.status_code == 401:
                    logging.info("Access token may be expired; refreshing...")
                    self.refresh_access_token()
                    req_headers = self._auth_headers().copy()
                    if headers:
                        req_headers.update(headers)
                    if accept:
                        req_headers["Accept"] = accept
                    continue
                self._raise_for_status(resp)
                break
            payload = resp.json()
            if isinstance(payload, list):
                for item in payload:
                    yield item
            else:
                # Some endpoints might return objects with 'items'
                items = payload.get("items", [])
                for item in items:
                    yield item
            # Parse Link header for next
            link = resp.headers.get("Link") or resp.headers.get("link")
            next_url = _parse_link_header_for_next(link)
            # After first page, params should not be sent when following absolute next_url
            local_params = None


def _parse_link_header_for_next(link_header: Optional[str]) -> Optional[str]:
    if not link_header:
        return None
    # Example: <https://api.mendeley.com/folders?marker=abc>; rel="next"
    parts = [p.strip() for p in link_header.split(",")]
    for p in parts:
        m = re.match(r'<([^>]+)>;\s*rel="next"', p)
        if m:
            return m.group(1)
    return None


def run_setup_auth(settings_path: str) -> None:
    settings = load_settings(settings_path)
    client = MendeleyClient(
        client_id=settings["client_id"],
        client_secret=settings["client_secret"],
        redirect_uri=settings["redirect_uri"],
        refresh_token=settings.get("refresh_token") or None,
    )
    parsed = urllib.parse.urlparse(settings["redirect_uri"])
    if parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1"):
        raise SystemExit("redirect_uri must be http://localhost:<port>/... for local setup.")
    port = parsed.port or 53682

    server = HTTPServer(("localhost", port), OAuthCallbackHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    logging.info("Started local HTTP server on http://localhost:%d for OAuth callback", port)

    url = client.build_authorize_url(state="mendeley-helper", scope="all")
    logging.info("Opening browser for authorization...")
    webbrowser.open(url)

    # Wait for callback
    for _ in range(600):  # up to 10 minutes
        if OAuthCallbackHandler.authorization_code or OAuthCallbackHandler.error:
            break
        time.sleep(1)
    server.shutdown()

    if OAuthCallbackHandler.error:
        raise SystemExit(f"Authorization failed: {OAuthCallbackHandler.error}")
    if not OAuthCallbackHandler.authorization_code:
        raise SystemExit("Authorization timed out without receiving code.")

    code = OAuthCallbackHandler.authorization_code
    access_token, refresh_token = client.exchange_code_for_tokens(code)
    logging.info("Obtained tokens; storing refresh_token in settings.")
    settings["refresh_token"] = refresh_token
    save_settings(settings_path, settings)
    logging.info("Setup complete.")


def resolve_group_id(client: MendeleyClient, group_name: str) -> Optional[str]:
    for group in client.paginate("/groups", accept="application/vnd.mendeley-group.1+json"):
        if not isinstance(group, dict):
            continue
        name = (group.get("name") or "").strip().lower()
        if name == group_name.strip().lower():
            return group.get("id") or group.get("group_id") or group.get("groupId")
    return None


def resolve_folder_id(client: MendeleyClient, folder_name: str, group_id: Optional[str]) -> Optional[str]:
    params = {"group_id": group_id} if group_id else None
    for folder in client.paginate("/folders", params=params, accept="application/vnd.mendeley-folder.1+json"):
        if not isinstance(folder, dict):
            continue
        name = (folder.get("name") or "").strip().lower()
        if name == folder_name.strip().lower():
            return folder.get("id")
    return None


def get_folder_name_by_id(client: MendeleyClient, folder_id: str) -> Optional[str]:
    resp = client.get(f"/folders/{folder_id}", accept="application/vnd.mendeley-folder.1+json")
    if resp.status_code == 404:
        return None
    client._raise_for_status(resp)
    data = resp.json()
    return (data.get("name") or "").strip() or None


def list_folders(client: MendeleyClient, group_id: Optional[str]) -> List[Dict]:
    params = {"group_id": group_id} if group_id else None
    folders: List[Dict] = []
    for f in client.paginate("/folders", params=params, accept="application/vnd.mendeley-folder.1+json"):
        if isinstance(f, dict):
            folders.append(f)
    return folders


def collect_descendant_folder_ids(client: MendeleyClient, root_folder_id: str, group_id: Optional[str]) -> List[str]:
    # Build a tree from all folders in scope (group or personal)
    all_folders = list_folders(client, group_id)
    id_to_children: Dict[str, List[str]] = {}
    for f in all_folders:
        fid = str(f.get("id"))
        pid = f.get("parent_id") or f.get("parentId")
        if pid:
            id_to_children.setdefault(str(pid), []).append(fid)
    # DFS from root to collect all descendant folder ids including root
    result: List[str] = []
    stack: List[str] = [root_folder_id]
    while stack:
        current = stack.pop()
        result.append(current)
        for child in id_to_children.get(current, []):
            stack.append(child)
    logging.debug("Folder subtree rooted at %s contains %d folder(s). First few: %s",
                  root_folder_id, len(result), ", ".join(result[:5]))
    return result


def list_folder_document_ids(client: MendeleyClient, folder_id: str) -> List[str]:
    ids: List[str] = []
    path = f"/folders/{folder_id}/documents"
    params = {"limit": 50}
    page_count = 0
    logging.debug("Listing documents via %s with params=%s (Accept=%s)", path, params, MENDELEY_DOCUMENT_ACCEPT)
    for item in client.paginate(path, params=params, accept=MENDELEY_DOCUMENT_ACCEPT):
        page_count += 1
        # Membership or full document payloads
        doc_id = (item.get("id") or item.get("document_id") or "").strip()
        if doc_id:
            ids.append(doc_id)
    if page_count:
        logging.debug("Folder documents listing returned %d items across pages. First few ids: %s",
                      len(ids), ", ".join(ids[:5]))
    # Fallback: some deployments may require filtering via /documents?folder_id=...
    if not ids:
        alt_path = "/documents"
        alt_params = {"folder_id": folder_id, "limit": 50}
        logging.debug("Primary listing empty; falling back to %s with params=%s (Accept=%s)",
                      alt_path, alt_params, MENDELEY_DOCUMENT_ACCEPT)
        page_count = 0
        for item in client.paginate(alt_path, params=alt_params, accept=MENDELEY_DOCUMENT_ACCEPT):
            page_count += 1
            doc_id = (item.get("id") or "").strip()
            if doc_id:
                ids.append(doc_id)
        if page_count:
            logging.debug("Fallback documents listing returned %d items across pages. First few ids: %s",
                          len(ids), ", ".join(ids[:5]))
    return ids


def fetch_document_metadata(client: MendeleyClient, document_id: str) -> Dict:
    resp = client.get(f"/documents/{document_id}", accept=MENDELEY_DOCUMENT_ACCEPT)
    client._raise_for_status(resp)
    return resp.json()


def normalize_document_row(doc: Dict, folder_name: str) -> Dict[str, Optional[str]]:
    title = doc.get("title") or ""
    year = None
    if doc.get("year"):
        year = str(doc.get("year"))
    elif doc.get("date"):
        try:
            year = str(dateparser.parse(doc["date"]).year)
        except Exception:
            year = None
    doi = normalize_doi(doc.get("identifiers", {}).get("doi") or doc.get("doi") or "")
    journal = ""
    if doc.get("type") == "journal":
        journal = (doc.get("source") or doc.get("journal") or "")
    else:
        journal = (doc.get("source") or "")
    url = doc.get("link") or first_url_from_links(doc.get("links") or [])
    abstract = doc.get("abstract") or ""
    tags = "; ".join([t for t in (doc.get("keywords") or []) if isinstance(t, str)]) or ""
    authors = format_authors(doc.get("authors") or [])
    mendeley_id = doc.get("id") or ""
    date_added = doc.get("created") or doc.get("last_modified") or ""
    return {
        "Title": title,
        "Authors": authors,
        "Year": year or "",
        "DOI": doi,
        "Journal": journal or "",
        "URL": url or "",
        "Abstract": abstract,
        "Tags": tags,
        "MendeleyID": mendeley_id,
        "Folder": folder_name,
        "DateAdded": date_added,
    }


def normalize_doi(doi: str) -> str:
    doi = (doi or "").strip()
    if doi.lower().startswith("https://doi.org/") or doi.lower().startswith("http://doi.org/"):
        doi = doi.split("/", 3)[-1] if "/" in doi else doi
    return doi.strip().lower()


def first_url_from_links(links: List[Dict]) -> Optional[str]:
    for l in links:
        if isinstance(l, dict) and l.get("type") == "web" and l.get("href"):
            return l["href"]
        if isinstance(l, dict) and l.get("href"):
            return l["href"]
    return None


def format_authors(authors: List[Dict]) -> str:
    formatted: List[str] = []
    for a in authors:
        if not isinstance(a, dict):
            continue
        first = (a.get("first_name") or a.get("firstName") or a.get("given") or "").strip()
        last = (a.get("last_name") or a.get("lastName") or a.get("family") or "").strip()
        if last and first:
            formatted.append(f"{last}, {first}")
        elif last:
            formatted.append(last)
        elif first:
            formatted.append(first)
    return "; ".join(formatted)


def append_rows_to_excel(excel_path: str, sheet_name: str, rows: List[Dict[str, str]]) -> None:
    os.makedirs(os.path.dirname(excel_path) or ".", exist_ok=True)
    new_df = pd.DataFrame(rows, columns=DEFAULT_COLUMNS)
    if os.path.exists(excel_path):
        try:
            existing = pd.read_excel(excel_path, sheet_name=sheet_name, engine="openpyxl")
        except ValueError:
            # Sheet doesn't exist; create empty
            existing = pd.DataFrame(columns=DEFAULT_COLUMNS)
    else:
        existing = pd.DataFrame(columns=DEFAULT_COLUMNS)
    # Ensure columns
    for col in DEFAULT_COLUMNS:
        if col not in existing.columns:
            existing[col] = ""
    existing = existing[DEFAULT_COLUMNS]
    # Dedup by DOI (primary), then MendeleyID
    existing_doi_set = set(
        (str(x).strip().lower()) for x in existing["DOI"].astype(str).fillna("").tolist() if str(x).strip()
    )
    existing_id_set = set(
        (str(x).strip()) for x in existing["MendeleyID"].astype(str).fillna("").tolist() if str(x).strip()
    )
    filtered_rows: List[Dict[str, str]] = []
    for r in rows:
        doi = (r.get("DOI") or "").strip().lower()
        mid = (r.get("MendeleyID") or "").strip()
        if doi and doi in existing_doi_set:
            continue
        if (not doi) and mid and mid in existing_id_set:
            continue
        filtered_rows.append(r)
    if not filtered_rows:
        return
    result = pd.concat([existing, pd.DataFrame(filtered_rows, columns=DEFAULT_COLUMNS)], ignore_index=True)
    # Use a .xlsx suffix for the temporary file so pandas/openpyxl accept the extension
    tmp_path = excel_path + ".tmp.xlsx"
    with pd.ExcelWriter(tmp_path, engine="openpyxl") as writer:
        result.to_excel(writer, index=False, sheet_name=sheet_name)
    # Replace atomically
    if os.path.exists(excel_path):
        os.replace(tmp_path, excel_path)
    else:
        shutil.move(tmp_path, excel_path)


def run_once(settings_path: str, state_path: str) -> None:
    settings = load_settings(settings_path)
    client = MendeleyClient(
        client_id=settings["client_id"],
        client_secret=settings["client_secret"],
        redirect_uri=settings["redirect_uri"],
        refresh_token=settings.get("refresh_token") or None,
    )
    # Initial token to confirm credentials; subsequent requests auto-refresh
    client.refresh_access_token()

    folder_name = settings.get("target_folder_name") or ""
    folder_id_from_settings = (settings.get("target_folder_id") or "").strip() or None
    group_id = (settings.get("target_group_id") or "").strip() or None
    group_name = (settings.get("target_group_name") or "").strip() or None

    # Resolve group id if name provided and id not set
    if (not group_id) and group_name:
        logging.info("Resolving group '%s' ...", group_name)
        group_id = resolve_group_id(client, group_name)
        if not group_id:
            raise SystemExit(f"Group '{group_name}' not found in Mendeley.")
        logging.info("Resolved group id: %s", group_id)
    sheet_name = settings.get("sheet_name", "Papers")
    excel_path = settings["excel_path"]
    excel_missing = not os.path.exists(excel_path)

    # Prefer explicit folder id if provided
    if folder_id_from_settings:
        folder_id = folder_id_from_settings
        # Try to fetch folder name for logging and Excel if not provided
        if not folder_name:
            looked_up_name = get_folder_name_by_id(client, folder_id)
            if looked_up_name:
                folder_name = looked_up_name
        if group_id:
            logging.info("Using provided folder id '%s' in group '%s'%s", folder_id, group_name or group_id, f" (name='{folder_name}')" if folder_name else "")
        else:
            logging.info("Using provided personal folder id '%s'%s", folder_id, f" (name='{folder_name}')" if folder_name else "")
    else:
        if group_id:
            logging.info("Resolving folder '%s' in group '%s' ...", folder_name, group_name or group_id)
        else:
            logging.info("Resolving personal folder '%s' ...", folder_name)
        folder_id = resolve_folder_id(client, folder_name, group_id)
    if not folder_id:
        if group_id:
            raise SystemExit(f"Folder '{folder_name}' not found in group '{group_name or group_id}'.")
        raise SystemExit(f"Folder '{folder_name}' not found in personal library.")
    logging.info("Resolved folder id: %s", folder_id)

    state = load_state(state_path)
    seen_ids: Set[str] = set(state.get("seen_document_ids") or [])

    # Single execution: discover new docs, write to Excel, update state, exit
    try:
        # Collect documents from the target folder and all its subfolders
        folder_ids_to_scan = collect_descendant_folder_ids(client, folder_id, group_id)
        # Build folder metadata maps to compute full paths
        all_folders = list_folders(client, group_id)
        id_to_name: Dict[str, str] = {}
        id_to_parent: Dict[str, Optional[str]] = {}
        for f in all_folders:
            fid = str(f.get("id"))
            id_to_name[fid] = (f.get("name") or "").strip()
            pid = f.get("parent_id") or f.get("parentId")
            id_to_parent[fid] = str(pid) if pid else None

        # Pre-compute full folder path for each folder in the subtree
        subtree_set: Set[str] = set(folder_ids_to_scan)
        folder_path_map: Dict[str, str] = {}

        def compute_folder_path(current_folder_id: str) -> Optional[str]:
            # Walk up parents until reaching the selected root; if the chain does not
            # include the root, return None to signal it's outside of the selected subtree.
            path_names: List[str] = []
            cur: Optional[str] = current_folder_id
            while cur:
                if cur == folder_id:
                    # Use the resolved/selected root name (may differ from API name casing)
                    path_names.append(folder_name or id_to_name.get(cur, "").strip())
                    break
                # For intermediate nodes, use API-provided names
                name = id_to_name.get(cur, "").strip()
                if name:
                    path_names.append(name)
                parent = id_to_parent.get(cur)
                cur = parent if parent else None
            else:
                # Did not encounter root in the chain
                return None
            # We collected from leaf->root; reverse to root->leaf
            path_names.reverse()
            return "/".join([p for p in path_names if p])

        for fid in folder_ids_to_scan:
            computed = compute_folder_path(str(fid))
            if computed:
                folder_path_map[str(fid)] = computed

        all_ids: List[str] = []
        # Track which folder(s) each document was discovered in
        doc_id_to_folder_ids: Dict[str, Set[str]] = {}
        for fid in folder_ids_to_scan:
            ids = list_folder_document_ids(client, fid)
            if ids:
                logging.debug("Folder %s yielded %d document id(s). First few: %s", fid, len(ids), ", ".join(ids[:5]))
            all_ids.extend(ids)
            for did in ids:
                doc_id_to_folder_ids.setdefault(did, set()).add(str(fid))
        # De-duplicate ids
        doc_ids = sorted(set(all_ids))
        logging.info("Aggregated %d document id(s) from %d folder(s).", len(doc_ids), len(folder_ids_to_scan))
        new_ids = [d for d in doc_ids if d not in seen_ids]
        # If the Excel file is missing, export everything we found so users get an initial snapshot
        if excel_missing and doc_ids:
            logging.info("Excel file not found at '%s'. Exporting all %d document(s) to initialize the file.", excel_path, len(doc_ids))
            new_ids = doc_ids
        if new_ids:
            logging.info("Found %d new document(s). Fetching metadata...", len(new_ids))
            rows: List[Dict[str, str]] = []
            for doc_id in new_ids:
                try:
                    doc = fetch_document_metadata(client, doc_id)
                    # Compute full folder path(s) for this document based on discovered memberships
                    folder_ids_for_doc = doc_id_to_folder_ids.get(doc_id, set())
                    folder_paths_for_doc = sorted(
                        {folder_path_map.get(fid) for fid in folder_ids_for_doc if folder_path_map.get(fid)}
                    )
                    path_str = " ; ".join(folder_paths_for_doc) if folder_paths_for_doc else (folder_name or "")
                    rows.append(normalize_document_row(doc, path_str))
                except Exception as e:
                    logging.error("Failed to fetch/normalize document %s: %s", doc_id, e)
            if rows:
                append_rows_to_excel(excel_path, sheet_name, rows)
                logging.info("Appended %d new row(s) to Excel.", len(rows))
            for nid in new_ids:
                seen_ids.add(nid)
            state["seen_document_ids"] = sorted(seen_ids)
            state["last_checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            save_state(state_path, state)
        else:
            logging.info("No new documents found.")
    except Exception as e:
        logging.error("Error during on-demand run: %s", e)


def run_loop(settings_path: str, state_path: str) -> None:
    # Compatibility: continuous polling mode
    settings = load_settings(settings_path)
    interval = int(settings.get("poll_interval_seconds", 60))
    logging.info("Entering continuous mode; interval=%ds", interval)
    while True:
        run_once(settings_path, state_path)
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            logging.info("Interrupted by user; exiting loop.")
            break


def main():
    parser = argparse.ArgumentParser(description="Mendeley Folder → Excel automation")
    parser.add_argument("--setup-auth", action="store_true", help="Run one-time OAuth authorization to store refresh_token")
    parser.add_argument("--run", action="store_true", help="Run once (on-demand) to append new papers to Excel")
    parser.add_argument("--run-loop", action="store_true", help="Run continuous loop mode (legacy polling)")
    parser.add_argument("--settings", default="config/settings.json", help="Path to settings JSON")
    parser.add_argument("--state", default="data/state.json", help="Path to state JSON")
    parser.add_argument("--log-level", default="INFO", help="Logging level (DEBUG, INFO, WARNING, ERROR)")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    ensure_dirs()

    if args.setup_auth:
        run_setup_auth(args.settings)
        return
    if args.run:
        run_once(args.settings, args.state)
        return
    if args.run_loop:
        run_loop(args.settings, args.state)
        return
    parser.print_help()


if __name__ == "__main__":
    main()


