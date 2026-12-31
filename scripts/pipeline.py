import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import feedparser
import requests

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "out"
USED_PATH = ROOT / "data" / "used_topics.json"
META_PATH = OUT_DIR / "meta.json"
TRENDS_RSS = "https://trends.google.com/trending/rss?geo=US"
BUFFER_GRAPHQL = "https://api.buffer.com"
BUFFER_UPLOAD_URL = "https://uploads.buffer.com/uploads/url"


def load_used_topics() -> list[str]:
    if not USED_PATH.exists():
        return []
    return json.loads(USED_PATH.read_text(encoding="utf-8"))


def save_used_topics(topics: list[str]) -> None:
    USED_PATH.write_text(json.dumps(topics[-500:], indent=2) + "\n", encoding="utf-8")


def pick_trending_topic(used: list[str]) -> str:
    feed = feedparser.parse(TRENDS_RSS)
    used_lower = {t.lower() for t in used}
    for entry in feed.entries:
        title = entry.get("title", "").strip()
        if title and title.lower() not in used_lower:
            return title
    raise RuntimeError("No unused trending topics found in RSS feed.")


def generate_script_json(topic: str) -> dict:
    api_key = os.environ["GEMINI_API_KEY"]
    primary_model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    models = [primary_model, "gemini-2.5-flash-lite"]

    prompt = (
        f"Create a 40-second Instagram Reel explainer about why '{topic}' is spiking in searches. "
        "Return STRICT JSON with keys: caption (engaging caption with 5 relevant hashtags), "
        "narration (under 115 words, punchy, factual, no markdown)."
    )
    payload = {"contents": [{"parts": [{"text": prompt}]}]}

    last_err = None
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        resp = requests.post(url, params={"key": api_key}, json=payload, timeout=45)
        if resp.status_code == 200:
            text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            match = re.search(r"\{.*\}", text, re.S)
            if match:
                return json.loads(match.group(0))
        last_err = f"{model} -> {resp.status_code}: {resp.text[:200]}"

    raise RuntimeError(f"Gemini generation failed: {last_err}")


def synthesize_voice_and_subs(narration: str, audio_path: Path, srt_path: Path) -> None:
    primary_voice = os.environ.get("TTS_VOICE", "en-US-AndrewMultilingualNeural").strip()
    voices = list(dict.fromkeys(v for v in [primary_voice, "en-US-GuyNeural", "en-US-AriaNeural"] if v))

    last_err = None
    for voice in voices:
        for attempt in range(1, 4):
            try:
                subprocess.run(
                    [
                        "edge-tts",
                        "--voice", voice,
                        "--rate", "+6%",
                        "--text", narration,
                        "--write-media", str(audio_path),
                        "--write-subtitles", str(srt_path),
                    ],
                    check=True,
                )
                return
            except subprocess.CalledProcessError as exc:
                last_err = exc
                print(f"edge-tts failed (voice={voice}, attempt={attempt}), retrying...")
                time.sleep(2 * attempt)

    raise RuntimeError(f"edge-tts failed across voices {voices}: {last_err}")


def render_vertical_video(topic: str, audio_path: Path, srt_path: Path, out_path: Path) -> None:
    safe_topic = topic.replace(":", " ").replace("'", "").replace('"', "")[:48]
    subtitle_filter = (
        f"subtitles={srt_path}:force_style="
        "'FontSize=18,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,Outline=2,Alignment=2,MarginV=140'"
    )
    drawtext = (
        f"drawtext=text='{safe_topic}':fontcolor=white:fontsize=44:"
        "box=1:boxcolor=black@0.65:boxborderw=16:x=(w-text_w)/2:y=220"
    )
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "color=c=#0f172a:s=1080x1920:r=30",
            "-i", str(audio_path),
            "-vf", f"{drawtext},{subtitle_filter}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-c:a", "aac", "-ar", "48000", "-b:a", "128k",
            "-shortest",
            str(out_path),
        ],
        check=True,
    )


def buffer_graphql(api_key: str, query: str, variables: dict | None = None) -> dict:
    payload = {"query": query}
    if variables is not None:
        payload["variables"] = variables
    resp = requests.post(
        BUFFER_GRAPHQL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("errors"):
        raise RuntimeError(f"Buffer GraphQL errors: {data['errors']}")
    return data["data"]


def get_organization_id(api_key: str) -> str:
    env_org = os.environ.get("BUFFER_ORG_ID", "").strip()
    if env_org:
        return env_org
    data = buffer_graphql(api_key, "{ account { organizations { id } } }")
    orgs = data.get("account", {}).get("organizations", [])
    if not orgs:
        raise RuntimeError("No Buffer organizations found for this API key.")
    return orgs[0]["id"]


def upload_video_from_url_to_buffer(
    api_key: str, org_id: str, video_url: str, filename: str = "short.mp4"
) -> str:
    resp = requests.post(
        BUFFER_UPLOAD_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Prefer": "wait=30",
        },
        json={
            "organizationId": org_id,
            "url": video_url,
            "metadata": {"name": filename},
        },
        timeout=90,
    )
    if not resp.ok:
        raise RuntimeError(
            f"Buffer upload failed ({resp.status_code}) for url={video_url}: {resp.text[:500]}"
        )
    asset = resp.json()
    asset_id = asset["id"]
    print(f"Uploaded Buffer asset: {asset_id} (status={asset.get('status')})")

    if asset.get("status") != "ready":
        query = """
        query GetAssets($input: AssetsInput!) {
          assets(input: $input) {
            edges { node { id status } }
          }
        }
        """
        for _ in range(12):
            time.sleep(5)
            data = buffer_graphql(
                api_key, query, {"input": {"organizationId": org_id, "ids": [asset_id]}}
            )
            edges = data.get("assets", {}).get("edges", [])
            if edges:
                status = edges[0]["node"].get("status")
                print(f"Asset {asset_id} status: {status}")
                if status == "ready":
                    break
                if status == "failed":
                    raise RuntimeError(f"Buffer asset processing failed: {asset_id}")

    return asset_id


def step_render() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    used = load_used_topics()
    topic = pick_trending_topic(used)
    meta = generate_script_json(topic)
    meta["topic"] = topic

    synthesize_voice_and_subs(meta["narration"], OUT_DIR / "voice.mp3", OUT_DIR / "voice.srt")
    render_vertical_video(topic, OUT_DIR / "voice.mp3", OUT_DIR / "voice.srt", OUT_DIR / "short.mp4")

    META_PATH.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(f"Rendered Reel for topic: {topic}")


def step_publish() -> None:
    meta = json.loads(META_PATH.read_text(encoding="utf-8"))
    api_key = os.environ["BUFFER_API_KEY"].strip()
    channel_id = os.environ["BUFFER_CHANNEL_ID"].strip()
    scheduling_type = os.environ.get("BUFFER_SCHEDULING_TYPE", "automatic").strip()
    mode = os.environ.get("BUFFER_MODE", "addToQueue").strip()

    asset_id = os.environ.get("BUFFER_ASSET_ID", "").strip()
    if not asset_id:
        video_url = os.environ["REEL_VIDEO_URL"].strip()
        org_id = get_organization_id(api_key)
        asset_id = upload_video_from_url_to_buffer(api_key, org_id, video_url, "short.mp4")

    mutation = """
    mutation CreateReelPost($input: CreatePostInput!) {
      createPost(input: $input) {
        ... on PostActionSuccess {
          post {
            id
            dueAt
            status
          }
        }
        ... on MutationError {
          message
        }
      }
    }
    """
    variables = {
        "input": {
            "text": meta["caption"][:2200],
            "channelId": channel_id,
            "schedulingType": scheduling_type,
            "mode": mode,
            "assets": [
                {
                    "video": {
                        "id": asset_id,
                        "metadata": {"thumbnailOffset": 2000},
                    }
                }
            ],
        }
    }
    data = buffer_graphql(api_key, mutation, variables)
    result = data["createPost"]
    if "message" in result:
        raise RuntimeError(f"Buffer createPost failed: {result['message']}")
    print(f"Queued Buffer post: {result['post']}")

    used = load_used_topics()
    used.append(meta["topic"])
    save_used_topics(used)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "render":
        step_render()
    elif mode == "publish":
        step_publish()
    else:
        raise SystemExit("Usage: python scripts/pipeline.py [render|publish]")
