import datetime
import os
import pathlib
import re
from typing import Any

import feedparser
import requests

ROOT = pathlib.Path(__file__).parent.resolve()
USERNAME = os.environ.get("GITHUB_USERNAME", "chensishen")
TOKEN = os.environ.get("GH_TOKEN", "")
BLOG_RSS_URL = os.environ.get("BLOG_RSS_URL", "").strip()
TITLE_MAX_LEN = 42
MAX_ITEMS = 6
GITHUB_API = "https://api.github.com"

EMOJI_RE = re.compile(
    "["
    "\U0001F1E0-\U0001F1FF"
    "\U0001F300-\U0001F5FF"
    "\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\u2600-\u26FF"
    "\u2700-\u27BF"
    "\uFE0F"
    "\u200D"
    "]+",
    flags=re.UNICODE,
)


def make_session(token: str) -> requests.Session:
    """Create a GitHub API HTTP session."""
    session = requests.Session()
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": f"{USERNAME}-profile-builder",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    session.headers.update(headers)
    return session


def replace_chunk(content: str, marker: str, chunk: str, inline: bool = False) -> str:
    """Replace content between HTML comment markers."""
    pattern = re.compile(
        rf"<!-- {re.escape(marker)} starts -->.*?<!-- {re.escape(marker)} ends -->",
        re.DOTALL,
    )
    body = chunk if inline else f"\n{chunk}\n"
    replacement = f"<!-- {marker} starts -->{body}<!-- {marker} ends -->"
    return pattern.sub(lambda _: replacement, content)


def _display_width(text: str) -> int:
    """Estimate terminal/UI display width (CJK wide chars count as 2)."""
    return sum(2 if ord(ch) > 0x2E7F else 1 for ch in text)


def truncate_text(text: str, max_len: int = TITLE_MAX_LEN) -> str:
    """Normalize whitespace and truncate long titles cleanly by display width."""
    normalized = re.sub(r"\s+", " ", (text or "")).strip()
    if _display_width(normalized) <= max_len:
        return normalized
    if max_len <= 3:
        return normalized[:max_len]
    budget = max_len - 3
    chars: list[str] = []
    used = 0
    for ch in normalized:
        w = 2 if ord(ch) > 0x2E7F else 1
        if used + w > budget:
            break
        chars.append(ch)
        used += w
    cut = "".join(chars)
    if " " in cut and len(cut) < len(normalized) and cut[-1].isascii() and normalized[len(cut)].isascii():
        spaced = cut.rsplit(" ", 1)[0]
        if _display_width(spaced) >= budget // 2:
            cut = spaced
    return f"{cut.rstrip(' ,.-:')}..."


def strip_emoji(text: str) -> str:
    """Remove emoji characters and collapse whitespace."""
    cleaned = EMOJI_RE.sub("", text or "")
    return re.sub(r"\s+", " ", cleaned).strip()


def normalize_release_title(repo_name: str, release: dict[str, Any]) -> str:
    """Build a concise release label without duplicating the repository name."""
    raw_title = (release.get("name") or "").strip()
    if raw_title.lower().startswith(repo_name.lower()):
        raw_title = raw_title[len(repo_name) :].strip(" -:")
    title = strip_emoji(raw_title)
    if not title:
        title = strip_emoji(release.get("tag_name") or "")
    return truncate_text(title or "Release", 28)


def fetch_public_repos(session: requests.Session, username: str) -> list[dict[str, Any]]:
    """Fetch public non-fork repositories owned by the user, sorted by last push."""
    repos: list[dict[str, Any]] = []
    page = 1
    while True:
        resp = session.get(
            f"{GITHUB_API}/users/{username}/repos",
            params={"type": "owner", "sort": "pushed", "per_page": 100, "page": page},
            timeout=15,
        )
        resp.raise_for_status()
        batch = resp.json()
        if not batch:
            break
        repos.extend(r for r in batch if not r.get("fork") and not r.get("private"))
        if len(batch) < 100:
            break
        page += 1
    return repos


def fetch_releases(
    session: requests.Session, username: str, repos: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """Collect the latest stable release for each repository."""
    releases: list[dict[str, str]] = []
    for repo in repos[:20]:
        name = repo["name"]
        resp = session.get(
            f"{GITHUB_API}/repos/{username}/{name}/releases",
            params={"per_page": 5},
            timeout=15,
        )
        if resp.status_code != 200:
            continue
        for rel in resp.json():
            if rel.get("draft"):
                continue
            tag = (rel.get("tag_name") or "").lower()
            if tag == "nightly":
                continue
            published_at = (rel.get("published_at") or rel.get("created_at") or "")[:10]
            if not published_at:
                continue
            releases.append(
                {
                    "repo": name,
                    "release": normalize_release_title(name, rel),
                    "published_at": published_at,
                    "url": rel.get("html_url") or repo["html_url"],
                }
            )
            break
    releases.sort(key=lambda item: item["published_at"], reverse=True)
    return releases


def fetch_recent_updates(
    session: requests.Session, username: str, repos: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """Fetch recent activity across recently pushed original public repositories."""
    updates: list[dict[str, str]] = []
    for repo in repos:
        name = repo["name"]
        if name.lower() == username.lower():
            continue
        resp = session.get(
            f"{GITHUB_API}/repos/{username}/{name}/commits",
            params={"per_page": 5},
            timeout=15,
        )
        if resp.status_code != 200:
            continue
        commits = resp.json()
        if not commits:
            continue

        chosen_msg = ""
        for c in commits:
            msg = ((c.get("commit") or {}).get("message") or "").splitlines()[0].strip()
            if msg and not msg.startswith(("Merge branch ", "Merge pull request ")):
                chosen_msg = msg
                break
        if not chosen_msg:
            chosen_msg = ((commits[0].get("commit") or {}).get("message") or "").splitlines()[0].strip()

        desc = (repo.get("description") or "").strip()
        summary_source = desc.split("·")[0].strip() if desc else chosen_msg
        if not summary_source:
            summary_source = repo.get("language") or "Updated"

        date_str = (repo.get("pushed_at") or "")[:10]
        if not date_str:
            date_str = (((commits[0].get("commit") or {}).get("author") or {}).get("date") or "")[:10]
        if not date_str:
            continue
        updates.append(
            {
                "repo": name,
                "summary": truncate_text(summary_source, 24),
                "url": repo["html_url"],
                "date": date_str,
            }
        )
        if len(updates) >= MAX_ITEMS:
            break
    updates.sort(key=lambda item: item["date"], reverse=True)
    return updates


def fetch_blog_entries(rss_url: str) -> list[dict[str, str]]:
    """Fetch recent blog entries from an optional RSS/Atom feed."""
    if not rss_url:
        return []
    feed = feedparser.parse(rss_url)
    results: list[dict[str, str]] = []
    for entry in feed.get("entries", []):
        title = truncate_text(entry.get("title", ""), TITLE_MAX_LEN)
        url = (entry.get("link") or "").split("#")[0]
        published = ""
        for key in ("published_parsed", "updated_parsed", "created_parsed"):
            parsed = entry.get(key)
            if parsed:
                published = datetime.datetime(*parsed[:6]).strftime("%Y-%m-%d")
                break
        if title and url and published:
            results.append({"title": title, "url": url, "published": published})
        if len(results) >= MAX_ITEMS:
            break
    return results


def format_stats(repos: list[dict[str, Any]], user_data: dict[str, Any]) -> str:
    """Format concise repository and language stats."""
    public_repos = user_data.get("public_repos", len(repos))
    original_repos = sum(1 for r in repos if r["name"].lower() != USERNAME.lower())
    return f"{public_repos} public repos · {original_repos} original projects"


def build() -> None:
    """Update README.md dynamic sections from live GitHub data."""
    readme_path = ROOT / "README.md"
    content = readme_path.read_text(encoding="utf-8")

    session = make_session(TOKEN)
    user_resp = session.get(f"{GITHUB_API}/users/{USERNAME}", timeout=15)
    user_resp.raise_for_status()
    user_data = user_resp.json()

    repos = fetch_public_repos(session, USERNAME)
    releases = fetch_releases(session, USERNAME, repos)
    if releases:
        releases_md = "<br>".join(
            f"• [{r['repo']} {r['release']}]({r['url']}) - {r['published_at']}"
            for r in releases[:MAX_ITEMS]
        )
        content = replace_chunk(content, "recent_releases", releases_md)

    blog_entries = fetch_blog_entries(BLOG_RSS_URL)
    if blog_entries:
        updates_md = "<br>".join(
            f"• [{e['title']}]({e['url']}) - {e['published']}" for e in blog_entries
        )
        content = replace_chunk(content, "recent_updates", updates_md)
    else:
        updates = fetch_recent_updates(session, USERNAME, repos)
        if updates:
            updates_md = "<br>".join(
                f"• [{u['repo']}]({u['url']}) · {u['summary']} - {u['date']}"
                for u in updates[:MAX_ITEMS]
            )
            content = replace_chunk(content, "recent_updates", updates_md)

    stats_text = format_stats(repos, user_data)
    content = replace_chunk(content, "github_stats", stats_text, inline=True)
    readme_path.write_text(content, encoding="utf-8")


if __name__ == "__main__":
    build()
