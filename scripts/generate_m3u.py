import argparse
from datetime import datetime, timedelta, timezone
import gzip
import html
import json
import os
import re
import urllib.parse
import urllib.request

from translator import (
    EpgTranslator,
    load_name_map_file,
    resolve_channel_name,
    resolve_group_name,
)

JST = timezone(timedelta(hours=9))

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)
DEFAULT_REFERER = "https://channel.rakuten.co.jp/"
EZDRM_PX = "97B7F0"
VODS_API_URL = "https://backendapi.channel.rakuten.co.jp/platform/content/vods?platform=WEB"
DEFAULT_CATCHUP_DAYS = 7
DEFAULT_CATCHUP_TYPE = "default"
DEFAULT_PROXY_BASE_URL = "https://obnoxious-elysia-herycp-161a17d4.koyeb.app"
DEFAULT_CATCHUP_PATH = "/api/rakuten/catchup?channelId={channelId}&start={utc}"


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


def build_proxy_catchup_source(proxy_base_url: str, catchup_path: str = DEFAULT_CATCHUP_PATH) -> str:
    base = (proxy_base_url or DEFAULT_PROXY_BASE_URL).strip().rstrip("/")
    path = (catchup_path or DEFAULT_CATCHUP_PATH).strip()
    if not path.startswith("/"):
        path = "/" + path
    return f"{base}{path}"


def load_cached_programs(cache_dir: str, date_str: str) -> dict:
    gz_file = os.path.join(cache_dir, f"programs_{date_str}.json.gz")
    if os.path.isfile(gz_file):
        with gzip.open(gz_file, "rt", encoding="utf-8") as f:
            return json.load(f)

    raw_file = os.path.join(cache_dir, f"programs_{date_str}.json")
    if os.path.isfile(raw_file):
        with open(raw_file, "r", encoding="utf-8") as f:
            return json.load(f)

    raise FileNotFoundError(
        f"File cache tidak ditemukan: {gz_file} atau {raw_file}. Jalankan script generate EPG terlebih dahulu."
    )


def parse_vod_payload(vod_payload: dict) -> dict[str, dict]:
    """Mengembalikan mapping {channel_id: info_catchup} untuk channel yang punya VOD aktif."""
    data = vod_payload.get("data")
    if not isinstance(data, list):
        return {}

    catchup_map: dict[str, dict] = {}

    for entry in data:
        if not isinstance(entry, dict):
            continue
        ch_id = clean_text(entry.get("id"))
        if not ch_id:
            continue

        vods = entry.get("vods")
        if not isinstance(vods, list) or not vods:
            continue

        active_vods: list[dict] = []
        for v in vods:
            if not isinstance(v, dict):
                continue
            vod_url = pick_url(v, ["vodUrl", "manifestUrl", "url"])
            status = v.get("vodStatus")
            if not vod_url or status == 0:
                continue
            active_vods.append(v)

        if not active_vods:
            continue

        catchup_map[ch_id] = {
            "has_catchup": True,
            "days": DEFAULT_CATCHUP_DAYS,
            "vod_count": len(active_vods),
            "sample_vod_url": pick_url(active_vods[0], ["vodUrl", "manifestUrl", "url"]),
        }

    return catchup_map


def fetch_vod_catchup_map(
    vods_url: str = VODS_API_URL,
    vods_json_path: str = "",
    timeout: int = 20,
) -> dict[str, dict]:
    if vods_json_path:
        with open(vods_json_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        return parse_vod_payload(payload)

    req = urllib.request.Request(
        vods_url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": DEFAULT_REFERER,
            "Accept": "application/json, text/plain, */*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        payload = json.loads(raw)
        return parse_vod_payload(payload)
    except Exception as exc:
        print(f"[WARN] Gagal mengambil VOD catchup API ({exc}). Lanjut tanpa catchup.")
        return {}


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


def format_catchup_source(
    template: str,
    ch_id: str,
    manifest_url: str,
    pipe_headers: bool = False,
    referer: str = DEFAULT_REFERER,
    user_agent: str = DEFAULT_USER_AGENT,
) -> str:
    if not template:
        return ""
    encoded_ch = urllib.parse.quote(ch_id, safe="")
    source = template.replace("{channelId}", encoded_ch)
    source = source.replace("{tvg-id}", encoded_ch)
    source = source.replace("{manifest_url}", urllib.parse.quote(manifest_url, safe=""))
    if pipe_headers and "|" not in source:
        source = f"{source}|Referer={referer}&User-Agent={user_agent}"
    return source


def build_license_key(license_url: str, referer: str = DEFAULT_REFERER) -> str:
    if not license_url:
        return ""
    if "|R{SSM}|" in license_url:
        return license_url
    if "Content-Type=" not in license_url:
        return f"{license_url}|Content-Type=application/octet-stream&Referer={referer}|R{{SSM}}|"
    return f"{license_url}|R{{SSM}}|"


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


def build_m3u(
    payload: dict,
    epg_url: str = "",
    translator: EpgTranslator | None = None,
    channel_overrides: dict[str, str] | None = None,
    group_overrides: dict[str, str] | None = None,
    bilingual_names: bool = True,
    catchup_map: dict[str, dict] | None = None,
    catchup_mode: str = DEFAULT_CATCHUP_TYPE,
    catchup_source_template: str = "",
    catchup_pipe_headers: bool = False,
    default_catchup_days: int = DEFAULT_CATCHUP_DAYS,
) -> tuple[str, int, int, int]:
    data = payload.get("data")
    if not isinstance(data, list):
        raise ValueError("Struktur JSON tidak valid: field 'data' bukan list.")

    catchup_map = catchup_map or {}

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
    catchup_count = 0

    for ch in sorted_chs:
        ch_id = clean_text(ch.get("id"))
        if ch_id and ch_id in seen_ids:
            continue
        if ch_id:
            seen_ids.add(ch_id)

        raw_title = clean_text(ch.get("title")) or ch_id or "Unknown Channel"
        raw_group = clean_text(ch.get("genreName")) or "Rakuten Channel"

        title = resolve_channel_name(
            original_title=raw_title,
            channel_id=ch_id,
            channel_overrides=channel_overrides,
            translator=translator,
            bilingual=bilingual_names,
        )
        group_title = resolve_group_name(
            original_group=raw_group,
            group_overrides=group_overrides,
            translator=translator,
            bilingual=bilingual_names,
            fallback="Rakuten Channel",
        )

        logo_url = pick_url(ch, ["thumbnailUrl", "altThumbnailUrl"])
        manifest_url = pick_url(ch, ["manifestUrl", "streamUrl", "url"])
        stream_line = build_stream_url(manifest_url)
        drm_info = extract_drm_info(ch, manifest_url)

        catchup_info = catchup_map.get(ch_id) if ch_id else None
        has_catchup = bool(
            catchup_info
            and catchup_info.get("has_catchup")
            and catchup_source_template
        )

        extinf_parts = ["#EXTINF:-1"]
        if ch_id:
            extinf_parts.append(f'tvg-id="{escape_attr(ch_id)}"')
        extinf_parts.append(f'tvg-name="{escape_attr(title)}"')
        if logo_url:
            extinf_parts.append(f'tvg-logo="{escape_attr(logo_url)}"')
        extinf_parts.append(f'group-title="{escape_attr(group_title)}"')

        if has_catchup:
            catchup_count += 1
            catchup_source = format_catchup_source(
                template=catchup_source_template,
                ch_id=ch_id,
                manifest_url=manifest_url,
                pipe_headers=catchup_pipe_headers,
            )
            extinf_parts.append(f'catchup="{escape_attr(catchup_mode)}"')
            extinf_parts.append(f'catchup-days="{int(default_catchup_days)}"')
            extinf_parts.append(f'catchup-source="{escape_attr(catchup_source)}"')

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

    return "\n".join(lines).strip() + "\n", ch_count, drm_count, catchup_count


def main():
    parser = argparse.ArgumentParser(
        description="Generate M3U playlist with DRM, proxy catchup/archive & bilingual channel/group names"
    )
    parser.add_argument("--date", default="", help="Tanggal YYYY-MM-DD (default: hari ini JST)")
    parser.add_argument("--cache-dir", default="data/epg_cache", help="Direktori cache JSON/GZ harian")
    parser.add_argument("--epg-url", default="", help="URL EPG XML/GZ opsional untuk x-tvg-url")
    parser.add_argument("--out-m3u", default="rakuten.m3u", help="Path output file M3U")
    parser.add_argument("--name-map", default="", help="Path JSON override manual channel/group (opsional)")
    parser.add_argument("--translate-cache", default="", help="Path cache terjemahan JSON")
    parser.add_argument("--translate-delay", type=float, default=1.0, help="Jeda detik antar request Google Translate")
    parser.add_argument("--no-auto-translate", action="store_true", help="Gunakan hanya override & cache tanpa memanggil API")
    parser.add_argument("--no-rename", action="store_true", help="Biarkan nama channel & group asli tanpa format dwibahasa")
    parser.add_argument("--vods-url", default=VODS_API_URL, help="Endpoint API VOD/catchup Rakuten")
    parser.add_argument("--vods-json", default="", help="Path file JSON VOD lokal (opsional, untuk override API)")
    parser.add_argument("--no-catchup", action="store_true", help="Nonaktifkan penambahan atribut catchup/archive")
    parser.add_argument(
        "--proxy-url",
        default=DEFAULT_PROXY_BASE_URL,
        help=f"Base URL server proxy Koyeb (default: {DEFAULT_PROXY_BASE_URL})",
    )
    parser.add_argument(
        "--catchup-path",
        default=DEFAULT_CATCHUP_PATH,
        help=f"Path & query template catchup di proxy (default: {DEFAULT_CATCHUP_PATH})",
    )
    parser.add_argument(
        "--catchup-mode",
        default=DEFAULT_CATCHUP_TYPE,
        help=f"Tipe catchup OTT Navigator (default: {DEFAULT_CATCHUP_TYPE})",
    )
    parser.add_argument(
        "--catchup-source",
        default="",
        help="Override penuh template catchup-source (jika kosong, dirakit dari --proxy-url + --catchup-path)",
    )
    parser.add_argument(
        "--catchup-pipe-headers",
        action="store_true",
        help="Sertakan |Referer=...&User-Agent=... pada catchup-source",
    )
    parser.add_argument(
        "--catchup-days",
        type=int,
        default=DEFAULT_CATCHUP_DAYS,
        help=f"Jumlah hari catchup (default: {DEFAULT_CATCHUP_DAYS})",
    )
    args = parser.parse_args()

    target_date = args.date.strip() if args.date.strip() else datetime.now(JST).date().isoformat()
    payload = load_cached_programs(cache_dir=args.cache_dir, date_str=target_date)

    catchup_source_template = (
        args.catchup_source.strip()
        or build_proxy_catchup_source(args.proxy_url.strip(), args.catchup_path.strip())
    )

    catchup_map: dict[str, dict] = {}
    if not args.no_catchup:
        catchup_map = fetch_vod_catchup_map(
            vods_url=args.vods_url.strip() or VODS_API_URL,
            vods_json_path=args.vods_json.strip(),
        )

    translate_cache = args.translate_cache.strip() or os.path.join(args.cache_dir, "epg_translate_cache.json")
    channel_overrides, group_overrides = load_name_map_file(args.name_map.strip())
    translator = EpgTranslator(
        cache_path=translate_cache,
        delay_sec=args.translate_delay,
        enabled=(not args.no_auto_translate) and (not args.no_rename),
    )

    try:
        m3u_content, ch_count, drm_count, catchup_count = build_m3u(
            payload,
            epg_url=args.epg_url.strip(),
            translator=translator,
            channel_overrides=channel_overrides,
            group_overrides=group_overrides,
            bilingual_names=not args.no_rename,
            catchup_map=catchup_map,
            catchup_mode=args.catchup_mode.strip() or DEFAULT_CATCHUP_TYPE,
            catchup_source_template=catchup_source_template,
            catchup_pipe_headers=args.catchup_pipe_headers,
            default_catchup_days=max(1, args.catchup_days),
        )
    finally:
        translator.save_cache(force=True)

    out_dir = os.path.dirname(args.out_m3u)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    with open(args.out_m3u, "w", encoding="utf-8") as f:
        f.write(m3u_content)

    print(
        f"[DONE] {args.out_m3u} ({ch_count} channel, DRM: {drm_count}, "
        f"Catchup: {catchup_count} [{max(1, args.catchup_days)}d], tanggal {target_date} JST)"
    )


if __name__ == "__main__":
    main()