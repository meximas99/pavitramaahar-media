import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

SCHEDULE_PATH = "schedule.json"
MCP_URL = "https://connect.composio.dev/mcp"


class ConnectMCPClient:
    def __init__(self, consumer_api_key: str) -> None:
        self.api_key = consumer_api_key
        self.mcp_session_id = None
        self.req_id = 0

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        self.req_id += 1
        body = {"jsonrpc": "2.0", "id": self.req_id, "method": method}
        if params is not None:
            body["params"] = params
        headers = {
            "x-consumer-api-key": self.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "pavitramaahar-reel-scheduler/1.0",
        }
        if self.mcp_session_id:
            headers["mcp-session-id"] = self.mcp_session_id

        req = urllib.request.Request(
            MCP_URL,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=240) as resp:
                sid = resp.headers.get("mcp-session-id")
                if sid:
                    self.mcp_session_id = sid
                raw = resp.read().decode("utf-8")
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as err:
            err_body = err.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"MCP {method} failed ({err.code}): {err_body}") from err

        if "text/event-stream" in ctype:
            parsed = None
            for line in raw.splitlines():
                if line.startswith("data:"):
                    chunk = line[5:].strip()
                    if chunk:
                        parsed = json.loads(chunk)
            if not parsed:
                raise RuntimeError(f"Empty SSE response from MCP {method}: {raw[:300]}")
        else:
            parsed = json.loads(raw)

        if "error" in parsed:
            raise RuntimeError(f"MCP error in {method}: {parsed['error']}")
        return parsed.get("result", {})

    def initialize(self) -> None:
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "pavitramaahar-reel-scheduler", "version": "1.0"},
            },
        )

    def call_tool(self, name: str, arguments: dict) -> dict:
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise RuntimeError(f"Tool {name} returned error: {result}")
        for block in result.get("content", []):
            if block.get("type") == "text":
                return json.loads(block["text"])
        return result


def main() -> int:
    api_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing COMPOSIO_API_KEY secret.")

    with open(SCHEDULE_PATH, "r", encoding="utf-8") as f:
        schedule = json.load(f)

    ist_now = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    explicit_date = os.environ.get("TARGET_DATE", "").strip()
    target_date = explicit_date or ist_now.strftime("%Y-%m-%d")
    print(f"Checking schedule for IST date: {target_date}")

    pending = [
        entry for entry in schedule.get("items", [])
        if entry.get("status") == "pending"
        and (entry.get("date_ist") == explicit_date if explicit_date else (entry.get("date_ist") or "") <= target_date)
    ]
    pending.sort(key=lambda e: e.get("date_ist") or "")
    item = pending[0] if pending else None
    if not item:
        print(f"No pending Reel scheduled for {target_date}. Exiting cleanly.")
        return 0

    account_id = schedule["composio_account"]
    ig_user_id = schedule["ig_user_id"]

    mcp = ConnectMCPClient(api_key)
    mcp.initialize()

    search_res = mcp.call_tool(
        "COMPOSIO_SEARCH_TOOLS",
        {
            "queries": [
                {
                    "use_case": "create and publish Instagram Reel and get media permalink",
                    "known_fields": f"ig_user_id: {ig_user_id}, media_type: REELS",
                }
            ],
            "session": {"generate_id": True},
        },
    )
    session_id = search_res["data"]["session"]["id"]

    def run_ig(tool_slug: str, arguments: dict) -> dict:
        res = mcp.call_tool(
            "COMPOSIO_MULTI_EXECUTE_TOOL",
            {
                "session_id": session_id,
                "sync_response_to_workbench": False,
                "tools": [
                    {
                        "tool_slug": tool_slug,
                        "account": account_id,
                        "arguments": arguments,
                    }
                ],
            },
        )
        entry = res["data"]["results"][0]["response"]
        if not entry.get("successful"):
            raise RuntimeError(f"{tool_slug} failed: {entry}")
        return entry.get("data", {})

    recent = run_ig(
        "INSTAGRAM_GET_IG_USER_MEDIA",
        {
            "ig_user_id": ig_user_id,
            "limit": 10,
            "fields": "id,caption,media_type,media_product_type,permalink,timestamp",
        },
    )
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
    container = run_ig(
        "INSTAGRAM_POST_IG_USER_MEDIA",
        {
            "ig_user_id": ig_user_id,
            "media_type": "REELS",
            "share_to_feed": True,
            "video_url": item["video_url"],
            "caption": item["caption"],
        },
    )
    creation_id = container.get("id")
    if not creation_id:
        raise RuntimeError(f"Missing container id in response: {container}")
    print(f"Container created: {creation_id}")

    print("Publishing Reel container...")
    published = run_ig(
        "INSTAGRAM_POST_IG_USER_MEDIA_PUBLISH",
        {
            "ig_user_id": ig_user_id,
            "creation_id": creation_id,
            "max_wait_seconds": 180,
            "poll_interval_seconds": 4,
        },
    )
    media_id = published.get("id")
    if not media_id:
        raise RuntimeError(f"Missing published media_id in response: {published}")

    details = run_ig("INSTAGRAM_GET_IG_MEDIA", {"ig_media_id": media_id})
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
