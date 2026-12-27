#!/usr/bin/env python3
"""Download Facebook videos and Reels at maximum available quality (WD_BLACK only).

Extraction order:
  1. Highest-resolution DASH stream (`dash_manifest_xml_string` or JSON `representations`)
     muxed losslessly with best DASH audio via `ffmpeg -c copy -movflags +faststart`.
  2. Progressive MP4 fallback (`browser_native_hd_url`, `playable_url_quality_hd`,
     `browser_native_sd_url`, `playable_url`).
  3. `--html-file` support for private/group videos captured from a logged-in managed
     SoftwareFactory Chrome (`shared`) session without touching raw cookies.

Storage guard:
  - Requires `/Volumes/WD_BLACK/System` to be mounted.
  - All temp files and final outputs MUST stay under `/Volumes/WD_BLACK/`.
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

WD_BLACK_ROOT = Path("/Volumes/WD_BLACK")
WD_BLACK_SYSTEM = WD_BLACK_ROOT / "System"
WD_BLACK_TEMP = WD_BLACK_SYSTEM / "Temp"

ALLOWED_PAGE_HOSTS = {
    "facebook.com",
    "www.facebook.com",
    "m.facebook.com",
    "mbasic.facebook.com",
    "web.facebook.com",
    "fb.watch",
    "www.fb.watch",
    "fb.com",
    "www.fb.com",
}

DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class StreamCandidate:
    source: str  # "dash_xml" | "dash_json" | "progressive"
    kind: str  # "video" | "audio" | "muxed"
    url: str
    mime_type: str = ""
    codecs: str = ""
    width: int = 0
    height: int = 0
    bandwidth: int = 0
    quality_label: str = ""
    html_pos: int = 0


def fail(message: str, code: int = 1, as_json: bool = False, extra: dict[str, Any] | None = None) -> None:
    if as_json:
        payload: dict[str, Any] = {"ok": False, "error": message, "exit_code": code}
        if extra:
            payload.update(extra)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"ERROR: {message}", file=sys.stderr)
    sys.exit(code)


def ensure_wd_black_mounted() -> None:
    if not WD_BLACK_SYSTEM.is_dir():
        raise RuntimeError(
            "WD_BLACK is not mounted (/Volumes/WD_BLACK/System missing). "
            "Refusing to fall back to internal SSD."
        )
    WD_BLACK_TEMP.mkdir(parents=True, exist_ok=True)


def ensure_on_wd_black(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    root_resolved = WD_BLACK_ROOT.resolve()
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise RuntimeError(
            f"Refusing to write outside /Volumes/WD_BLACK: {resolved}"
        ) from exc
    return resolved


def find_binary(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    homebrew_candidate = Path("/opt/homebrew/bin") / name
    if homebrew_candidate.is_file():
        return str(homebrew_candidate)
    raise RuntimeError(f"Required binary not found on PATH: {name}")


def is_allowed_page_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return host in ALLOWED_PAGE_HOSTS or host.endswith(".facebook.com")


def is_allowed_media_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    return (
        host.endswith(".fbcdn.net")
        or host == "fbcdn.net"
        or host.endswith(".facebook.com")
        or host.endswith(".fbsbx.com")
    )


def normalize_input_url(raw_url: str) -> str:
    url = raw_url.strip()
    if not is_allowed_page_url(url):
        raise ValueError(f"Unsupported or non-Facebook URL: {url}")
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    # Normalize mobile hosts to desktop www.facebook.com so full JSON/DASH metadata is embedded.
    if host in ("m.facebook.com", "mbasic.facebook.com", "facebook.com", "web.facebook.com"):
        parsed = parsed._replace(netloc="www.facebook.com", scheme="https")
        return urllib.parse.urlunparse(parsed)
    return url


def extract_video_id(url: str, html_text: str = "") -> str | None:
    patterns = [
        r"/reel/(\d+)",
        r"/reels/(\d+)",
        r"/videos/(?:[^/?#]+/)?(\d+)",
        r"[?&]v=(\d+)",
        r"/watch/\?v=(\d+)",
        r"/posts/(\d+)",
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    if html_text:
        for pat in (r'"video_id":"(\d+)"', r'"story_fbid":"(\d+)"', r"/reel/(\d+)"):
            m = re.search(pat, html_text)
            if m:
                return m.group(1)
    return None


def fetch_html(url: str, out_html_path: Path, curl_bin: str) -> tuple[str, str]:
    cmd = [
        curl_bin,
        "-sSL",
        "--max-redirs",
        "10",
        "--connect-timeout",
        "15",
        "--max-time",
        "35",
        "-A",
        DESKTOP_UA,
        "-H",
        "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "-H",
        "Accept-Language: en-US,en;q=0.9,vi;q=0.8",
        "-H",
        "Sec-Fetch-Dest: document",
        "-H",
        "Sec-Fetch-Mode: navigate",
        "-H",
        "Sec-Fetch-Site: none",
        "-o",
        str(out_html_path),
        "-w",
        "%{http_code}\n%{url_effective}",
        url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"curl failed (rc={proc.returncode}): {proc.stderr.strip()}")
    lines = proc.stdout.strip().splitlines()
    http_code = lines[0] if lines else "000"
    final_url = lines[1] if len(lines) > 1 else url
    if not is_allowed_page_url(final_url):
        raise RuntimeError(f"Redirected to non-Facebook host: {final_url}")
    if not http_code.startswith("2"):
        raise RuntimeError(f"Facebook returned HTTP {http_code} for {final_url}")
    html_text = out_html_path.read_text(encoding="utf-8", errors="ignore")
    return html_text, final_url


def find_json_string_values(html_text: str, key: str) -> list[tuple[int, str]]:
    needle = f'"{key}":"'
    dec = json.JSONDecoder()
    results: list[tuple[int, str]] = []
    pos = 0
    while True:
        idx = html_text.find(needle, pos)
        if idx == -1:
            break
        val_start = idx + len(f'"{key}":')
        try:
            value, end_idx = dec.raw_decode(html_text, val_start)
            if isinstance(value, str) and value:
                results.append((idx, value))
            pos = end_idx
        except json.JSONDecodeError:
            pos = idx + len(needle)
    return results


def parse_dash_xml_candidates(xml_text: str, html_pos: int) -> list[StreamCandidate]:
    candidates: list[StreamCandidate] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return candidates
    for elem in root.iter():
        if not elem.tag.endswith("Representation"):
            continue
        attrs = {k.split("}")[-1]: v for k, v in elem.attrib.items()}
        base_url = ""
        for child in elem:
            if child.tag.endswith("BaseURL") and child.text:
                base_url = child.text.strip()
                break
        if not base_url or not is_allowed_media_url(base_url):
            continue
        mime = attrs.get("mimeType", "")
        kind = "audio" if mime.startswith("audio/") else "video"
        candidates.append(
            StreamCandidate(
                source="dash_xml",
                kind=kind,
                url=base_url,
                mime_type=mime,
                codecs=attrs.get("codecs", ""),
                width=int(attrs.get("width", "0") or 0),
                height=int(attrs.get("height", "0") or 0),
                bandwidth=int(attrs.get("bandwidth", "0") or 0),
                quality_label=attrs.get("FBQualityLabel", ""),
                html_pos=html_pos,
            )
        )
    return candidates


def parse_dash_json_candidates(html_text: str) -> list[StreamCandidate]:
    """Fallback parser for newer JSON `representations` arrays containing `base_url`."""
    candidates: list[StreamCandidate] = []
    needle = '"representations":['
    dec = json.JSONDecoder()
    pos = 0
    while True:
        idx = html_text.find(needle, pos)
        if idx == -1:
            break
        arr_start = idx + len('"representations":')
        try:
            arr, end_idx = dec.raw_decode(html_text, arr_start)
            pos = end_idx
        except json.JSONDecodeError:
            pos = idx + len(needle)
            continue
        if not isinstance(arr, list):
            continue
        for item in arr:
            if not isinstance(item, dict):
                continue
            url = item.get("base_url")
            if not isinstance(url, str) or not is_allowed_media_url(url):
                continue
            mime = str(item.get("mime_type") or "")
            kind = "audio" if mime.startswith("audio/") else "video"
            candidates.append(
                StreamCandidate(
                    source="dash_json",
                    kind=kind,
                    url=url,
                    mime_type=mime,
                    codecs=str(item.get("codecs") or ""),
                    width=int(item.get("width") or 0),
                    height=int(item.get("height") or 0),
                    bandwidth=int(item.get("bandwidth") or 0),
                    quality_label=str(item.get("fb_quality_label") or ""),
                    html_pos=idx,
                )
            )
    return candidates


def distance_to_video_id(pos: int, id_positions: list[int]) -> int:
    if not id_positions:
        return pos
    # Prefer candidates appearing shortly after a video_id occurrence, else nearest absolute distance.
    after = [pos - p for p in id_positions if 0 <= pos - p <= 120_000]
    if after:
        return min(after)
    return min(abs(pos - p) for p in id_positions) + 200_000


def extract_title(html_text: str) -> str:
    for pat in (
        r'property="og:title"\s+content="([^"]+)"',
        r'content="([^"]+)"\s+property="og:title"',
        r"<title>([^<]+)</title>",
    ):
        m = re.search(pat, html_text)
        if m:
            title = html_lib.unescape(m.group(1)).strip()
            if title and title.lower() != "facebook":
                return title
    return ""


def extract_all_candidates(
    html_text: str, video_id: str | None
) -> tuple[list[StreamCandidate], list[StreamCandidate], list[StreamCandidate]]:
    id_positions = [m.start() for m in re.finditer(re.escape(video_id), html_text)] if video_id else []

    # 1. DASH manifests (group by html_pos so video + audio come from the SAME reel/video block)
    dash_groups: list[tuple[int, int, list[StreamCandidate]]] = []
    for pos, xml_txt in find_json_string_values(html_text, "dash_manifest_xml_string"):
        streams = parse_dash_xml_candidates(xml_txt, pos)
        if streams:
            dash_groups.append((distance_to_video_id(pos, id_positions), pos, streams))

    if not dash_groups:
        json_streams = parse_dash_json_candidates(html_text)
        by_pos: dict[int, list[StreamCandidate]] = {}
        for c in json_streams:
            by_pos.setdefault(c.html_pos, []).append(c)
        for pos, streams in by_pos.items():
            dash_groups.append((distance_to_video_id(pos, id_positions), pos, streams))

    dash_groups.sort(key=lambda item: (item[0], item[1]))
    chosen_dash = dash_groups[0][2] if dash_groups else []
    dash_videos = [c for c in chosen_dash if c.kind == "video"]
    dash_audios = [c for c in chosen_dash if c.kind == "audio"]

    # 2. Progressive URLs
    prog_candidates: list[StreamCandidate] = []
    prog_priority = [
        ("browser_native_hd_url", "hd", 2),
        ("playable_url_quality_hd", "hd", 2),
        ("browser_native_sd_url", "sd", 1),
        ("playable_url", "sd", 1),
    ]
    seen_urls: set[str] = set()
    for key, label, tier in prog_priority:
        matches = find_json_string_values(html_text, key)
        matches.sort(key=lambda item: (distance_to_video_id(item[0], id_positions), item[0]))
        for pos, url in matches:
            if not is_allowed_media_url(url) or url in seen_urls:
                continue
            seen_urls.add(url)
            prog_candidates.append(
                StreamCandidate(
                    source="progressive",
                    kind="muxed",
                    url=url,
                    mime_type="video/mp4",
                    codecs="h264+aac",
                    bandwidth=tier,
                    quality_label=f"{key} ({label})",
                    html_pos=pos,
                )
            )
            break

    return dash_videos, dash_audios, prog_candidates


def pick_best_video(
    dash_videos: list[StreamCandidate],
    prefer_h264: bool,
) -> StreamCandidate | None:
    if not dash_videos:
        return None
    if prefer_h264:
        h264_only = [c for c in dash_videos if c.codecs.lower().startswith("avc")]
        if h264_only:
            return max(h264_only, key=lambda c: (c.height * c.width, c.bandwidth))
    return max(dash_videos, key=lambda c: (c.height * c.width, c.bandwidth))


def pick_best_audio(dash_audios: list[StreamCandidate]) -> StreamCandidate | None:
    if not dash_audios:
        return None
    return max(dash_audios, key=lambda c: c.bandwidth)


def download_file(url: str, dest: Path, curl_bin: str) -> None:
    cmd = [
        curl_bin,
        "-fsSL",
        "--retry",
        "2",
        "--retry-delay",
        "1",
        "--connect-timeout",
        "15",
        "--max-time",
        "600",
        "-A",
        DESKTOP_UA,
        "-o",
        str(dest),
        url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Download failed (rc={proc.returncode}): {proc.stderr.strip()}")
    if not dest.is_file() or dest.stat().st_size == 0:
        raise RuntimeError(f"Downloaded file is empty: {dest}")


def run_ffprobe(path: Path, ffprobe_bin: str) -> dict[str, Any]:
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-show_entries",
        "format=duration,size,bit_rate",
        "-show_entries",
        "stream=index,codec_type,codec_name,width,height,r_frame_rate,bit_rate,channels,sample_rate",
        "-of",
        "json",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def verify_decode(path: Path, ffmpeg_bin: str) -> None:
    for extra in (["-t", "3"], ["-sseof", "-3"]):
        cmd = [ffmpeg_bin, "-v", "error", *extra, "-i", str(path), "-f", "null", "-"]
        if extra == ["-t", "3"]:
            cmd = [ffmpeg_bin, "-v", "error", "-i", str(path), "-t", "3", "-f", "null", "-"]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"Decode integrity check failed ({extra}): {proc.stderr.strip()}")


def default_output_dir() -> Path:
    cwd = Path.cwd().resolve()
    try:
        cwd.relative_to(WD_BLACK_ROOT.resolve())
        return cwd / "data" / "downloads"
    except ValueError:
        return WD_BLACK_TEMP / "fb-downloads"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Download Facebook videos/Reels at highest quality strictly onto WD_BLACK."
    )
    parser.add_argument("url", nargs="?", help="Facebook Reel, Watch, Video, or fb.watch URL")
    parser.add_argument(
        "-o",
        "--output",
        help="Output .mp4 path or directory (MUST be under /Volumes/WD_BLACK/)",
    )
    parser.add_argument(
        "--html-file",
        help="Optional saved HTML file (e.g. from logged-in Chrome for private/group videos)",
    )
    parser.add_argument(
        "--prefer-h264",
        action="store_true",
        help="Prefer H.264 stream (DASH avc1 or progressive HD) over AV1 for maximum player compatibility",
    )
    parser.add_argument(
        "--transcode-h264",
        action="store_true",
        help="Download highest resolution (e.g. 1080p AV1) and transcode video to H.264 (libx264) while copying audio",
    )
    parser.add_argument(
        "--probe-only",
        action="store_true",
        help="Inspect available streams and exit without downloading",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON output",
    )
    args = parser.parse_args()

    if not args.url and not args.html_file:
        parser.error("Provide a Facebook URL or --html-file.")

    try:
        ensure_wd_black_mounted()
        if args.output and not args.probe_only:
            ensure_on_wd_black(Path(args.output))
        curl_bin = find_binary("curl")
        ffmpeg_bin = find_binary("ffmpeg")
        ffprobe_bin = find_binary("ffprobe")
    except RuntimeError as exc:
        fail(str(exc), code=2, as_json=args.json)

    tmp_dir = Path(tempfile.mkdtemp(prefix="fb_dl_", dir=str(WD_BLACK_TEMP)))
    part_path: Path | None = None
    try:
        final_url = ""
        if args.html_file:
            html_path = Path(args.html_file).expanduser().resolve()
            if not html_path.is_file():
                fail(f"HTML file not found: {html_path}", code=2, as_json=args.json)
            html_text = html_path.read_text(encoding="utf-8", errors="ignore")
            final_url = args.url or ""
        else:
            try:
                norm_url = normalize_input_url(args.url)
            except ValueError as exc:
                fail(str(exc), code=2, as_json=args.json)
            try:
                html_text, final_url = fetch_html(norm_url, tmp_dir / "page.html", curl_bin)
            except RuntimeError as exc:
                fail(str(exc), code=4, as_json=args.json)

        video_id = extract_video_id(final_url or (args.url or ""), html_text)
        title = extract_title(html_text)
        dash_videos, dash_audios, prog_candidates = extract_all_candidates(html_text, video_id)

        if not dash_videos and not prog_candidates:
            fail(
                "No video streams found in page HTML (AUTH_REQUIRED_OR_UNAVAILABLE: "
                "video may be private, inside a closed group, deleted, or behind a login wall).",
                code=3,
                as_json=args.json,
                extra={"status": "AUTH_REQUIRED_OR_UNAVAILABLE", "final_url": final_url, "video_id": video_id},
            )

        if args.probe_only:
            payload = {
                "ok": True,
                "mode": "probe",
                "final_url": final_url,
                "video_id": video_id,
                "title": title,
                "dash_videos": [
                    {k: v for k, v in asdict(c).items() if k != "url"} for c in dash_videos
                ],
                "dash_audios": [
                    {k: v for k, v in asdict(c).items() if k != "url"} for c in dash_audios
                ],
                "progressive": [
                    {k: v for k, v in asdict(c).items() if k != "url"} for c in prog_candidates
                ],
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(f"Title: {title or '(untitled)'}")
                print(f"Video ID: {video_id or '(unknown)'} | URL: {final_url}")
                print(f"DASH videos ({len(dash_videos)}):")
                for c in dash_videos:
                    print(f"  - {c.width}x{c.height} {c.codecs} bw={c.bandwidth} ({c.quality_label or c.source})")
                print(f"DASH audios ({len(dash_audios)}):")
                for c in dash_audios:
                    print(f"  - {c.codecs} bw={c.bandwidth}")
                print(f"Progressive ({len(prog_candidates)}):")
                for c in prog_candidates:
                    print(f"  - {c.quality_label}")
            return

        # Choose download strategy
        use_progressive = False
        chosen_video: StreamCandidate | None = None
        chosen_audio: StreamCandidate | None = None

        if args.prefer_h264 and not args.transcode_h264:
            h264_dash = [c for c in dash_videos if c.codecs.lower().startswith("avc")]
            if h264_dash:
                chosen_video = pick_best_video(h264_dash, prefer_h264=True)
                chosen_audio = pick_best_audio(dash_audios)
            elif prog_candidates:
                use_progressive = True
                chosen_video = prog_candidates[0]
            else:
                chosen_video = pick_best_video(dash_videos, prefer_h264=False)
                chosen_audio = pick_best_audio(dash_audios)
        elif dash_videos:
            chosen_video = pick_best_video(dash_videos, prefer_h264=False)
            chosen_audio = pick_best_audio(dash_audios)
        else:
            use_progressive = True
            chosen_video = prog_candidates[0]

        assert chosen_video is not None

        # Determine final output path (strictly under /Volumes/WD_BLACK/)
        tag_id = video_id or "video"
        if use_progressive:
            suffix = "hd_h264" if "hd" in chosen_video.quality_label else "sd"
        else:
            res_tag = f"{chosen_video.height}p" if chosen_video.height else "best"
            suffix = f"{res_tag}_h264" if args.transcode_h264 else res_tag
        default_name = f"facebook_video_{tag_id}_{suffix}.mp4"

        if args.output:
            out_arg = Path(args.output)
            if out_arg.suffix.lower() == ".mp4":
                final_path = ensure_on_wd_black(out_arg)
            else:
                final_path = ensure_on_wd_black(out_arg / default_name)
        else:
            final_path = ensure_on_wd_black(default_output_dir() / default_name)

        final_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = final_path.with_suffix(".mp4.part")

        if use_progressive:
            download_file(chosen_video.url, part_path, curl_bin)
        else:
            v_tmp = tmp_dir / "video.mp4"
            download_file(chosen_video.url, v_tmp, curl_bin)
            ff_cmd = [ffmpeg_bin, "-y", "-v", "warning", "-i", str(v_tmp)]
            if chosen_audio is not None:
                a_tmp = tmp_dir / "audio.m4a"
                download_file(chosen_audio.url, a_tmp, curl_bin)
                ff_cmd.extend(["-i", str(a_tmp)])

            if args.transcode_h264:
                ff_cmd.extend(["-c:v", "libx264", "-crf", "20", "-preset", "medium", "-pix_fmt", "yuv420p"])
                if chosen_audio is not None:
                    ff_cmd.extend(["-c:a", "copy"])
            else:
                ff_cmd.extend(["-c", "copy"])

            ff_cmd.extend(["-movflags", "+faststart", "-f", "mp4", str(part_path)])
            proc = subprocess.run(ff_cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                raise RuntimeError(f"ffmpeg mux failed: {proc.stderr.strip()}")

        probe = run_ffprobe(part_path, ffprobe_bin)
        streams = probe.get("streams", [])
        v_streams = [s for s in streams if s.get("codec_type") == "video"]
        a_streams = [s for s in streams if s.get("codec_type") == "audio"]
        if not v_streams:
            raise RuntimeError("Output file has no video stream.")

        verify_decode(part_path, ffmpeg_bin)
        os.replace(part_path, final_path)
        part_path = None

        fmt = probe.get("format", {})
        v0 = v_streams[0]
        a0 = a_streams[0] if a_streams else None
        result = {
            "ok": True,
            "path": str(final_path),
            "title": title,
            "video_id": video_id,
            "final_url": final_url,
            "strategy": "progressive" if use_progressive else ("dash_transcode_h264" if args.transcode_h264 else "dash_copy"),
            "width": v0.get("width"),
            "height": v0.get("height"),
            "video_codec": v0.get("codec_name"),
            "fps": v0.get("r_frame_rate"),
            "audio_codec": a0.get("codec_name") if a0 else None,
            "audio_channels": a0.get("channels") if a0 else 0,
            "audio_sample_rate": a0.get("sample_rate") if a0 else None,
            "duration_seconds": float(fmt.get("duration") or 0.0),
            "size_bytes": int(fmt.get("size") or final_path.stat().st_size),
        }
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            size_mb = result["size_bytes"] / (1024 * 1024)
            print(f"Saved: {result['path']}")
            if title:
                print(f"Title: {title}")
            print(
                f"Video: {result['width']}x{result['height']} ({result['video_codec']}, {result['fps']} fps)"
                f" | Audio: {result['audio_codec'] or 'none'}"
                f" | Duration: {result['duration_seconds']:.1f}s"
                f" | Size: {size_mb:.2f} MiB"
            )
    except RuntimeError as exc:
        fail(str(exc), code=4, as_json=args.json)
    finally:
        if part_path is not None and part_path.exists():
            part_path.unlink(missing_ok=True)
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
