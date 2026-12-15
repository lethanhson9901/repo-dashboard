#!/usr/bin/env python3
"""Fetch Reddit community news via Arctic Shift API — no credentials required."""

import json
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List

import requests

# ---------------------------------------------------------------------------
# Local imports (no PRAW dependency)
# ---------------------------------------------------------------------------
sys.path.insert(0, str(Path(__file__).resolve().parent))
from news_merge import merge_news_items
from subreddit_news import (
    filter_recent_posts,
    group_by_subreddit,
    sanitize_subreddit_name,
    trim_top_posts,
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
ARCTIC_SHIFT_BASE = "https://arctic-shift.photon-reddit.com"
HEADERS = {"User-Agent": "repo-dashboard/1.0 (github.com/lethanhson9901/repo-dashboard)"}
OUTPUT_DIR = Path("src/data/reddit")
DAYS_BACK = 7
MIN_SCORE = 3
REQUEST_DELAY = 0.5   # seconds between subreddit requests
MAX_RETRIES = 3

# Hardcoded from src/data/reddit/community_news/index.json (96 subreddits)
SUBREDDITS: List[str] = [
    "agile", "AI_Agents", "AIAssisted", "aipromptprogramming", "Anthropic",
    "AppBusiness", "ArtificialInteligence", "automation", "aws", "b2bmarketing",
    "Bard", "Blogging", "Business_Ideas", "ChatGPT", "ChatGPTCoding", "ChatGPTPro",
    "ChatGPTPromptGenius", "ClaudeAI", "ClaudeAIJailbreak", "ClaudeCode", "CLine",
    "comfyui", "cursor", "cybersecurity", "CyberSecurityAdvice", "dataengineering",
    "datascience", "DeepSeek", "devops", "digital_marketing", "Entrepreneur",
    "EntrepreneurRideAlong", "Entrepreneurship", "ExperiencedDevs", "fintech",
    "FluxAI", "GeminiAI", "GoogleGeminiAI", "GrowthHacking", "hacking",
    "Hacking_Tutorials", "hermesagent", "HowToHack", "huggingface", "IndieDev",
    "indiehackers", "kaggle", "kilocode", "LangChain", "learnmachinelearning",
    "LLMDevs", "LocalLLaMA", "LocalLLM", "machinelearningnews", "marketing",
    "Marketresearch", "masterhacker", "mcp", "MistralAI", "mlops", "n8n",
    "netsec", "notebooklm", "ollama", "openclaw", "opencodeCLI", "opensource",
    "OpenSourceAI", "perplexity_ai", "ProductHunters", "productivity",
    "ProductManagement", "programming", "projectmanagement", "PromptEngineering",
    "PromptSynergy", "Qwen_AI", "Rag", "rss", "SaaS", "selfhosted", "SideProject",
    "singularity", "softwarearchitecture", "sre", "StableDiffusion", "startup",
    "Startup_Ideas", "startups", "technology", "tryhackme", "unsloth", "vibecoding",
    "webdev", "webscraping", "ycombinator",
]

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler()],
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Arctic Shift fetch
# ---------------------------------------------------------------------------
def fetch_posts(subreddit: str, session: requests.Session) -> List[Dict]:
    """Fetch posts for a subreddit from the last DAYS_BACK days."""
    after = (datetime.now(timezone.utc) - timedelta(days=DAYS_BACK)).strftime("%Y-%m-%d")
    params = {"subreddit": subreddit, "after": after, "limit": 100, "sort": "desc"}

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.get(
                f"{ARCTIC_SHIFT_BASE}/api/posts/search",
                params=params,
                timeout=25,
            )
            if resp.status_code == 422:
                # Arctic Shift cold-cache: needs ~10s to warm the query plan
                logger.warning(f"r/{subreddit} 422 cold-cache, waiting 10s (attempt {attempt}/{MAX_RETRIES})")
                time.sleep(10)
                continue
            if resp.status_code == 429:
                reset = int(resp.headers.get("X-RateLimit-Reset", 60))
                logger.warning(f"Rate limited on r/{subreddit}, waiting {reset}s")
                time.sleep(reset)
                continue
            resp.raise_for_status()
            return resp.json().get("data", [])
        except requests.RequestException as exc:
            logger.warning(f"r/{subreddit} attempt {attempt}/{MAX_RETRIES}: {exc}")
            if attempt < MAX_RETRIES:
                time.sleep(5 * attempt)

    logger.error(f"r/{subreddit}: all retries exhausted, skipping")
    return []


def convert_post(raw: Dict, subreddit: str) -> Dict:
    """Convert Arctic Shift post schema → NewsContent TypedDict schema."""
    epoch = raw.get("created_utc", 0)
    created_str = datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    permalink = raw.get("permalink", "")
    if permalink and not permalink.startswith("http"):
        permalink = f"https://reddit.com{permalink}"
    return {
        "id": raw["id"],
        "title": raw.get("title", ""),
        "subreddit": raw.get("subreddit") or subreddit,
        "url": raw.get("url") or permalink,
        "author": str(raw["author"]) if raw.get("author") else "[deleted]",
        "created_utc": created_str,
        "score": int(raw.get("score") or 0),
        "num_comments": int(raw.get("num_comments") or 0),
        "upvote_ratio": float(raw.get("upvote_ratio") or 0.0),
        "text": raw.get("selftext", "") if raw.get("is_self") else "[External Link]",
        "is_original_content": bool(raw.get("is_original_content", False)),
        "link_flair_text": raw.get("link_flair_text"),
        "permalink": permalink,
        "domain": raw.get("domain", ""),
        "is_self": bool(raw.get("is_self", False)),
        # Comments intentionally empty: news_merge preserves cached comments for
        # existing posts; new posts start with no comments (acceptable trade-off).
        "comments": [],
    }


# ---------------------------------------------------------------------------
# Save — mirrors collector.save_community_news_by_subreddit without PRAW
# ---------------------------------------------------------------------------
def save_by_subreddit(news_items: List[Dict], output_dir: Path) -> None:
    community_dir = output_dir / "community_news"
    community_dir.mkdir(parents=True, exist_ok=True)

    grouped = group_by_subreddit(news_items)

    for subreddit, items in grouped.items():
        file_name = f"{sanitize_subreddit_name(subreddit)}.json"
        output_file = community_dir / file_name

        existing: List[Dict] = []
        if output_file.exists():
            try:
                existing = json.loads(output_file.read_text(encoding="utf-8")).get("items", [])
            except Exception:
                pass

        merged = merge_news_items(existing, items)
        recent = filter_recent_posts(merged, days=DAYS_BACK)
        trimmed = trim_top_posts(recent, limit=20)
        total_comments = sum(len(item.get("comments", [])) for item in trimmed)

        data = {
            "metadata": {
                "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "time_filter": "week",
                "subreddit": subreddit,
                "total_items": len(trimmed),
                "total_comments": total_comments,
            },
            "items": trimmed,
        }
        output_file.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        logger.info(f"  Saved r/{subreddit}: {len(trimmed)} posts")

    # Rebuild full index from all existing per-subreddit files
    all_entries: List[Dict] = []
    for json_file in community_dir.glob("*.json"):
        if json_file.name == "index.json":
            continue
        try:
            meta = json.loads(json_file.read_text(encoding="utf-8")).get("metadata", {})
            all_entries.append({
                "subreddit": meta.get("subreddit", json_file.stem),
                "file": json_file.name,
                "total_items": meta.get("total_items", 0),
                "last_updated": meta.get("last_updated", ""),
            })
        except Exception:
            pass

    index = {
        "metadata": {
            "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "time_filter": "week",
            "total_subreddits": len(all_entries),
        },
        "items": sorted(all_entries, key=lambda e: e["subreddit"].lower()),
    }
    (community_dir / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    logger.info(f"Updated index.json with {len(all_entries)} subreddits")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main() -> None:
    start = time.time()
    logger.info("=" * 70)
    logger.info("🚀 Fetching Reddit community news via Arctic Shift API")
    logger.info(f"   Subreddits: {len(SUBREDDITS)}  |  Days: {DAYS_BACK}  |  Min score: {MIN_SCORE}")
    logger.info("=" * 70)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update(HEADERS)

    all_posts: List[Dict] = []
    success = 0
    failed = 0

    for i, subreddit in enumerate(SUBREDDITS, 1):
        logger.info(f"[{i:3d}/{len(SUBREDDITS)}] r/{subreddit}")
        raw_posts = fetch_posts(subreddit, session)

        if raw_posts:
            posts = [
                convert_post(p, subreddit)
                for p in raw_posts
                if int(p.get("score") or 0) >= MIN_SCORE
            ]
            all_posts.extend(posts)
            success += 1
            logger.info(f"         → {len(posts)} posts (score ≥ {MIN_SCORE}, total raw: {len(raw_posts)})")
        else:
            failed += 1

        if i < len(SUBREDDITS):
            time.sleep(REQUEST_DELAY)

    all_posts.sort(key=lambda x: x["score"], reverse=True)
    logger.info(f"\nTotal posts: {len(all_posts)} from {success}/{len(SUBREDDITS)} subreddits ({failed} failed)")

    logger.info("Saving by subreddit...")
    save_by_subreddit(all_posts, OUTPUT_DIR)

    elapsed = time.time() - start
    logger.info("=" * 70)
    logger.info(f"✅ Done in {elapsed:.1f}s  |  {success} OK  |  {failed} failed")
    logger.info("=" * 70)

    if failed == len(SUBREDDITS):
        # Every subreddit failed — likely Arctic Shift is down. Exit non-zero
        # so GitHub Actions marks the job as failed rather than committing empty data.
        sys.exit(1)


if __name__ == "__main__":
    main()
