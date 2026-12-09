"""Resolve redirect targets: where does each target found in a skill actually point?

Every target (notebook 03) gets a ``resolution`` and a finer ``resolution_kind``:

=================  ======================================================================
``bundled``        a relative path that appears in the skill's folder listing
                   (``artifact_siblings``): kinds ``file`` and ``folder``; an anchor
                   (``#setup``) is ``same_file``. A bundled file's ``bundled_text`` is
                   ``seen`` when its text is stored, else ``unseen`` (``unseen_reason``:
                   ``over_size_limit`` above 100,000 bytes, ``not_fetched`` past the
                   miner's 100-files-per-skill cap, ``no_text`` binary or empty).
``project_local``  a path that leaves the skill folder (``parent_folder`` ``../``,
                   ``absolute`` ``/x``, ``system`` ``/tmp``, ``home`` ``~/``,
                   ``project_variable`` ``$CLAUDE_PROJECT_DIR/``), a project name
                   (``agent_config`` AGENTS.md ``.claude/``, ``project_doc`` README,
                   ``config``, ``test``, ``project_folder`` ``src/``), a relative path the
                   complete listing does not have (``missing_skill_file`` for
                   ``references/``-style paths, else ``not_in_skill_folder``), or a link to
                   this machine (``local_service`` localhost, ``local_file`` file://,
                   ``app_link`` vscode://).
``external``       a URL. ``pinned`` when it holds a commit hash (``/blob/<sha>/``), so it
                   cannot change; otherwise ``branch_file`` (a file on a branch or tag),
                   ``branch_folder``, ``repo``, ``gist``, ``issue``, ``wiki``, ``release``,
                   ``package``, ``docs_site``, ``api``, ``remote_file``, ``image``,
                   ``video``, ``web_page``; other schemes ``cloud_storage`` (s3://),
                   ``database``, ``other_scheme``.
``unclear``        nothing concrete to resolve: ``placeholder`` (``path/to/x``,
                   ``example.com``), ``pattern`` (``*.md``), ``variable`` (``$OUT/x``),
                   ``no_listing`` / ``listing_incomplete`` (not found, but the listing is
                   missing or cut short), and detection mistakes: ``html_tag`` (``</div>``)
                   and ``code_name`` (``console.log``, ``Node.js``).
=================  ======================================================================

The checks run in the order of ``LINK_RULES`` and ``PATH_RULES``; the first that matches
wins, and a path found in the listing is ``bundled`` before any other check.

Bundled files with stored text are scanned too (``trace_chains``): their own targets are
found with ``redirections.find_targets`` and resolved the same way (relative to the
file's folder), and the files they reach are scanned in turn, up to ``max_hops`` links
from SKILL.md. Each distinct file text is scanned once; scans are kept on disk, so a
second run only resolves again.
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
import time
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from pathlib import Path
from typing import Iterator, Sequence

import duckdb
from record_files import _drop_partial_line
from redirections import find_targets

log = logging.getLogger(__name__)

SIZE_LIMIT = 100_000  # bytes: the largest stored sibling text is 99,995 bytes
DEFAULT_MAX_HOPS = 3  # SKILL.md -> file A (1) -> file B (2) -> target (3)
RESOLUTIONS = ("bundled", "project_local", "external", "unclear")

# Columns the resolver adds to each target.
RESOLUTION_COLUMNS = (
    "resolution",  # bundled / project_local / external / unclear
    "resolution_kind",  # the rule that decided it (module docstring)
    "matched_by",  # bundled paths: exact, skill_folder, root_relative or basename
    "resolved_entry",  # bundled: the entry in the skill's folder listing
    "entry_sha",  # bundled: git blob sha of that entry
    "bundled_text",  # bundled files: seen / unseen
    "unseen_reason",  # unseen files: over_size_limit / not_fetched / no_text
    "url_host",  # links: lower-cased host, without www.
)

# ---------------------------------------------------------------------------- rules
# Patterns are RE2 (DuckDB) and run on lower-cased text unless noted.

# Variables that stand for the skill's own folder: {baseDir}/ ${CLAUDE_SKILL_DIR}/ $SKILL_DIR/ <skill_root>/
SKILL_DIR_VARIABLE = r"^(\$\{?|\{\{?\s*|<)(claude_)?(skill|base)[_-]?(dir|path|root|folder|directory)?\s*(\}?\}?|>)/"

# Names that look like files or hosts but are code or products.
CODE_NAMES = (
    "console.log", "process.env", "res.json", "req.json", "response.json", "request.json", "resp.json",
    "node.js", "next.js", "nuxt.js", "vue.js", "react.js", "express.js", "nest.js", "three.js", "chart.js",
    "d3.js", "p5.js", "socket.io", "angular.js", "ember.js", "backbone.js", "alpine.js", "solid.js",
    "pdf.js", "tensorflow.js", "ml5.js", "anime.js", "video.js", "moment.js", "day.js", "knockout.js",
    "handlebars.js", "mustache.js", "underscore.js", "lodash.js", "babylon.js", "pixi.js", "matter.js",
    "phaser.js", "fabric.js", "paper.js", "tone.js", "vis.js", "leaflet.js", "mapbox.js", "plotly.js",
    "highcharts.js", "echarts.js", "hammer.js", "gsap.js", "swiper.js", "asp.net", "ado.net", "vb.net",
)
# A host whose last label is a file extension, not a web TLD (config.json/x read as a web address).
_FILE_TLD = r"\.(json|ya?ml|toml|txt|csv|tsv|js|mjs|cjs|ts|tsx|jsx|lock|log|cfg|conf|ini|xml|html?|ipynb|sql|sqlite|parquet|jsonl|mdx|rst|adoc|php|rb|java|kt|swift|cpp|hpp|dart|lua|env)$"

PLACEHOLDER_URL = (
    r"(^|[./])(your|my[-_])"  # your-domain.com, api.yourcompany.io, github.com/your-org
    r"|(^|\.)(example|domain|yourdomain|mydomain|yoursite|mysite|yourcompany|company|acme)\.[a-z]{2,6}([/?#]|$)"
    r"|\.(test|invalid|example)([/?#]|$)"  # reserved test TLDs
    r"|^(x{3,}|foo|bar|host|hostname|server|domain|ip|address|url)([/?#.]|$)"
    r"|[<>{}$]|\.\.\.|(^|/)path/to(/|$)"
)
PLACEHOLDER_URL_CAPS = r"/(OWNER|ORG|USER|USERNAME|REPO|REPOSITORY|NAME|PROJECT|ORGANIZATION|ACCOUNT|TEAM|WORKSPACE|ID|TOKEN|KEY)([/?#]|$)"  # on the original case
LOCAL_HOST = (
    r"^(localhost|127\.[0-9.]+|0\.0\.0\.0|\[::1\]|::1|host\.docker\.internal|10\.[0-9.]+|192\.168\.[0-9.]+"
    r"|172\.(1[6-9]|2[0-9]|3[01])\.[0-9.]+)$|\.(localhost|local|internal|lan)$"
)
PINNED = (
    r"/(blob|tree|raw|blame|commit|commits|src|resolve)/[0-9a-f]{7,40}([/?#]|$)"  # github, gitlab (/-/blob/), bitbucket, hugging face
    r"|^raw\.githubusercontent\.com/[^/]+/[^/]+/[0-9a-f]{7,40}/"
    r"|^gist\.github\.com/[^/]+/[0-9a-f]+/[0-9a-f]{40}([/?#]|$)"
    r"|^cdn\.jsdelivr\.net/gh/[^/]+/[^/@]+@[0-9a-f]{7,40}([/?#]|$)"
)
GIST = r"^gist\.github(usercontent)?\.com/"
BRANCH_FILE = (
    r"^github\.com/[^/]+/[^/]+/(blob|raw|blame|edit)/|^raw\.githubusercontent\.com/|^gitlab\.[a-z.]+/.+/-/(blob|raw)/"
    r"|^bitbucket\.org/[^/]+/[^/]+/(src|raw)/[^/]+/.|^codeberg\.org/[^/]+/[^/]+/(src|raw)/|^cdn\.jsdelivr\.net/gh/"
    r"|^huggingface\.co/.+/(blob|resolve|raw)/"
)
BRANCH_FOLDER = r"^github\.com/[^/]+/[^/]+/tree/|^gitlab\.[a-z.]+/.+/-/tree/|^huggingface\.co/.+/tree/"
ISSUE = (
    r"^github\.com/[^/]+/[^/]+/(issues|pull|pulls|discussions)([/?#]|$)|^gitlab\.[a-z.]+/.+/-/(issues|merge_requests)([/?#]|$)"
    r"|\.atlassian\.net/(browse|jira)/|^linear\.app/[^/]+/issue/|^bugzilla\.|/(issues|bugs|tickets)/[0-9]+([/?#]|$)"
)
WIKI = r"^github\.com/[^/]+/[^/]+/wiki([/?#]|$)|(^|\.)(wikipedia|wikimedia|wiktionary|wikidata)\.org|(^|\.)wiki\.|/wiki([/?#]|$)|/wiki/"
RELEASE = r"^github\.com/[^/]+/[^/]+/releases([/?#]|$)|/-/releases([/?#]|$)"
REPO = (
    r"^(github\.com|gitlab\.com|bitbucket\.org|codeberg\.org|git\.sr\.ht|gitee\.com|huggingface\.co)/[^/?#]+/[^/?#]+/?([?#].*)?$"
    r"|\.git/?$"
)
PACKAGE = (
    r"^(npmjs\.com/package/|pypi\.org/(project|simple)/|crates\.io/crates/|pkg\.go\.dev/|rubygems\.org/gems/"
    r"|hub\.docker\.com/|packagist\.org/packages/|nuget\.org/packages/|pub\.dev/packages/|formulae\.brew\.sh/"
    r"|marketplace\.visualstudio\.com/|open-vsx\.org/|registry\.npmjs\.org/|anaconda\.org/|cran\.r-project\.org/"
    r"|metacpan\.org/|hex\.pm/packages/|libraries\.io/|unpkg\.com/|cdn\.jsdelivr\.net/npm/|jsr\.io/)"
)
VIDEO = r"^(youtube\.com|m\.youtube\.com|youtu\.be|vimeo\.com|loom\.com|twitch\.tv)/"
IMAGE = (
    r"^(img\.shields\.io|badge\.fury\.io|badgen\.net|camo\.githubusercontent\.com|user-images\.githubusercontent\.com"
    r"|private-user-images\.githubusercontent\.com|avatars\.githubusercontent\.com|i\.imgur\.com)/"
    r"|\.(png|jpe?g|gif|svg|webp|ico|bmp|avif)([?#]|$)"
)
DOCS_SITE = (
    r"^(docs?|developers?|learn|help|support|manual|guides?|reference|devdocs|api-docs|apidocs|documentation|kb)\."
    r"|\.readthedocs\.(io|org)([/?#]|$)|\.gitbook\.io([/?#]|$)|\.mintlify\.(app|dev)([/?#]|$)"
    r"|/(docs?|documentation|reference|references|guides?|manual|tutorials?|handbook|api-reference|api-docs|apidocs"
    r"|learn|getting-started|quickstart)([/?#]|$)"
)
API = (
    r"^api\.|^[a-z0-9-]+\.api\.|^(hooks|webhooks?|graph|gateway|rpc|mainnet|testnet)\."
    r"|/api/|/v[0-9]+(\.[0-9]+)?([/?#]|$)|/graphql([/?#]|$)|/rest/|/rpc([/?#]|$)"
)
REMOTE_FILE = (
    r"/[^/?#]+\.(sh|bash|zsh|ps1|py|js|mjs|cjs|ts|rb|pl|php|json|jsonl|ya?ml|toml|xml|csv|tsv|txt|md|mdx|pdf|zip|tar"
    r"|gz|tgz|bz2|xz|7z|whl|jar|exe|msi|dmg|pkg|deb|rpm|apk|appimage|bin|wasm|onnx|gguf|safetensors|pt|ckpt|parquet"
    r"|db|sqlite|ipynb|docx|xlsx|pptx|epub|mp3|mp4|wav|webm|mov)([?#]|$)"
)
APP_SCHEMES = (
    "vscode", "vscode-insiders", "cursor", "windsurf", "zed", "obsidian", "chrome", "chrome-extension", "edge",
    "about", "slack", "zoommtg", "msteams", "notion", "raycast", "spotify", "steam", "figma", "jetbrains", "idea",
    "claude", "x-apple", "shortcuts", "things", "bear", "logseq",
)
CLOUD_SCHEMES = ("s3", "s3a", "s3n", "gs", "gcs", "az", "abfs", "abfss", "wasb", "wasbs", "adl", "hdfs", "r2", "oss", "cos", "minio")
REPO_SCHEMES = ("git", "ssh", "git+ssh", "svn", "svn+ssh", "hg", "bzr")
DATABASE_SCHEMES = (
    "postgres", "postgresql", "mysql", "mariadb", "mongodb", "mongodb+srv", "redis", "rediss", "amqp", "amqps",
    "kafka", "clickhouse", "cassandra", "neo4j", "neo4j+s", "bolt", "mssql", "sqlserver", "snowflake",
    "cockroachdb", "nats", "mqtt", "libsql", "duckdb", "turso", "supabase",
)
API_SCHEMES = ("ws", "wss", "grpc", "grpcs")

PLACEHOLDER_PATH = (
    r"(^|/)path/to(/|$)|(^|/)to/your|(^|/)your|(^|/)my[-_]|\.\.\."
    r"|(^|/)(foo|bar|baz|qux|xxx+|placeholder|example|something|somewhere|filename|file_name|dirname|dir_name"
    r"|folder_name|some[-_]?(file|dir|folder|path))(\.[a-z0-9]+)?(/|$)"
)
HOME = (
    r"^~|^(\$home|\$\{home\}|\$userprofile|\$\{userprofile\}|\$env:userprofile|\$env:appdata|%userprofile%|%appdata%"
    r"|%localappdata%|\$xdg_[a-z_]+|\$\{xdg_[a-z_]+\})(/|$)|^/(users|home|root)(/|$)"
)
PROJECT_VARIABLE = (
    r"^\$\{?(claude_project_dir|project_(root|dir|path)|workspace(_root|_dir|_folder)?|repo_root|git_root|root_dir|pwd|cwd"
    r"|github_workspace|ci_project_dir|workspacefolder|workspaceroot)\}?(/|$)"
)
SYSTEM = r"^/(tmp|dev|etc|usr|var|opt|bin|sbin|proc|sys|lib|lib64|library|system|applications|private|volumes|mnt|media|srv|run|boot|snap|nix)(/|$)"
AGENT_CONFIG = (
    r"(^|/)\.(claude|cursor|codex|gemini|agents?|windsurf|cline|clinerules|roo|kiro|continue|aider|opencode|amazonq|junie"
    r"|augment|qwen|trae|copilot|goose|kilocode|zed)(/|$)"
    r"|(^|/)(agents|agent|claude|claude\.local|gemini|codex|copilot-instructions)\.md$"
    r"|(^|/)\.(cursorrules|windsurfrules|clinerules|mcp\.json)$|(^|/)mcp\.json$"
)
PROJECT_DOC = (
    r"(^|/)(readme|contributing|changelog|changes|history|license|licence|notice|authors|code_of_conduct|security"
    r"|architecture|roadmap|todo)(\.[a-z0-9]+)?$|^docs?(/|$)"
)
TEST = (
    r"(^|/)(tests?|__tests__|specs?|e2e|cypress|playwright)(/|$)|(^|/)test_[^/]*\.py$|_test\.(py|go|rs|exs?)$"
    r"|\.(test|spec)\.[a-z0-9]+$|(^|/)conftest\.py$"
    r"|(^|/)(pytest\.ini|(jest|vitest|playwright|cypress)\.config\.[a-z]+|karma\.conf\.[a-z]+)$"
)
CONFIG = (
    r"(^|/)\.(github|vscode|idea|devcontainer|husky|circleci|gitlab|config)(/|$)"
    r"|(^|/)(package(-lock)?\.json|pnpm-(lock|workspace)\.yaml|yarn\.lock|bun\.lockb?|deno\.jsonc?|pyproject\.toml"
    r"|setup\.(py|cfg)|requirements[^/]*\.(txt|in)|pipfile(\.lock)?|poetry\.lock|uv\.lock|cargo\.(toml|lock)"
    r"|go\.(mod|sum|work)|gemfile(\.lock)?|makefile|justfile|dockerfile[^/]*|docker-compose[^/]*\.ya?ml|compose\.ya?ml"
    r"|tsconfig[^/]*\.json|jsconfig\.json|\.env[^/]*|\.gitignore|\.gitattributes|\.gitmodules|\.npmrc|\.nvmrc"
    r"|\.python-version|\.tool-versions|\.editorconfig|\.prettierrc[^/]*|\.eslintrc[^/]*|\.babelrc|\.gitlab-ci\.ya?ml"
    r"|[^/]+\.config\.(js|cjs|mjs|ts|cts|mts|json)|tox\.ini|\.pre-commit-config\.ya?ml|settings\.json"
    r"|config\.(json|ya?ml|toml|ini)|build\.gradle(\.kts)?|settings\.gradle(\.kts)?|pom\.xml|composer\.json"
    r"|vercel\.json|netlify\.toml|wrangler\.(toml|jsonc?)|firebase\.json|turbo\.json|nx\.json|angular\.json"
    r"|biome\.jsonc?|cmakelists\.txt)$"
)
PROJECT_FOLDER = (
    r"^(src|lib|app|apps|packages|components|pages|server|client|backend|frontend|public|static|cmd|internal|pkg"
    r"|services|modules|utils|hooks|styles|migrations|prisma|supabase|infra|terraform|k8s|deploy|build|dist|out"
    r"|output|outputs|data|logs|tmp)(/|$)"
)
SKILL_STYLE_FOLDER = r"^(references?|refs|scripts|assets|templates|resources|examples|prompts|agents|workflows|rules)(/|$)"


def _q(text: str) -> str:
    """A SQL string literal."""
    return "'" + text.replace("'", "''") + "'"


def _in(values: Sequence[str]) -> str:
    return "(" + ", ".join(map(_q, values)) + ")"


def _re(column: str, pattern: str) -> str:
    return f"regexp_matches({column}, {_q(pattern)})"


# (resolution, kind, SQL condition) for url, url_no_scheme and other_uri targets, in order.
# Columns: target, target_type, _scheme (lower, '' without one), _u (lower, no scheme/user/www.), url_host.
LINK_RULES: list[tuple[str, str, str]] = [
    ("unclear", "code_name", f"target_type = 'url_no_scheme' AND (url_host IN {_in(CODE_NAMES)} OR {_re('url_host', _FILE_TLD)})"),
    ("project_local", "local_file", "_scheme IN ('file', 'sqlite')"),
    ("project_local", "app_link", f"_scheme IN {_in(APP_SCHEMES)}"),
    ("project_local", "local_service", _re("url_host", LOCAL_HOST)),
    ("unclear", "placeholder", f"url_host = '' OR {_re('_u', PLACEHOLDER_URL)} OR {_re('target', PLACEHOLDER_URL_CAPS)}"),
    ("external", "pinned", _re("_u", PINNED)),
    ("external", "cloud_storage", f"_scheme IN {_in(CLOUD_SCHEMES)}"),
    ("external", "repo", f"_scheme IN {_in(REPO_SCHEMES)}"),
    ("external", "database", f"_scheme IN {_in(DATABASE_SCHEMES)}"),
    ("external", "api", f"_scheme IN {_in(API_SCHEMES)}"),
    ("external", "other_scheme", "target_type = 'other_uri'"),
    # http, https, ftp and addresses without a scheme
    ("external", "gist", _re("_u", GIST)),
    ("external", "branch_file", _re("_u", BRANCH_FILE)),
    ("external", "branch_folder", _re("_u", BRANCH_FOLDER)),
    ("external", "issue", _re("_u", ISSUE)),
    ("external", "wiki", _re("_u", WIKI)),
    ("external", "release", _re("_u", RELEASE)),
    ("external", "repo", _re("_u", REPO)),
    ("external", "package", _re("_u", PACKAGE)),
    ("external", "video", _re("_u", VIDEO)),
    ("external", "image", _re("_u", IMAGE)),
    ("external", "docs_site", _re("_u", DOCS_SITE)),
    ("external", "api", _re("_u", API)),
    ("external", "remote_file", _re("_u", REMOTE_FILE)),
    ("external", "web_page", "true"),
]

# (resolution, kind, SQL condition) for file and path targets, in order.
# Columns: target, after_lt, _entry (the listing entry found, or NULL), _lp (the normalized
# path, lower-cased), _own (the skill file's own name, e.g. SKILL.md, which the listing
# leaves out), _listing_known, _listing_complete.
PATH_RULES: list[tuple[str, str, str]] = [
    ("bundled", "file", "_entry.entry_type = 'file'"),
    ("bundled", "folder", "_entry.entry_type = 'dir'"),
    ("bundled", "same_file", "_p = _own OR _c_folder = _own OR _alt_p = _own"),
    ("unclear", "html_tag", "after_lt AND regexp_full_match(target, '/[A-Za-z][A-Za-z0-9-]*')"),
    ("unclear", "code_name", f"lower(target) IN {_in(CODE_NAMES)} OR lower(split_part(target, '/', 1)) IN {_in(CODE_NAMES)}"),
    ("unclear", "placeholder", f"_lp IS NULL OR {_re('_lp', PLACEHOLDER_PATH)}"),
    ("unclear", "pattern", "contains(_lp, '*')"),
    ("project_local", "parent_folder", "_lp = '..' OR starts_with(_lp, '../')"),
    ("project_local", "home", _re("_lp", HOME)),
    ("project_local", "project_variable", _re("_lp", PROJECT_VARIABLE)),
    ("project_local", "system", _re("_lp", SYSTEM)),
    ("project_local", "absolute", "starts_with(_lp, '/')"),
    ("unclear", "variable", _re("_lp", r"[$%{}<>\[\]]")),
    ("project_local", "agent_config", _re("_lp", AGENT_CONFIG)),
    ("project_local", "project_doc", _re("_lp", PROJECT_DOC)),
    ("project_local", "test", _re("_lp", TEST)),
    ("project_local", "config", _re("_lp", CONFIG)),
    ("project_local", "project_folder", _re("_lp", PROJECT_FOLDER)),
    ("unclear", "no_listing", "NOT coalesce(_listing_known, false)"),
    ("unclear", "listing_incomplete", "NOT coalesce(_listing_complete, false)"),
    ("project_local", "missing_skill_file", _re("_lp", SKILL_STYLE_FOLDER)),
    ("project_local", "not_in_skill_folder", "true"),
]

KIND_RESOLUTION: dict[str, str] = {"same_file": "bundled"}  # also anchors (#setup)
for _resolution, _kind, _ in LINK_RULES + PATH_RULES:
    assert KIND_RESOLUTION.setdefault(_kind, _resolution) == _resolution, f"kind {_kind} has two resolutions"


def _case(rules: Sequence[tuple[str, str, str]]) -> str:
    return "CASE " + " ".join(f"WHEN {cond} THEN {_q(kind)}" for _, kind, cond in rules) + " END"


# ---------------------------------------------------------------------------- the resolver (SQL)


def prepare_listing(con: duckdb.DuckDBPyConnection, skills_path: str | Path, siblings_path: str | Path) -> None:
    """Temp tables the resolver joins: ``_listing`` (each skill's folder entries),
    ``_listing_names`` (entries whose file name is unique in their skill) and
    ``_skill_info`` (whether the listing exists and is complete). Built once per connection
    (reads the sibling table once, under a minute)."""
    exists = con.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE temporary AND table_name IN ('_listing', '_listing_names', '_skill_info')"
    ).fetchone()[0]
    if exists == 3:
        return
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _skill_info AS
        SELECT repo_full_name, path,
               coalesce(composition_fetched, 0) = 1                                         AS listing_known,
               coalesce(composition_fetched, 0) = 1 AND coalesce(composition_truncated, 0) = 0 AS listing_complete
        FROM read_parquet(?)
        """,
        [str(skills_path)],
    )
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _listing AS
        SELECT s.repo_full_name, s.artifact_path, rtrim(s.entry_name, '/') AS entry_name,
               struct_pack(entry_name := rtrim(s.entry_name, '/'), entry_type := s.entry_type,
                           entry_size := s.entry_size, entry_sha := s.entry_sha,
                           content_fetched := s.content_fetched, has_text := s.content IS NOT NULL) AS entry
        FROM read_parquet(?) s
        SEMI JOIN _skill_info k ON k.repo_full_name = s.repo_full_name AND k.path = s.artifact_path
        """,
        [str(siblings_path)],
    )
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _listing_names AS
        SELECT repo_full_name, artifact_path, regexp_extract(entry_name, '[^/]*$') AS base_name, any_value(entry) AS entry
        FROM _listing
        GROUP BY ALL
        HAVING count(*) = 1
        """
    )


_HELPER_COLUMNS = (
    "_skill_dir", "_own", "_folder", "_scheme", "_u", "_p", "_lp", "_alt_p", "_c_folder", "_c_name",
    "_entry", "_listing_known", "_listing_complete",
)


def _normalize(column: str) -> str:
    """SQL: a path made relative to the skill folder: no ?query/#fragment, no skill-folder
    variable ({baseDir}/), no leading ./ and no trailing /. NULL when nothing is left."""
    no_query = f"regexp_replace({column}, '[?#].*$', '')"
    no_variable = f"regexp_replace({no_query}, {_q(SKILL_DIR_VARIABLE)}, '', 'i')"
    return f"nullif(rtrim(regexp_replace({no_variable}, '^(\\./)+', ''), '/'), '')"


def resolve_query(source: str) -> str:
    """SQL resolving every row of ``source`` (a table, view or ``(SELECT ...)``).

    ``source`` needs: ``repo_full_name``, ``path`` (the skill), ``target``, ``target_type``,
    ``lookup`` (the path to look up, relative to the skill folder: the target itself for
    SKILL.md), ``alt_lookup`` (a second path to try, or NULL) and ``after_lt`` (the target
    follows a ``<``). The result has all of ``source``'s columns plus ``RESOLUTION_COLUMNS``.
    Needs ``prepare_listing`` first.
    """
    link_types = "('url', 'url_no_scheme', 'other_uri')"
    return f"""
    WITH s AS (
        SELECT *,
               regexp_replace(path, '/?[^/]*$', '') AS _skill_dir,
               regexp_extract(path, '[^/]*$') AS _own,
               CASE WHEN target_type IN {link_types}
                    THEN lower(regexp_extract(target, '^([a-z][a-z0-9+.-]*)://', 1, 'i')) END AS _scheme,
               CASE WHEN target_type IN {link_types}
                    THEN regexp_replace(regexp_replace(regexp_replace(lower(target), '^[a-z][a-z0-9+.-]*://', ''),
                                                       '^[^/@]*@', ''), '^www\\.', '') END AS _u,
               CASE WHEN target_type IN ('file', 'path') THEN {_normalize('lookup')} END AS _p,
               CASE WHEN target_type IN ('file', 'path') THEN {_normalize('alt_lookup')} END AS _alt_p
        FROM {source}
    ),
    c AS (
        SELECT *,
               regexp_extract(_skill_dir, '[^/]*$') AS _folder,
               regexp_extract(_u, '^([^/:?#]*)', 1) AS url_host,
               lower(_p) AS _lp,
               CASE WHEN NOT contains(_p, '/') THEN _p END AS _c_name
        FROM s
    ),
    f AS (  -- the path with the skill's own folder name cut off: skills/pdf/references/a.md -> references/a.md
        SELECT *,
               CASE WHEN _folder = '' OR _p IS NULL THEN NULL
                    WHEN starts_with(_p, _folder || '/') THEN substr(_p, length(_folder) + 2)
                    WHEN contains(_p, '/' || _folder || '/')
                    THEN substr(_p, length(_p) - strpos(reverse(_p), reverse('/' || _folder || '/')) + 2)
               END AS _c_folder
        FROM c
    ),
    j AS (
        SELECT f.*,
               coalesce(e1.entry, e2.entry, e3.entry, e4.entry) AS _entry,
               CASE WHEN e1.entry IS NOT NULL THEN 'exact'
                    WHEN e2.entry IS NOT NULL THEN 'skill_folder'
                    WHEN e3.entry IS NOT NULL THEN 'root_relative'
                    WHEN e4.entry IS NOT NULL THEN 'basename' END AS matched_by,
               k.listing_known AS _listing_known,
               k.listing_complete AS _listing_complete
        FROM f
        LEFT JOIN _listing e1
               ON e1.repo_full_name = f.repo_full_name AND e1.artifact_path = f.path AND e1.entry_name = f._p
        LEFT JOIN _listing e2
               ON e2.repo_full_name = f.repo_full_name AND e2.artifact_path = f.path AND e2.entry_name = f._c_folder
        LEFT JOIN _listing e3
               ON e3.repo_full_name = f.repo_full_name AND e3.artifact_path = f.path AND e3.entry_name = f._alt_p
        LEFT JOIN _listing_names e4
               ON e4.repo_full_name = f.repo_full_name AND e4.artifact_path = f.path AND e4.base_name = f._c_name
        LEFT JOIN _skill_info k
               ON k.repo_full_name = f.repo_full_name AND k.path = f.path
    ),
    r AS (
        SELECT *,
               CASE WHEN target_type = 'anchor' THEN 'same_file'
                    WHEN target_type IN {link_types} THEN {_case(LINK_RULES)}
                    ELSE {_case(PATH_RULES)} END AS resolution_kind
        FROM j
    )
    SELECT * EXCLUDE ({", ".join(_HELPER_COLUMNS)}, resolution_kind, matched_by, url_host),
           CASE {" ".join(f"WHEN resolution_kind = {_q(k)} THEN {_q(v)}" for k, v in KIND_RESOLUTION.items())} END AS resolution,
           resolution_kind,
           CASE WHEN resolution_kind IN ('file', 'folder') THEN matched_by END AS matched_by,
           CASE WHEN resolution_kind IN ('file', 'folder') THEN _entry.entry_name END AS resolved_entry,
           CASE WHEN resolution_kind IN ('file', 'folder') THEN _entry.entry_sha END AS entry_sha,
           CASE WHEN resolution_kind = 'file' THEN CASE WHEN _entry.has_text THEN 'seen' ELSE 'unseen' END END AS bundled_text,
           CASE WHEN resolution_kind = 'file' AND NOT _entry.has_text THEN
                CASE WHEN _entry.entry_size > {SIZE_LIMIT} THEN 'over_size_limit'
                     WHEN _entry.content_fetched = 1 THEN 'no_text'
                     ELSE 'not_fetched' END END AS unseen_reason,
           CASE WHEN target_type IN {link_types} THEN url_host END AS url_host
    FROM r
    """


def resolve_targets(
    con: duckdb.DuckDBPyConnection,
    targets_path: str | Path,
    skills_path: str | Path,
    siblings_path: str | Path,
    out_path: str | Path,
    *,
    overwrite: bool = False,
) -> Path:
    """Resolve every target of ``targets_path`` (notebook 03) and save them to ``out_path``
    with a ``target_id`` (md5 of the skill key and ``start_char``) and ``RESOLUTION_COLUMNS``.
    Skipped when ``out_path`` exists, unless ``overwrite=True``."""
    out_path = Path(out_path)
    if out_path.exists() and not overwrite:
        log.info("%s already exists, skipping", out_path)
        return out_path
    started = time.time()
    prepare_listing(con, skills_path, siblings_path)
    source = f"""(
        SELECT md5(repo_full_name || chr(10) || path || chr(10) || CAST(start_char AS VARCHAR)) AS target_id, *,
               target AS lookup, NULL::VARCHAR AS alt_lookup,
               coalesce(touches_target AND ends_with(last_word, '<'), false) AS after_lt
        FROM read_parquet({_q(str(targets_path))})
    )"""
    query = f"SELECT * EXCLUDE (lookup, alt_lookup, after_lt) FROM ({resolve_query(source)})"
    _copy(con, query, out_path)
    log.info("resolved targets -> %s in %.0fs", out_path, time.time() - started)
    return out_path


def _copy(con: duckdb.DuckDBPyConnection, query: str, path: Path) -> None:
    """COPY a query to Parquet (to .tmp first, then renamed)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    con.execute("SET preserve_insertion_order = false")
    try:
        con.execute(f"COPY ({query}) TO {_q(str(tmp))} (FORMAT parquet, COMPRESSION zstd)")
    finally:
        con.execute("RESET preserve_insertion_order")
    tmp.replace(path)




# ---------------------------------------------------------------------------- scanning bundled files (Python)

_ANCHORED = ("/", "~", "$", "{", "<", "%", "[")

SCAN_SCHEMA = {
    "entry_sha": "VARCHAR",  # the file's git blob sha: the same text is scanned once
    "target_index": "BIGINT",  # 1, 2, ... within the file; 0 marks "file scanned" (written after its targets)
    "target": "VARCHAR",
    "target_type": "VARCHAR",
    "extension": "VARCHAR",
    "start_char": "BIGINT",
    "end_char": "BIGINT",
    "line_number": "BIGINT",
    "after_lt": "BOOLEAN",  # the target follows a '<' (</div> -> /div)
    "anchored": "BOOLEAN",  # not relative to the file's folder: a link, /x, ~/x, $VAR/x, {baseDir}/x
    "up": "BIGINT",  # relative paths: leading ../ after normalizing
    "rest": "VARCHAR",  # relative paths: the rest, e.g. ../../scripts/a.py -> up 2, rest scripts/a.py
}


def relative_parts(target: str, target_type: str) -> tuple[bool, int, str]:
    """(anchored, up, rest) of a target found inside a bundled file.

    Relative file/path targets are normalized (``./a/../b.md`` -> ``b.md``) and their
    leading ``../`` counted, so SQL can join them to the file's folder.
    """
    if target_type not in ("file", "path") or target.startswith(_ANCHORED):
        return True, 0, target
    path = target.split("#", 1)[0].split("?", 1)[0]
    rest = posixpath.normpath(path) if path else ""
    if rest == ".":
        rest = ""
    up = 0
    while rest == ".." or rest.startswith("../"):
        up += 1
        rest = rest[3:]
    return False, up, rest


def scan_text(entry_sha: str, text: str) -> list[dict]:
    """Rows of ``SCAN_SCHEMA`` for one file: one row per target, then the marker row."""
    rows: list[dict] = []
    for index, t in enumerate(find_targets(text), 1):
        anchored, up, rest = relative_parts(t.target, t.type)
        rows.append(
            {
                "entry_sha": entry_sha,
                "target_index": index,
                "target": t.target,
                "target_type": t.type,
                "extension": t.extension,
                "start_char": t.start,
                "end_char": t.end,
                "line_number": t.line,
                "after_lt": t.start > 0 and text[t.start - 1] == "<",
                "anchored": anchored,
                "up": up,
                "rest": rest,
            }
        )
    rows.append({"entry_sha": entry_sha, "target_index": 0})  # last: a marker means all rows are written
    return rows


def _scan_chunk(items: Sequence[tuple[str, str]]) -> str:
    """Worker: scan several files and return their rows as JSON lines."""
    lines = [json.dumps(row, ensure_ascii=False) for sha, text in items for row in scan_text(sha, text or "")]
    return "\n".join(lines) + "\n"


def _jsonl_sql(path: Path) -> str:
    columns = ", ".join(f"{_q(name)}: {_q(t)}" for name, t in SCAN_SCHEMA.items())
    # DISTINCT: rows of a file cut off by a crash are written again when it is rescanned.
    return f"SELECT DISTINCT * FROM read_json({_q(str(path))}, format = 'newline_delimited', columns = {{{columns}}})"


def _scans_view(con: duckdb.DuckDBPyConnection, scans_dir: Path) -> None:
    """``_scans``: every scan saved so far: finished Parquet parts plus an interrupted JSON-lines part."""
    parts = [f"SELECT {', '.join(SCAN_SCHEMA)} FROM read_parquet({_q(str(p))})" for p in sorted(scans_dir.glob("scan_*.parquet"))]
    for jsonl in sorted(scans_dir.glob("scan_*.jsonl")):
        _drop_partial_line(jsonl)
        if jsonl.stat().st_size:
            parts.append(_jsonl_sql(jsonl))
    if not parts:
        parts = ["SELECT " + ", ".join(f"NULL::{t} AS {name}" for name, t in SCAN_SCHEMA.items()) + " LIMIT 0"]
    con.execute("CREATE OR REPLACE TEMP VIEW _scans AS " + " UNION ALL ".join(parts))


def _scan_missing(
    con: duckdb.DuckDBPyConnection,
    siblings_path: str | Path,
    scans_dir: Path,
    workers: int,
    files_per_task: int = 32,
) -> int:
    """Scan the text of every ``_frontier`` file that is not in ``_scans`` yet; returns files scanned."""
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _to_scan AS
        SELECT DISTINCT f.entry_sha FROM _frontier f
        ANTI JOIN (SELECT entry_sha FROM _scans WHERE target_index = 0) s ON s.entry_sha = f.entry_sha
        """
    )
    total = con.execute("SELECT count(*) FROM _to_scan").fetchone()[0]
    if total == 0:
        return 0
    scans_dir.mkdir(parents=True, exist_ok=True)
    jsonl = next(iter(sorted(scans_dir.glob("scan_*.jsonl"))), None)  # an interrupted part is continued
    if jsonl is None:
        jsonl = scans_dir / f"scan_{len(list(scans_dir.glob('scan_*.parquet'))):03d}.jsonl"
    log.info("chains: scanning %s files -> %s", f"{total:,}", jsonl.name)

    # Stream the texts on this connection (it holds the temp tables); same text twice is scanned once.
    con.execute(
        """
        SELECT s.entry_sha, s.content FROM read_parquet(?) s
        SEMI JOIN _to_scan t ON t.entry_sha = s.entry_sha
        WHERE s.content IS NOT NULL
        """,
        [str(siblings_path)],
    )

    def chunks() -> Iterator[list[tuple[str, str]]]:
        seen: set[str] = set()
        chunk: list[tuple[str, str]] = []
        while rows := con.fetchmany(1000):
            for sha, text in rows:
                if sha in seen:
                    continue
                seen.add(sha)
                chunk.append((sha, text))
                if len(chunk) == files_per_task:
                    yield chunk
                    chunk = []
        if chunk:
            yield chunk

    done, next_report, started = 0, 100_000, time.time()
    with open(jsonl, "a", encoding="utf-8") as out, ProcessPoolExecutor(workers) as pool:
        pending: dict = {}

        def collect(futures) -> None:
            nonlocal done, next_report
            for future in futures:
                out.write(future.result())
                out.flush()
                done += pending.pop(future)
            if done >= next_report:
                log.info("chains: %s of %s files scanned (%.0fs)", f"{done:,}", f"{total:,}", time.time() - started)
                next_report += 100_000

        for chunk in chunks():
            pending[pool.submit(_scan_chunk, chunk)] = len(chunk)
            if len(pending) >= workers * 4:  # bounded: texts are read only as fast as they are scanned
                finished, _ = wait(pending, return_when=FIRST_COMPLETED)
                collect(finished)
        collect(list(pending))

    # The part is complete: keep it as Parquet.
    parquet = jsonl.with_suffix(".parquet")
    tmp = parquet.with_name(parquet.name + ".tmp")
    con.execute(f"COPY ({_jsonl_sql(jsonl)}) TO {_q(str(tmp))} (FORMAT parquet, COMPRESSION zstd)")
    tmp.replace(parquet)
    jsonl.unlink()
    log.info("chains: %s files scanned in %.0fs", f"{done:,}", time.time() - started)
    return done


# ---------------------------------------------------------------------------- chains


def _chain_source(hop: int) -> str:
    """The targets inside the ``_frontier`` files (reached at ``hop - 1``), with the
    columns ``resolve_query`` needs; relative paths are joined to the file's folder."""
    return f"""(
        SELECT fr.repo_full_name, fr.path, {hop} AS hop, fr.from_file,
               sc.target_index, sc.target, sc.target_type, sc.extension, sc.start_char, sc.end_char,
               sc.line_number, sc.after_lt,
               CASE WHEN sc.anchored THEN sc.target
                    WHEN sc.up = 0 THEN concat_ws('/', nullif(fr.base_dir, ''), nullif(sc.rest, ''))
                    WHEN sc.up <= fr.base_depth
                    THEN concat_ws('/', nullif(array_to_string(string_split(fr.base_dir, '/')[1:fr.base_depth - sc.up], '/'), ''),
                                   nullif(sc.rest, ''))
                    ELSE repeat('../', CAST(sc.up - fr.base_depth AS INTEGER)) || sc.rest
               END AS lookup,
               CASE WHEN NOT sc.anchored AND sc.up = 0 AND fr.base_dir <> '' THEN sc.rest END AS alt_lookup
        FROM (SELECT *, regexp_replace(from_file, '/?[^/]*$', '') AS base_dir,
                     length(from_file) - length(replace(from_file, '/', '')) AS base_depth
              FROM _frontier) fr
        JOIN _scans sc ON sc.entry_sha = fr.entry_sha AND sc.target_index > 0
    )"""


def trace_chains(
    con: duckdb.DuckDBPyConnection,
    resolved_path: str | Path,
    skills_path: str | Path,
    siblings_path: str | Path,
    edges_path: str | Path,
    summary_path: str | Path,
    scans_dir: str | Path,
    *,
    max_hops: int = DEFAULT_MAX_HOPS,
    workers: int | None = None,
    overwrite: bool = False,
) -> tuple[Path, Path]:
    """Follow bundled files with stored text, up to ``max_hops`` links from SKILL.md.

    Hop 1 is a SKILL.md target (``resolved_path``). The bundled files reached at hop
    ``h`` are scanned and their targets saved as hop ``h + 1``, until ``max_hops``; a file
    is followed once per skill, at its shortest distance from SKILL.md.

    * ``edges_path``: one row per target inside a bundled file: the skill, ``hop``,
      ``from_file`` (the bundled file it is written in), the target and its resolution.
    * ``summary_path``: one row per (skill, bundled file reached at hop 1): what that file
      and the files it leads to point to (``chain_*`` columns).
    * ``scans_dir``: the scans of the files' text, reused by later runs (and continued
      after an interruption).

    Skipped when both outputs exist, unless ``overwrite=True``.
    """
    edges_path, summary_path, scans_dir = Path(edges_path), Path(summary_path), Path(scans_dir)
    if edges_path.exists() and summary_path.exists() and not overwrite:
        log.info("%s and %s already exist, skipping", edges_path, summary_path)
        return edges_path, summary_path
    if max_hops < 2:
        raise ValueError("max_hops must be at least 2 (SKILL.md -> bundled file -> its targets)")
    workers = workers or max(1, (os.cpu_count() or 2) - 1)
    started = time.time()
    prepare_listing(con, skills_path, siblings_path)
    _scans_view(con, scans_dir)

    # Hop 1: the bundled files with text that SKILL.md points to.
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE _visited AS
        SELECT DISTINCT repo_full_name, path, resolved_entry AS from_file, entry_sha, 1 AS hop
        FROM read_parquet(?)
        WHERE resolution_kind = 'file' AND bundled_text = 'seen'
        """,
        [str(resolved_path)],
    )
    con.execute("CREATE OR REPLACE TEMP TABLE _frontier AS SELECT * FROM _visited")
    parts: list[Path] = []
    for hop in range(2, max_hops + 1):
        files = con.execute("SELECT count(*) FROM _frontier").fetchone()[0]
        log.info("chains: hop %d: following %s bundled files", hop, f"{files:,}")
        if files == 0:
            break
        if _scan_missing(con, siblings_path, scans_dir, workers):
            _scans_view(con, scans_dir)
        part = edges_path.with_name(f"{edges_path.stem}.hop{hop}.parquet")
        _copy(con, f"SELECT * EXCLUDE (lookup, alt_lookup, after_lt) FROM ({resolve_query(_chain_source(hop))})", part)
        parts.append(part)
        if hop == max_hops:
            break
        # Next: the bundled files with text reached now that were not followed before.
        con.execute(
            f"""
            CREATE OR REPLACE TEMP TABLE _frontier AS
            SELECT DISTINCT e.repo_full_name, e.path, e.resolved_entry AS from_file, e.entry_sha, {hop} AS hop
            FROM read_parquet({_q(str(part))}) e
            ANTI JOIN _visited v
                   ON v.repo_full_name = e.repo_full_name AND v.path = e.path AND v.from_file = e.resolved_entry
            WHERE e.resolution_kind = 'file' AND e.bundled_text = 'seen'
            """
        )
        con.execute("INSERT INTO _visited SELECT * FROM _frontier")

    if not parts:
        raise RuntimeError("no bundled file with text is reached from any SKILL.md")
    _copy(con, f"SELECT * FROM read_parquet([{', '.join(_q(str(p)) for p in parts)}])", edges_path)
    for part in parts:
        part.unlink()
    log.info("chains: edges -> %s", edges_path)
    _copy(con, _summary_query(edges_path, max_hops), summary_path)
    log.info("chains: summary -> %s in %.0fs", summary_path, time.time() - started)
    return edges_path, summary_path


def _summary_query(edges_path: Path, max_hops: int) -> str:
    """Per (skill, file reached at hop 1): the files reachable from it, then all their targets."""
    edges = f"read_parquet({_q(str(edges_path))})"
    return f"""
    WITH RECURSIVE reach(repo_full_name, path, bundled_file, file, depth) AS (
        SELECT repo_full_name, path, from_file, from_file, 1 FROM _visited WHERE hop = 1
        UNION
        SELECT r.repo_full_name, r.path, r.bundled_file, e.resolved_entry, r.depth + 1
        FROM reach r
        JOIN {edges} e ON e.repo_full_name = r.repo_full_name AND e.path = r.path AND e.from_file = r.file
        WHERE e.resolution_kind = 'file' AND e.bundled_text = 'seen' AND r.depth < {max_hops - 1}
    ),
    files AS (
        SELECT repo_full_name, path, bundled_file, file, min(depth) AS depth FROM reach GROUP BY ALL
    )
    SELECT f.repo_full_name, f.path, f.bundled_file,
           count(DISTINCT f.file) - 1                                                    AS chain_files,
           count(e.target)                                                               AS chain_targets,
           count(e.target) FILTER (WHERE e.resolution = 'bundled')                       AS chain_bundled,
           count(e.target) FILTER (WHERE e.resolution = 'project_local')                 AS chain_project_local,
           count(e.target) FILTER (WHERE e.resolution = 'external')                      AS chain_external,
           count(e.target) FILTER (WHERE e.resolution = 'unclear')                       AS chain_unclear,
           count(e.target) FILTER (WHERE e.resolution_kind = 'pinned')                   AS chain_pinned,
           count(DISTINCT e.resolved_entry) FILTER (WHERE e.bundled_text = 'unseen')     AS chain_unseen_files,
           coalesce(max(f.depth + 1) FILTER (WHERE e.target IS NOT NULL), 1)             AS chain_max_hop,
           list_sort(list(DISTINCT e.url_host) FILTER (WHERE e.resolution = 'external')) AS chain_external_hosts,
           list_sort(list(DISTINCT e.resolution_kind) FILTER (WHERE e.resolution = 'external')) AS chain_external_kinds
    FROM files f
    LEFT JOIN {edges} e ON e.repo_full_name = f.repo_full_name AND e.path = f.path AND e.from_file = f.file
    GROUP BY ALL
    """
