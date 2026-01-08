#!/usr/bin/env python3
import argparse
import json
import logging
import os
import re
import sys
import time
from typing import Dict, Iterable, List, Optional, Tuple, DefaultDict
from collections import defaultdict

import requests

MENDELEY_API_BASE = "https://api.mendeley.com"
OAUTH_TOKEN_URL = f"{MENDELEY_API_BASE}/oauth/token"


def load_settings(path: str) -> Dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


class MendeleyClient:
    def __init__(self, client_id: str, client_secret: str, redirect_uri: str, refresh_token: Optional[str] = None):
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.refresh_token = refresh_token
        self.access_token: Optional[str] = None
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "mendeley-helper/1.0"})

    def refresh_access_token(self) -> str:
        if not self.refresh_token:
            raise RuntimeError("Missing refresh_token; run setup-auth in mendeley_to_excel.py first.")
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
            self.refresh_access_token()
        return {"Authorization": f"Bearer {self.access_token}"}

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
                items = payload.get("items", [])
                for item in items:
                    yield item
            link = resp.headers.get("Link") or resp.headers.get("link")
            next_url = _parse_link_header_for_next(link)
            local_params = None

    @staticmethod
    def _raise_for_status(resp: requests.Response):
        try:
            resp.raise_for_status()
        except requests.HTTPError as e:
            logging.error("HTTP error: %s; body=%s", e, resp.text[:1000])
            raise


def _parse_link_header_for_next(link_header: Optional[str]) -> Optional[str]:
    if not link_header:
        return None
    parts = [p.strip() for p in link_header.split(",")]
    for p in parts:
        m = re.match(r'<([^>]+)>;\s*rel="next"', p)
        if m:
            return m.group(1)
    return None


def resolve_group_id(client: MendeleyClient, group_name: str) -> Optional[str]:
    for group in client.paginate("/groups"):
        if not isinstance(group, dict):
            continue
        name = (group.get("name") or "").strip().lower()
        if name == group_name.strip().lower():
            return group.get("id") or group.get("group_id") or group.get("groupId")
    return None


def list_groups(client: MendeleyClient) -> List[Dict]:
    return [g for g in client.paginate("/groups", accept="application/vnd.mendeley-group.1+json") if isinstance(g, dict)]


def list_folders(client: MendeleyClient, group_id: Optional[str] = None) -> List[Dict]:
    params = {"group_id": group_id} if group_id else None
    return [f for f in client.paginate("/folders", params=params, accept="application/vnd.mendeley-folder.1+json") if isinstance(f, dict)]


def build_folder_tree(folders: List[Dict], group_id: Optional[str]) -> Tuple[List[Dict], DefaultDict[str, List[Dict]]]:
    # Folders already filtered by group_id at fetch time when provided
    parent_to_children: DefaultDict[str, List[Dict]] = defaultdict(list)
    roots: List[Dict] = []
    for f in folders:
        pid = f.get("parent_id") or f.get("parentId") or None
        if pid:
            parent_to_children[str(pid)].append(f)
        else:
            roots.append(f)
    return roots, parent_to_children


def print_folder_tree(roots: List[Dict], parent_to_children: DefaultDict[str, List[Dict]], indent: int = 2) -> None:
    def _recurse(node: Dict, level: int):
        name = node.get("name") or ""
        fid = node.get("id") or ""
        print((" " * (level * indent)) + f"- Collection: {name} ({fid})")
        for child in sorted(parent_to_children.get(str(fid), []), key=lambda x: (x.get("name") or "").lower()):
            _recurse(child, level + 1)

    for r in sorted(roots, key=lambda x: (x.get("name") or "").lower()):
        _recurse(r, 0)


def main():
    parser = argparse.ArgumentParser(description="List Mendeley groups and recursively print collections (folders) within groups.")
    parser.add_argument("--settings", default="config/settings.json", help="Path to settings JSON")
    parser.add_argument("--group-id", default="a141abcb-6c97-3244-b349-7803c8137290", help="Filter by specific group id")
    parser.add_argument("--group-name", default="", help="Filter by specific group name (resolved to id)")
    parser.add_argument("--root-folder-id", default="", help="Optional: print only the subtree under this folder id")
    parser.add_argument("--root-folder-name", default="", help="Optional: print only the subtree under this folder name")
    parser.add_argument("--all-groups", action="store_true", help="List all groups (default if no filter provided)")
    parser.add_argument("--log-level", default="INFO", help="Logging level")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    settings = load_settings(args.settings)
    client = MendeleyClient(
        client_id=settings["client_id"],
        client_secret=settings["client_secret"],
        redirect_uri=settings["redirect_uri"],
        refresh_token=settings.get("refresh_token") or None,
    )
    client.refresh_access_token()

    target_group_id = (args.group_id or "").strip()
    if not target_group_id and args.group_name:
        logging.info("Resolving group name '%s' ...", args.group_name)
        gid = resolve_group_id(client, args.group_name)
        if not gid:
            print(f"Group '{args.group_name}' not found.")
            return
        target_group_id = gid

    groups = list_groups(client)
    if target_group_id:
        groups = [g for g in groups if str(g.get("id") or g.get("group_id") or g.get("groupId")) == str(target_group_id)]
        if not groups:
            print(f"No group found with id {target_group_id}.")
            return
    elif not args.all_groups and not args.group_name:
        # Default to listing all groups
        pass

    # Fetch only folders for the target group (if any)
    folders = list_folders(client, target_group_id or None)

    for g in sorted(groups, key=lambda x: (x.get("name") or "").lower()):
        gid = g.get("id") or g.get("group_id") or g.get("groupId")
        gname = g.get("name") or ""
        print(f"Group: {gname} ({gid})")
        roots, parent_to_children = build_folder_tree(folders, str(gid))
        if not roots:
            print("  (no collections)")
            print()
            continue
        # Optional root filter: by id or name
        root_id_filter = (args.root_folder_id or "").strip()
        root_name_filter = (args.root_folder_name or "").strip().lower()
        if root_id_filter or root_name_filter:
            # Find matching root node or any node in the tree to treat as root
            all_nodes = {str(f.get("id")): f for f in roots}
            # include children as potential roots
            for parent_id, children in parent_to_children.items():
                for c in children:
                    all_nodes[str(c.get("id"))] = c
            selected: Optional[Dict] = None
            if root_id_filter and root_id_filter in all_nodes:
                selected = all_nodes[root_id_filter]
            elif root_name_filter:
                for node in all_nodes.values():
                    if (node.get("name") or "").strip().lower() == root_name_filter:
                        selected = node
                        break
            if not selected:
                print(f"  (no matching folder found for filter id='{root_id_filter}' name='{args.root_folder_name}')")
            else:
                print_folder_tree([selected], parent_to_children, indent=2)
        else:
            print_folder_tree(roots, parent_to_children, indent=2)
        print()


if __name__ == "__main__":
    main()


