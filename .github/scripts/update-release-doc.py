#!/usr/bin/env python3
"""
Release Doc Generator
Triggered on every PR merge to main.

Flow:
  1. Extract [ED-XXXXX] from PR title
  2. Jira: get issue → get fixVersion → skip if none; picks earliest version if ticket is in multiple
  3. Jira: find ALL version names for that number (free + pro)
  4. Jira: get ALL epics + user-facing stories for those versions
  5. Jira: fetch Figma / video links per issue
  6. Build feature rows grouped by topic (keyword-matched from summary)
  7. Confluence: find or create "Version X.Y.Z" page → regenerate auto section,
     preserving manual top (release dates) and bottom (notes) sections
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import base64

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pending_release import (  # noqa: E402
    added_during_window,
    build_pending_rows,
    earliest_beta_date,
    jerusalem_today,
    parse_pending_page,
    include_waiting_issue,
    is_bug_type,
    is_engineering_work,
    pending_window,
    render_pending_page,
    select_pending_issues,
    window_start,
)

# ── Config ────────────────────────────────────────────────────────────────────
JIRA_BASE   = os.environ["JIRA_BASE_URL"].rstrip("/")
JIRA_EMAIL  = os.environ["JIRA_EMAIL"]
JIRA_TOKEN  = os.environ["JIRA_API_TOKEN"]
CONF_PARENT   = os.environ["CONFLUENCE_PARENT_PAGE_ID"]  # 471075795
CONF_SPACE    = os.environ["CONFLUENCE_SPACE_KEY"]        # RDDEP
JIRA_PROJECT  = os.environ.get("JIRA_PROJECT", "ED")

PR_TITLE  = os.environ.get("PR_TITLE", "")
PR_URL    = os.environ.get("PR_URL", "")
PR_NUMBER = os.environ.get("PR_NUMBER", "")

JIRA_AUTH = base64.b64encode(f"{JIRA_EMAIL}:{JIRA_TOKEN}".encode()).decode()
JIRA_HEADERS = {
    "Authorization": f"Basic {JIRA_AUTH}",
    "Content-Type":  "application/json",
    "Accept":        "application/json",
}
CONF_HEADERS = {
    "Authorization": f"Basic {JIRA_AUTH}",
    "Content-Type":  "application/json",
    "Accept":        "application/json",
}

# Issue types considered "user-facing"
USER_FACING_TYPES = {"Epic", "Story", "Task"}

# Confluence strips HTML comments. Anchor macros survive a save.
_ANCHOR_TMPL = (
    '<ac:structured-macro ac:name="anchor" ac:schema-version="1">'
    '<ac:parameter ac:name="">{name}</ac:parameter></ac:structured-macro>'
)
BOT_START_MARKER = _ANCHOR_TMPL.format(name="bot-start")
BOT_END_MARKER   = _ANCHOR_TMPL.format(name="bot-end")
FREE_START_MARKER = _ANCHOR_TMPL.format(name="free-start")
FREE_END_MARKER   = _ANCHOR_TMPL.format(name="free-end")
SECTION_DIVIDER = "<p>&nbsp;</p>\n<hr />\n<p>&nbsp;</p>\n"

DEFAULT_TOP_SECTION = """\
<p>&nbsp;</p>
<h2>Release Info</h2>
<p><strong>Beta:</strong> TBD &nbsp;&nbsp;|&nbsp;&nbsp; <strong>GA:</strong> TBD</p>
"""

DEFAULT_BOTTOM_SECTION = """\
<p>&nbsp;</p>
<h2>Notes</h2>
<p><em>Add manual notes here — they will not be overwritten.</em></p>
"""

# Prefixes that indicate internal / non-user-facing issues (case-insensitive)
INTERNAL_PREFIXES = (
    "internal:",
    "experiments status",
    "unskip",
    "tweak:",
    "chore:",
    "refactor:",
    "fix:",
    "remove unused",
    "remove per-",
    "remove deprecated",  # removing deprecated code is technical cleanup
    "bump ",
    "[research]",
    "research:",
    "research -",
    "ci >",              # CI/infrastructure tasks (e.g. "CI > Release tag creation")
    "ci:",
    "ci/cd",
)

# Issues whose summary contains ANY of these substrings are excluded from the doc.
# Case-insensitive. Add entries here for whole categories you never want shown.
EXCLUDE_KEYWORDS = [
    "product analytics",
    "accessibility panel",
    "site planner",
    "adoption-blocking",
    "analytics",
    "plg",
    "promotion",
    "10bday",            # 10th-birthday promotional campaign
    "birthday",          # promotional campaigns (birthday, anniversaries)
    "black friday",
    "cyber monday",
    "pro widget",        # editor-internal V4 widget canvas issues
    "locked widget",      # Pro upsell / activation flow (not user-facing)
    "connect & activate", # Pro activation popover (commercial UI)
    "license is not active", # Pro license activation state — internal/commercial
]

# Issues tagged with this Jira label are excluded (for one-off per-issue exclusions).
EXCLUDE_LABEL = "release-doc-skip"
DOC_SKIP_LABEL = "doc-skip"          # shorter alias — use either label
DOC_PUBLIC_LABEL = "doc-public"      # force-include on Full Details, bypass keyword filters
DOC_INTERNAL_LABEL = "doc-internal"  # force into Internal Changes, off the public tables
DOC_TO_KNOW_LABEL = "doc-to-know"    # force-include and file under Good to Know
DOC_TOPIC_PREFIX = "doc-topic:"      # force section; value = full name or slug (see topic_slugs_for_labels)

# Issues tagged with "doc-group:ED-XXXXX" are rerouted under that epic.
DOC_GROUP_PREFIX = "doc-group:"
EPIC_LINK_FIELD = "customfield_10014"

# Keywords that exclude issues from BOTH the main table AND the internal section.
# Use for product areas that are never relevant to any external or internal stakeholder
# in this doc (e.g. site planner, accessibility panel).
ALWAYS_EXCLUDE_KEYWORDS = [
    "accessibility panel",
    "planner",      # catches "site planner", "planner flow", etc.
    "minification",  # build process improvements (e.g. "JS Minification in Build")
    "build process", # build tooling changes — not user-facing
    # NOTE: "experiment" removed — too broad, catches product features named "experiment"
    # "experiments status" is already in INTERNAL_PREFIXES (starts-with check)
]

# Additional filters applied only to child rows (tasks/stories under an Epic).
# These catch implementation details that are too technical even if the parent Epic is user-facing.
CHILD_INTERNAL_PREFIXES = (
    "migrate ",
    "introduce a ",
    "move the ",
    "rebuild ",
    "add missing",
    "refactor ",
    "create basic",
    "create the ",
    "build the ",
    "add support",
    "verify ",
    "ensure ",
    "align ",
    "update ",
    "rename ",
    "test ",
    "add feature",
    "add attribute",
    "set ",
    "get ",
    "fix ",
    "tweak ",    # catches "Tweak [V4]: ..." style summaries
    "tweak:",
)
CHILD_EXCLUDE_KEYWORDS = [
    "mcp-proxy",
    "wp_capabilities",
    "schema-driven",
    "mirroring in php",
    "client side mcp",
    "server side mcp",
    "client-side mcp",
    "server-side mcp",
    "playwright",
    "qunit",
    "webpack",
    "babel",
    "slack",
    "translate service",
    "e2e",
    "sanity test",
    "flaky test",
]

def is_child_technical(summary):
    s = summary.lower()
    return (any(s.startswith(p) for p in CHILD_INTERNAL_PREFIXES) or
            any(kw in s for kw in CHILD_EXCLUDE_KEYWORDS))

# ── Topic grouping ─────────────────────────────────────────────────────────────
# Topics are matched by keywords found anywhere in the Epic/Story summary.
# First match wins. Issues that match nothing go into TOPIC_DEFAULT (Pending).
# Edit keywords and colors freely — order defines section order in the doc.
#
# Format: (keywords_list, display_name, header_background_color)
TOPIC_RULES = [
    # (keywords, display_name, hex_color, confluence_colorname)
    (["ai", "angie", "mcp", "design system", "composition", "copilot", "agent"],
     "Agent Ready & AI Experience", "#e6d9f3", "Light purple"),

    (["atomic", "accordion", "background video", "css grid", "html tag",
      "form element", "slider", "tabs widget", "loop",
      "carousel", "icon library", "v4 element", "v4 widget",
      "base style", "component variant", "import export", "interactive component",
      "button", "list element", "nav menu", "gallery", "off-canvas"],
     "Atomic Editor",    "#deebff", "Light blue"),

    (["performance", "optimization", "canvas load", "lcp", "ttfb"],
     "Performance",      "#e3fcef", "Light green"),

    (["accessibility", "a11y", "good to know", "deprecat"],
     "Good to Know",     "#fff7c0", "Light yellow"),
]
# Issues that don't match any TOPIC_RULES keyword fall into Good to Know
TOPIC_DEFAULT           = "Good to Know"
TOPIC_DEFAULT_COLOR     = "#fff7c0"
TOPIC_DEFAULT_COLORNAME = "Light yellow"


# ── Page status (derived from Jira version released flags) ────────────────────
# Native Confluence page status IDs (RDDEP space)
_STATE_DRAFT       = {"id": 740786804, "name": "DRAFT",            "color": "#ffc400"}
_STATE_IN_PROGRESS = {"id": 687051862, "name": "In progress",      "color": "#2684ff"}
_STATE_DONE        = {"id": 687051863, "name": "Ready for review",  "color": "#57d9a3"}


def determine_phase(matching_versions):
    """
    Determine release phase from Jira version objects (each has a 'released' bool).
      'draft'       - unreleased betas exist (beta in flight)
      'in_progress' - all betas released (or none exist) and GA not yet released
      'released'    - GA version is released
    Falls back to 'in_progress' when no version data is available.
    """
    if not matching_versions:
        return 'in_progress'
    betas = [v for v in matching_versions if 'beta' in v.get('name', '').lower()]
    gas   = [v for v in matching_versions if 'beta' not in v.get('name', '').lower()]
    if any(v.get('released', False) for v in gas):
        return 'released'
    if betas and not all(v.get('released', False) for v in betas):
        return 'draft'
    return 'in_progress'


def phase_to_page_state(phase):
    if phase == 'released':
        return _STATE_DONE
    if phase == 'in_progress':
        return _STATE_IN_PROGRESS
    return _STATE_DRAFT


# ── Helpers ───────────────────────────────────────────────────────────────────
def jira_get(path, params=None):
    url = JIRA_BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=JIRA_HEADERS)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def jira_post(path, body):
    url = JIRA_BASE + path
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=JIRA_HEADERS, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def jira_search(jql, fields):
    issues, next_token = [], None
    while True:
        body = {"jql": jql, "fields": fields, "maxResults": 50}
        if next_token:
            body["nextPageToken"] = next_token
        data = jira_post("/rest/api/3/search/jql", body)
        batch = data.get("issues", [])
        issues.extend(batch)
        if data.get("isLast", True) or not batch:
            break
        next_token = data.get("nextPageToken")
        if not next_token:
            break
        time.sleep(0.3)
    return issues


def get_remote_links(key):
    """Return (figma_url, video_url, has_pr, confluence_url) from the issue's Jira remote links."""
    figma = video = confluence = ""
    has_pr = False
    try:
        links = jira_get(f"/rest/api/3/issue/{key}/remotelink")
        for link in links:
            obj = link.get("object", {})
            url = obj.get("url", "")
            if "figma.com" in url and not figma:
                figma = url
            elif any(d in url for d in ["loom.com", "youtube.com", "youtu.be"]) and not video:
                video = url
            elif "github.com" in url and "/pull/" in url:
                has_pr = True
            elif "atlassian.net/wiki" in url and not confluence:
                confluence = url
    except Exception:
        pass
    return figma, video, has_pr, confluence


def _is_rovo_error_line(line):
    lower = (line or "").lower().strip()
    if not lower:
        return False
    markers = (
        "cannot be completed",
        "can't be completed",
        "description details are missing",
        "missing and ambiguous input",
    )
    return any(marker in lower for marker in markers)

def extract_adf_paragraphs(adf):
    """Return list of plain-text strings, one per line (paragraph or hardBreak-separated).
    Strips lines starting with 'Changelog:' and Rovo generation error messages."""
    if not adf or not isinstance(adf, dict):
        return []
    lines = []

    def append_paragraph(block):
        current = []
        for node in block.get("content", []):
            if node.get("type") == "hardBreak":
                line = "".join(current).strip()
                if line:
                    lines.append(line)
                current = []
            elif node.get("type") == "text":
                current.append(node.get("text", ""))
        line = "".join(current).strip()
        if line:
            lines.append(line)

    def walk(node):
        if not isinstance(node, dict):
            return
        if node.get("type") == "paragraph":
            append_paragraph(node)
            return
        for child in node.get("content") or []:
            walk(child)

    for block in adf.get("content", []):
        walk(block)
    lines = [l for l in lines if not l.lower().startswith("changelog:")]
    lines = [line for line in lines if not _is_rovo_error_line(line)]
    return lines


def extract_adf_text(adf, max_chars=200):
    if not adf or not isinstance(adf, dict):
        return ""

    def _collect(node):
        if not isinstance(node, dict):
            return []
        if node.get("type") == "text":
            return [node.get("text", "")]
        if node.get("type") == "tableHeader":
            return []
        parts = []
        for child in node.get("content", []):
            parts.extend(_collect(child))
        return parts

    text = " ".join(part for part in _collect(adf) if part.strip()).strip()
    if len(text) > max_chars:
        text = text[:max_chars].rsplit(" ", 1)[0] + "…"
    return text


def release_copy(fields, summary):
    """Return (title, brief sentence, full-details description, has_rovo)."""
    rovo = extract_adf_paragraphs((fields or {}).get("customfield_19347"))
    title = rovo[0] if rovo else (summary or "").strip()
    sentence = rovo[1] if len(rovo) > 1 else ""
    if len(rovo) > 1:
        detail = " ".join(rovo[1:])
    else:
        detail = extract_adf_text((fields or {}).get("description"))
    return title, sentence, detail, bool(rovo)


def conf_request(method, path, body=None):
    url = "https://elementor.atlassian.net/wiki" + path
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, data=data, headers=CONF_HEADERS, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read()) if r.read else {}
    except urllib.error.HTTPError as e:
        body_text = e.read().decode()
        print(f"  Confluence HTTP {e.code}: {body_text[:300]}", file=sys.stderr)
        return e.code, {}


def conf_get(path, params=None):
    url = "https://elementor.atlassian.net/wiki" + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=CONF_HEADERS)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def _page_under_past_releases(page_id):
    try:
        page_info = conf_get(f"/rest/api/content/{page_id}?expand=ancestors")
    except Exception as error:
        print(f"  Warning: could not read ancestors for {page_id}: {error}", file=sys.stderr)
        return False
    for ancestor in page_info.get("ancestors") or []:
        if "past releases" in (ancestor.get("title") or "").lower():
            return True
    return False


def _release_doc_is_frozen():
    force = os.environ.get("RELEASE_DOC_FORCE_UPDATE", "").strip() == "1"
    if force or phase != "released" or not existing:
        return False
    return _page_under_past_releases(existing[0]["id"])


PAGE_STATUS_RETRY_DELAY_SECONDS = 2


def conf_set_page_status(page_id, state):
    """Set the native Confluence page status badge via the content-state API."""
    url = f"https://elementor.atlassian.net/wiki/rest/api/content/{page_id}/state?status=current"
    data = json.dumps(state).encode()
    for attempt in (1, 2):
        req = urllib.request.Request(url, data=data, headers=CONF_HEADERS, method="PUT")
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                response.read()
            print(f"  Page status set to: {state['name']}", file=sys.stderr)
            return
        except urllib.error.HTTPError as error:
            if error.code == 409 and attempt == 1:
                time.sleep(PAGE_STATUS_RETRY_DELAY_SECONDS)
                continue
            print(f"  Warning: could not set page status — {error}", file=sys.stderr)
            return
        except Exception as error:
            print(f"  Warning: could not set page status — {error}", file=sys.stderr)
            return


def extract_version_number(v):
    """Return 'X.Y.Z' from strings like 'v4.3.0 - Beta 1' or 'Pro v4.3.0', or None."""
    m = re.search(r'(\d+\.\d+\.\d+)', v)
    return m.group(1) if m else None


def version_tuple(v):
    """Return (major, minor, patch) tuple for sorting, or None if not parseable."""
    num = extract_version_number(v)
    if not num:
        return None
    parts = num.split(".")
    return tuple(int(x) for x in parts)


def earlier_release(version_names, current):
    """Newest X.Y.Z in version_names that is strictly before current.

    None when a version is missing, equal, or later, so a future epic stays off this page.
    """
    current_tuple = version_tuple(current)
    if not current_tuple or not version_names:
        return None
    parsed = []
    for name in version_names:
        parsed_version = version_tuple(name)
        if not parsed_version:
            return None
        parsed.append(parsed_version)
    if any(item >= current_tuple for item in parsed):
        return None
    newest = max(parsed)
    return ".".join(str(part) for part in newest)


def get_tier(fix_version_names):
    """Derive plugin tier from fixVersion names (e.g. 'Pro v4.3.0' → Pro)."""
    has_pro  = any("pro" in (v or "").lower() for v in fix_version_names)
    has_free = any("pro" not in (v or "").lower() for v in fix_version_names)
    if has_free and has_pro: return "Free + Pro"
    if has_pro:              return "Pro"
    if has_free:             return "Free"
    return ""


def _keyword_in_text(keyword, text):
    return re.search(r"\b" + re.escape(keyword.lower()) + r"\b", text) is not None


def topic_slugs_for_labels():
    """Valid doc-topic: label suffixes (Jira labels cannot include commas)."""
    names = {name for _, name, _hex, _cn in TOPIC_RULES}
    names.add(TOPIC_DEFAULT)
    slugs = {}
    for name in names:
        slugs[name.lower()] = name
        slugs[re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")] = name
    slugs.update({
        "ai": "Agent Ready & AI Experience",
        "agent-ready": "Agent Ready & AI Experience",
        "ai-experience": "Agent Ready & AI Experience",
        "atomic": "Atomic Editor",
        "atomic-editor": "Atomic Editor",
        "good-to-know": "Good to Know",
    })
    return slugs


_TOPIC_SLUGS = None


def _topic_slugs():
    global _TOPIC_SLUGS
    if _TOPIC_SLUGS is None:
        _TOPIC_SLUGS = topic_slugs_for_labels()
    return _TOPIC_SLUGS


def topic_from_labels(labels):
    if _is_doc_to_know(labels):
        return TOPIC_DEFAULT
    for label in labels or []:
        if not label.lower().startswith(DOC_TOPIC_PREFIX):
            continue
        raw = label[len(DOC_TOPIC_PREFIX):].strip()
        if not raw:
            continue
        resolved = _topic_slugs().get(raw.lower().replace(" ", "-"))
        if not resolved:
            resolved = _topic_slugs().get(raw.lower())
        if resolved:
            return resolved
        print(f"  Warning: unknown {DOC_TOPIC_PREFIX} value {raw!r}", file=sys.stderr)
    return None


def has_topic_label(labels):
    return topic_from_labels(labels) is not None


def resolve_topics(summary, labels):
    labeled = topic_from_labels(labels)
    if labeled:
        return labeled, labeled
    return get_topic(summary), detail_topic(summary)


def get_topic(summary):
    """Match summary text against TOPIC_RULES keywords as whole words."""
    s = (summary or "").lower()
    for keywords, topic_name, _hex, _cn in TOPIC_RULES:
        if any(_keyword_in_text(kw, s) for kw in keywords):
            return topic_name
    return TOPIC_DEFAULT


def detail_topic(summary):
    """Full Details grouping. Keywords match inside other words."""
    s = (summary or "").lower()
    for keywords, topic_name, _hex, _cn in TOPIC_RULES:
        if any(kw.lower() in s for kw in keywords):
            return topic_name
    return TOPIC_DEFAULT


def get_topic_color(topic_name):
    """Return (hex_color, colorname) for a topic name."""
    for _, name, hex_color, colorname in TOPIC_RULES:
        if name == topic_name:
            return hex_color, colorname
    return TOPIC_DEFAULT_COLOR, TOPIC_DEFAULT_COLORNAME


def status_icon(name):
    name = (name or "").lower()
    if "done" in name:        return "✅ Done"
    if "progress" in name:    return "🔄 In Progress"
    if "review" in name:      return "👀 In Review"
    if "testing" in name:     return "🧪 Testing"
    if "stuck" in name:       return "🔴 Stuck"
    if "ready for merge" in name or "ready to merge" in name: return "🟢 Ready To Merge"
    return name.title()


def epic_parent_key(fields):
    """Parent epic key from hierarchy parent or classic Epic Link field."""
    parent_key = (fields.get("parent") or {}).get("key", "")
    if parent_key:
        return parent_key
    epic_link = fields.get(EPIC_LINK_FIELD)
    if isinstance(epic_link, dict):
        return (epic_link.get("key") or epic_link.get("value") or "").strip().upper()
    if isinstance(epic_link, str):
        return epic_link.strip().upper()
    return ""


def doc_status_excluded(status_name):
    return "backlog" in (status_name or "").lower()


def _is_doc_to_know(labels):
    return DOC_TO_KNOW_LABEL in (labels or [])


def _is_doc_internal(labels):
    return DOC_INTERNAL_LABEL in (labels or [])


def _is_doc_public(labels):
    return DOC_PUBLIC_LABEL in (labels or [])


def is_excluded(summary, labels):
    labels = labels or []
    if _is_doc_public(labels):
        return False  # public on Full Details, bypass keyword filters
    if EXCLUDE_LABEL in labels or DOC_SKIP_LABEL in labels:
        return True
    if _is_doc_internal(labels):
        return True  # Internal Changes only
    if _is_doc_to_know(labels):
        return False
    s = (summary or "").lower().strip()
    if is_engineering_work(s):
        return True
    if any(s.startswith(p) for p in INTERNAL_PREFIXES):
        return True
    if any(kw.lower() in s for kw in ALWAYS_EXCLUDE_KEYWORDS):
        return True
    if any(kw.lower() in s for kw in EXCLUDE_KEYWORDS):
        return True
    return False


def is_internal_stakeholder(summary, labels):
    """Return True if this issue belongs in the Internal Changes section:
    excluded from the main release table but relevant to internal stakeholders
    (e.g. onboarding changes, promotions). Purely technical issues are dropped."""
    labels = labels or []
    if _is_doc_public(labels) or _is_doc_to_know(labels):
        return False
    if EXCLUDE_LABEL in labels or DOC_SKIP_LABEL in labels:
        return False
    if _is_doc_internal(labels):
        return True
    s = (summary or "").lower().strip()
    if is_engineering_work(s):
        return False
    if any(s.startswith(p) for p in INTERNAL_PREFIXES):
        return False  # purely technical — drop entirely
    if any(kw.lower() in s for kw in ALWAYS_EXCLUDE_KEYWORDS):
        return False  # never show anywhere
    return any(kw.lower() in s for kw in EXCLUDE_KEYWORDS)


# ── Step 1 & 2: Determine fix version ────────────────────────────────────────
# FIXED_VERSION env var bypasses PR title parsing (used by run-all-versions.py)
FIXED_VERSION = os.environ.get("FIXED_VERSION", "").strip()

if FIXED_VERSION:
    fix_version   = extract_version_number(FIXED_VERSION) or FIXED_VERSION
    issue_type    = "Epic"   # not used in scan-all mode
    issue_summary = ""
    status_name   = ""
    fix_versions  = []       # no anchor ticket in scan-all mode; updated after step 3
    _fv_parts_early = fix_version.split(".")
    _is_patch_anchor = len(_fv_parts_early) == 3 and _fv_parts_early[2].isdigit() and int(_fv_parts_early[2]) > 0
    print(f"FIXED_VERSION mode: {fix_version}  patch={_is_patch_anchor}", file=sys.stderr)
else:
    match = re.search(r'\[?(ED-\d+)\]?', PR_TITLE)
    if not match:
        print(f"No Jira ticket in PR title: '{PR_TITLE}' — skipping.", file=sys.stderr)
        sys.exit(0)

    ticket = match.group(1)
    print(f"PR #{PR_NUMBER}: {ticket}", file=sys.stderr)

    issue_data = jira_get(f"/rest/api/3/issue/{ticket}",
                          {"fields": "fixVersions,issuetype,summary,parent,status,labels,"
                                     "description,customfield_10127,customfield_10459,customfield_19347"})
    fields = issue_data.get("fields", {})
    fix_versions = [v["name"] for v in (fields.get("fixVersions") or [])]

    if not fix_versions:
        print(f"{ticket} has no fixVersion — skipping.", file=sys.stderr)
        sys.exit(0)

    versioned = [(version_tuple(v), v) for v in fix_versions if version_tuple(v)]
    if not versioned:
        print(f"{ticket} fixVersions={fix_versions} — no recognizable version, skipping.", file=sys.stderr)
        sys.exit(0)

    versioned.sort(key=lambda t: t[0])
    fix_version_jira = versioned[0][1]
    fix_version      = extract_version_number(fix_version_jira)
    issue_type    = (fields.get("issuetype") or {}).get("name", "")
    issue_summary = (fields.get("summary") or "").strip()
    status_name   = (fields.get("status") or {}).get("name", "")
    print(f"fixVersion: {fix_version}  type: {issue_type}  status: {status_name}", file=sys.stderr)

    _fv_parts_early = fix_version.split(".")
    _is_patch_anchor = len(_fv_parts_early) == 3 and _fv_parts_early[2].isdigit() and int(_fv_parts_early[2]) > 0
    if issue_type not in USER_FACING_TYPES and not _is_patch_anchor:
        print(f"Issue type '{issue_type}' is not user-facing — skipping.", file=sys.stderr)
        sys.exit(0)


# ── Step 3: Find ALL Jira versions matching this number (free + pro) ──────────
# e.g. both "v4.3.0 - Beta 1" and "Pro v4.3.0 - Beta 1"
try:
    all_project_versions = jira_get(f"/rest/api/3/project/{JIRA_PROJECT}/versions")
    matching_versions = [
        v for v in all_project_versions
        if extract_version_number(v.get("name", "")) == fix_version
    ]
    matching_version_names = [v["name"] for v in matching_versions]
except Exception:
    matching_versions = []
    matching_version_names = [fix_version_jira]

phase = determine_phase(matching_versions)
print(f"Querying versions: {matching_version_names}  phase: {phase}", file=sys.stderr)
if FIXED_VERSION:
    fix_versions = matching_version_names  # use all matched versions for tier (no anchor ticket in scan-all mode)

# Build Jira version links (Core / Pro). Beta 1 wins over later betas and over GA.
def _is_beta_one(name):
    return bool(re.search(r'beta\s*1\b', name or '', re.IGNORECASE))


def _jira_version_links(versions):
    """Return HTML snippet with Jira version links, one per tier (Core/Pro)."""
    by_tier = {}
    for version in versions:
        name = version.get('name', '')
        tier = 'Pro' if 'pro' in name.lower() else 'Core'
        is_beta = 'beta' in name.lower()
        existing = by_tier.get(tier)
        candidate = {**version, '_beta': is_beta}
        if not existing or (_is_beta_one(name) and not _is_beta_one(existing.get('name', ''))):
            by_tier[tier] = candidate
            continue
        if _is_beta_one(existing.get('name', '')):
            continue
        if is_beta and (not existing['_beta'] or name < existing['name']):
            by_tier[tier] = candidate
    links = []
    for tier in ('Core', 'Pro'):
        version = by_tier.get(tier)
        if version:
            url = f"{JIRA_BASE}/projects/{JIRA_PROJECT}/versions/{version['id']}"
            label = tier + (' (Beta)' if version['_beta'] else '')
            links.append(f'<a href="{url}">{label}</a>')
    return " &nbsp;|&nbsp; ".join(links)

# For patch releases: tier is derived from the anchor ticket's own fixVersions
# (e.g. anchor in "Pro v4.1.3" only → Pro-only page).
# For major/minor releases: tier covers all matching versions
# (anchor may be in one tier but the release ships both Free & Pro).
_is_patch_release_early = _is_patch_anchor  # reuse the flag computed above
_anchor_tier = get_tier(fix_versions) if _is_patch_release_early else get_tier(matching_version_names)
# FIXED_TIER env var: overrides tier detection (used by run-all-versions.py for patch releases)
_FIXED_TIER = os.environ.get("FIXED_TIER", "").strip()
if _FIXED_TIER:
    _anchor_tier = _FIXED_TIER
    print(f"FIXED_TIER override: {_anchor_tier}", file=sys.stderr)

# Filter Jira version links to match the page tier
_tier_filtered_versions = [
    v for v in matching_versions
    if _anchor_tier == "Free + Pro"
    or (_anchor_tier == "Pro"  and 'pro' in v.get('name', '').lower())
    or (_anchor_tier == "Free" and 'pro' not in v.get('name', '').lower())
]
_version_links_html = _jira_version_links(_tier_filtered_versions)
_version_links_line = (f'<p><strong>Jira:</strong> {_version_links_html}</p>\n'
                       if _version_links_html else '')


# ── Step 4: Get ALL user-facing issues for this version ──────────────────────
# Full release-line consolidation: every Jira fixVersion whose number is fix_version
# (Core/Pro, all betas whether released in Jira or not, and GA when it exists).
# Do not drop items when an earlier beta is closed — the doc is cumulative for X.Y.Z.
query_version_names = (
    list(matching_version_names)
    if matching_version_names
    else ([FIXED_VERSION] if FIXED_VERSION else [fix_version_jira])
)

# For patch releases: filter query to anchor tier so a Pro-only patch doesn't pull free tickets
if _is_patch_release_early:
    if _anchor_tier == "Pro":
        query_version_names = [v for v in query_version_names if 'pro' in v.lower()] or query_version_names
    elif _anchor_tier == "Free":
        query_version_names = [v for v in query_version_names if 'pro' not in v.lower()] or query_version_names
print(f"Anchor tier: {_anchor_tier}  Query versions: {query_version_names}", file=sys.stderr)

version_filter = " OR ".join(f'fixVersion = "{v}"' for v in query_version_names)
jql = (
    f'project = {JIRA_PROJECT} AND ({version_filter}) '
    f'AND issuetype in (Epic, Story, Task) '
)
if phase == 'released':
    jql += 'AND status in (Done, Closed) '
jql += 'ORDER BY updated DESC'

ISSUE_FIELDS = [
    "summary", "status", "resolution", "issuetype", "parent", "labels", "description",
    "fixVersions",
    "customfield_10014",   # Epic Link (classic Jira — stories/tasks under an epic)
    "customfield_10127",   # Owner (user)
    "customfield_10459",   # Editor Team (select)
    "customfield_19347",   # Release Doc Description (Rovo-generated)
]
raw_issues = jira_search(jql, ISSUE_FIELDS)
print(f"Found {len(raw_issues)} issues for {fix_version} (free + pro)", file=sys.stderr)

def _visible_issue(issue):
    fields = issue.get("fields") or {}
    if is_bug_type((fields.get("issuetype") or {}).get("name")):
        return False
    return not is_excluded(fields.get("summary", ""), fields.get("labels", []))


main_issues = [i for i in raw_issues if _visible_issue(i)]

# Detect patch release (Z > 0 in X.Y.Z)
_fv_parts = fix_version.split(".")
_is_patch_release = len(_fv_parts) == 3 and _fv_parts[2].isdigit() and int(_fv_parts[2]) > 0

if _is_patch_release:
    # For patches, show non-main-table issues that are stakeholder-relevant.
    # Exclude purely-infra prefixes (package bumps, internal plumbing, research)
    # but keep "tweak:", "fix:" etc. which may contain onboarding / UX changes.
    _PATCH_INFRA_PREFIXES = (
        "bump ",
        "internal:",
        "experiments status",
        "unskip",
        "chore:",
        "ci:",
        "refactor:",
        "remove unused",
        "remove per-",
        "[research]",
        "research:",
        "research -",
    )
    _main_keys = {i["key"] for i in main_issues}
    internal_issues = [
        i for i in raw_issues
        if i["key"] not in _main_keys
        and EXCLUDE_LABEL not in (i.get("fields", {}).get("labels") or [])
        and not is_engineering_work((i.get("fields", {}).get("summary") or ""))
        and not is_bug_type(((i.get("fields", {}).get("issuetype") or {}).get("name")))
        and not any(kw.lower() in (i.get("fields", {}).get("summary") or "").lower()
                    for kw in ALWAYS_EXCLUDE_KEYWORDS)
        and not any((i.get("fields", {}).get("summary") or "").lower().strip().startswith(p)
                    for p in _PATCH_INFRA_PREFIXES)
    ]
else:
    internal_issues = [i for i in raw_issues
                       if is_internal_stakeholder(i.get("fields", {}).get("summary", ""),
                                                  i.get("fields", {}).get("labels", []))]


def _issue_labels(issue):
    return (issue.get("fields") or {}).get("labels") or []


def _stays_out_of_internal(labels):
    return (
        _is_doc_public(labels)
        or _is_doc_to_know(labels)
        or EXCLUDE_LABEL in labels
        or DOC_SKIP_LABEL in labels
    )


internal_issues = [
    issue for issue in internal_issues
    if not _stays_out_of_internal(_issue_labels(issue))
]
_internal_keys = {issue["key"] for issue in internal_issues}
for issue in raw_issues:
    labels = _issue_labels(issue)
    if issue["key"] in _internal_keys or not _is_doc_internal(labels):
        continue
    if _stays_out_of_internal(labels):
        continue
    internal_issues.append(issue)
    _internal_keys.add(issue["key"])

print(f"  {len(main_issues)} user-facing, {len(internal_issues)} internal", file=sys.stderr)

bug_issues = []

# Build parent→children map from all raw issues (used to check Epic progress)
_raw_children_by_parent = {}
for _i in raw_issues:
    _pk = epic_parent_key(_i.get("fields", {}))
    if _pk:
        _raw_children_by_parent.setdefault(_pk, []).append(_i)

# For internal Epics with no children in the version query, fetch their children
# separately (regardless of fixVersion) so we can show what specifically changed.
_CHILD_EXTRA_FIELDS = ["summary", "status", "issuetype", "description", "customfield_19347"]
for _issue in internal_issues:
    _f    = _issue.get("fields", {})
    _key  = _issue["key"]
    _type = (_f.get("issuetype") or {}).get("name", "")
    if _type == "Epic" and not _raw_children_by_parent.get(_key):
        try:
            _extra = jira_search(
                f'project={JIRA_PROJECT} AND (parent={_key} OR "Epic Link" = {_key}) '
                f'ORDER BY updated DESC',
                _CHILD_EXTRA_FIELDS,
            )
            if _extra:
                _raw_children_by_parent[_key] = _extra
            time.sleep(0.2)
        except Exception:
            pass


# ── Step 6: Build the issue table data ───────────────────────────────────────
rows = {}
for issue in main_issues:
    f       = issue.get("fields", {})
    key     = issue["key"]
    summary = (f.get("summary") or "").strip()
    itype      = (f.get("issuetype") or {}).get("name", "")
    status     = (f.get("status") or {}).get("name", "")
    if doc_status_excluded(status):
        continue
    resolution = (f.get("resolution") or {}).get("name", "")
    labels     = f.get("labels") or []
    fv_names   = [v["name"] for v in (f.get("fixVersions") or [])]
    parent     = epic_parent_key(f)
    owner      = (f.get("customfield_10127") or {}).get("displayName", "")
    teams      = [t["value"] for t in (f.get("customfield_10459") or [])]

    feature_text, desc_text, detail_text, has_rovo = release_copy(f, summary)
    figma, video, has_pr, conf_url = get_remote_links(key)
    time.sleep(0.2)
    row_topic, row_detail_topic = resolve_topics(summary, labels)

    rows[key] = {
        "key":            key,
        "feature":        feature_text,
        "description":    desc_text,
        "detail_description": detail_text,
        "version":        fix_version,
        "tier":           get_tier(fv_names),
        "topic":          row_topic,
        "detail_topic":   row_detail_topic,
        "status":         status_icon(status),
        "type":           itype,
        "jira_url":       f"{JIRA_BASE}/browse/{key}",
        "parent":         parent,
        "figma_url":      figma,
        "video_url":      video,
        "has_pr":         has_pr,
        "resolution":     resolution,
        "confluence_url": conf_url,
        "team":           ", ".join(teams),
        "owner":          owner,
        "has_rovo_desc":  has_rovo,
        "labels":         labels,
        "fix_version_names": fv_names,
    }

# A merged PR can name a ticket the version query missed. Its sentence is still Rovo line 2.
if not FIXED_VERSION and ticket not in rows and not is_excluded(issue_summary, fields.get("labels", [])):
    t_fv_names = [v["name"] for v in (fields.get("fixVersions") or [])]
    t_owner    = (fields.get("customfield_10127") or {}).get("displayName", "")
    t_teams    = [t["value"] for t in (fields.get("customfield_10459") or [])]
    t_feat, t_desc, t_detail, t_has_rovo = release_copy(fields, issue_summary)
    figma, video, _has_pr, conf_url = get_remote_links(ticket)
    t_labels = fields.get("labels") or []
    anchor_topic, anchor_detail_topic = resolve_topics(issue_summary, t_labels)
    rows[ticket] = {
        "key":            ticket,
        "feature":        t_feat,
        "description":    t_desc,
        "detail_description": t_detail,
        "version":        fix_version,
        "tier":           get_tier(t_fv_names),
        "topic":          anchor_topic,
        "detail_topic":   anchor_detail_topic,
        "status":         status_icon(status_name),
        "type":           issue_type,
        "jira_url":       f"{JIRA_BASE}/browse/{ticket}",
        "parent":         epic_parent_key(fields),
        "figma_url":      figma,
        "video_url":      video,
        "has_pr":         True,  # this ticket triggered the run, so a PR definitely exists
        "resolution":     (fields.get("resolution") or {}).get("name", ""),
        "confluence_url": conf_url,
        "team":           ", ".join(t_teams),
        "owner":          t_owner,
        "has_rovo_desc":  t_has_rovo,
        "labels":         t_labels,
    }

pending_todo_rows = {
    key: row for key, row in rows.items()
    if "to do" in row["status"].lower() and not row["has_pr"]
}

# Drop "To Do" issues that have no linked GitHub PR (not yet started)
rows = {key: r for key, r in rows.items()
        if not ("to do" in r["status"].lower() and not r["has_pr"])}

# Drop "Won't Do" issues that have no linked GitHub PR (cancelled work).
# Won't Do + has PR = developer may have mis-resolved; the code shipped so keep it.
rows = {key: r for key, r in rows.items()
        if not ("won't do" in r.get("resolution", "").lower() and not r["has_pr"])}

# ── doc-group: label — reroute issues under a specified epic ─────────────────
def _doc_group_target(labels):
    """Return the target epic key from a 'doc-group:ED-XXXXX' label, or None."""
    for lbl in (labels or []):
        if lbl.lower().startswith(DOC_GROUP_PREFIX):
            return lbl[len(DOC_GROUP_PREFIX):].strip().upper()
    return None

doc_group_targets = set()
for r in rows.values():
    target = _doc_group_target(r.get("labels", []))
    if target:
        r["parent"] = target
        doc_group_targets.add(target)

# Fetch any target epics that aren't already in rows
for epic_key in doc_group_targets:
    if epic_key not in rows:
        try:
            ep = jira_get(f"/rest/api/3/issue/{epic_key}",
                          {"fields": "summary,issuetype,fixVersions,labels,status,customfield_19347"})
            ef = ep.get("fields", {})
            ep_summary = ef.get("summary", epic_key)
            ep_fv_names = [v["name"] for v in (ef.get("fixVersions") or [])]
            feature_text, desc_text, _detail_text, has_rovo = release_copy(ef, ep_summary)
            ep_labels = ef.get("labels") or []
            group_topic, group_detail_topic = resolve_topics(ep_summary, ep_labels)
            rows[epic_key] = {
                "key":            epic_key,
                "feature":        feature_text,
                "description":    desc_text,
                "detail_description": "",
                "version":        fix_version,
                "tier":           get_tier(ep_fv_names),
                "topic":          group_topic,
                "detail_topic":   group_detail_topic,
                "status":         status_icon((ef.get("status") or {}).get("name", "")),
                "type":           "Epic",
                "jira_url":       f"{JIRA_BASE}/browse/{epic_key}",
                "parent":         "",
                "figma_url":      None,
                "video_url":      None,
                "has_pr":         False,
                "resolution":     "",
                "confluence_url": None,
                "team":           "",
                "owner":          "",
                "has_rovo_desc":  has_rovo,
                "labels":         ep_labels,
            }
            print(f"  doc-group: fetched epic {epic_key}: {ep_summary}", file=sys.stderr)
        except Exception as e:
            print(f"  doc-group: could not fetch {epic_key}: {e}", file=sys.stderr)

# Auto-fetch parent Epics that aren't in rows (Epic has no fix version but its children do).
# This ensures stories/tasks are grouped under their Epic even when the Epic itself
# isn't assigned to the release version in Jira.
_missing_parents = {
    r["parent"] for r in rows.values()
    if r["type"] in {"Story", "Task"} and r["parent"] and r["parent"] not in rows
}
for epic_key in _missing_parents:
    try:
        ep = jira_get(f"/rest/api/3/issue/{epic_key}",
                      {"fields": "summary,issuetype,fixVersions,labels,status,"
                                 "customfield_10127,customfield_10459,customfield_19347,description"})
        ef = ep.get("fields", {})
        if (ef.get("issuetype") or {}).get("name") != "Epic":
            continue
        ep_summary  = (ef.get("summary") or epic_key).strip()
        ep_labels   = ef.get("labels") or []
        ep_fv_names = [v["name"] for v in (ef.get("fixVersions") or [])]
        # No fix version: group the children under the epic.
        # An earlier release: show the epic on Full Details as context for this
        # release's tasks. A current or later release stays on its own page.
        continued_from = earlier_release(ep_fv_names, fix_version) if ep_fv_names else ""
        # Children on this release already reference this epic (missing_parents). Fetch it
        # for table grouping even when the epic's fixVersion is a later line (e.g. epic on
        # 4.5, tasks shipping in 4.4 betas).
        if EXCLUDE_LABEL in ep_labels or DOC_SKIP_LABEL in ep_labels:
            continue
        if not continued_from and is_excluded(ep_summary, ep_labels):
            continue
        feature_text, desc_text, _detail_text, has_rovo = release_copy(ef, ep_summary)
        parent_topic, parent_detail_topic = resolve_topics(ep_summary, ep_labels)
        rows[epic_key] = {
            "key":            epic_key,
            "feature":        feature_text,
            "description":    desc_text,
            "detail_description": "",
            "version":        fix_version,
            "tier":           get_tier(ep_fv_names) if ep_fv_names else get_tier(matching_version_names),
            "topic":          parent_topic,
            "detail_topic":   parent_detail_topic,
            "status":         status_icon((ef.get("status") or {}).get("name", "")),
            "type":           "Epic",
            "jira_url":       f"{JIRA_BASE}/browse/{epic_key}",
            "parent":         "",
            "figma_url":      None,
            "video_url":      None,
            "has_pr":         False,
            "resolution":     "",
            "confluence_url": None,
            "team":           ", ".join(t["value"] for t in (ef.get("customfield_10459") or [])),
            "owner":          (ef.get("customfield_10127") or {}).get("displayName", ""),
            "has_rovo_desc":  has_rovo,
            "labels":         ep_labels,
            "continued_from": continued_from,
        }
        if continued_from:
            print(f"  prior-release epic {epic_key} shipped in {continued_from}: {ep_summary}", file=sys.stderr)
        else:
            print(f"  auto-fetched parent epic {epic_key}: {ep_summary}", file=sys.stderr)
    except Exception as e:
        print(f"  could not auto-fetch parent epic {epic_key}: {e}", file=sys.stderr)

# Fetch active (non-To-Do) children of Epics in the doc that have a different fix
# version. Example: Epic is v4.5, child fix version is v4.4 but work has started —
# the child follows the Epic. Children still in "To Do" are excluded (not started).
_epic_keys_now = [
    key for key, r in rows.items()
    if r["type"] == "Epic" and not r.get("continued_from")
]
if _epic_keys_now:
    _parent_filter = ", ".join(f'"{k}"' for k in _epic_keys_now)
    _active_jql = (
        f'project = {JIRA_PROJECT} AND issuetype in (Story, Task) '
        f'AND (parent in ({_parent_filter}) OR "Epic Link" in ({_parent_filter})) '
        f'AND status not in ("To Do", "Backlog") '
        f'ORDER BY updated DESC'
    )
    try:
        _active_children = jira_search(_active_jql, ISSUE_FIELDS)
        for issue in _active_children:
            key = issue["key"]
            if key in rows:
                continue  # already fetched via main JQL
            f       = issue.get("fields", {})
            summary = (f.get("summary") or "").strip()
            labels  = f.get("labels") or []
            if is_excluded(summary, labels):
                continue
            itype      = (f.get("issuetype") or {}).get("name", "")
            status     = (f.get("status") or {}).get("name", "")
            if doc_status_excluded(status):
                continue
            resolution = (f.get("resolution") or {}).get("name", "")
            fv_names   = [v["name"] for v in (f.get("fixVersions") or [])]
            # Skip children explicitly assigned to a different version (any status)
            if fv_names and all(extract_version_number(v) != fix_version for v in fv_names):
                print(f"  skipping active child {key} — assigned to {fv_names}", file=sys.stderr)
                continue
            parent     = epic_parent_key(f)
            owner      = (f.get("customfield_10127") or {}).get("displayName", "")
            teams      = [t["value"] for t in (f.get("customfield_10459") or [])]
            feature_text, desc_text, detail_text, has_rovo = release_copy(f, summary)
            figma, video, has_pr, conf_url = get_remote_links(key)
            time.sleep(0.2)
            child_topic, child_detail_topic = resolve_topics(summary, labels)
            rows[key] = {
                "key":               key,
                "feature":           feature_text,
                "description":       desc_text,
                "detail_description": detail_text,
                "version":           fix_version,
                "tier":              get_tier(fv_names) if fv_names else get_tier(matching_version_names),
                "topic":             child_topic,
                "detail_topic":      child_detail_topic,
                "status":            status_icon(status),
                "type":              itype,
                "jira_url":          f"{JIRA_BASE}/browse/{key}",
                "parent":            parent,
                "figma_url":         figma,
                "video_url":         video,
                "has_pr":            has_pr,
                "resolution":        resolution,
                "confluence_url":    conf_url,
                "team":              ", ".join(teams),
                "owner":             owner,
                "has_rovo_desc":     has_rovo,
                "labels":            labels,
                "is_active_child":   True,  # fetched because Epic is in release, not fix version
            }
            print(f"  active child fetched {key} (fix={fv_names}): {summary}", file=sys.stderr)
    except Exception as e:
        print(f"  active children fetch failed: {e}", file=sys.stderr)

# Mark children of Epics in the list; they'll be shown indented under their parent
epic_keys = {
    key for key, r in rows.items()
    if r["type"] == "Epic" and not r.get("continued_from")
}
for r in rows.values():
    r["is_child"] = r["type"] in {"Story", "Task"} and r["parent"] in epic_keys
for r in rows.values():
    if _is_doc_to_know(r.get("labels")):
        r["topic"] = TOPIC_DEFAULT
        r["detail_topic"] = TOPIC_DEFAULT
for r in rows.values():
    if (
        r["is_child"]
        and r["parent"] in rows
        and not _is_doc_to_know(r.get("labels"))
        and not has_topic_label(r.get("labels"))
    ):
        r["topic"] = rows[r["parent"]]["topic"]
        r["detail_topic"] = rows[r["parent"]].get("detail_topic", rows[r["parent"]]["topic"])

# Sort by topic order, then by status, then key
topic_order = [name for _, name, _hex, _cn in TOPIC_RULES] + [TOPIC_DEFAULT]

def status_sort_key(status_str):
    s = (status_str or "").lower()
    if "done" in s:     return 0
    if "progress" in s: return 1
    return 2  # To Do / other

def topic_sort_key(r):
    try:    ti = topic_order.index(r["topic"])
    except: ti = len(topic_order)
    return (ti, status_sort_key(r["status"]), r["key"])

def _visible_children(parent_key):
    children = [c for c in rows.values()
                if c["is_child"] and c["parent"] == parent_key
                and not _is_doc_to_know(c.get("labels"))
                and (DOC_PUBLIC_LABEL in c.get("labels", [])
                     or (c.get("is_active_child") and not is_child_technical(c["feature"]))
                     or (c.get("has_rovo_desc") and not is_child_technical(c["feature"])))]
    children.sort(key=lambda c: (status_sort_key(c["status"]), c["key"]))
    return children


def _under_continued_epic(row):
    parent = rows.get(row.get("parent"))
    return bool(parent and parent.get("continued_from") and not _is_doc_to_know(row.get("labels")))


def _continued_children(parent_key):
    children = [
        c for c in rows.values()
        if c.get("parent") == parent_key and _under_continued_epic(c)
    ]
    children.sort(key=lambda c: (status_sort_key(c["status"]), c["key"]))
    return children


def _rows_under(parents):
    ordered = []
    for parent in parents:
        ordered.append(parent)
        if parent.get("continued_from"):
            ordered.extend(_continued_children(parent["key"]))
        elif parent["type"] == "Epic":
            ordered.extend(_visible_children(parent["key"]))
    return ordered


def _detail_view(row):
    viewed = dict(row)
    parent = rows.get(row.get("parent")) if _under_continued_epic(row) else None
    if parent:
        viewed["topic"] = parent.get("detail_topic", parent["topic"])
        viewed["is_child"] = True
    else:
        viewed["topic"] = row.get("detail_topic", row["topic"])
    viewed["description"] = row.get("detail_description", "")
    return viewed


top_level = [
    r for r in rows.values()
    if not r.get("continued_from")
    and (
        _is_doc_to_know(r.get("labels"))
        or (not r["is_child"] and r["type"] in USER_FACING_TYPES)
    )
]
top_level.sort(key=topic_sort_key)
sorted_rows = _rows_under(top_level)

detail_level = [
    r for r in rows.values()
    if _is_doc_to_know(r.get("labels"))
    or r.get("continued_from")
    or (
        not r["is_child"]
        and not _under_continued_epic(r)
        and (r["type"] == "Epic" or _is_doc_public(r.get("labels")))
    )
]
detail_level = [
    r for r in detail_level
    if not r.get("continued_from") or _continued_children(r["key"])
]
detail_level.sort(key=lambda row: topic_sort_key(_detail_view(row)))
detail_rows = [_detail_view(row) for row in _rows_under(detail_level)]


# ── Step 7: Build Confluence storage format (HTML table) ─────────────────────
def escape(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

NUM_COLS = 6  # Feature | Desc | Tier | Team/Owner | Jira | Figma

COLGROUP = """\
  <colgroup>
    <col style="width: 175px;" />
    <col style="width: 395px;" />
    <col style="width: 65px;" />
    <col style="width: 130px;" />
    <col style="width: 100px;" />
    <col style="width: 135px;" />
  </colgroup>"""

THEAD = """\
    <tr>
      <th><p><strong>Feature</strong></p></th>
      <th><p><strong>Description</strong></p></th>
      <th><p><strong>Plugin</strong></p></th>
      <th><p><strong>Team / Owner</strong></p></th>
      <th><p><strong>Epic</strong></p></th>
      <th><p><strong>Spec / Figma</strong></p></th>
    </tr>"""



def _is_active_status(status_name):
    """Return True for In Progress, In Review, Testing, Done, Closed."""
    s = (status_name or "").lower()
    return any(kw in s for kw in ("in progress", "in review", "testing", "done", "closed"))


def _issue_rdd(fields):
    """Return (title, description) from RDD field, or (None, None) if empty.
    Line 1 = user-facing title, Line 2 = value sentence."""
    rovo = extract_adf_paragraphs(fields.get("customfield_19347"))
    if not rovo:
        return None, None
    title = rovo[0] if len(rovo) >= 1 else None
    desc  = rovo[1] if len(rovo) >= 2 else None
    return title, desc


def _issue_description(fields):
    _, desc = _issue_rdd(fields)
    if desc:
        return desc
    return extract_adf_text(fields.get("description"), max_chars=300)


_BUG_PREFIX_RE = re.compile(
    r'^(Fix\s+\[V4\]:?|Fix:|Bug:|Editor Bug:|Issue:|Error:|\[V4\]|v4\.?x?:?)\s*',
    re.IGNORECASE,
)


def build_bugs_section(issues):
    """Build a 'Bugs Fixed' table for patch releases — shows all Bug/Editor Bug/Security Fix issues."""
    if not issues:
        return ""
    rows_html = ""
    for issue in issues:
        f          = issue.get("fields", {})
        key        = issue["key"]
        summary    = (f.get("summary") or "").strip()
        status_raw = (f.get("status") or {}).get("name", "")
        jira_url   = f"{JIRA_BASE}/browse/{key}"
        clean      = _BUG_PREFIX_RE.sub("", summary).strip() or summary
        stat       = escape(status_icon(status_raw))
        rows_html += f"""
    <tr>
      <td><p><a href="{jira_url}">{escape(key)}</a></p></td>
      <td><p>{escape(clean)}</p></td>
      <td><p>{stat}</p></td>
    </tr>"""
    if not rows_html:
        return ""
    return f"""
<p>&nbsp;</p>
<h2>Bugs Fixed</h2>
<table data-table-width="1000" data-layout="full-width">
  <colgroup>
    <col style="width: 100px;" />
    <col style="width: 680px;" />
    <col style="width: 120px;" />
  </colgroup>
  <tbody>
    <tr>
      <th><p><strong>Ticket</strong></p></th>
      <th><p><strong>Bug</strong></p></th>
      <th><p><strong>Status</strong></p></th>
    </tr>
{rows_html}
  </tbody>
</table>
"""


INTERNAL_CHILD_ROW_LIMIT = 6


def build_internal_section(issues, require_active=True):
    """Build a simple HTML table for internal-only issues (below the main table).
    Epics are flattened: each active child appears as its own row, with the Epic
    name shown as italic context. When require_active=False (patch releases), all
    issues in the fixVersion are shown regardless of status."""
    if not issues:
        return ""
    rows_html = ""
    for issue in issues:
        f          = issue.get("fields", {})
        key        = issue["key"]
        itype      = (f.get("issuetype") or {}).get("name", "")
        status_raw = (f.get("status") or {}).get("name", "")

        if require_active and not _is_active_status(status_raw):
            continue

        if itype == "Epic":
            epic_summary = (f.get("summary") or "").strip()
            epic_url     = f"{JIRA_BASE}/browse/{key}"

            # Gate: only include if at least one Story/Task child is active.
            # (If no typed children found, trust the Epic's own status.)
            # When require_active=False (patch releases), skip the gate entirely.
            if require_active:
                story_task_children = [
                    c for c in _raw_children_by_parent.get(key, [])
                    if (c.get("fields", {}).get("issuetype") or {}).get("name", "") in ("Story", "Task")
                ]
                if story_task_children:
                    child_active = any(
                        _is_active_status((c.get("fields", {}).get("status") or {}).get("name", ""))
                        for c in story_task_children
                    )
                    if not child_active:
                        continue

            if require_active:
                active_children = [
                    c for c in _raw_children_by_parent.get(key, [])
                    if _is_active_status((c.get("fields", {}).get("status") or {}).get("name", ""))
                ]
            else:
                active_children = _raw_children_by_parent.get(key, [])

            # If no active children found, fall back to ALL children so we still
            # flatten rather than collapsing to the Epic row.
            display_children = active_children or _raw_children_by_parent.get(key, [])

            if display_children:
                # Flatten: one row per child, Epic name shown as italic context
                for child in display_children[:INTERNAL_CHILD_ROW_LIMIT]:
                    cf          = child.get("fields", {})
                    c_key       = child["key"]
                    c_stat_raw  = (cf.get("status") or {}).get("name", "")
                    c_url       = f"{JIRA_BASE}/browse/{c_key}"
                    c_stat      = escape(status_icon(c_stat_raw))
                    rdd_title, rdd_desc = _issue_rdd(cf)
                    c_title     = escape(rdd_title or (cf.get("summary") or "").strip())
                    desc        = rdd_desc or extract_adf_text(cf.get("description"), max_chars=300)
                    desc_html   = f'<p>{escape(desc)}</p>' if desc else ""
                    context     = f'<p><em>Part of: <a href="{epic_url}">{escape(key)}</a> — {escape(epic_summary)}</em></p>'
                    rows_html += f"""
    <tr>
      <td><p><a href="{c_url}">{escape(c_key)}</a></p></td>
      <td><p><strong>{c_title}</strong></p>{desc_html}{context}</td>
      <td><p>{c_stat}</p></td>
    </tr>"""
            else:
                # Truly no children at all — show the Epic itself
                desc     = _issue_description(f)
                desc_html = f'<p>{escape(desc)}</p>' if desc else ""
                epic_stat = escape(status_icon(status_raw))
                rows_html += f"""
    <tr>
      <td><p><a href="{epic_url}">{escape(key)}</a></p></td>
      <td><p><strong>{escape(epic_summary)}</strong></p>{desc_html}</td>
      <td><p>{epic_stat}</p></td>
    </tr>"""
        else:
            # Story / Task — show directly, no type label
            summary  = escape((f.get("summary") or "").strip())
            stat     = escape(status_icon(status_raw))
            jira_url = f"{JIRA_BASE}/browse/{key}"
            desc     = _issue_description(f)
            desc_html = f'<p>{escape(desc)}</p>' if desc else ""
            rows_html += f"""
    <tr>
      <td><p><a href="{jira_url}">{escape(key)}</a></p></td>
      <td><p><strong>{summary}</strong></p>{desc_html}</td>
      <td><p>{stat}</p></td>
    </tr>"""
    if not rows_html:
        return ""  # all issues filtered out by status/Epic rules
    return f"""
<p>&nbsp;</p>
<h2>Internal Changes</h2>
<p><em>Internal product changes — not user-facing, but worth knowing.</em></p>
<table data-table-width="1000" data-layout="full-width">
  <colgroup>
    <col style="width: 100px;" />
    <col style="width: 680px;" />
    <col style="width: 120px;" />
  </colgroup>
  <tbody>
    <tr>
      <th><p><strong>Ticket</strong></p></th>
      <th><p><strong>What Changed</strong></p></th>
      <th><p><strong>Status</strong></p></th>
    </tr>
{rows_html}
  </tbody>
</table>
"""


def _get_release_date(versions):
    """Return the GA release date (YYYY-MM-DD) from Jira version objects, or empty string."""
    gas = [v for v in versions if "beta" not in v.get("name", "").lower()]
    for v in gas:
        rd = v.get("releaseDate", "")
        if rd:
            return rd
    return ""


def _get_beta_date(versions):
    """Return the earliest beta releaseDate (YYYY-MM-DD) from Jira versions, or ''."""
    betas = sorted(
        [v for v in versions if "beta" in v.get("name", "").lower()],
        key=lambda x: x.get("name", "")
    )
    for v in betas:
        rd = v.get("releaseDate", "")
        if rd:
            return rd
    return ""


def _format_jira_date(date_str):
    """Convert YYYY-MM-DD to 'Jul 14, 2026', or 'TBD' if empty."""
    if not date_str:
        return "TBD"
    try:
        import datetime as _dt
        d = _dt.datetime.strptime(date_str, "%Y-%m-%d")
        return f"{d.strftime('%b')} {d.day}, {d.year}"
    except ValueError:
        return date_str


# Build release info line from Jira version data — updated on every run so the
# page reflects the actual dates once the version is released in Jira.
_ga_date   = _get_release_date(matching_versions)
_beta_date = _get_beta_date(matching_versions)
if _is_patch_release:
    _release_info_line = (
        f'<p><strong>Release Date:</strong> {_format_jira_date(_ga_date)}</p>\n'
    )
else:
    _release_info_line = (
        f'<p><strong>Beta:</strong> {_format_jira_date(_beta_date)}'
        f' &nbsp;&nbsp;|&nbsp;&nbsp; '
        f'<strong>GA:</strong> {_format_jira_date(_ga_date)}</p>\n'
    )

# Regex that matches either the old Beta/GA line or a Release Date line
_RELEASE_INFO_RE = re.compile(
    r'<p>\s*<strong>(?:Beta|Release Date):</strong>.*?</p>',
    re.IGNORECASE | re.DOTALL,
)


def build_auto_section(version, rows_list, internal_issues=None, bug_issues=None):
    # Group rows by topic (preserving order)
    topics = {}
    for r in rows_list:
        topics.setdefault(r["topic"], []).append(r)

    _toc_macro = (
        '<ac:structured-macro ac:name="toc" ac:schema-version="1">'
        '<ac:parameter ac:name="minLevel">2</ac:parameter>'
        '</ac:structured-macro>'
    )
    html = f"""\
<p>&nbsp;</p>
<hr/>
<p>&nbsp;</p>
{_toc_macro}
<p>&nbsp;</p>
<hr/>
<p>&nbsp;</p>
"""

    if topics:
        html += "<h2>Release Content</h2>\n"

    for topic_name, topic_rows in topics.items():
        color_hex, color_name = get_topic_color(topic_name)

        # Pre-compute rowspan for Epic feature cells (1 + number of visible children)
        feat_rowspan = {}
        i = 0
        while i < len(topic_rows):
            r = topic_rows[i]
            if r["type"] == "Epic":
                j = i + 1
                while (j < len(topic_rows)
                       and topic_rows[j].get("is_child")
                       and topic_rows[j]["parent"] == r["key"]):
                    j += 1
                feat_rowspan[r["key"]] = j - i
            i += 1

        rows_html = ""
        for r in topic_rows:
            is_child  = r.get("is_child", False)
            feat      = escape(r["feature"])
            desc      = escape(r["description"])
            tier      = escape(r["tier"])
            ver       = escape(r["version"])
            stat      = escape(r["status"])
            key       = escape(r["key"])
            jira_url  = r["jira_url"]
            figma_url      = r.get("figma_url", "")
            confluence_url = r.get("confluence_url", "")
            team      = escape(r.get("team", ""))
            owner     = escape(r.get("owner", ""))

            team_items  = f'<li>{team}</li>' if team else ""
            owner_items = f'<li>{owner}</li>' if owner else ""
            team_owner_cell = f'<ul>{team_items}{owner_items}</ul>' if (team or owner) else ""
            spec_parts = []
            if figma_url:
                spec_parts.append(f'<a href="{figma_url}" target="_blank">Figma</a>')
            if confluence_url:
                spec_parts.append(f'<a href="{confluence_url}" target="_blank">Confluence</a>')
            figma_cell = "<p>" + " | ".join(spec_parts) + "</p>" if spec_parts else ""

            jira_cell = f'<p><a href="{jira_url}">{key}</a></p><hr/><p>{stat}</p>'

            if is_child:
                # Feature cell omitted — parent Epic cell uses rowspan
                feat_td   = ""
                desc_cell = f'<p><strong>{feat}</strong></p>' + (f'<p>{desc}</p>' if desc else "")
            else:
                rs = feat_rowspan.get(r["key"], 1)
                rowspan_attr = f' rowspan="{rs}"' if rs > 1 else ""
                feat_td   = f'<td{rowspan_attr}><p>{feat}</p></td>'
                if r.get("continued_from") and rs > 1:
                    desc_cell = (
                        f'<p><em>Shipped in {escape(r["continued_from"])}. '
                        f'In this release the following tasks happened.</em></p>'
                    )
                else:
                    desc_cell = f'<p><em>See child tasks for details.</em></p>' if rs > 1 else f'<p>{desc}</p>'

            rows_html += f"""
    <tr>
      {feat_td}
      <td>{desc_cell}</td>
      <td><p>{tier}</p></td>
      <td>{team_owner_cell}</td>
      <td>{jira_cell}</td>
      <td>{figma_cell}</td>
    </tr>"""

        html += f"""
<table data-table-width="1500" data-layout="full-width">
{COLGROUP}
  <tbody>
    <tr>
      <td colspan="{NUM_COLS}" data-highlight-colour="{color_hex}" colorname="{color_name}">
        <p><strong>{escape(topic_name)}</strong></p>
      </td>
    </tr>
{THEAD}
{rows_html}
  </tbody>
</table>
"""

    if bug_issues:
        html += build_bugs_section(bug_issues)

    if internal_issues:
        html += build_internal_section(internal_issues, require_active=not _is_patch_release)

    html += '<p>&nbsp;</p>\n'
    if PR_NUMBER:
        html += (
            f'<p><em>Last updated by release-doc script — PR '
            f'<a href="{PR_URL}">#{PR_NUMBER}</a></em></p>\n'
        )
    else:
        html += '<p><em>Last updated by release-doc script</em></p>\n'
    html += '<p>&nbsp;</p>\n<hr/>\n<p>&nbsp;</p>\n'
    return html


# ── Step 8: Find or create the Confluence page ────────────────────────────────
_test_run      = os.environ.get("TEST_RUN") == "1"
_tier_label    = _anchor_tier.replace(" + ", " & ")  # already computed above (patch→anchor, major→all)
_tier_suffix   = f" - {_tier_label}" if _tier_label else ""
_title_suffix  = " [Test]" if _test_run else ""
page_title     = f"Version {fix_version}{_tier_suffix}{_title_suffix}"
page_title_old = f"\U0001f6a7 Version {fix_version} [WIP]"              # legacy title format
page_title_old2 = f"Version {fix_version}{_title_suffix}"               # old format without tier suffix

_TITLE_IN_PROGRESS = "\U0001f6a7"
_TITLE_DONE = "\u2611\ufe0f"


def _title_icons():
    return (_TITLE_IN_PROGRESS, _TITLE_DONE, "\u2611")


def _bare_doc_title(title):
    text = (title or "").strip()
    for icon in _title_icons():
        prefix = f"{icon} "
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


def _live_doc_title(title):
    icon = _TITLE_DONE if phase == "released" else _TITLE_IN_PROGRESS
    return f"{icon} {title}"


def _doc_title_candidates(base):
    current = _live_doc_title(base)
    titled = [f"{icon} {base}" for icon in _title_icons()]
    return [current] + [title for title in titled if title != current] + [base]

# Versions that should never be touched by the script (manually maintained pages).
_SKIP_VERSIONS = {"4.2.0"}
if fix_version in _SKIP_VERSIONS:
    print(f"Version {fix_version} is manually maintained — skipping.", file=sys.stderr)
    sys.exit(0)

# In TEST_RUN mode only search the test title — never touch the real page.
# Also search old title formats so existing pages are found and renamed.
_title_candidates = (
    _doc_title_candidates(page_title) if _test_run
    else _doc_title_candidates(page_title) + [page_title_old2, page_title_old]
)
existing = []
try:
    for title_candidate in _title_candidates:
        search_params = urllib.parse.urlencode({
            "title":    title_candidate,
            "spaceKey": CONF_SPACE,
            "expand":   "version,body.storage",
        })
        result = conf_get(f"/rest/api/content?{search_params}")
        if result.get("results"):
            existing = result["results"]
            break
except Exception as e:
    print(f"Confluence search failed: {e}", file=sys.stderr)
    sys.exit(1)

if _release_doc_is_frozen():
    print(
        f"Version {fix_version} is archived under Past Releases — skipping auto-update.",
        file=sys.stderr,
    )
    sys.exit(0)

auto_section = build_auto_section(fix_version, detail_rows, internal_issues, bug_issues=bug_issues)

NARRATIVE_START_MARKER = "<!-- NARRATIVE:START -->"
NARRATIVE_END_MARKER = "<!-- NARRATIVE:END -->"
_BRIEF_SKIP_TOPICS = {"Good to Know"}


def assemble_page(top, auto, bottom):
    return top + BOT_START_MARKER + auto + BOT_END_MARKER + bottom


def _find_html_marker(body, marker):
    index = body.find(marker)
    if index == -1:
        return -1, -1
    return index, index + len(marker)


def _find_anchor(body, anchor_name):
    pattern = (
        r'<ac:structured-macro[^>]*ac:name="anchor"[^>]*>'
        r'\s*<ac:parameter[^>]*ac:name=""[^>]*>'
        + re.escape(anchor_name) +
        r'</ac:parameter>\s*</ac:structured-macro>'
    )
    match = re.search(pattern, body)
    if match:
        return match.start(), match.end()
    return -1, -1


def _split_preserved(body):
    """Return the hand-kept sections before and after the generated block."""
    legacy_status_end = "<!-- BOT:STATUS:END -->"
    start, start_end = _find_html_marker(body, BOT_START_MARKER)
    _, end_end = _find_html_marker(body, BOT_END_MARKER)
    end = body.find(BOT_END_MARKER)
    if start == -1:
        start, start_end = _find_anchor(body, "bot-start")
        end, end_end = _find_anchor(body, "bot-end")
    if start == -1:
        return DEFAULT_TOP_SECTION, DEFAULT_BOTTOM_SECTION
    status_end = body.find(legacy_status_end)
    if status_end != -1 and status_end < start:
        top = body[status_end + len(legacy_status_end):start]
    else:
        top = body[:start]
    bottom = body[end_end:] if end != -1 else DEFAULT_BOTTOM_SECTION
    return top, bottom


def _existing_narrative(body):
    start, start_end = _find_html_marker(body, NARRATIVE_START_MARKER)
    end, _ = _find_html_marker(body, NARRATIVE_END_MARKER)
    if start == -1:
        start, start_end = _find_anchor(body, "narrative-start")
        end, _ = _find_anchor(body, "narrative-end")
    if start == -1 or end == -1 or end <= start_end:
        return None
    content = body[start_end:end].strip()
    if not content:
        return None
    return NARRATIVE_START_MARKER + "\n" + content + "\n" + NARRATIVE_END_MARKER


def _prepare_sections(top_section, bottom_section):
    top_section = re.sub(r'\s*<p><em>Edit this section freely[^<]*</em></p>', '', top_section)
    top_section = re.sub(r'\s*<p><strong>Document status:</strong>.*?</p>', '', top_section)
    if not top_section.lstrip().startswith('<p>&nbsp;</p>'):
        top_section = '<p>&nbsp;</p>\n' + top_section.lstrip()
    auto_note_html = '<p><em>This page is managed automatically. Do not edit manually.</em></p>\n'
    auto_note_re = re.compile(
        r'<p><em>This (?:section is auto-updated|page is managed automatically)[^<]*</em></p>\s*\n?'
    )
    top_section = auto_note_re.sub('', top_section)
    if '<h2>Release Info</h2>' in top_section:
        top_section = top_section.replace('<h2>Release Info</h2>', auto_note_html + '<h2>Release Info</h2>', 1)
    bottom_section = re.sub(r'^\s*<hr\s*/?>\s*(<p>&nbsp;</p>\s*)?', '', bottom_section)
    if not bottom_section.lstrip().startswith('<p>&nbsp;</p>'):
        bottom_section = '<p>&nbsp;</p>\n' + bottom_section.lstrip()
    if _RELEASE_INFO_RE.search(top_section):
        top_section = _RELEASE_INFO_RE.sub(_release_info_line.strip(), top_section, count=1)
    elif '<h2>Release Info</h2>' in top_section:
        top_section = top_section.replace(
            '<h2>Release Info</h2>',
            '<h2>Release Info</h2>\n' + _release_info_line,
            1,
        )
    if _version_links_line and 'href' not in top_section:
        top_section = top_section.rstrip() + '\n' + _version_links_line
    return top_section, bottom_section


def _default_top():
    return (
        '<p>&nbsp;</p>\n'
        '<p><em>This page is managed automatically. Do not edit manually.</em></p>\n'
        '<h2>Release Info</h2>\n'
        + _release_info_line + _version_links_line
    )


def _placeholder_intro_html():
    return "<p><em>Summary coming soon — edit this section to add the release intro.</em></p>"


def _anchor_inner(body, start_name, end_name):
    start, start_end = _find_anchor(body, start_name)
    end, _ = _find_anchor(body, end_name)
    if start == -1 or end == -1 or end <= start_end:
        return None
    return body[start_end:end].strip()


def _legacy_free_inner(body):
    """Intro written before the free-area anchors existed: between Jira and the first topic."""
    jira = re.search(r'<p[^>]*>\s*<strong>Jira:</strong>.*?</p>', body or "", re.IGNORECASE | re.DOTALL)
    topic = re.search(r'<h3[\s>]', body or "", re.IGNORECASE)
    if not jira or not topic or topic.start() <= jira.end():
        return None
    chunk = body[jira.end():topic.start()].strip()
    plain = re.sub(r'<[^>]+>', ' ', chunk)
    plain = plain.replace('\xa0', ' ').replace('&nbsp;', ' ').strip()
    if not plain:
        return None
    return chunk


def _heading_slice(body, tag, title):
    match = re.search(
        rf'<{tag}[^>]*>\s*{re.escape(title)}\s*</{tag}>',
        body or "",
        re.IGNORECASE,
    )
    if not match:
        return None
    return body[match.start():].strip()


def _legacy_notes_inner(body):
    match = re.search(r'<h2[^>]*>\s*Notes\s*</h2>', body or "", re.IGNORECASE)
    if not match:
        return ""
    inner = body[match.end():].strip()
    plain = re.sub(r'<[^>]+>', ' ', inner)
    plain = (
        plain.replace('\xa0', ' ')
        .replace('&nbsp;', ' ')
        .replace('&mdash;', '-')
        .replace('—', '-')
    )
    if not plain.strip() or "Add manual notes here" in plain:
        return ""
    return inner


def _ensure_help_heading(content, title):
    if re.search(rf'<h3[^>]*>\s*{re.escape(title)}\s*</h3>', content, re.IGNORECASE):
        return content
    return content.rstrip() + f"\n<h3>{title}</h3>\n<p>&nbsp;</p>\n"


def _help_center_bottom(body):
    existing = _heading_slice(body, "h2", "Help Center Docs")
    if existing:
        content = existing
    else:
        moved = _legacy_notes_inner(body)
        content = "<h2>Help Center Docs</h2>\n"
        if moved:
            content += moved.strip() + "\n"
    content = _ensure_help_heading(content, "New Articles")
    content = _ensure_help_heading(content, "Update articles")
    return SECTION_DIVIDER + content.strip() + "\n"


def _release_info_block():
    top, _bottom = _prepare_sections(_default_top(), "<p>&nbsp;</p>")
    top = re.sub(
        r'<p><em>(?:This page is managed automatically|The release list below is generated automatically)[^<]*</em></p>\s*',
        '',
        top,
        count=1,
    )
    return top.rstrip() + "\n"


def _details_link_html(detail_url):
    return f'<p><strong><a href="{detail_url}">→ View Full Details</a></strong></p>\n'


def _add_details_link(top, detail_url):
    link = _details_link_html(detail_url)
    top = re.sub(
        r'<p><strong><a href="[^"]*">→ View Full Details</a></strong></p>\s*',
        '',
        top,
    )
    jira_line = re.compile(r'(<p><strong>Jira:</strong>.*?</p>\s*)', re.IGNORECASE)
    if jira_line.search(top):
        return jira_line.sub(lambda match: match.group(1) + link, top, count=1)
    return top.rstrip() + "\n" + link


def _main_page_sections(body):
    """Release Info, the hand-kept intro, then room for the automatic list."""
    free_inner = _anchor_inner(body, "free-start", "free-end")
    if free_inner is None:
        free_inner = _legacy_free_inner(body)
    if not free_inner:
        free_inner = _placeholder_intro_html()
    top = (
        _release_info_block()
        + SECTION_DIVIDER
        + FREE_START_MARKER + "\n"
        + free_inner.strip() + "\n"
        + FREE_END_MARKER + "\n"
    )
    return top, _help_center_bottom(body)


def _continued_epic_bullet(epic, highlights):
    follow_ups = [
        f'<a href="{row["jira_url"]}">{escape(row["feature"])}</a>'
        for row in highlights
        if _under_continued_epic(row) and row["parent"] == epic["key"]
    ]
    return (
        f'<li><a href="{epic["jira_url"]}">{escape(epic["feature"])}</a>'
        f' — Follow-up to {escape(epic["continued_from"])}: '
        + "; ".join(follow_ups)
        + "</li>\n"
    )


def build_brief_section(rows_list, detail_url):
    """Automatic block: one bullet list per topic, then the details link."""
    topics = {}
    for row in rows_list:
        topics.setdefault(row["topic"], []).append(row)

    html = ""
    for topic_name, topic_rows in topics.items():
        if topic_name in _BRIEF_SKIP_TOPICS:
            highlights = [row for row in topic_rows if _is_doc_to_know(row.get("labels"))]
        else:
            highlights = [
                row for row in topic_rows
                if not row.get("is_child") or _is_doc_to_know(row.get("labels"))
            ]
        if not highlights:
            continue
        html += f"<h3>{escape(topic_name)}</h3>\n<ul>\n"
        grouped_epics = set()
        for row in highlights:
            if _under_continued_epic(row):
                epic = rows[row["parent"]]
                if epic["key"] in grouped_epics:
                    continue
                grouped_epics.add(epic["key"])
                html += _continued_epic_bullet(epic, highlights)
                continue
            line = f'<li><a href="{row["jira_url"]}">{escape(row["feature"])}</a>'
            description = (row.get("description") or "").strip()
            if description:
                line += f" — {escape(description)}"
            html += line + "</li>\n"
        html += "</ul>\n"
    if detail_url:
        html += (
            '<p>&nbsp;</p>\n'
            f'<p><strong><a href="{detail_url}">→ View Full Details</a></strong></p>\n'
        )
    return html


def _find_pending_page(parent_id, title):
    try:
        children = conf_get(f"/rest/api/content/{parent_id}/child/page?limit=100")
    except Exception as error:
        print(f"  Warning: could not list children of {parent_id}: {error}", file=sys.stderr)
        return None
    for child in children.get("results", []):
        if _bare_doc_title(child.get("title")) == title:
            return conf_get(f"/rest/api/content/{child['id']}?expand=version,body.storage")
    return None


def _pending_issue(issue):
    fields = issue.get("fields") or {}
    version_names = [version["name"] for version in (fields.get("fixVersions") or [])]
    owner = (fields.get("customfield_10127") or {}).get("displayName", "")
    return {
        "key": issue["key"],
        "summary": (fields.get("summary") or "").strip(),
        "status": (fields.get("status") or {}).get("name", ""),
        "type": (fields.get("issuetype") or {}).get("name", ""),
        "tier": get_tier(version_names),
        "owner": owner,
        "labels": fields.get("labels") or [],
    }


def _changelog_histories(key):
    histories = []
    start_at = 0
    while True:
        data = jira_get(
            f"/rest/api/3/issue/{key}/changelog",
            {"startAt": start_at, "maxResults": 100},
        )
        histories.extend(data.get("values") or [])
        if data.get("isLast", True):
            break
        start_at += 100
        time.sleep(0.05)
    return histories


def _pending_epic(row):
    if (row.get("type") or "") == "Epic":
        return "", ""
    parent_key = _doc_group_target(row.get("labels")) or row.get("parent") or ""
    if not parent_key:
        return "", ""
    parent = rows.get(parent_key) or pending_todo_rows.get(parent_key)
    if parent and parent.get("type") != "Epic":
        return "", ""
    summary = ""
    if parent:
        summary = (parent.get("feature") or parent.get("summary") or "").strip()
    return parent_key, summary


def _pending_view(row, topic=None):
    parent_key, parent_summary = _pending_epic(row)
    return {
        "key": row["key"],
        "summary": (row.get("feature") or row.get("summary") or "").strip(),
        "status": row.get("status") or "",
        "type": row.get("type") or "",
        "tier": row.get("tier") or "",
        "owner": row.get("owner") or "",
        "labels": row.get("labels") or [],
        "topic": topic or row.get("topic") or TOPIC_DEFAULT,
        "parent": parent_key,
        "parent_summary": parent_summary,
    }


def _pending_todo_views():
    on_details = {row["key"] for row in detail_rows}
    views = []
    for row in pending_todo_rows.values():
        parent_key = _doc_group_target(row.get("labels")) or row.get("parent")
        parent = rows.get(parent_key) if parent_key in on_details else None
        if not include_waiting_issue(row, fix_version, parent):
            continue
        if _is_doc_to_know(row.get("labels")):
            topic = TOPIC_DEFAULT
        elif parent:
            topic = parent.get("detail_topic") or parent.get("topic") or TOPIC_DEFAULT
        else:
            topic = row.get("detail_topic") or row.get("topic") or TOPIC_DEFAULT
        views.append(_pending_view(row, topic))
    return views


def _pending_topics():
    return [
        (name, hex_color, colorname)
        for _keywords, name, hex_color, colorname in TOPIC_RULES
    ]


def _assigned_to_release(issue):
    names = [version["name"] for version in ((issue.get("fields") or {}).get("fixVersions") or [])]
    return any(extract_version_number(name) == fix_version for name in names)


def _off_version_keys(previous, current_keys):
    missing = [key for key in previous if key not in current_keys]
    off_version = set()
    found = set()
    fields = ["summary", "status", "issuetype", "fixVersions", "customfield_10127"]
    try:
        for start in range(0, len(missing), 40):
            chunk = missing[start:start + 40]
            for issue in jira_search("key in (" + ",".join(chunk) + ")", fields):
                found.add(issue["key"])
                if _assigned_to_release(issue):
                    continue
                off_version.add(issue["key"])
                refreshed = _pending_issue(issue)
                previous[issue["key"]].update({
                    "summary": refreshed["summary"],
                    "status": refreshed["status"],
                    "type": refreshed["type"],
                    "tier": refreshed["tier"],
                    "owner": refreshed["owner"],
                })
    except Exception as error:
        print(f"  Pending removed check skipped: {error}", file=sys.stderr)
        return set()
    off_version.update(key for key in missing if key not in found)
    return off_version


def _rename_pending_title(parent_id, title):
    page = _find_pending_page(parent_id, title)
    if not page:
        return
    live = _live_doc_title(title)
    if page.get("title") == live:
        return
    body = page.get("body", {}).get("storage", {}).get("value", "")
    _upsert_page(page, live, body, parent_id)


def _sync_pending_page(parent_id):
    beta_date = earliest_beta_date(matching_versions)
    state = pending_window(beta_date, jerusalem_today())
    title = f"Pending — {fix_version}{_title_suffix}"
    if state != "open":
        _rename_pending_title(parent_id, title)
        print(f"  Pending page not updated ({state})", file=sys.stderr)
        return
    if not matching_version_names:
        print("  Pending page not updated (no versions)", file=sys.stderr)
        return
    pool = [_pending_view(row) for row in detail_rows] + _pending_todo_views()
    start = window_start(beta_date)
    histories_by_key = {}
    added_keys = set()
    for item in pool:
        try:
            histories = _changelog_histories(item["key"])
        except Exception as error:
            print(f"  Pending changelog skipped for {item['key']}: {error}", file=sys.stderr)
            histories = []
        histories_by_key[item["key"]] = histories
        if added_during_window(histories, fix_version, start, beta_date):
            added_keys.add(item["key"])
        time.sleep(0.05)
    current = select_pending_issues(pool, histories_by_key, start, beta_date)
    page = _find_pending_page(parent_id, title)
    previous_html = page.get("body", {}).get("storage", {}).get("value", "") if page else ""
    previous = parse_pending_page(previous_html)
    current_keys = {item["key"] for item in current}
    off_version = _off_version_keys(previous, current_keys)
    pending_rows = build_pending_rows(current, previous, added_keys, off_version)
    _upsert_page(
        page, _live_doc_title(title),
        render_pending_page(pending_rows, beta_date, JIRA_BASE, _pending_topics()),
        parent_id,
    )
    print(f"  Pending page rows: {len(pending_rows)}", file=sys.stderr)


def _find_detail_page(parent_id):
    try:
        children = conf_get(f"/rest/api/content/{parent_id}/child/page?limit=100")
    except Exception as error:
        print(f"  Warning: could not list children of {parent_id}: {error}", file=sys.stderr)
        return None
    for child in children.get("results", []):
        title = _bare_doc_title(child.get("title"))
        if title.startswith("Full Details") and fix_version in title:
            return conf_get(f"/rest/api/content/{child['id']}?expand=version,body.storage")
    return None


def _upsert_page(page, title, body, ancestor_id):
    if page:
        status, _response = conf_request("PUT", f"/rest/api/content/{page['id']}", {
            "version": {"number": page["version"]["number"] + 1},
            "title": title,
            "type": "page",
            "body": {"storage": {"value": body, "representation": "storage"}},
        })
        if status not in (200, 204):
            print(f"❌ Update failed for {title} (status {status})", file=sys.stderr)
            sys.exit(1)
        print(
            f"✅ Updated {title}: https://elementor.atlassian.net/wiki/spaces/{CONF_SPACE}/pages/{page['id']}",
            file=sys.stderr,
        )
        conf_set_page_status(page["id"], page_state)
        return page["id"], page["version"]["number"] + 1

    status, response = conf_request("POST", "/rest/api/content", {
        "title": title,
        "type": "page",
        "space": {"key": CONF_SPACE},
        "ancestors": [{"id": ancestor_id}],
        "body": {"storage": {"value": body, "representation": "storage"}},
    })
    if status not in (200, 201):
        print(f"❌ Create failed for {title} (status {status})", file=sys.stderr)
        sys.exit(1)
    new_id = response.get("id")
    print(
        f"✅ Created {title}: https://elementor.atlassian.net/wiki/spaces/{CONF_SPACE}/pages/{new_id}",
        file=sys.stderr,
    )
    conf_set_page_status(new_id, page_state)
    return new_id, 1


if not _is_patch_release:
    page_state = phase_to_page_state(phase)
    parent = existing[0] if existing else None
    parent_body = parent.get("body", {}).get("storage", {}).get("value", "") if parent else ""
    if parent:
        parent_top, parent_bottom = _main_page_sections(parent_body)
        parent_version = parent["version"]["number"]
        parent_id = parent["id"]
    else:
        if not sorted_rows and not internal_issues:
            print(f"No issues found for {fix_version} ({_anchor_tier}) — skipping page creation.", file=sys.stderr)
            sys.exit(0)
        parent_top, parent_bottom = _main_page_sections("")
        parent_id, parent_version = _upsert_page(
            None, _live_doc_title(page_title),
            assemble_page(parent_top, "<p>&nbsp;</p>", parent_bottom),
            CONF_PARENT,
        )
        try:
            siblings = conf_get(f"/rest/api/content/{CONF_PARENT}/child/page?limit=50")
            past_releases = next(
                (child for child in siblings.get("results", [])
                 if "past releases" in child.get("title", "").lower()),
                None,
            )
            if past_releases:
                conf_request("PUT", f"/rest/api/content/{parent_id}/move/before/{past_releases['id']}")
        except Exception as error:
            print(f"  Warning: could not reorder page — {error}", file=sys.stderr)

    detail = _find_detail_page(parent_id)
    detail_title = f"Full Details — {fix_version}{_title_suffix}"
    if detail:
        detail_body = detail.get("body", {}).get("storage", {}).get("value", "")
        detail_top, detail_bottom = _prepare_sections(*_split_preserved(detail_body))
    else:
        detail_top, _detail_bottom = _prepare_sections(_default_top(), DEFAULT_BOTTOM_SECTION)
        detail_bottom = DEFAULT_BOTTOM_SECTION
    detail_id, _detail_version = _upsert_page(
        detail, _live_doc_title(detail_title),
        assemble_page(detail_top, auto_section, detail_bottom),
        parent_id,
    )
    detail_url = f"https://elementor.atlassian.net/wiki/spaces/{CONF_SPACE}/pages/{detail_id}"
    parent_top = _add_details_link(parent_top, detail_url)
    parent_id, parent_version = _upsert_page(
        {"id": parent_id, "version": {"number": parent_version}},
        _live_doc_title(page_title),
        assemble_page(parent_top, "", parent_bottom),
        CONF_PARENT,
    )
    _sync_pending_page(parent_id)
    if phase == 'released':
        try:
            siblings = conf_get(f"/rest/api/content/{CONF_PARENT}/child/page?limit=50")
            past_releases = next(
                (child for child in siblings.get("results", [])
                 if "past releases" in child.get("title", "").lower()),
                None,
            )
            if past_releases:
                page_info = conf_get(f"/rest/api/content/{parent_id}?expand=ancestors")
                ancestors = page_info.get("ancestors") or [{}]
                current_parent_id = ancestors[-1].get("id", "")
                if str(current_parent_id) != str(past_releases["id"]):
                    conf_request("PUT", f"/rest/api/content/{parent_id}/move/append/{past_releases['id']}")
                    print("  Moved into Past Releases folder", file=sys.stderr)
        except Exception as error:
            print(f"  Warning: could not move to Past Releases — {error}", file=sys.stderr)
    sys.exit(0)

if existing:
    page_id      = existing[0]["id"]
    page_version = existing[0]["version"]["number"]
    current_body = existing[0].get("body", {}).get("storage", {}).get("value", "")

    # Extract the manually-editable Release Info section.
    # Support migration from old BOT:STATUS format.
    BOT_STATUS_END_LEGACY = "<!-- BOT:STATUS:END -->"
    status_end_idx = current_body.find(BOT_STATUS_END_LEGACY)
    start_idx      = current_body.find(BOT_START_MARKER)
    if status_end_idx != -1:
        top_section = current_body[status_end_idx + len(BOT_STATUS_END_LEGACY):start_idx] if start_idx != -1 else DEFAULT_TOP_SECTION
    else:
        top_section = current_body[:start_idx] if start_idx != -1 else DEFAULT_TOP_SECTION

    end_idx = current_body.find(BOT_END_MARKER)
    bottom_section = current_body[end_idx + len(BOT_END_MARKER):] if end_idx != -1 else DEFAULT_BOTTOM_SECTION

    # ── Migrate old content ────────────────────────────────────────────────────
    top_section = re.sub(r'\s*<p><em>Edit this section freely[^<]*</em></p>', '', top_section)
    top_section = re.sub(r'\s*<p><strong>Document status:</strong>.*?</p>', '', top_section)
    if not top_section.lstrip().startswith('<p>&nbsp;</p>'):
        top_section = '<p>&nbsp;</p>\n' + top_section.lstrip()
    # ── Inject/update auto-note above Release Info ────────────────────────────
    _AUTO_NOTE_HTML = '<p><em>This page is managed automatically. Do not edit manually.</em></p>\n'
    _AUTO_NOTE_RE = re.compile(r'<p><em>This (?:section is auto-updated|page is managed automatically)[^<]*</em></p>\s*\n?')
    top_section = _AUTO_NOTE_RE.sub('', top_section)
    if '<h2>Release Info</h2>' in top_section:
        top_section = top_section.replace('<h2>Release Info</h2>', _AUTO_NOTE_HTML + '<h2>Release Info</h2>', 1)
    bottom_section = re.sub(r'^\s*<hr\s*/?>\s*(<p>&nbsp;</p>\s*)?', '', bottom_section)
    if not bottom_section.lstrip().startswith('<p>&nbsp;</p>'):
        bottom_section = '<p>&nbsp;</p>\n' + bottom_section.lstrip()
    # ── Update release dates from Jira on every run ───────────────────────────
    # Replaces Beta/GA or Release Date line so the page reflects the actual
    # Jira release date once the version is marked released there.
    if _RELEASE_INFO_RE.search(top_section):
        top_section = _RELEASE_INFO_RE.sub(_release_info_line.strip(), top_section, count=1)
    elif '<h2>Release Info</h2>' in top_section:
        top_section = top_section.replace(
            '<h2>Release Info</h2>',
            '<h2>Release Info</h2>\n' + _release_info_line,
            1,
        )
    # ── Inject Jira version links if not already present ──────────────────────
    if _version_links_line and 'href' not in top_section:
        top_section = top_section.rstrip() + '\n' + _version_links_line
    # ──────────────────────────────────────────────────────────────────────────

    page_state = phase_to_page_state(phase)
    page_body  = assemble_page(top_section, auto_section, bottom_section)
    print(f"Updating existing page id={page_id} v{page_version}", file=sys.stderr)

    status, resp = conf_request("PUT", f"/rest/api/content/{page_id}", {
        "version": {"number": page_version + 1},
        "title":   page_title,
        "type":    "page",
        "body":    {"storage": {"value": page_body, "representation": "storage"}},
    })
    if status in (200, 204):
        print(f"✅ Updated: https://elementor.atlassian.net/wiki/spaces/{CONF_SPACE}/pages/{page_id}", file=sys.stderr)
        conf_set_page_status(page_id, page_state)
        # Move released pages into "Past Releases" folder
        if phase == 'released':
            try:
                siblings = conf_get(f"/rest/api/content/{CONF_PARENT}/child/page?limit=50")
                past_releases = next(
                    (c for c in siblings.get("results", [])
                     if "past releases" in c.get("title", "").lower()), None
                )
                if past_releases:
                    # Check if page is already under Past Releases (not a direct child of parent)
                    page_info = conf_get(f"/rest/api/content/{page_id}?expand=ancestors")
                    current_parent_id = page_info.get("ancestors", [{}])[-1].get("id", "") if page_info.get("ancestors") else ""
                    if str(current_parent_id) != str(past_releases['id']):
                        mv_status, _ = conf_request(
                            "PUT", f"/rest/api/content/{page_id}/move/append/{past_releases['id']}"
                        )
                        if mv_status in (200, 204):
                            print(f"  Moved into Past Releases folder", file=sys.stderr)
                        else:
                            print(f"  Warning: move to Past Releases returned {mv_status}", file=sys.stderr)
                    else:
                        print(f"  Already in Past Releases folder", file=sys.stderr)
            except Exception as e:
                print(f"  Warning: could not move to Past Releases — {e}", file=sys.stderr)
    else:
        print(f"❌ Update failed (status {status})", file=sys.stderr)
        sys.exit(1)

else:
    # Don't create a new page if there are no issues yet — avoids empty placeholder pages
    if not sorted_rows and not internal_issues:
        print(f"No issues found for {fix_version} ({_anchor_tier}) — skipping page creation.", file=sys.stderr)
        sys.exit(0)
    page_state   = phase_to_page_state(phase)
    _new_top     = ('<p>&nbsp;</p>\n'
                    '<p><em>This page is managed automatically. Do not edit manually.</em></p>\n'
                    '<h2>Release Info</h2>\n'
                    + _release_info_line + _version_links_line)
    page_body    = assemble_page(_new_top, auto_section, DEFAULT_BOTTOM_SECTION)
    print(f"Creating new page: {page_title}", file=sys.stderr)
    status, resp = conf_request("POST", "/rest/api/content", {
        "title":     page_title,
        "type":      "page",
        "space":     {"key": CONF_SPACE},
        "ancestors": [{"id": CONF_PARENT}],
        "body":      {"storage": {"value": page_body, "representation": "storage"}},
    })
    if status in (200, 201):
        new_id = resp.get("id", "?")
        print(f"✅ Created: https://elementor.atlassian.net/wiki/spaces/{CONF_SPACE}/pages/{new_id}", file=sys.stderr)
        conf_set_page_status(new_id, page_state)
        # Move new page above "Past Releases" folder if it exists under the parent
        try:
            siblings = conf_get(f"/rest/api/content/{CONF_PARENT}/child/page?limit=50")
            past_releases = next(
                (c for c in siblings.get("results", [])
                 if "past releases" in c.get("title", "").lower()), None
            )
            if past_releases:
                mv_status, _ = conf_request(
                    "PUT", f"/rest/api/content/{new_id}/move/before/{past_releases['id']}"
                )
                if mv_status in (200, 204):
                    print(f"  Moved above Past Releases", file=sys.stderr)
                else:
                    print(f"  Warning: move API returned {mv_status}", file=sys.stderr)
        except Exception as e:
            print(f"  Warning: could not reorder page — {e}", file=sys.stderr)
    else:
        print(f"❌ Create failed (status {status})", file=sys.stderr)
        sys.exit(1)
