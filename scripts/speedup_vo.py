"""
Speed up all 12 voiceover lines by 1.25x using ffmpeg atempo filter.
Overwrites original files with sped-up versions.

Usage:
  python speedup_vo.py --video-dir <path_to_video_folder>
  python speedup_vo.py --video-dir <path_to_video_folder> --speed 1.3
"""
import os
import json
import subprocess
import argparse


def main():
    parser = argparse.ArgumentParser(description="Speed up voiceover files")
    parser.add_argument("--video-dir", required=True, help="Path to video directory")
    parser.add_argument("--speed", type=float, default=1.25,
                        help="Speed multiplier (default: 1.25)")
    args = parser.parse_args()

    vo_dir = os.path.join(args.video_dir, "assets", "vo")
    durations = {}

    # Dynamically find all line-*.mp3 files
    import glob
    mp3_files = sorted(glob.glob(os.path.join(vo_dir, "line-*.mp3")),
                       key=lambda f: int(os.path.basename(f).replace("line-", "").replace(".mp3", "")) if os.path.basename(f).replace("line-", "").replace(".mp3", "").isdigit() else 0)

    if not mp3_files:
        print(f"WARNING: No line-*.mp3 files found in {vo_dir}")

    for filepath in mp3_files:
        filename = os.path.basename(filepath)
        stem = filename.replace(".mp3", "")
        temp_path = os.path.join(vo_dir, f"{stem}-fast.mp3")

        # Speed up with ffmpeg atempo filter
        subprocess.run([
            "ffmpeg", "-y", "-i", filepath,
            "-filter:a", f"atempo={args.speed}",
            "-b:a", "128k",
            temp_path
        ], check=True, capture_output=True)

        # Replace original file with sped-up file safely on Windows
        import shutil
        try:
            os.replace(temp_path, filepath)
        except Exception:
            shutil.copyfile(temp_path, filepath)
            try:
                os.remove(temp_path)
            except Exception:
                pass

        # Get new duration with ffprobe
        stdout = subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", filepath
        ]).decode().strip()

        dur = round(float(stdout), 3)
        durations[stem] = dur
        print(f"Speedup {filename} ({args.speed}x) -> Duration: {dur}s")

    with open(os.path.join(vo_dir, "durations.json"), "w", encoding="utf-8") as f:
        json.dump(durations, f, indent=2)

    print(f"\nVoiceover speedup ({args.speed}x) complete!")
    print(f"New durations: {json.dumps(durations, indent=2)}")


if __name__ == "__main__":
    main()
