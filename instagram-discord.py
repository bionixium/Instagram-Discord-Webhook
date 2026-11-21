#!/usr/bin/python

# DESCRIPTION:
# Uses Apify's Instagram post scraper (residential proxies, no account needed).
# 1.) Calls Apify to get the most recent posts of the target Instagram account
#     (pinned posts skipped, only posts newer than the last one already seen).
# 2.) Sends every new post to Discord, oldest first, so none are missed when
#     several posts are published between two runs.
# 3.) Saves state between GitHub Actions runs via state.txt (JSON).

# REQUIREMENTS:
# - Python v3.9+
# - pip install requests

# ENVIRONMENT VARIABLES (GitHub Actions secrets):
#   APIFY_TOKEN : your Apify API token (free at apify.com)
#   IG_TARGET   : Instagram account to monitor (e.g. "lebronjames")
#   WEBHOOK_URL : Discord webhook URL

import os
import json
import time
import requests

STATE_FILE  = "state.txt"
APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "")
IG_TARGET   = os.environ.get("IG_TARGET", "")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "")

ACTOR_ID      = "apify~instagram-post-scraper"
FETCH_LIMIT   = 5    # max posts fetched per run (= max posts sent per run)
SEEN_ID_LIMIT = 50   # how many already-sent post IDs to remember


class ApifyError(Exception):
    pass


def fetch_recent_posts(newer_than: str | None) -> list[dict]:
    """Run the Apify scraper and return recent non-pinned posts, newest first."""
    url = (
        f"https://api.apify.com/v2/acts/{ACTOR_ID}/run-sync-get-dataset-items"
        f"?token={APIFY_TOKEN}&timeout=120&memory=256&maxItems={FETCH_LIMIT}"
    )
    payload = {
        "username":        [IG_TARGET],
        "resultsLimit":    FETCH_LIMIT,
        "skipPinnedPosts": True,
    }
    if newer_than:
        # Only posts published after the last one we already sent:
        # most runs return nothing, so they cost almost nothing on Apify.
        payload["onlyPostsNewerThan"] = newer_than

    resp = requests.post(url, json=payload, timeout=150)
    if not resp.ok:
        hint = ""
        if resp.status_code == 401:
            hint = (" -> Token Apify refusé : génère un nouveau token sur "
                    "console.apify.com (Settings > API & Integrations) et mets-le "
                    "dans le secret GitHub APIFY_TOKEN.")
        elif resp.status_code in (402, 403):
            hint = " -> Crédits Apify épuisés ou acteur non autorisé : vérifie ton compte Apify."
        raise ApifyError(f"Apify HTTP {resp.status_code}: {resp.text[:500]}{hint}")

    items = resp.json()
    if isinstance(items, dict):  # Apify returns an object on actor errors
        raise ApifyError(f"Unexpected Apify response: {json.dumps(items)[:500]}")

    posts = []
    for item in items:
        if item.get("error") or item.get("isPinned"):
            continue
        post_id = item.get("id") or item.get("shortCode")
        if not post_id:
            continue
        short = item.get("shortCode")
        posts.append({
            "id":        str(post_id),
            "timestamp": item.get("timestamp") or "",
            "post_url":  item.get("url") or f"https://www.instagram.com/p/{short}/",
            "image_url": item.get("displayUrl"),
            "caption":   (item.get("caption") or "")[:2000],
        })

    posts.sort(key=lambda p: p["timestamp"], reverse=True)
    return posts


def load_state() -> dict | None:
    """Return {"last_timestamp": str|None, "seen_ids": [...]}, or None if no state."""
    if not os.path.exists(STATE_FILE):
        return None
    content = open(STATE_FILE).read().strip()
    if not content or content == "None":
        return None
    try:
        state = json.loads(content)
        if isinstance(state, dict):
            state.setdefault("last_timestamp", None)
            state.setdefault("seen_ids", [])
            return state
    except json.JSONDecodeError:
        pass
    # Legacy format: state.txt only contained the last post ID.
    return {"last_timestamp": None, "seen_ids": [content]}


def save_state(state: dict) -> None:
    state["seen_ids"] = state["seen_ids"][-SEEN_ID_LIMIT:]
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)
        f.write("\n")


def remember(state: dict, post: dict) -> None:
    if post["id"] not in state["seen_ids"]:
        state["seen_ids"].append(post["id"])
    if post["timestamp"] and post["timestamp"] > (state["last_timestamp"] or ""):
        state["last_timestamp"] = post["timestamp"]


def send_to_discord(post: dict) -> None:
    embed = {
        "color":       15467852,
        "title":       f"Nouveau post de @{IG_TARGET} ! Va vite le voir !",
        "url":         post["post_url"],
        "description": post["caption"],
    }
    if post["image_url"]:
        embed["image"] = {"url": post["image_url"]}

    resp = requests.post(
        WEBHOOK_URL,
        json={
            "content": "@everyone",
            "allowed_mentions": {"parse": ["everyone"]},
            "embeds": [embed],
        },
        timeout=10,
    )
    resp.raise_for_status()
    print(f"Posted to Discord (HTTP {resp.status_code}): {post['post_url']}")


def main():
    print(f"Checking @{IG_TARGET} via Apify …")
    state = load_state()

    posts = fetch_recent_posts(state["last_timestamp"] if state else None)
    print(f"Apify returned {len(posts)} post(s): {[p['id'] for p in posts]}")

    if state is None:
        state = {"last_timestamp": None, "seen_ids": []}
        for post in reversed(posts):
            remember(state, post)
        save_state(state)
        print("First run — state recorded, nothing sent to Discord.")
        return

    # Newest first: stop at the first post we already know (older ones were
    # already handled), and drop anything not newer than the last sent post.
    new_posts = []
    for post in posts:
        if post["id"] in state["seen_ids"]:
            break
        if state["last_timestamp"] and post["timestamp"] and post["timestamp"] <= state["last_timestamp"]:
            continue
        new_posts.append(post)

    if not new_posts:
        # Still record the timestamp of a known post (legacy state migration).
        for post in posts:
            if post["id"] in state["seen_ids"]:
                remember(state, post)
        save_state(state)
        print("No new post.")
        return

    print(f"{len(new_posts)} new post(s) detected!")
    for post in reversed(new_posts):          # oldest first
        send_to_discord(post)
        remember(state, post)
        save_state(state)                     # saved after each send: no duplicates on crash
        time.sleep(1)                         # stay under Discord webhook rate limits


if __name__ == "__main__":
    required = ["APIFY_TOKEN", "IG_TARGET", "WEBHOOK_URL"]
    missing  = [v for v in required if not os.environ.get(v)]
    if missing:
        print(f"Missing environment variables: {', '.join(missing)}")
        raise SystemExit(1)

    try:
        main()
    except ApifyError as e:
        print(f"ERROR: {e}")
        raise SystemExit(1)
