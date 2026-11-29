import argparse
from datetime import datetime, timedelta, timezone
import html
import json
import os
import re
import urllib.parse

JST = timezone(timedelta(hours=9))

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)
DEFAULT_REFERER = "https://channel.rakuten.co.jp/"
EZDRM_PX = "97B7F0"


def clean_text(val: object) -> str:
    if val is None:
        return ""
    text = html.unescape(str(val))
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def escape_attr(val: str) -> str:
    return val.replace('"', "&quot;").replace("\n", " ").replace("\r", " ").strip()


def pick_url(item: dict, keys: list[str]) -> str:
    for key in keys:
        val = clean_text(item.get(key))
        if val.startswith(("http://", "https://")):
            return val
    return ""


def load_cached_programs(cache_dir: str, date_str: str) -> dict:
    cache_file = os.path.join(cache_dir, f"programs_{date_str}.json")
    if not os.path.isfile(cache_file):
        raise FileNotFoundError(
            f"File cache tidak ditemukan: {cache_file}. Jalankan script generate EPG terlebih dahulu."
        )
    with open(cache_file, "r", encoding="utf-8") as f:
        return json.load(f)


def build_stream_url(
    manifest_url: str,
    referer: str = DEFAULT_REFERER,
    user_agent: str = DEFAULT_USER_AGENT,
) -> str:
    if not manifest_url:
        return ""
    if "|" in manifest_url:
        return manifest_url
    return f"{manifest_url}|Referer={referer}&User-Agent={user_agent}"


def build_license_key(license_url: str, referer: str = DEFAULT_REFERER) -> str:
    if not license_url:
        return ""
    if "|R{SSM}|" in license_url:
        return license_url
    sep = "&" if "?" in license_url else "?"
    if "Content-Type=" not in license_url:
        return f"{license_url}|Content-Type=application/octet-stream&Referer={referer}|R{{SSM}}|"
    return f"{license_url}{sep if False else ''}|R{{SSM}}|"


def extract_drm_info(ch: dict, manifest_url: str) -> dict:
    drm_raw = ch.get("drm")
    drm_dict: dict = drm_raw if isinstance(drm_raw, dict) else {}

    px = clean_text(drm_dict.get("px") or drm_dict.get("pX")) or EZDRM_PX
    widevine_token = ""
    for k in ("widevineToken", "wvToken", "token", "drmToken"):
        val = clean_text(drm_dict.get(k))
        if val:
            widevine_token = val
            break

    direct_lic_url = ""
    for k in ("licenseUrl", "laUrl", "widevineLicenseUrl", "drmUrl"):
        val = clean_text(drm_dict.get(k))
        if val.startswith(("http://", "https://")):
            direct_lic_url = val
            break

    has_drm_obj = bool(
        drm_dict
        or (drm_raw not in (None, False, "", 0) and not isinstance(drm_raw, dict))
    )
    is_drm_stream = (
        has_drm_obj
        or ("hls-drm" in manifest_url.lower())
        or ("/drm/" in manifest_url.lower())
    )

    if not is_drm_stream:
        return {"has_drm": False, "license_key": "", "manifest_type": "hls"}

    license_url = direct_lic_url
    if not license_url and widevine_token:
        license_url = (
            f"https://widevine-dash.ezdrm.com/proxy?pX={urllib.parse.quote(px)}"
            f"&token={urllib.parse.quote(widevine_token)}"
        )

    license_key = build_license_key(license_url) if license_url else ""
    manifest_type = "mpd" if ".mpd" in manifest_url.lower() else "hls"

    return {
        "has_drm": True,
        "license_key": license_key,
        "manifest_type": manifest_type,
    }


def sort_channels(channels: list[dict]) -> list[dict]:
    def key_fn(ch: dict) -> tuple[int, int, int, str]:
        raw_order = ch.get("order")
        try:
            order_val = int(raw_order)
            has_order = 0
        except (ValueError, TypeError):
            order_val = 999999
            has_order = 1

        raw_id = clean_text(ch.get("id"))
        if raw_id.isdigit():
            return (has_order, order_val, int(raw_id), raw_id)
        return (has_order, order_val, 999999, raw_id)

    return sorted(channels, key=key_fn)


def build_m3u(payload: dict, epg_url: str = "") -> tuple[str, int, int]:
    data = payload.get("data")
    if not isinstance(data, list):
        raise ValueError("Struktur JSON tidak valid: field 'data' bukan list.")

    valid_channels: list[dict] = []
    for ch in data:
        if not isinstance(ch, dict):
            continue
        manifest_url = pick_url(ch, ["manifestUrl", "streamUrl", "url"])
        if not manifest_url:
            continue
        valid_channels.append(ch)

    sorted_chs = sort_channels(valid_channels)
    lines: list[str] = []

    if epg_url:
        lines.append(f'#EXTM3U x-tvg-url="{escape_attr(epg_url)}"')
    else:
        lines.append("#EXTM3U")

    seen_ids: set[str] = set()
    ch_count = 0
    drm_count = 0

    for ch in sorted_chs:
        ch_id = clean_text(ch.get("id"))
        if ch_id and ch_id in seen_ids:
            continue
        if ch_id:
            seen_ids.add(ch_id)

        title = clean_text(ch.get("title")) or ch_id or "Unknown Channel"
        group_title = clean_text(ch.get("genreName")) or "Rakuten Channel"
        logo_url = pick_url(ch, ["thumbnailUrl", "altThumbnailUrl"])
        manifest_url = pick_url(ch, ["manifestUrl", "streamUrl", "url"])
        stream_line = build_stream_url(manifest_url)
        drm_info = extract_drm_info(ch, manifest_url)

        extinf_parts = ["#EXTINF:-1"]
        if ch_id:
            extinf_parts.append(f'tvg-id="{escape_attr(ch_id)}"')
        extinf_parts.append(f'tvg-name="{escape_attr(title)}"')
        if logo_url:
            extinf_parts.append(f'tvg-logo="{escape_attr(logo_url)}"')
        extinf_parts.append(f'group-title="{escape_attr(group_title)}"')

        lines.append(f"{' '.join(extinf_parts)},{title}")

        if drm_info["has_drm"]:
            drm_count += 1
            lines.append("#KODIPROP:inputstream=inputstream.adaptive")
            lines.append(f"#KODIPROP:inputstream.adaptive.manifest_type={drm_info['manifest_type']}")
            lines.append("#KODIPROP:inputstream.adaptive.license_type=com.widevine.alpha")
            if drm_info["license_key"]:
                lines.append(f"#KODIPROP:inputstream.adaptive.license_key={drm_info['license_key']}")

        lines.append(stream_line)
        lines.append("")
        ch_count += 1

    return "\n".join(lines).strip() + "\n", ch_count, drm_count


def main():
    parser = argparse.ArgumentParser(description="Generate M3U playlist with DRM support from cached EPG JSON")
    parser.add_argument("--date", default="", help="Tanggal YYYY-MM-DD (default: hari ini JST)")
    parser.add_argument("--cache-dir", default="data/epg_cache", help="Direktori cache JSON harian")
    parser.add_argument("--epg-url", default="", help="URL EPG XML/GZ opsional untuk x-tvg-url")
    parser.add_argument("--out-m3u", default="rakuten.m3u", help="Path output file M3U")
    args = parser.parse_args()

    target_date = args.date.strip() if args.date.strip() else datetime.now(JST).date().isoformat()
    payload = load_cached_programs(cache_dir=args.cache_dir, date_str=target_date)
    m3u_content, ch_count, drm_count = build_m3u(payload, epg_url=args.epg_url.strip())

    out_dir = os.path.dirname(args.out_m3u)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    with open(args.out_m3u, "w", encoding="utf-8") as f:
        f.write(m3u_content)

    print(f"[DONE] {args.out_m3u} ({ch_count} channel, DRM: {drm_count}, tanggal {target_date} JST)")


if __name__ == "__main__":
    main()
