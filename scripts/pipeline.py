import json
import os
import re
import subprocess
import time
from pathlib import Path

import feedparser
import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "out"
USED_PATH = ROOT / "data" / "used_topics.json"

TRENDS_RSS = "https://trends.google.com/trending/rss?geo=US"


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
        f"Create a 40-second YouTube Short explainer about why '{topic}' is spiking in searches. "
        "Return STRICT JSON with keys: title, description, tags (list of 5 short strings), narration. "
        "Keep narration under 115 words, punchy, factual, no markdown."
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
    voice = os.environ.get("TTS_VOICE", "en-US-AndrewMultilingualNeural")
    cmd = [
        "edge-tts",
        "--voice", voice,
        "--rate", "+6%",
        "--text", narration,
        "--write-media", str(audio_path),
        "--write-subtitles", str(srt_path),
    ]
    subprocess.run(cmd, check=True)


def render_vertical_video(topic: str, audio_path: Path, srt_path: Path, out_path: Path) -> None:
    safe_topic = topic.replace(":", " ").replace("'", "").replace('"', "")[:48]
    subtitle_filter = f"subtitles={srt_path}:force_style='FontSize=18,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,Outline=2,Alignment=2,MarginV=120'"
    drawtext = (
        f"drawtext=text='{safe_topic}':fontcolor=white:fontsize=44:box=1:boxcolor=black@0.65:boxborderw=16:"
        "x=(w-text_w)/2:y=220"
    )
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "color=c=#0f172a:s=1080x1920:r=30",
        "-i", str(audio_path),
        "-vf", f"{drawtext},{subtitle_filter}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-shortest",
        str(out_path),
    ]
    subprocess.run(cmd, check=True)


def upload_youtube_short(video_path: Path, meta: dict) -> str:
    creds = Credentials(
        token=None,
        refresh_token=os.environ["YT_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["YT_CLIENT_ID"],
        client_secret=os.environ["YT_CLIENT_SECRET"],
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    creds.refresh(Request())
    youtube = build("youtube", "v3", credentials=creds)

    body = {
        "snippet": {
            "title": meta["title"][:95],
            "description": f"{meta['description']}\n\n#Shorts",
            "tags": meta.get("tags", []),
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(str(video_path), mimetype="video/mp4", resumable=True)
    req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        _, response = req.next_chunk()
    return response["id"]


def publish_instagram_reel_if_configured(caption: str) -> str | None:
    user_id = os.environ.get("IG_USER_ID", "").strip()
    token = os.environ.get("IG_ACCESS_TOKEN", "").strip()
    video_url = os.environ.get("IG_VIDEO_URL", "").strip()
    if not (user_id and token and video_url):
        return None

    base = f"https://graph.instagram.com/v21.0/{user_id}"
    create = requests.post(
        f"{base}/media",
        data={
            "media_type": "REELS",
            "video_url": video_url,
            "caption": caption[:2200],
            "share_to_feed": "true",
            "access_token": token,
        },
        timeout=60,
    )
    create.raise_for_status()
    creation_id = create.json()["id"]

    for _ in range(20):
        status = requests.get(
            f"https://graph.instagram.com/v21.0/{creation_id}",
            params={"fields": "status_code", "access_token": token},
            timeout=30,
        ).json()
        state = status.get("status_code")
        if state == "FINISHED":
            break
        if state == "ERROR":
            raise RuntimeError(f"Instagram container error: {status}")
        time.sleep(15)

    pub = requests.post(
        f"{base}/media_publish",
        data={"creation_id": creation_id, "access_token": token},
        timeout=60,
    )
    pub.raise_for_status()
    return pub.json().get("id")


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    used = load_used_topics()
    topic = pick_trending_topic(used)

    meta = generate_script_json(topic)
    audio_path = OUT_DIR / "voice.mp3"
    srt_path = OUT_DIR / "voice.srt"
    video_path = OUT_DIR / "short.mp4"

    synthesize_voice_and_subs(meta["narration"], audio_path, srt_path)
    render_vertical_video(topic, audio_path, srt_path, video_path)

    yt_id = upload_youtube_short(video_path, meta)
    print(f"Uploaded YouTube Short: {yt_id}")

    ig_id = publish_instagram_reel_if_configured(f"{meta['title']}\n\n{meta['description']}")
    if ig_id:
        print(f"Published Instagram Reel: {ig_id}")

    used.append(topic)
    save_used_topics(used)


if __name__ == "__main__":
    main()
