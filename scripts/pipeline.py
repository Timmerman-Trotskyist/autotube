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
GRAPH_HOST = "https://graph.instagram.com/v26.0"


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
    voice = os.environ.get("TTS_VOICE", "en-US-AndrewMultilingualNeural")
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
    user_id = os.environ["IG_USER_ID"].strip()
    token = os.environ["IG_ACCESS_TOKEN"].strip()
    video_url = os.environ["IG_VIDEO_URL"].strip()
    is_ai = os.environ.get("IG_IS_AI_GENERATED", "true").lower() == "true"

    # 1. Create Reel container
    create = requests.post(
        f"{GRAPH_HOST}/{user_id}/media",
        data={
            "media_type": "REELS",
            "video_url": video_url,
            "caption": meta["caption"][:2200],
            "share_to_feed": "true",
            "is_ai_generated": str(is_ai).lower(),
            "access_token": token,
        },
        timeout=60,
    )
    create.raise_for_status()
    creation_id = create.json()["id"]
    print(f"Created IG container: {creation_id}")

    # 2. Poll container status until Meta finishes downloading & processing
    for _ in range(15):
        time.sleep(20)
        status = requests.get(
            f"{GRAPH_HOST}/{creation_id}",
            params={"fields": "status_code", "access_token": token},
            timeout=30,
        ).json()
        state = status.get("status_code")
        print(f"Container status: {state}")
        if state == "FINISHED":
            break
        if state in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram container failed: {status}")
    else:
        raise RuntimeError("Timed out waiting for Instagram container to finish.")

    # 3. Publish Reel
    pub = requests.post(
        f"{GRAPH_HOST}/{user_id}/media_publish",
        data={"creation_id": creation_id, "access_token": token},
        timeout=60,
    )
    pub.raise_for_status()
    print(f"Published Instagram Reel ID: {pub.json().get('id')}")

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
