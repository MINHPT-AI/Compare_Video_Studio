"""
Generate Vietnamese voiceover using gTTS (Google Text-to-Speech).
Falls back to Vbee TTS if gTTS fails and VBEE_APP_ID / VBEE_ACCESS_TOKEN are set in .env.

Usage:
  python gen_vo.py --video-dir <path_to_video_folder>

The script reads lines from a 'lines' list defined below.
Edit the 'lines' list with your 12 caption lines before running.
"""
import os
import sys
import json
import subprocess
import argparse

sys.stdout.reconfigure(encoding='utf-8')

# ============================================================
# EDIT THESE 12 LINES for each new video
# ============================================================
lines = [
    {"id": "line-1",  "text": "{{LINE_1_TEXT}}"},
    {"id": "line-2",  "text": "{{LINE_2_TEXT}}"},
    {"id": "line-3",  "text": "{{LINE_3_TEXT}}"},
    {"id": "line-4",  "text": "{{LINE_4_TEXT}}"},
    {"id": "line-5",  "text": "{{LINE_5_TEXT}}"},
    {"id": "line-6",  "text": "{{LINE_6_TEXT}}"},
    {"id": "line-7",  "text": "{{LINE_7_TEXT}}"},
    {"id": "line-8",  "text": "{{LINE_8_TEXT}}"},
    {"id": "line-9",  "text": "{{LINE_9_TEXT}}"},
    {"id": "line-10", "text": "{{LINE_10_TEXT}}"},
    {"id": "line-11", "text": "{{LINE_11_TEXT}}"},
    {"id": "line-12", "text": "{{LINE_12_TEXT}}"},
]


def get_duration(filepath):
    """Get audio duration using ffprobe."""
    try:
        stdout = subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", filepath
        ]).decode().strip()
        return round(float(stdout), 3)
    except Exception:
        # Fallback: estimate from word count
        return round(len(open(filepath, 'rb').read()) / 16000, 3)


def generate_gtts(text, output_path, max_retries=3, retry_delay=2.0):
    """Generate TTS using gTTS (free, no API key needed). Retries on network errors."""
    import time
    from gtts import gTTS

    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            tts = gTTS(text=text, lang='vi', slow=False)
            tts.save(output_path)
            if attempt > 1:
                print(f"  gTTS succeeded on attempt {attempt}")
            return True
        except Exception as e:
            last_err = e
            if attempt < max_retries:
                print(f"  gTTS attempt {attempt} failed: {e}. Retrying in {retry_delay}s...")
                time.sleep(retry_delay)
            else:
                raise last_err


def generate_vbee(text, output_path, app_id, access_token, voice_code=None):
    """Generate TTS using Vbee API (paid, higher quality)."""
    import urllib.request
    import time

    api_url = "https://vbee.vn/api/v1/tts"
    voice = voice_code or "n_hanoi_male_protrainer_education_vc"

    payload = json.dumps({
        "app_id": app_id,
        "input_text": text,
        "voice_code": voice,
        "audio_type": "mp3",
        "speed_rate": 1.0,
        "callback_url": "https://example.com/callback"
    }).encode('utf-8')

    req = urllib.request.Request(api_url, data=payload, headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {access_token}"
    })

    resp = urllib.request.urlopen(req)
    data = json.loads(resp.read().decode())

    if data.get("status") != 1:
        raise Exception(f"Vbee error: {data.get('error_message', 'Unknown')}")

    request_id = data["result"]["request_id"]

    # Check if audio_link is immediately available
    if data["result"].get("audio_link"):
        audio_url = data["result"]["audio_link"]
    else:
        # Poll for result
        check_url = f"https://vbee.vn/api/v1/tts/{request_id}"
        for _ in range(30):
            time.sleep(2)
            check_req = urllib.request.Request(check_url, headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {access_token}"
            })
            check_resp = urllib.request.urlopen(check_req)
            status_data = json.loads(check_resp.read().decode())
            if status_data.get("status") == 1:
                if status_data["result"].get("status") == "SUCCESS":
                    audio_url = status_data["result"]["audio_link"]
                    break
                elif status_data["result"].get("status") == "FAILURE":
                    raise Exception("Vbee processing failed")
        else:
            raise Exception("Vbee timeout (60s)")

    # Download audio
    urllib.request.urlretrieve(audio_url, output_path)
    return True


def load_env(start_dir):
    """Walk upward from start_dir to find .env file (max 6 levels)."""
    env = {}
    search_dir = os.path.abspath(start_dir)
    env_path = None
    for _ in range(6):
        candidate = os.path.join(search_dir, ".env")
        if os.path.exists(candidate):
            env_path = candidate
            break
        parent = os.path.dirname(search_dir)
        if parent == search_dir:
            break
        search_dir = parent
    if env_path:
        with open(env_path, 'r') as f:
            for line in f:
                line = line.strip()
                if '=' in line and not line.startswith('#'):
                    key, val = line.split('=', 1)
                    env[key.strip()] = val.strip()
    return env


def main():
    parser = argparse.ArgumentParser(description="Generate Vietnamese voiceover")
    parser.add_argument("--video-dir", required=True, help="Path to video directory")
    parser.add_argument("--tts", default="gtts", choices=["gtts", "vbee"],
                        help="TTS engine (default: gtts)")
    parser.add_argument("--lines-json", default=None,
                        help="Path to lines.json file (overrides hardcoded lines)")
    args = parser.parse_args()

    vo_dir = os.path.join(args.video_dir, "assets", "vo")
    os.makedirs(vo_dir, exist_ok=True)

    # Load env for Vbee fallback — walk upward from video dir to find .env
    env = load_env(args.video_dir)

    # Determine lines source: --lines-json file or fallback to hardcoded
    active_lines = lines  # default: hardcoded placeholder list
    if args.lines_json and os.path.exists(args.lines_json):
        with open(args.lines_json, 'r', encoding='utf-8') as f:
            raw = json.load(f)
        # Normalise: ensure each item has 'id' key like "line-N"
        active_lines = []
        for i, item in enumerate(raw):
            lid = item.get('id', f'line-{i+1}')
            # If id is numeric (e.g. 1, 2, 3), convert to "line-N"
            if isinstance(lid, int) or (isinstance(lid, str) and lid.isdigit()):
                lid = f'line-{lid}'
            active_lines.append({'id': lid, 'text': item.get('text', '')})
        print(f"Loaded {len(active_lines)} lines from {args.lines_json}")
    else:
        print("Using hardcoded lines (no --lines-json provided)")

    durations = {}

    for item in active_lines:
        out_path = os.path.join(vo_dir, f"{item['id']}.mp3")
        print(f"Generating {item['id']}: {item['text']}")

        success = False

        # Try primary TTS engine
        if args.tts == "gtts":
            try:
                generate_gtts(item['text'], out_path)
                success = True
            except Exception as e:
                print(f"  gTTS failed: {e}")
                # Fallback to Vbee if credentials available
                if env.get("VBEE_APP_ID") and env.get("VBEE_ACCESS_TOKEN"):
                    print("  Falling back to Vbee...")
                    try:
                        generate_vbee(item['text'], out_path,
                                      env["VBEE_APP_ID"], env["VBEE_ACCESS_TOKEN"],
                                      env.get("VBEE_VOICE_CODE"))
                        success = True
                    except Exception as e2:
                        print(f"  Vbee also failed: {e2}")
        elif args.tts == "vbee":
            if not env.get("VBEE_APP_ID") or not env.get("VBEE_ACCESS_TOKEN"):
                print("  ERROR: VBEE_APP_ID and VBEE_ACCESS_TOKEN required in .env")
                sys.exit(1)
            try:
                generate_vbee(item['text'], out_path,
                              env["VBEE_APP_ID"], env["VBEE_ACCESS_TOKEN"],
                              env.get("VBEE_VOICE_CODE"))
                success = True
            except Exception as e:
                print(f"  Vbee failed: {e}")

        if not success:
            print(f"  FAILED to generate {item['id']}!")
            sys.exit(1)

        dur = get_duration(out_path)
        durations[item['id']] = dur
        print(f"  Duration: {dur}s")

    with open(os.path.join(vo_dir, "durations.json"), "w", encoding="utf-8") as f:
        json.dump(durations, f, indent=2, ensure_ascii=False)

    print(f"\nAll 12 Vietnamese VO lines generated successfully!")
    print(f"Durations saved to: {os.path.join(vo_dir, 'durations.json')}")


if __name__ == "__main__":
    main()
