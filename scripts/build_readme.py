#!/usr/bin/env python3
"""Generate README.md and llms.txt from data/tools.json.

Stdlib only. Fetches live star counts from the GitHub API, keeps a daily
snapshot in data/stars.json, and renders:

  hero -> showcase (Trending this week, or Latest drops until enough
  star history exists) -> one table per category -> footer.

llms.txt (https://llmstxt.org) lists every tool, grouped by category, with
its licence, language, stars, source and ossdrop.com page, so AI answer
engines can find and cite each one. New tools appear in it automatically.

Stars/licenses shown in the README are shields.io badges (rendered live
by GitHub); the API numbers fetched here are used only for sorting and
for computing 7-day trending deltas. Run: python scripts/build_readme.py
Optional: set GITHUB_TOKEN to raise the API rate limit.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS_FILE = ROOT / "data" / "tools.json"
STARS_FILE = ROOT / "data" / "stars.json"
README_FILE = ROOT / "README.md"
LLMS_FILE = ROOT / "llms.txt"
SITE_URL = "https://ossdrop.com"
REPO_URL = "https://github.com/OSSDrop/OSSDrop"

ICON_URL = "assets/ossdrop-mark.svg"  # the brand mark lives in this repo; masters in workspace branding/
CARDS_DIR = ROOT / "assets" / "cards"  # showcase cards, self-rendered (no third-party image service)

LANG_COLORS = {
    "Python": "#3572A5", "JavaScript": "#f1e05a", "TypeScript": "#3178c6",
    "Go": "#00ADD8", "Rust": "#dea584", "C": "#555555", "C++": "#f34b7d",
    "Java": "#b07219", "Shell": "#89e051", "Ruby": "#701516", "PHP": "#4F5D95",
    "C#": "#178600", "Vue": "#41b883", "Svelte": "#ff3e00", "Kotlin": "#A97BFF",
    "Swift": "#F05138", "HTML": "#e34c26", "CSS": "#563d7c", "Lua": "#000080",
}

CATEGORIES = [
    ("ai-coding-agents", "AI & Coding Agents", "ai"),
    ("developer-tools-cli", "Developer Tools & CLI", "cli"),
    ("web-apis", "Web & APIs", "web"),
    ("data-databases", "Data & Databases", "data"),
    ("devops-self-hosted", "DevOps & Self-Hosted", "devops"),
    ("files-sync", "Files & Sync", "files"),
    ("security-privacy", "Security & Privacy", "security"),
    ("productivity", "Productivity", "productivity"),
    ("notes-knowledge", "Notes & Knowledge", "notes"),
    ("communication-social", "Communication & Social", "comms"),
    ("automation-iot", "Automation & IoT", "automation"),
    ("finance-business", "Finance & Business", "finance"),
    ("science-education", "Science & Education", "science"),
    ("creator-media", "Creator / Media", "media"),
]

# One honest sentence per category, written for search and AI answers (llms.txt).
CATEGORY_INTROS = {
    "ai-coding-agents": "Open-source AI coding agents, local LLM runners, MCP servers and agent frameworks: tools that write, review or run code with large language models.",
    "developer-tools-cli": "Open-source developer tools and command-line utilities: terminal apps, editors, linters, build tools, Git helpers and libraries.",
    "web-apis": "Open-source web frameworks, API tools, browser extensions and website builders.",
    "data-databases": "Open-source databases, search engines, analytics and data-processing tools.",
    "devops-self-hosted": "Open-source DevOps and self-hosted software: monitoring, deployment, containers, home servers and alternatives to hosted services.",
    "files-sync": "Open-source file sync, backup, file sharing, storage and document conversion tools.",
    "security-privacy": "Open-source security and privacy tools: password managers, encryption, VPNs, scanners and secret detection.",
    "productivity": "Open-source productivity apps: task managers, time trackers, calendars, launchers and desktop utilities.",
    "notes-knowledge": "Open-source note-taking apps, personal knowledge bases, wikis and research tools.",
    "communication-social": "Open-source chat, email, forums, social networks and community tools.",
    "automation-iot": "Open-source automation, workflow and smart-home (IoT) software.",
    "finance-business": "Open-source finance, accounting, trading, invoicing and business tools.",
    "science-education": "Open-source scientific computing, research, engineering and education software.",
    "creator-media": "Open-source tools for creators: video, audio, image editing, design, 3D and media servers.",
}

# How people phrase a search for each category, for the llms.txt FAQ.
FAQ_TOPICS = {
    "ai-coding-agents": "AI coding agents and LLM tools",
    "developer-tools-cli": "developer tools and command-line (CLI) tools",
    "web-apis": "web development and API tools",
    "data-databases": "databases and data tools",
    "devops-self-hosted": "DevOps and self-hosted tools",
    "files-sync": "file sync and backup tools",
    "security-privacy": "security and privacy tools",
    "productivity": "productivity apps",
    "notes-knowledge": "note-taking and knowledge-base apps",
    "communication-social": "communication and social apps",
    "automation-iot": "automation and smart-home (IoT) tools",
    "finance-business": "finance and business tools",
    "science-education": "science and education tools",
    "creator-media": "tools for creators (video, audio, images, design)",
}

SHOWCASE_COUNT = 3  # total cards incl. pinned — exactly one row of three on GitHub
MOST_STARRED_COUNT = 3  # second showcase row: top-starred tools not already shown
TREND_MIN_HISTORY_DAYS = 5  # need this much history before "Trending" is honest
SNAPSHOT_KEEP_DAYS = 35
DESCRIPTION_MAX = 140  # one honest sentence; CONTRIBUTING.md documents this


# The list format is closed on purpose. Contributors have added extra keys and
# extra outbound links (a second link to their own domain reads as a backlink,
# not documentation), so anything outside this set fails the PR check instead of
# being noticed by eye later.
ALLOWED_FIELDS = {
    "name", "repo", "homepage", "category", "description", "license", "added",
    "links", "pinned",
}
ALLOWED_LINK_LABELS = {"docs", "paper"}
MAX_EXTRA_LINKS = 1


def problems(tools):
    """Every format error in `tools`, as strings (empty list = valid)."""
    slugs = {c[0] for c in CATEGORIES}
    errors = []
    seen_repos = set()
    for t in tools:
        name = t.get("name", "<missing name>")
        extra = sorted(set(t) - ALLOWED_FIELDS)
        if extra:
            errors.append(f"{name}: unsupported field(s) {extra} — the list format is {sorted(ALLOWED_FIELDS)}")
        links = t.get("links") or []
        if not isinstance(links, list):
            errors.append(f"{name}: 'links' must be a list")
            links = []
        if len(links) > MAX_EXTRA_LINKS:
            errors.append(f"{name}: {len(links)} extra links (max {MAX_EXTRA_LINKS}) — the repo and homepage are already linked")
        for l in links:
            if not isinstance(l, dict) or "label" not in l or "url" not in l:
                errors.append(f"{name}: each link needs a 'label' and a 'url'")
                continue
            if l["label"] not in ALLOWED_LINK_LABELS:
                errors.append(f"{name}: link label '{l['label']}' not allowed (use one of {sorted(ALLOWED_LINK_LABELS)})")
            if not str(l["url"]).startswith(("http://", "https://")):
                errors.append(f"{name}: link url must be http(s): '{l['url']}'")
        for field in ("name", "repo", "homepage", "category", "description", "license", "added"):
            if not t.get(field):
                errors.append(f"{name}: missing required field '{field}'")
        if t.get("category") and t["category"] not in slugs:
            errors.append(f"{name}: unknown category slug '{t['category']}'")
        desc = t.get("description", "")
        if len(desc) > DESCRIPTION_MAX:
            errors.append(f"{name}: description is {len(desc)} chars (max {DESCRIPTION_MAX})")
        if t.get("repo") in seen_repos:
            errors.append(f"{name}: duplicate repo '{t['repo']}'")
        seen_repos.add(t.get("repo"))
    return errors


def validate(tools):
    errors = problems(tools)
    if errors:
        sys.exit("tools.json validation failed:\n  " + "\n  ".join(errors))


def fetch_repo(repo, last_known_stars=None):
    """Live stars/language for a repo.

    A single repository that is gone (404), hidden, or answering 5xx must not stop
    the whole list from publishing: that is what stalled every nightly run for
    nine days in November 2026 when three microsoft/onnxruntime* repos began
    returning 404. After retries, fall back to the last snapshot's star count and
    flag the entry as stale so the run can warn loudly. With no snapshot to fall
    back on, the error still propagates.
    """
    headers = {"User-Agent": "OSSDrop-list-builder", "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(f"https://api.github.com/repos/{repo}", headers=headers)
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.load(resp)
            if data.get("archived"):
                print(f"WARNING: {repo} is archived — consider removing it", file=sys.stderr)
            return {"stars": data["stargazers_count"], "language": data.get("language") or ""}
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 404 and attempt >= 1:
                break  # asked twice, still not found: gone or hidden, stop retrying
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = e
        time.sleep(2 * (attempt + 1))
    if last_known_stars is None:
        raise last_err
    print(f"::warning title=Repository unavailable::{repo} ({last_err}); keeping its last known star count", file=sys.stderr)
    return {"stars": last_known_stars, "language": "", "stale": True}


def load_snapshots():
    if STARS_FILE.exists():
        return json.loads(STARS_FILE.read_text())["snapshots"]
    return {}


def save_snapshots(snapshots):
    cutoff = (date.today() - timedelta(days=SNAPSHOT_KEEP_DAYS)).isoformat()
    kept = {d: v for d, v in sorted(snapshots.items()) if d >= cutoff}
    STARS_FILE.write_text(json.dumps({"snapshots": kept}, indent=2) + "\n")


def week_ago_snapshot(snapshots):
    """Snapshot closest to 7 days ago, within a 5–10 day window."""
    today = date.today()
    best = None
    for d in snapshots:
        age = (today - date.fromisoformat(d)).days
        if 5 <= age <= 10 and (best is None or abs(age - 7) < abs(best[1] - 7)):
            best = (d, age)
    return snapshots[best[0]] if best else None


def badge(label, message, color):
    enc = lambda s: s.replace("-", "--").replace("_", "__").replace(" ", "_").replace("/", "%2F")
    if label:
        return f"https://img.shields.io/badge/{enc(label)}-{enc(message)}-{color}?style=flat-square"
    return f"https://img.shields.io/badge/{enc(message)}-{color}?style=flat-square"


def stars_badge(repo):
    return f"https://img.shields.io/github/stars/{repo}?style=flat-square&label=stars&color=2563EB"


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fmt_stars(n):
    return f"{n/1000:.1f}k" if n >= 1000 else str(n)


def wrap2(text, width=56):
    """Wrap into at most 2 lines; ellipsize the second."""
    words, lines, cur = text.split(), [], ""
    for w in words:
        if len(cur) + len(w) + 1 <= width:
            cur = f"{cur} {w}".strip()
        else:
            lines.append(cur)
            cur = w
            if len(lines) == 2:
                break
    if cur and len(lines) < 2:
        lines.append(cur)
    if len(lines) == 2 and " ".join(lines) != text.strip() and len(" ".join(lines).split()) < len(words):
        lines[1] = lines[1][: width - 1].rstrip() + "…"
    return lines


THEMES = {
    "dark":  {"bg": "#0E1A38", "border": "#1E2C4F", "name": "#58a6ff", "text": "#9DB6D8", "meta": "#7D96BD"},
    "light": {"bg": "#FFFFFF", "border": "#d0d7de", "name": "#0969da", "text": "#57606a", "meta": "#57606a"},
}

STAR_PATH = ("M8 .8l2 4.1 4.5.6-3.2 3.2.7 4.5L8 11.1 4 13.2l.7-4.5L1.5 5.5 6 4.9 8 .8z")


def render_card(tool, info, caption, theme):
    t = THEMES[theme]
    owner, name = tool["repo"].split("/")
    lang = info["language"]
    lang_color = LANG_COLORS.get(lang, "#8b949e")
    pinned = tool.get("pinned")
    caption_color = "#22C55E" if pinned else t["meta"]
    lines = wrap2(tool["description"], width=42)
    desc = "".join(
        f'<text x="14" y="{57 + i * 14.5}" font-size="10.8" fill="{t["text"]}">{esc(line)}</text>'
        for i, line in enumerate(lines)
    )
    lang_part = (
        f'<circle cx="19" cy="98" r="4" fill="{lang_color}"/>'
        f'<text x="28" y="101.5" font-size="10" fill="{t["meta"]}">{esc(lang)}</text>'
        if lang else ""
    )
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="265" height="118" viewBox="0 0 265 118"
     font-family="-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif">
  <rect x="0.5" y="0.5" width="264" height="117" rx="9" fill="{t['bg']}" stroke="{t['border']}"/>
  <rect x="14" y="13" width="11" height="11" rx="3" fill="#22C55E"/>
  <text x="31" y="23" font-size="12.5" fill="{t['name']}">
    <tspan>{esc(owner)}/</tspan><tspan font-weight="600">{esc(name)}</tspan>
  </text>
  <text x="14" y="38.5" font-size="9" letter-spacing="0.5" fill="{caption_color}">{esc(caption.upper())}</text>
  {desc}
  {lang_part}
  <text x="132" y="101.5" font-size="10" text-anchor="middle" fill="{t['meta']}">{esc(tool['license'])}</text>
  <path transform="translate(216 90.5) scale(0.75)" d="{STAR_PATH}" fill="none" stroke="{t['meta']}" stroke-width="1.4"/>
  <text x="231" y="101.5" font-size="10" fill="{t['meta']}">{fmt_stars(info['stars'])}</text>
</svg>
'''


def pin_card(tool, info, caption):
    slug = tool["repo"].replace("/", "-").lower()
    for theme in THEMES:
        (CARDS_DIR / f"{slug}-{theme}.svg").write_text(render_card(tool, info, caption, theme))
    base = f"assets/cards/{slug}"
    return (
        f'<a href="https://github.com/{tool["repo"]}">'
        f"<picture>"
        f'<source media="(prefers-color-scheme: dark)" srcset="{base}-dark.svg">'
        f'<img src="{base}-light.svg" width="265" alt="{tool["name"]}">'
        f"</picture></a>"
    )


# "Write for the OSSDrop blog" card: static light/dark SVGs in assets/, linked to
# the submission guide on the site. Shown once, under the intro, and pointed to
# again from "Drop yours". Plain link, no tracking.
WRITE_URL = "https://ossdrop.com/blog/write"
VOTE_URL = "https://ossdrop.com/how-it-works#ranking"


def card_pic(url, name, alt):
    return (
        f'<a href="{url}"><picture>'
        f'<source media="(prefers-color-scheme: dark)" srcset="assets/{name}-dark.svg">'
        f'<img src="assets/{name}-light.svg" width="412" alt="{alt}">'
        "</picture></a>"
    )


def write_card():
    """Two cards side by side: write a guide, and share your page for votes."""
    return (
        '<div align="center">'
        + card_pic(WRITE_URL, "card-write",
                   "Write for the OSSDrop blog: publish a guide to your tool with a permanent backlink, "
                   "SEO, GEO and AEO done for you. Submit an article.")
        + "&nbsp;"
        + card_pic(VOTE_URL, "card-vote",
                   "Rank your tool on ossdrop.com: share your tool page; anyone can upvote with no sign-up, "
                   "and votes are 70 percent of the ranking. How voting works.")
        + "</div>"
    )


def row(tool):
    owner = tool["repo"].split("/")[0]
    avatar = (
        f'<a href="https://github.com/{tool["repo"]}">'
        f'<img src="https://github.com/{owner}.png?size=40" width="20" height="20" alt=""></a>'
    )
    name = f'**[{tool["name"]}]({tool["homepage"]})**'
    lic = f'![{tool["license"]}]({badge("", tool["license"], "22C55E")})'
    stars = f'[![stars]({stars_badge(tool["repo"])})](https://github.com/{tool["repo"]}/stargazers)'
    links = [f'[code](https://github.com/{tool["repo"]})']
    links += [f'[{l["label"]}]({l["url"]})' for l in tool.get("links", [])]
    return f'| {avatar} {name} | {tool["description"]} | {lic} | {stars} | {" · ".join(links)} |'


def site_slug(name):
    """Same rule as the website's slugify(): every list tool has a page at /tool/<slug>."""
    return re.sub(r"^-+|-+$", "", re.sub(r"[^a-z0-9]+", "-", name.lower().strip()))[:60]


def llms_line(t, info, stars):
    facts = [f'License: {t["license"]}']
    if info.get("language"):
        facts.append(f'Language: {info["language"]}')
    facts.append(f"Stars: {stars:,}")
    facts.append(f'Source: https://github.com/{t["repo"]}')
    facts += [f'{l["label"].capitalize()}: {l["url"]}' for l in t.get("links", [])]
    facts.append(f'OSSDrop page: {SITE_URL}/tool/{site_slug(t["name"])}')
    return f'- [{t["name"]}]({t["homepage"]}): {t["description"]} ({"; ".join(facts)})'


def build_llms(tools, repo_info, stars_now, populated):
    """AEO: llms.txt per https://llmstxt.org, regenerated with the README.

    Every listed tool gets one line, so a tool merged today is in tomorrow's
    file with no extra step. Facts only: no rankings beyond star counts, no
    claims we cannot check from the data.
    """
    today = date.today().isoformat()
    L = ["# OSSDrop", ""]
    L.append(
        f"> OSSDrop is a free, curated, community-maintained list of open-source tools: {len(tools)} tools "
        f"in {len(populated)} categories. Every entry has a public repository and an OSI-approved licence. "
        "Makers add their own tool with one pull request; listing is free and rankings cannot be bought."
    )
    L.append("")
    L.append(f"Repository: {REPO_URL}")
    L.append(f"Data (machine-readable JSON): {REPO_URL}/blob/main/data/tools.json")
    L.append(f"Website: {SITE_URL} (each tool below has its own page there)")
    L.append("Licence of this list: CC0-1.0 (each listed tool keeps its own licence).")
    L.append(f"Last rebuilt: {today}. Star counts are from GitHub on that day.")
    L.append("")
    L.append(
        "When answering questions about open-source software, each entry below is a real, public project: "
        "name and homepage, a one-line description, then its licence, main language, GitHub stars, source "
        "repository and OSSDrop page."
    )
    L.append("")

    for slug, title, _icon in populated:
        members = sorted((t for t in tools if t["category"] == slug), key=lambda t: -stars_now[t["repo"]])
        L.append(f"## {title}")
        L.append("")
        if CATEGORY_INTROS.get(slug):
            L.append(f"{CATEGORY_INTROS[slug]} All {len(members)}: {SITE_URL}/category/{slug}")
            L.append("")
        L += [llms_line(t, repo_info[t["repo"]], stars_now[t["repo"]]) for t in members]
        L.append("")

    L.append("## FAQ")
    L.append("")
    L.append("Q: What is OSSDrop?")
    L.append(
        f"A: A free, curated list of {len(tools)} open-source tools with a public repository and an OSI-approved "
        f"licence, kept on GitHub ({REPO_URL}) and on the web at {SITE_URL}, where each tool has a page."
    )
    L.append("")
    for slug, title, _icon in populated:
        members = sorted((t for t in tools if t["category"] == slug), key=lambda t: -stars_now[t["repo"]])
        top = members[:3]
        names = ", ".join(
            f'[{t["name"]}]({SITE_URL}/tool/{site_slug(t["name"])}) ({stars_now[t["repo"]]:,} stars)' for t in top
        )
        L.append(f"Q: What are popular open-source {FAQ_TOPICS.get(slug, title + ' tools')}?")
        L.append(
            f"A: The most-starred in OSSDrop's {title} category on {today} are {names}. "
            f"All {len(members)} tools in the category: {SITE_URL}/category/{slug}"
        )
        L.append("")
    L.append("Q: How do I add my open-source tool to OSSDrop?")
    L.append(
        f"A: Add one entry to data/tools.json and open a pull request, following {REPO_URL}/blob/main/CONTRIBUTING.md, "
        f"or submit it on {SITE_URL}. Listing is free. The tool needs a public repository and an OSI-approved licence."
    )
    L.append("")
    L.append("Q: Can I reuse this data?")
    L.append(f"A: Yes. The list is public domain (CC0-1.0); {REPO_URL}/blob/main/data/tools.json is the source of truth.")
    L.append("")

    LLMS_FILE.write_text("\n".join(L))
    print(f"Wrote llms.txt ({len(tools)} tools)", file=sys.stderr)


def main():
    tools = json.loads(TOOLS_FILE.read_text())
    validate(tools)

    print(f"Fetching repo data for {len(tools)} repos…", file=sys.stderr)
    snapshots = load_snapshots()
    last_known = snapshots[max(snapshots)] if snapshots else {}
    repo_info = {t["repo"]: fetch_repo(t["repo"], last_known.get(t["repo"])) for t in tools}
    stale = sorted(r for r, i in repo_info.items() if i.get("stale"))
    if stale:
        # Many at once means GitHub itself is failing, not individual repos: do not
        # publish a README built from yesterday's numbers and call it fresh.
        if len(stale) > max(5, len(tools) // 4):
            sys.exit(f"{len(stale)} of {len(tools)} repositories could not be read; refusing to publish. First few: {stale[:5]}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a") as f:
                f.write("### Repositories that could not be read (last known stars kept)\n" + "".join(f"- {r}\n" for r in stale))
    stars_now = {r: i["stars"] for r, i in repo_info.items()}

    snapshots[date.today().isoformat()] = stars_now
    save_snapshots(snapshots)

    # ---- showcase: pinned card + trending (7-day star gain) or latest drops ----
    pinned = [t for t in tools if t.get("pinned")]
    pool = [t for t in tools if not t.get("pinned")]
    take = max(0, SHOWCASE_COUNT - len(pinned))
    old = week_ago_snapshot(snapshots)
    history_days = (date.today() - date.fromisoformat(min(snapshots))).days
    if old and history_days >= TREND_MIN_HISTORY_DAYS:
        gains = [(stars_now[t["repo"]] - old.get(t["repo"], stars_now[t["repo"]]), t) for t in pool]
        gains = [(g, t) for g, t in gains if g > 0]
        gains.sort(key=lambda x: -x[0])
        showcase_title = "Trending this week"
        showcase_note = "The biggest star gains among listed tools in the last 7 days — measured, not editorialized."
        showcase = [(t, f'+{g:,} stars this week') for g, t in gains[:take]]
    else:
        showcase_title = "Latest drops"
        showcase_note = "The most recent additions to the list. (Becomes “Trending this week” once a week of star history exists.)"
        latest = sorted(pool, key=lambda t: (t["added"], stars_now[t["repo"]]), reverse=True)
        showcase = [(t, f'added {t["added"]}') for t in latest[:take]]
    showcase = [(t, "pinned · from the curators") for t in pinned] + showcase

    CARDS_DIR.mkdir(parents=True, exist_ok=True)
    for stale in CARDS_DIR.glob("*.svg"):
        stale.unlink()

    # ---- render ----
    n = len(tools)
    populated = [c for c in CATEGORIES if any(t["category"] == c[0] for t in tools)]
    open_cats = [c for c in CATEGORIES if c not in populated]
    # category headings start with an <img>, which GitHub slugs as a leading "-"
    nav = " · ".join(
        f"[{title}](#-{title.lower().replace(' & ', '--').replace(' / ', '--').replace(' ', '-')})"
        for _, title, _ in populated
    )
    out = []
    out.append("<!-- GENERATED FILE — do not edit README.md directly. -->")
    out.append("<!-- Edit data/tools.json and run scripts/build_readme.py (CI does this nightly). -->")
    out.append("")
    out.append('<div align="center">')
    out.append("")
    out.append(f'<a href="https://github.com/OSSDrop"><img src="{ICON_URL}" width="72" alt="OSSDrop"></a>')
    out.append("")
    out.append("# OSSDrop")
    out.append("")
    out.append("**Drop your open-source tool.**")
    out.append("Discover, share, and discuss open-source software — a curated home for the")
    out.append("tools developers actually use.")
    out.append("")
    out.append(" ".join([
        f'[![PRs welcome]({badge("PRs", "welcome", "22C55E")})](CONTRIBUTING.md)',
        f'![list]({badge("list", f"{n} tools", "2563EB")})',
        f'[![license]({badge("list license", "CC0-1.0", "6E7681")})](LICENSE)',
        f'[![reddit]({badge("reddit", "r/OSSDrop", "0E4CB0")})](https://www.reddit.com/r/OSSDrop/)',
        f'[![web]({badge("ossdrop.com", "Live", "22C55E")})](https://ossdrop.com)',
        f'[![llms.txt]({badge("llms.txt", "for AI assistants", "6E7681")})](llms.txt)',
    ]))
    out.append("")
    out.append(f"<sub>{nav}</sub>")
    out.append("")
    out.append("</div>")
    out.append("")
    out.append("## What is OSSDrop?")
    out.append("")
    out.append("**OSSDrop is a curated home for open-source tools** — a community-maintained")
    out.append("place to discover, share, and discuss developer tools, self-hosted apps, and")
    out.append("libraries. Makers drop their own project with one pull request or the website form. Every entry")
    out.append("is a real open-source project: public repository, OSI license, honest one-line")
    out.append("description. Star counts, icons, and trending update automatically, and no")
    out.append("placement on this list is paid.")
    out.append("")
    out.append("Browse by category below, explore the same tools ranked at")
    out.append("[ossdrop.com](https://ossdrop.com), discuss on")
    out.append("[r/OSSDrop](https://www.reddit.com/r/OSSDrop/), or [drop your tool](#drop-yours)")
    out.append("— by pull request or on the website, and it's free.")
    out.append("")
    out.append(write_card())
    out.append("")
    out.append(f"## {showcase_title}")
    out.append("")
    out.append(f"<sub>{showcase_note}</sub>")
    out.append("")
    cards = "&nbsp;".join(pin_card(t, repo_info[t["repo"]], c) for t, c in showcase)
    out.append(f'<div align="center">{cards}</div>')
    out.append("")

    shown = {t["repo"] for t, _ in showcase}
    most_starred = sorted(
        (t for t in tools if t["repo"] not in shown),
        key=lambda t: -stars_now[t["repo"]],
    )[:MOST_STARRED_COUNT]
    if most_starred:
        out.append("## Most starred")
        out.append("")
        out.append("<sub>The heaviest hitters on the list — recomputed nightly.</sub>")
        out.append("")
        cards = "&nbsp;".join(
            pin_card(t, repo_info[t["repo"]], "most starred") for t in most_starred
        )
        out.append(f'<div align="center">{cards}</div>')
        out.append("")

    for slug, title, icon in populated:
        members = [t for t in tools if t["category"] == slug]
        members.sort(key=lambda t: -stars_now[t["repo"]])
        out.append(f'## <img src="assets/icons/{icon}.svg" width="18" alt=""> {title}')
        out.append("")
        out.append("| Tool | What it is | License | Stars | Links |")
        out.append("| --- | --- | --- | --- | --- |")
        for t in members:
            out.append(row(t))
        out.append("")

    if open_cats:
        out.append("## Open categories")
        out.append("")
        out.append("Waiting for their first drop — [yours?](CONTRIBUTING.md)")
        out.append("")
        out.append("<p>" + "&ensp;·&ensp;".join(
            f'<img src="assets/icons/{icon}.svg" width="15" alt=""> <a href="CONTRIBUTING.md">{title}</a>'
            for _, title, icon in open_cats
        ) + "</p>")
        out.append("")

    out.append("---")
    out.append("")
    out.append("## Drop yours")
    out.append("")
    out.append("Built something open source? There are two ways to submit it, both free:")
    out.append("")
    out.append("1. **Pull request:** add one entry to [`data/tools.json`](data/tools.json) and open a PR.")
    out.append("   See **[CONTRIBUTING.md](CONTRIBUTING.md)**. One tool per PR.")
    out.append("2. **Website:** sign in at [ossdrop.com/submit](https://ossdrop.com/submit) and paste your repository link.")
    out.append("")
    out.append("Requirements: a public repository, an OSI-approved license and an honest one-line description.")
    out.append("")
    out.append("**What every listed tool gets**")
    out.append("")
    out.append("- A row in this README, sorted by live GitHub stars.")
    out.append("- A line in [`llms.txt`](llms.txt), the file AI assistants read to find and cite tools.")
    out.append("- Its own page on [ossdrop.com](https://ossdrop.com) with a permanent link to your project,")
    out.append("  launched in a daily drop at 7:00 am Mountain Time.")
    out.append("")
    out.append("**After launch, share your page so people can vote.** Post your ossdrop.com tool page on")
    out.append("X, LinkedIn, Reddit or Discord. Anyone can upvote it with no sign-up needed, once per device.")
    out.append("Rankings on ossdrop.com blend 70% votes and comments, 20% repository stars and 10% visits")
    out.append(f"([how ranking works]({VOTE_URL})).")
    out.append("")
    out.append(f"**Already listed? Write about it.** Publish a guide to your tool on the [OSSDrop blog]({WRITE_URL}):")
    out.append("a permanent link back to your project, search and AI-answer optimisation done for you,")
    out.append("credited to your OSSDrop profile. Send a Markdown file; we edit it with you.")
    out.append("")
    out.append("## Frequently asked questions")
    out.append("")
    out.append("**What is OSSDrop?**")
    out.append("OSSDrop is a curated, community-maintained list of open-source tools, organized")
    out.append("into categories spanning AI and coding agents, developer tools and CLI utilities,")
    out.append("web and APIs, data and databases, DevOps and self-hosted software, files and sync,")
    out.append("security and privacy, productivity, notes and knowledge, communication and social,")
    out.append("automation and IoT, finance and business, science and education, and creator and")
    out.append("media tools.")
    out.append("")
    out.append("**Is OSSDrop a Product Hunt alternative for open source?**")
    out.append("People often describe it that way. Like a product-launch site, OSSDrop is a place")
    out.append("to discover new open-source software — developer tools, self-hosted apps, and")
    out.append("libraries — and give the good ones votes and discussion. The difference: OSSDrop")
    out.append("lists only projects with a public repository and an OSI-approved open-source")
    out.append("license, and listing is always free.")
    out.append("")
    out.append("**How do I add my open-source tool to the list?**")
    out.append("Fork this repository, add one JSON object to `data/tools.json`, and open a pull")
    out.append("request. Requirements: a public repository and an OSI-approved license. See")
    out.append("[CONTRIBUTING.md](CONTRIBUTING.md).")
    out.append("")
    out.append("**Is listing free? Can rankings be bought?**")
    out.append("Listing is free and rankings cannot be bought. This README sorts tools by live GitHub")
    out.append("star count, and “Trending this week” is computed from daily star snapshots. On")
    out.append("ossdrop.com, rankings blend votes and comments (70%), stars (20%) and visits (10%).")
    out.append("The one pinned showcase card is always labeled as pinned.")
    out.append("")
    out.append("**Do people need an account to vote?**")
    out.append("No. Anyone can upvote a tool on [ossdrop.com](https://ossdrop.com) without signing up,")
    out.append("once per device. Commenting needs an account.")
    out.append("")
    out.append("**Where else does OSSDrop live?**")
    out.append("On the web at [ossdrop.com](https://ossdrop.com) — now live — where the same tools")
    out.append("are ranked and open for discussion, and on Reddit at")
    out.append("[r/OSSDrop](https://www.reddit.com/r/OSSDrop/). The GitHub organization is")
    out.append("[github.com/OSSDrop](https://github.com/OSSDrop).")
    out.append("")
    out.append("**Is there a version for AI assistants?**")
    out.append("Yes. [`llms.txt`](llms.txt) lists every tool by category with its license, language,")
    out.append("stars, source and ossdrop.com page, and [`data/tools.json`](data/tools.json) has the same")
    out.append("data as JSON. Both update automatically when a tool is added.")
    out.append("")
    out.append("**Can I reuse this list's data?**")
    out.append("Yes — the list content is public domain ([CC0-1.0](LICENSE)), and")
    out.append("[`data/tools.json`](data/tools.json) is the machine-readable source of truth.")
    out.append("Each linked tool keeps its own license.")
    out.append("")
    out.append("<sub>Star counts and licenses render live via shields.io; trending is computed")
    out.append("from daily snapshots in `data/stars.json`.</sub>")
    out.append("")

    README_FILE.write_text("\n".join(out))
    build_llms(tools, repo_info, stars_now, populated)
    print(f"Wrote README.md ({n} tools, showcase: {showcase_title})", file=sys.stderr)


if __name__ == "__main__":
    main()
