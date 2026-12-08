#!/usr/bin/env python3
"""Validate Zero to Hundred plugin manifests, skills, docs, and links."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except ModuleNotFoundError:
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
FENCE_RE = re.compile(r"^\s*(```+|~~~+)(.*)$")
INLINE_CODE_RE = re.compile(r"`[^`]*`")
MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>)\]`'\"]+")
USER_AGENT = "zero-to-hundred-plugin-ci/1.0 (+https://github.com/Zero-to-hundred/zero-to-hundred-plugin)"


class ValidationResult:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.checked: list[str] = []

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    def ok(self, msg: str) -> None:
        self.checked.append(msg)


def rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def is_valid_https_url(value: Any) -> bool:
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        return False
    parsed = urllib.parse.urlparse(value)
    return parsed.scheme == "https" and bool(parsed.netloc) and "." in parsed.netloc


def iter_repo_files(suffixes: tuple[str, ...]) -> list[Path]:
    files: list[Path] = []
    for path in sorted(REPO_ROOT.rglob("*")):
        if ".git" in path.parts or not path.is_file():
            continue
        if path.suffix.lower() in suffixes:
            files.append(path)
    return files


def parse_yaml_text(text: str, source: str, require_yaml: bool) -> Any:
    if yaml is not None:
        return yaml.safe_load(text)

    if require_yaml:
        raise RuntimeError(
            f"PyYAML is required (--require-yaml) to validate {source}, but is not installed"
        )

    ruby = shutil.which("ruby")
    if ruby:
        proc = subprocess.run(
            [
                ruby,
                "-ryaml",
                "-rjson",
                "-e",
                "data = YAML.safe_load(STDIN.read, permitted_classes: [Date, Time]); puts JSON.generate(data)",
            ],
            input=text,
            text=True,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise ValueError(proc.stderr.strip() or f"Ruby YAML parser failed on {source}")
        return json.loads(proc.stdout)

    raise RuntimeError(
        f"No YAML parser available to validate {source}; install PyYAML (`pip install pyyaml`)"
    )


def validate_json_files(res: ValidationResult) -> dict[str, Any]:
    parsed_files: dict[str, Any] = {}
    json_files = iter_repo_files((".json",))
    if not json_files:
        res.error("No JSON files found in repository")
        return parsed_files

    for path in json_files:
        name = rel(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            res.error(f"{name}: invalid JSON ({exc})")
            continue
        if not isinstance(data, dict):
            res.error(f"{name}: expected top-level JSON object")
            continue
        parsed_files[name] = data
    res.ok(f"JSON syntax validated ({len(parsed_files)}/{len(json_files)} files)")
    return parsed_files


def validate_yaml_files(res: ValidationResult, require_yaml: bool) -> None:
    yaml_files = iter_repo_files((".yml", ".yaml"))
    valid_count = 0
    for path in yaml_files:
        name = rel(path)
        try:
            data = parse_yaml_text(path.read_text(encoding="utf-8"), name, require_yaml)
        except Exception as exc:
            res.error(f"{name}: invalid YAML ({exc})")
            continue
        if data is None:
            res.error(f"{name}: YAML file is empty")
            continue
        valid_count += 1
    res.ok(f"YAML syntax validated ({valid_count}/{len(yaml_files)} files)")


def require_non_empty_str(obj: dict[str, Any], key: str, ctx: str, res: ValidationResult) -> str | None:
    val = obj.get(key)
    if not isinstance(val, str) or not val.strip():
        res.error(f"{ctx}: missing or empty string field '{key}'")
        return None
    return val


def require_https_url(obj: dict[str, Any], key: str, ctx: str, res: ValidationResult) -> str | None:
    val = require_non_empty_str(obj, key, ctx, res)
    if val is not None and not is_valid_https_url(val):
        res.error(f"{ctx}: field '{key}' must be a valid https:// URL (got {val!r})")
        return None
    return val


def require_str_list(obj: dict[str, Any], key: str, ctx: str, res: ValidationResult) -> list[str] | None:
    val = obj.get(key)
    if not isinstance(val, list) or not val or not all(isinstance(x, str) and x.strip() for x in val):
        res.error(f"{ctx}: field '{key}' must be a non-empty list of strings")
        return None
    return val


def validate_manifests(parsed_json: dict[str, Any], res: ValidationResult) -> tuple[str | None, set[str]]:
    external_urls: set[str] = set()
    mcp_url: str | None = None

    # 1. Portable plugin.json
    plugin = parsed_json.get("plugin.json")
    if plugin is None:
        res.error("Missing required manifest: plugin.json")
    else:
        schema = require_https_url(plugin, "$schema", "plugin.json", res)
        if schema:
            external_urls.add(schema)
        require_non_empty_str(plugin, "name", "plugin.json", res)
        version = require_non_empty_str(plugin, "version", "plugin.json", res)
        if version and not SEMVER_RE.match(version):
            res.error(f"plugin.json: 'version' is not valid semver ({version!r})")
        require_non_empty_str(plugin, "license", "plugin.json", res)
        require_non_empty_str(plugin, "description", "plugin.json", res)
        homepage = require_https_url(plugin, "homepage", "plugin.json", res)
        if homepage:
            external_urls.add(homepage)
        require_str_list(plugin, "keywords", "plugin.json", res)

        author = plugin.get("author")
        if not isinstance(author, dict):
            res.error("plugin.json: 'author' must be an object")
        else:
            require_non_empty_str(author, "name", "plugin.json.author", res)
            author_url = require_https_url(author, "url", "plugin.json.author", res)
            if author_url:
                external_urls.add(author_url)

        openai_ext = plugin.get("extensions", {}).get("com.openai") if isinstance(plugin.get("extensions"), dict) else None
        if not isinstance(openai_ext, dict):
            res.error("plugin.json: missing 'extensions.com.openai' object")
        else:
            interface = openai_ext.get("interface")
            if not isinstance(interface, dict):
                res.error("plugin.json: missing 'extensions.com.openai.interface' object")
            else:
                for field in ("displayName", "shortDescription", "longDescription", "developerName", "category"):
                    require_non_empty_str(interface, field, "plugin.json.extensions.com.openai.interface", res)
                require_str_list(interface, "capabilities", "plugin.json.extensions.com.openai.interface", res)
                require_str_list(interface, "defaultPrompt", "plugin.json.extensions.com.openai.interface", res)
                for url_field in ("websiteURL", "supportURL", "privacyPolicyURL", "termsOfServiceURL"):
                    u = require_https_url(interface, url_field, "plugin.json.extensions.com.openai.interface", res)
                    if u:
                        external_urls.add(u)
                for asset_field in ("composerIcon", "logo"):
                    asset_rel = require_non_empty_str(
                        interface, asset_field, "plugin.json.extensions.com.openai.interface", res
                    )
                    if asset_rel:
                        asset_path = (REPO_ROOT / asset_rel).resolve()
                        if not asset_path.is_relative_to(REPO_ROOT) or not asset_path.is_file():
                            res.error(f"plugin.json: asset '{asset_field}' not found at {asset_rel!r}")
                        elif asset_path.stat().st_size == 0:
                            res.error(f"plugin.json: asset '{asset_field}' is empty ({asset_rel!r})")

            review = openai_ext.get("review")
            if not isinstance(review, dict):
                res.error("plugin.json: missing 'extensions.com.openai.review' object")
            else:
                if not isinstance(review.get("commerce"), bool):
                    res.error("plugin.json.extensions.com.openai.review: 'commerce' must be boolean")
                require_non_empty_str(review, "commerce_description", "plugin.json.extensions.com.openai.review", res)
                test_cases = review.get("test_cases")
                if not isinstance(test_cases, dict):
                    res.error("plugin.json.extensions.com.openai.review: missing 'test_cases' object")
                else:
                    for group in ("positive", "negative"):
                        cases = test_cases.get(group)
                        if not isinstance(cases, list) or not cases:
                            res.error(f"plugin.json: review.test_cases.{group} must be a non-empty list")
                            continue
                        for idx, case in enumerate(cases):
                            if not isinstance(case, dict):
                                res.error(f"plugin.json: review.test_cases.{group}[{idx}] must be an object")
                                continue
                            require_non_empty_str(
                                case, "description", f"plugin.json:review.test_cases.{group}[{idx}]", res
                            )
                            require_non_empty_str(
                                case, "prompt", f"plugin.json:review.test_cases.{group}[{idx}]", res
                            )

    # 2. Claude-native .claude-plugin/plugin.json
    claude_plugin = parsed_json.get(".claude-plugin/plugin.json")
    if claude_plugin is None:
        res.error("Missing required manifest: .claude-plugin/plugin.json")
    else:
        for field in ("name", "displayName", "version", "license", "description"):
            require_non_empty_str(claude_plugin, field, ".claude-plugin/plugin.json", res)
        c_version = claude_plugin.get("version")
        if isinstance(c_version, str) and not SEMVER_RE.match(c_version):
            res.error(f".claude-plugin/plugin.json: 'version' is not valid semver ({c_version!r})")
        c_homepage = require_https_url(claude_plugin, "homepage", ".claude-plugin/plugin.json", res)
        if c_homepage:
            external_urls.add(c_homepage)
        require_str_list(claude_plugin, "keywords", ".claude-plugin/plugin.json", res)
        c_author = claude_plugin.get("author")
        if not isinstance(c_author, dict):
            res.error(".claude-plugin/plugin.json: 'author' must be an object")
        else:
            require_non_empty_str(c_author, "name", ".claude-plugin/plugin.json.author", res)
            c_author_url = require_https_url(c_author, "url", ".claude-plugin/plugin.json.author", res)
            if c_author_url:
                external_urls.add(c_author_url)

    # Cross-manifest parity between plugin.json and .claude-plugin/plugin.json
    if plugin is not None and claude_plugin is not None:
        for shared_key in ("name", "version", "license", "description", "author", "homepage", "keywords"):
            if plugin.get(shared_key) != claude_plugin.get(shared_key):
                res.error(
                    f"Manifest drift: '{shared_key}' differs between plugin.json and .claude-plugin/plugin.json"
                )
        openai_display = (
            plugin.get("extensions", {}).get("com.openai", {}).get("interface", {}).get("displayName")
            if isinstance(plugin.get("extensions"), dict)
            else None
        )
        if openai_display is not None and openai_display != claude_plugin.get("displayName"):
            res.error(
                "Manifest drift: 'displayName' differs between plugin.json (extensions.com.openai.interface) and .claude-plugin/plugin.json"
            )

    # 3. MCP manifests (mcp.json and .mcp.json)
    mcp_portable = parsed_json.get("mcp.json")
    mcp_claude = parsed_json.get(".mcp.json")
    portable_url: str | None = None
    claude_url: str | None = None

    if mcp_portable is None:
        res.error("Missing required manifest: mcp.json")
    else:
        mcp_schema = require_https_url(mcp_portable, "$schema", "mcp.json", res)
        if mcp_schema:
            external_urls.add(mcp_schema)
        servers = mcp_portable.get("mcpServers")
        if not isinstance(servers, dict) or "zero-to-hundred" not in servers:
            res.error("mcp.json: missing 'mcpServers.zero-to-hundred'")
        elif isinstance(servers["zero-to-hundred"], dict):
            srv = servers["zero-to-hundred"]
            if srv.get("type") != "streamable-http":
                res.error(f"mcp.json: expected type 'streamable-http', got {srv.get('type')!r}")
            portable_url = require_https_url(srv, "url", "mcp.json.mcpServers.zero-to-hundred", res)

    if mcp_claude is None:
        res.error("Missing required manifest: .mcp.json")
    else:
        servers = mcp_claude.get("mcpServers")
        if not isinstance(servers, dict) or "zero-to-hundred" not in servers:
            res.error(".mcp.json: missing 'mcpServers.zero-to-hundred'")
        elif isinstance(servers["zero-to-hundred"], dict):
            srv = servers["zero-to-hundred"]
            if srv.get("type") != "http":
                res.error(f".mcp.json: expected type 'http', got {srv.get('type')!r}")
            claude_url = require_https_url(srv, "url", ".mcp.json.mcpServers.zero-to-hundred", res)

    if portable_url and claude_url and portable_url != claude_url:
        res.error(f"Manifest drift: MCP URL differs between mcp.json ({portable_url}) and .mcp.json ({claude_url})")
    mcp_url = portable_url or claude_url

    res.ok("Plugin and MCP manifest schemas, assets, and cross-manifest parity checked")
    return mcp_url, external_urls


def validate_skills(res: ValidationResult, require_yaml: bool) -> None:
    skill_files = sorted((REPO_ROOT / "skills").glob("*/SKILL.md"))
    if not skill_files:
        res.error("No skills found under skills/*/SKILL.md")
        return

    for path in skill_files:
        name = rel(path)
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        if len(lines) < 3 or lines[0].strip() != "---":
            res.error(f"{name}: missing opening YAML frontmatter delimiter '---'")
            continue
        end_idx = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is None:
            res.error(f"{name}: missing closing YAML frontmatter delimiter '---'")
            continue

        frontmatter_text = "\n".join(lines[1:end_idx])
        body_text = "\n".join(lines[end_idx + 1 :]).strip()
        try:
            meta = parse_yaml_text(frontmatter_text, f"{name} frontmatter", require_yaml)
        except Exception as exc:
            res.error(f"{name}: invalid YAML frontmatter ({exc})")
            continue
        if not isinstance(meta, dict):
            res.error(f"{name}: YAML frontmatter must be a mapping")
            continue

        skill_name = require_non_empty_str(meta, "name", f"{name} frontmatter", res)
        require_non_empty_str(meta, "description", f"{name} frontmatter", res)
        expected_dir = path.parent.name
        if skill_name and skill_name != expected_dir:
            res.error(f"{name}: frontmatter name {skill_name!r} does not match directory {expected_dir!r}")
        if not body_text:
            res.error(f"{name}: markdown body after frontmatter is empty")

    res.ok(f"Skills frontmatter and structure checked ({len(skill_files)} skills)")


def github_slug(heading: str) -> str:
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = text.replace("`", "")
    text = re.sub(r"[*_~]", "", text)
    text = text.strip().lower()
    out_chars: list[str] = []
    for ch in text:
        if ch.isalnum() or ch in (" ", "-"):
            out_chars.append("-" if ch == " " else ch)
    return "".join(out_chars)


def extract_markdown_headings(path: Path) -> set[str]:
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in path.read_text(encoding="utf-8").splitlines():
        fence_match = FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
            continue
        if in_fence:
            continue
        heading_match = HEADING_RE.match(line)
        if heading_match:
            base = github_slug(heading_match.group(2))
            if not base:
                continue
            count = counts.get(base, 0)
            counts[base] = count + 1
            anchors.add(base if count == 0 else f"{base}-{count}")
    return anchors


def validate_markdown_docs(res: ValidationResult) -> set[str]:
    md_files = iter_repo_files((".md",))
    heading_cache: dict[Path, set[str]] = {}
    external_urls: set[str] = set()
    json_blocks_checked = 0
    internal_links_checked = 0

    def get_headings(path: Path) -> set[str]:
        if path not in heading_cache:
            heading_cache[path] = extract_markdown_headings(path)
        return heading_cache[path]

    for path in md_files:
        name = rel(path)
        lines = path.read_text(encoding="utf-8").splitlines()
        in_fence = False
        fence_char = ""
        fence_len = 0
        fence_lang = ""
        fence_start = 0
        fence_buf: list[str] = []

        for lineno, line in enumerate(lines, start=1):
            fence_match = FENCE_RE.match(line)
            if fence_match:
                marker = fence_match.group(1)
                info = fence_match.group(2).strip().split()[0].lower() if fence_match.group(2).strip() else ""
                if not in_fence:
                    in_fence = True
                    fence_char = marker[0]
                    fence_len = len(marker)
                    fence_lang = info
                    fence_start = lineno
                    fence_buf = []
                elif marker[0] == fence_char and len(marker) >= fence_len:
                    if fence_lang == "json":
                        json_blocks_checked += 1
                        try:
                            json.loads("\n".join(fence_buf))
                        except Exception as exc:
                            res.error(f"{name}:{fence_start}: invalid fenced JSON block ({exc})")
                    in_fence = False
                    fence_lang = ""
                    fence_buf = []
                else:
                    fence_buf.append(line)
                continue

            if in_fence:
                fence_buf.append(line)
                continue

            # Collect external URLs in inline code/text too (for optional live probing)
            for match in URL_IN_TEXT_RE.finditer(line):
                raw_url = match.group(0).rstrip(".,;:")
                if is_valid_https_url(raw_url):
                    external_urls.add(raw_url)

            # Strip inline code before checking markdown links
            stripped_line = INLINE_CODE_RE.sub("", line)
            for match in MD_LINK_RE.finditer(stripped_line):
                raw_target = match.group(1).strip()
                if raw_target.startswith("<") and raw_target.endswith(">"):
                    raw_target = raw_target[1:-1].strip()
                # Strip optional markdown link title: (url "title")
                target = raw_target.split()[0] if raw_target else ""
                if not target or target.startswith(("mailto:", "tel:")):
                    continue

                if target.startswith(("http://", "https://")):
                    if not is_valid_https_url(target):
                        res.error(f"{name}:{lineno}: external link must be a valid https:// URL ({target!r})")
                    else:
                        external_urls.add(target)
                    continue

                internal_links_checked += 1
                file_part, _, fragment = target.partition("#")
                target_path = (path.parent / file_part).resolve() if file_part else path.resolve()

                if not target_path.is_relative_to(REPO_ROOT):
                    res.error(f"{name}:{lineno}: relative link escapes repository root ({target!r})")
                    continue
                if not target_path.exists():
                    res.error(f"{name}:{lineno}: broken internal link ({target!r})")
                    continue
                if fragment and target_path.suffix.lower() == ".md":
                    headings = get_headings(target_path)
                    if fragment not in headings:
                        res.error(
                            f"{name}:{lineno}: broken anchor '#{fragment}' in {rel(target_path)}"
                        )

    res.ok(
        f"Markdown docs validated ({len(md_files)} files, {internal_links_checked} internal links, {json_blocks_checked} JSON code blocks)"
    )
    return external_urls


def probe_mcp_endpoint(mcp_url: str, timeout: float, res: ValidationResult) -> None:
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "zero-to-hundred-plugin-ci", "version": "1.0.0"},
            },
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        mcp_url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            body = resp.read(16384).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code in (429, 502, 503, 504):
            res.warn(f"MCP endpoint {mcp_url} returned transient HTTP {exc.code}")
        else:
            res.error(f"MCP endpoint {mcp_url} returned HTTP {exc.code}")
        return
    except Exception as exc:
        res.error(f"MCP endpoint {mcp_url} request failed ({exc})")
        return

    if status != 200:
        res.error(f"MCP endpoint {mcp_url} expected HTTP 200, got {status}")
        return

    # Parse either raw JSON or SSE `data: {...}` payload
    parsed_rpc: dict[str, Any] | None = None
    for line in body.splitlines():
        candidate = line[5:].strip() if line.startswith("data:") else line.strip()
        if candidate.startswith("{"):
            try:
                parsed_rpc = json.loads(candidate)
                break
            except json.JSONDecodeError:
                continue

    server_name = (
        parsed_rpc.get("result", {}).get("serverInfo", {}).get("name")
        if isinstance(parsed_rpc, dict) and isinstance(parsed_rpc.get("result"), dict)
        else None
    )
    if not server_name:
        res.error(f"MCP endpoint {mcp_url} did not return a valid JSON-RPC initialize result")
        return

    res.ok(f"MCP endpoint healthy: {mcp_url} (serverInfo.name={server_name})")


def probe_http_url(url: str, timeout: float) -> tuple[str, str]:
    """Return ('ok'|'warn'|'error', detail)."""
    # Strip fragment before requesting
    clean_url = urllib.parse.urldefrag(url).url
    methods = ("HEAD", "GET")
    last_err = ""

    for attempt in range(2):
        for method in methods:
            req = urllib.request.Request(
                clean_url,
                method=method,
                headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    if 200 <= resp.status < 400:
                        return "ok", f"HTTP {resp.status}"
                    last_err = f"HTTP {resp.status}"
            except urllib.error.HTTPError as exc:
                if method == "HEAD" and exc.code in (403, 405, 501):
                    continue
                if exc.code == 429:
                    return "warn", "HTTP 429 (rate-limited)"
                if exc.code in (500, 502, 503, 504):
                    last_err = f"HTTP {exc.code}"
                    break
                return "error", f"HTTP {exc.code}"
            except Exception as exc:
                last_err = str(exc)
                break
        if attempt == 0:
            time.sleep(1.0)

    return "warn" if last_err.startswith("HTTP 5") else "error", last_err or "request failed"


def validate_external_links(
    mcp_url: str | None, external_urls: set[str], timeout: float, res: ValidationResult
) -> None:
    if mcp_url:
        probe_mcp_endpoint(mcp_url, timeout, res)

    urls_to_probe = sorted(
        {urllib.parse.urldefrag(u).url for u in external_urls if u != mcp_url}
    )
    ok_count = 0
    for url in urls_to_probe:
        outcome, detail = probe_http_url(url, timeout)
        if outcome == "ok":
            ok_count += 1
        elif outcome == "warn":
            res.warn(f"External URL warning: {url} ({detail})")
        else:
            res.error(f"External URL broken: {url} ({detail})")

    res.ok(f"External HTTP URLs probed ({ok_count}/{len(urls_to_probe)} OK)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate Zero to Hundred plugin repository.")
    parser.add_argument(
        "--require-yaml",
        action="store_true",
        help="Require PyYAML to be installed for YAML validation.",
    )
    parser.add_argument(
        "--check-external",
        action="store_true",
        help="Also probe the live MCP endpoint and external HTTPS links.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Per-request timeout in seconds for --check-external (default: 10).",
    )
    args = parser.parse_args()

    res = ValidationResult()
    parsed_json = validate_json_files(res)
    validate_yaml_files(res, require_yaml=args.require_yaml)
    mcp_url, manifest_urls = validate_manifests(parsed_json, res)
    validate_skills(res, require_yaml=args.require_yaml)
    doc_urls = validate_markdown_docs(res)

    if args.check_external:
        validate_external_links(mcp_url, manifest_urls | doc_urls, args.timeout, res)

    for line in res.checked:
        print(f"OK: {line}")
    for line in res.warnings:
        print(f"WARN: {line}", file=sys.stderr)
    for line in res.errors:
        print(f"ERROR: {line}", file=sys.stderr)

    if res.errors:
        print(f"\nValidation failed with {len(res.errors)} error(s).", file=sys.stderr)
        return 1

    print("\nValidation passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
