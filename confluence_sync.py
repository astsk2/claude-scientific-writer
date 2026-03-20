#!/usr/bin/env python3
"""
Confluence Sync for Claude Scientific Writer
Syncs documentation and writing outputs to Confluence pages.

Required environment variables:
  CONFLUENCE_TOKEN   - Confluence API token (Personal Access Token or API key)
  CONFLUENCE_URL     - Base URL of your Confluence instance (e.g. https://myorg.atlassian.net)
  CONFLUENCE_SPACE   - Confluence space key (e.g. DOCS)
  CONFLUENCE_EMAIL   - Email address for Atlassian Cloud authentication (not needed for PAT)

Optional:
  CONFLUENCE_PARENT_PAGE_ID - Parent page ID to nest pages under
"""

import os
import sys
import json
import argparse
import logging
from pathlib import Path
from datetime import datetime

import requests
from requests.auth import HTTPBasicAuth

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


class ConfluenceClient:
    """Minimal Confluence REST API v2 client."""

    def __init__(self, base_url: str, token: str, email: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.api_base = f"{self.base_url}/wiki/rest/api"
        self.token = token
        self.email = email
        self.session = requests.Session()

        # Atlassian Cloud uses Basic auth (email + API token).
        # Self-hosted Confluence Server/DC uses Bearer token.
        if email:
            self.session.auth = HTTPBasicAuth(email, token)
        else:
            self.session.headers["Authorization"] = f"Bearer {token}"

        self.session.headers.update(
            {"Content-Type": "application/json", "Accept": "application/json"}
        )

    # ------------------------------------------------------------------
    # Low-level helpers
    # ------------------------------------------------------------------

    def _get(self, path: str, params: dict | None = None) -> dict:
        url = f"{self.api_base}{path}"
        resp = self.session.get(url, params=params)
        resp.raise_for_status()
        return resp.json()

    def _post(self, path: str, payload: dict) -> dict:
        url = f"{self.api_base}{path}"
        resp = self.session.post(url, json=payload)
        resp.raise_for_status()
        return resp.json()

    def _put(self, path: str, payload: dict) -> dict:
        url = f"{self.api_base}{path}"
        resp = self.session.put(url, json=payload)
        resp.raise_for_status()
        return resp.json()

    # ------------------------------------------------------------------
    # Space helpers
    # ------------------------------------------------------------------

    def get_space(self, space_key: str) -> dict:
        return self._get("/space", params={"spaceKey": space_key})

    # ------------------------------------------------------------------
    # Page helpers
    # ------------------------------------------------------------------

    def get_page_by_title(self, space_key: str, title: str) -> dict | None:
        data = self._get(
            "/content",
            params={"spaceKey": space_key, "title": title, "expand": "version"},
        )
        results = data.get("results", [])
        return results[0] if results else None

    def create_page(
        self, space_key: str, title: str, body: str, parent_id: str | None = None
    ) -> dict:
        payload: dict = {
            "type": "page",
            "title": title,
            "space": {"key": space_key},
            "body": {
                "storage": {"value": body, "representation": "storage"}
            },
        }
        if parent_id:
            payload["ancestors"] = [{"id": parent_id}]
        return self._post("/content", payload)

    def update_page(
        self, page_id: str, title: str, body: str, current_version: int
    ) -> dict:
        payload = {
            "type": "page",
            "title": title,
            "version": {"number": current_version + 1},
            "body": {
                "storage": {"value": body, "representation": "storage"}
            },
        }
        return self._put(f"/content/{page_id}", payload)

    def upsert_page(
        self,
        space_key: str,
        title: str,
        body: str,
        parent_id: str | None = None,
    ) -> tuple[dict, str]:
        """Create or update a page. Returns (page, action) where action is 'created'|'updated'."""
        existing = self.get_page_by_title(space_key, title)
        if existing:
            version = existing["version"]["number"]
            page = self.update_page(existing["id"], title, body, version)
            return page, "updated"
        else:
            page = self.create_page(space_key, title, body, parent_id)
            return page, "created"


# ---------------------------------------------------------------------------
# Markdown → Confluence Storage Format (minimal conversion)
# ---------------------------------------------------------------------------

def md_to_confluence_storage(md_text: str) -> str:
    """
    Convert Markdown to Confluence Storage Format (XHTML-like).
    This is a lightweight conversion covering the most common elements.
    For full fidelity consider using 'markdown2confluence' or similar library.
    """
    import re

    lines = md_text.splitlines()
    html_lines = []
    in_code_block = False
    code_lang = ""
    code_buf: list[str] = []

    for line in lines:
        # Fenced code blocks
        fence_match = re.match(r"^```(\w*)", line)
        if fence_match and not in_code_block:
            in_code_block = True
            code_lang = fence_match.group(1) or "none"
            code_buf = []
            continue
        if line.strip() == "```" and in_code_block:
            in_code_block = False
            code_body = "\n".join(code_buf)
            html_lines.append(
                f'<ac:structured-macro ac:name="code">'
                f'<ac:parameter ac:name="language">{code_lang}</ac:parameter>'
                f"<ac:plain-text-body><![CDATA[{code_body}]]></ac:plain-text-body>"
                f"</ac:structured-macro>"
            )
            code_buf = []
            continue
        if in_code_block:
            code_buf.append(line)
            continue

        # Headings
        h_match = re.match(r"^(#{1,6})\s+(.*)", line)
        if h_match:
            level = len(h_match.group(1))
            text = h_match.group(2).strip()
            html_lines.append(f"<h{level}>{text}</h{level}>")
            continue

        # Horizontal rule
        if re.match(r"^-{3,}$|^\*{3,}$|^_{3,}$", line.strip()):
            html_lines.append("<hr/>")
            continue

        # Unordered list items
        if re.match(r"^[-*+]\s+", line):
            item = re.sub(r"^[-*+]\s+", "", line)
            html_lines.append(f"<ul><li>{_inline_md(item)}</li></ul>")
            continue

        # Ordered list items
        if re.match(r"^\d+\.\s+", line):
            item = re.sub(r"^\d+\.\s+", "", line)
            html_lines.append(f"<ol><li>{_inline_md(item)}</li></ol>")
            continue

        # Blank line
        if not line.strip():
            html_lines.append("")
            continue

        # Regular paragraph
        html_lines.append(f"<p>{_inline_md(line)}</p>")

    return "\n".join(html_lines)


def _inline_md(text: str) -> str:
    """Convert inline Markdown elements to HTML."""
    import re

    # Bold + italic ***text***
    text = re.sub(r"\*\*\*(.*?)\*\*\*", r"<strong><em>\1</em></strong>", text)
    # Bold **text**
    text = re.sub(r"\*\*(.*?)\*\*", r"<strong>\1</strong>", text)
    # Italic *text* or _text_
    text = re.sub(r"\*(.*?)\*", r"<em>\1</em>", text)
    text = re.sub(r"_(.*?)_", r"<em>\1</em>", text)
    # Inline code `code`
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    # Links [text](url)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', text)
    return text


# ---------------------------------------------------------------------------
# Content discovery
# ---------------------------------------------------------------------------

def collect_markdown_files(root: Path) -> list[Path]:
    """Return all .md files under root, excluding hidden dirs and node_modules."""
    results = []
    for md_file in sorted(root.rglob("*.md")):
        parts = md_file.parts
        if any(p.startswith(".") or p == "node_modules" for p in parts):
            continue
        results.append(md_file)
    return results


def page_title_from_path(root: Path, md_path: Path) -> str:
    """Derive a Confluence page title from a file path relative to root."""
    rel = md_path.relative_to(root)
    parts = list(rel.parts)
    # Strip .md extension from last part
    parts[-1] = parts[-1][:-3]
    # Replace underscores/hyphens with spaces and title-case
    parts = [p.replace("_", " ").replace("-", " ").title() for p in parts]
    return " / ".join(parts)


# ---------------------------------------------------------------------------
# Sync logic
# ---------------------------------------------------------------------------

def sync_file(
    client: ConfluenceClient,
    space_key: str,
    md_path: Path,
    root: Path,
    parent_id: str | None,
    dry_run: bool,
) -> dict:
    title = page_title_from_path(root, md_path)
    md_text = md_path.read_text(encoding="utf-8")
    body = md_to_confluence_storage(md_text)

    if dry_run:
        logger.info("[DRY RUN] Would upsert page: %r", title)
        return {"title": title, "action": "dry-run"}

    page, action = client.upsert_page(space_key, title, body, parent_id)
    page_id = page.get("id", "?")
    page_url = f"{client.base_url}/wiki{page.get('_links', {}).get('webui', '')}"
    logger.info("[%s] %r  ->  %s", action.upper(), title, page_url)
    return {"title": title, "action": action, "id": page_id, "url": page_url}


def run_sync(args: argparse.Namespace) -> None:
    token = os.environ.get("CONFLUENCE_TOKEN") or args.token
    if not token:
        logger.error(
            "CONFLUENCE_TOKEN environment variable is not set. "
            "Export it with: export CONFLUENCE_TOKEN='your_token'"
        )
        sys.exit(1)

    base_url = os.environ.get("CONFLUENCE_URL") or args.url
    if not base_url:
        logger.error(
            "CONFLUENCE_URL is required. Set it via environment variable or --url flag. "
            "Example: export CONFLUENCE_URL='https://myorg.atlassian.net'"
        )
        sys.exit(1)

    space_key = os.environ.get("CONFLUENCE_SPACE") or args.space
    if not space_key:
        logger.error(
            "CONFLUENCE_SPACE is required. Set it via environment variable or --space flag. "
            "Example: export CONFLUENCE_SPACE='DOCS'"
        )
        sys.exit(1)

    email = os.environ.get("CONFLUENCE_EMAIL") or args.email  # optional for Server/DC
    parent_id = os.environ.get("CONFLUENCE_PARENT_PAGE_ID") or args.parent_id

    root = Path(args.root).resolve()
    if not root.exists():
        logger.error("Root directory does not exist: %s", root)
        sys.exit(1)

    client = ConfluenceClient(base_url, token, email)

    # Validate connectivity
    try:
        space_data = client.get_space(space_key)
        if not space_data.get("results"):
            logger.error("Space %r not found or not accessible.", space_key)
            sys.exit(1)
        logger.info("Connected to Confluence. Space: %s", space_key)
    except requests.HTTPError as exc:
        logger.error("Authentication/connectivity error: %s", exc)
        sys.exit(1)

    # Discover files
    if args.files:
        md_files = [Path(f).resolve() for f in args.files]
    else:
        md_files = collect_markdown_files(root)

    if not md_files:
        logger.warning("No Markdown files found under %s", root)
        return

    logger.info("Found %d Markdown file(s) to sync.", len(md_files))

    results = []
    errors = []
    for md_path in md_files:
        try:
            result = sync_file(client, space_key, md_path, root, parent_id, args.dry_run)
            results.append(result)
        except Exception as exc:
            logger.error("Failed to sync %s: %s", md_path, exc)
            errors.append({"file": str(md_path), "error": str(exc)})

    # Summary
    print("\n" + "=" * 60)
    print(f"Confluence Sync Complete — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"  Synced : {len(results)} page(s)")
    print(f"  Errors : {len(errors)}")
    if errors:
        print("  Failed files:")
        for e in errors:
            print(f"    - {e['file']}: {e['error']}")

    if args.output:
        out_path = Path(args.output)
        out_path.write_text(
            json.dumps({"synced": results, "errors": errors}, indent=2), encoding="utf-8"
        )
        logger.info("Results written to %s", out_path)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync Markdown documentation to Confluence.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--root",
        default=".",
        help="Root directory to search for Markdown files (default: current directory).",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        metavar="FILE",
        help="Explicit list of Markdown files to sync (overrides --root discovery).",
    )
    parser.add_argument(
        "--url",
        metavar="URL",
        help="Confluence base URL (overrides CONFLUENCE_URL env var).",
    )
    parser.add_argument(
        "--space",
        metavar="KEY",
        help="Confluence space key (overrides CONFLUENCE_SPACE env var).",
    )
    parser.add_argument(
        "--email",
        metavar="EMAIL",
        help="Email for Atlassian Cloud auth (overrides CONFLUENCE_EMAIL env var).",
    )
    parser.add_argument(
        "--token",
        metavar="TOKEN",
        help="API token (overrides CONFLUENCE_TOKEN env var).",
    )
    parser.add_argument(
        "--parent-id",
        metavar="PAGE_ID",
        help="Parent page ID to nest all synced pages under.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview what would be synced without making any changes.",
    )
    parser.add_argument(
        "--output",
        metavar="FILE",
        help="Write sync results as JSON to this file.",
    )
    return parser


if __name__ == "__main__":
    parser = build_parser()
    args = parser.parse_args()
    run_sync(args)
