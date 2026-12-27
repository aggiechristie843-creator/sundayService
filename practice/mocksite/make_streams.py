"""Generate the local HLS test streams the mock site serves under ``/hls/``.

Needs ``ffmpeg`` on your PATH. Writes a few seconds of test pattern per stream, so the
result is small. Run: ``uv run python -m practice.mocksite.make_streams``.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
from pathlib import Path

from practice.mocksite.app import DEFAULT_STREAMS_DIR

#: ffmpeg lavfi sources for each stream name in ``data.LOCAL_STREAM_NAMES``.
SOURCES: dict[str, str] = {
    "bars": "smptehdbars=size=640x360:rate=25",
    "clock": "testsrc2=size=640x360:rate=25",
}


def ffmpeg_command(ffmpeg: str, source: str, out_dir: Path, seconds: int) -> list[str]:
    return [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"{source}:duration={seconds}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={seconds}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-f",
        "hls",
        "-hls_time",
        "4",
        "-hls_playlist_type",
        "vod",
        "-hls_segment_filename",
        str(out_dir / "seg%03d.ts"),
        str(out_dir / "index.m3u8"),
    ]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_STREAMS_DIR)
    parser.add_argument("--seconds", type=int, default=20)
    args = parser.parse_args(argv)
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        parser.error("ffmpeg was not found on your PATH")
    for name, source in SOURCES.items():
        out_dir = args.out / name
        out_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(ffmpeg_command(ffmpeg, source, out_dir, args.seconds), check=True)  # noqa: S603
        print(f"wrote {out_dir / 'index.m3u8'}")


if __name__ == "__main__":  # pragma: no cover
    main()
