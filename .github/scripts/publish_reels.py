import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

SCHEDULE_PATH = "schedule.json"
COMPOSIO_BASE = "https://backend.composio.dev/api/v3.1/tools/execute"


def call_composio(api_key: str, connected_account_id: str, tool_slug: str, arguments: dict) -> dict:
    url = f"{COMPOSIO_BASE}/{tool_slug}"
    payload = json.dumps({
        "connected_account_id": connected_account_id,
        "arguments": arguments,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "x-api-key": api_key,
            "Content-Type": "application/json",
            "User-Agent": "pavitramaahar-reel-scheduler/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=240) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{tool_slug} failed ({err.code}): {body}") from err


def extract_data(resp: dict) -> dict:
    if isinstance(resp, dict):
        if "data" in resp and isinstance(resp["data"], dict):
            return resp["data"]
        if "response_data" in resp and isinstance(resp["response_data"], dict):
            return resp["response_data"]
    return resp


def main() -> int:
    api_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing COMPOSIO_API_KEY secret.")

    with open(SCHEDULE_PATH, "r", encoding="utf-8") as f:
        schedule = json.load(f)

    ist_now = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    target_date = os.environ.get("TARGET_DATE", "").strip() or ist_now.strftime("%Y-%m-%d")
    print(f"Checking schedule for IST date: {target_date}")

    item = next(
        (entry for entry in schedule.get("items", [])
         if entry.get("date_ist") == target_date and entry.get("status") == "pending"),
        None,
    )
    if not item:
        print(f"No pending Reel scheduled for {target_date}. Exiting cleanly.")
        return 0

    account_id = schedule["composio_account"]
    ig_user_id = schedule["ig_user_id"]

    # Check recent posts to prevent duplicate publishing
    recent = extract_data(call_composio(
        api_key,
        account_id,
        "INSTAGRAM_GET_IG_USER_MEDIA",
        {
            "ig_user_id": ig_user_id,
            "limit": 10,
            "fields": "id,caption,media_type,media_product_type,permalink,timestamp",
        },
    ))
    first_line = item["caption"].splitlines()[0].strip()
    for post in recent.get("data", []):
        if first_line and first_line in (post.get("caption") or ""):
            print(f"Reel already appears live ({post.get('permalink')}). Marking published.")
            item["status"] = "published"
            item["media_id"] = post.get("id")
            item["permalink"] = post.get("permalink")
            item["published_at_utc"] = post.get("timestamp")
            with open(SCHEDULE_PATH, "w", encoding="utf-8") as f:
                json.dump(schedule, f, indent=2, ensure_ascii=False)
                f.write("\n")
            return 0

    print(f"Creating Reel container for {item['file']}...")
    container = extract_data(call_composio(
        api_key,
        account_id,
        "INSTAGRAM_POST_IG_USER_MEDIA",
        {
            "ig_user_id": ig_user_id,
            "media_type": "REELS",
            "share_to_feed": True,
            "video_url": item["video_url"],
            "caption": item["caption"],
        },
    ))
    creation_id = container.get("id")
    if not creation_id:
        raise RuntimeError(f"Missing container id in response: {container}")
    print(f"Container created: {creation_id}")

    print("Publishing Reel container...")
    published = extract_data(call_composio(
        api_key,
        account_id,
        "INSTAGRAM_POST_IG_USER_MEDIA_PUBLISH",
        {
            "ig_user_id": ig_user_id,
            "creation_id": creation_id,
            "max_wait_seconds": 180,
            "poll_interval_seconds": 4,
        },
    ))
    media_id = published.get("id")
    if not media_id:
        raise RuntimeError(f"Missing published media_id in response: {published}")

    details = extract_data(call_composio(
        api_key,
        account_id,
        "INSTAGRAM_GET_IG_MEDIA",
        {"ig_media_id": media_id},
    ))
    permalink = details.get("permalink")
    print(f"Published live: media_id={media_id}, permalink={permalink}")

    item["status"] = "published"
    item["media_id"] = media_id
    item["permalink"] = permalink
    item["published_at_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    with open(SCHEDULE_PATH, "w", encoding="utf-8") as f:
        json.dump(schedule, f, indent=2, ensure_ascii=False)
        f.write("\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
