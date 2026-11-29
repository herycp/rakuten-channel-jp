import argparse
from datetime import date, datetime, timedelta, timezone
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


def pick_url(item: dict, keys: list[str], fallback: str = "") -> str:
    for key in keys:
        val = clean_text(item.get(key))
        if val.startswith(("http://", "https://")):
            return val
    return fallback


def parse_iso_dt(iso_str: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso_str)
    except (ValueError, TypeError):
        return None


def is_vod_enabled(prog: dict) -> bool:
    return prog.get("vodStatus") in (1, "1", True)


def get_window_dates(anchor_str: str = "", past_days: int = 7, future_days: int = 1) -> list[date]:
    anchor = date.fromisoformat(anchor_str.strip()) if anchor_str else datetime.now(JST).date()
    return [anchor + timedelta(days=offset) for offset in range(-abs(past_days), abs(future_days) + 1)]


def build_stream_url(
    vod_url: str,
    referer: str = DEFAULT_REFERER,
    user_agent: str = DEFAULT_USER_AGENT,
) -> str:
    if not vod_url:
        return ""
    if "|" in vod_url:
        return vod_url
    return f"{vod_url}|Referer={referer}&User-Agent={user_agent}"


def build_license_key(license_url: str, referer: str = DEFAULT_REFERER) -> str:
    if not license_url:
        return ""
    if "|R{SSM}|" in license_url:
        return license_url
    if "Content-Type=" not in license_url:
        return f"{license_url}|Content-Type=application/octet-stream&Referer={referer}|R{{SSM}}|"
    return f"{license_url}|R{{SSM}}|"


def extract_vod_stream_url(item: dict) -> str:
    for key in ("_vodUrl", "vodUrl", "streamUrl", "hlsUrl", "playUrl", "url"):
        val = clean_text(item.get(key))
        if val.startswith(("http://", "https://")):
            return val
    return ""


def extract_vod_drm(vod_item: dict, vod_url: str) -> dict:
    cached_drm = vod_item.get("_drm")
    if isinstance(cached_drm, dict) and cached_drm.get("has_drm"):
        lic_key = clean_text(cached_drm.get("licenseKey"))
        if not lic_key and cached_drm.get("licenseUrl"):
            lic_key = build_license_key(clean_text(cached_drm.get("licenseUrl")))
        return {
            "has_drm": True,
            "license_key": lic_key,
            "manifest_type": "mpd" if ".mpd" in vod_url.lower() else "hls",
        }

    drm_raw = vod_item.get("drm")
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
        or ("hls-drm" in vod_url.lower())
        or ("/drm/" in vod_url.lower())
    )

    if not is_drm_stream:
        return {"has_drm": False, "license_key": "", "manifest_type": "hls"}

    license_url = direct_lic_url
    if not license_url and widevine_token:
        license_url = (
            f"https://widevine-dash.ezdrm.com/proxy?pX={urllib.parse.quote(px)}"
            f"&token={urllib.parse.quote(widevine_token)}"
        )

    return {
        "has_drm": True,
        "license_key": build_license_key(license_url) if license_url else "",
        "manifest_type": "mpd" if ".mpd" in vod_url.lower() else "hls",
    }


def load_json_if_exists(path: str) -> dict | None:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def build_vod_m3u(
    cache_dir: str,
    window_dates: list[date],
    epg_url: str = "",
    group_mode: str = "channel",
) -> tuple[str, int, int, int]:
    window_start_jst = datetime.combine(window_dates[0], datetime.min.time(), tzinfo=JST)
    window_end_jst = datetime.combine(window_dates[-1] + timedelta(days=1), datetime.min.time(), tzinfo=JST)

    channels_meta: dict[str, dict] = {}
    vod_entries_by_key: dict[tuple[str, str], dict] = {}
    missing_vod_cache = 0

    for day in window_dates:
        day_file = os.path.join(cache_dir, f"programs_{day.isoformat()}.json")
        payload = load_json_if_exists(day_file)
        if not payload:
            continue

        for ch in payload.get("data") or []:
            if not isinstance(ch, dict):
                continue
            ch_id = clean_text(ch.get("id"))
            ch_title = clean_text(ch.get("title")) or ch_id
            ch_logo = pick_url(ch, ["thumbnailUrl", "altThumbnailUrl", "posterUrl"])
            ch_genre = clean_text(ch.get("genreName")) or "Rakuten VOD"

            try:
                ch_order = int(ch.get("order"))
            except (ValueError, TypeError):
                ch_order = 999999

            if ch_id:
                meta = channels_meta.setdefault(
                    ch_id,
                    {
                        "id": ch_id,
                        "title": ch_title,
                        "logo": ch_logo,
                        "genre": ch_genre,
                        "order": ch_order,
                    },
                )
                if ch_title and meta["title"] == ch_id:
                    meta["title"] = ch_title
                if ch_logo and not meta["logo"]:
                    meta["logo"] = ch_logo
                if ch_order < meta["order"]:
                    meta["order"] = ch_order

            for prog in ch.get("programs") or []:
                if not isinstance(prog, dict) or not is_vod_enabled(prog):
                    continue

                p_ch_id = clean_text(prog.get("channelId")) or ch_id
                prog_id = clean_text(prog.get("id"))
                start_raw = clean_text(prog.get("start"))
                end_raw = clean_text(prog.get("end"))
                if not p_ch_id or not prog_id or not start_raw or not end_raw:
                    continue

                dt_start = parse_iso_dt(start_raw)
                dt_end = parse_iso_dt(end_raw)
                if not dt_start or not dt_end:
                    continue

                dt_start_jst = dt_start.astimezone(JST)
                dt_end_jst = dt_end.astimezone(JST)
                if dt_end_jst <= window_start_jst or dt_start_jst >= window_end_jst:
                    continue

                vod_file = os.path.join(cache_dir, f"vod_{prog_id}.json")
                vod_item = load_json_if_exists(vod_file)
                if not vod_item:
                    missing_vod_cache += 1
                    continue

                vod_url = extract_vod_stream_url(vod_item)
                if not vod_url:
                    continue

                drm_info = extract_vod_drm(vod_item, vod_url)
                playable_url = clean_text(vod_item.get("_playableUrl")) or build_stream_url(vod_url)
                prog_title = clean_text(prog.get("title")) or clean_text(vod_item.get("title")) or f"VOD {prog_id}"
                prog_logo = pick_url(
                    vod_item,
                    ["thumbnailUrl", "posterUrl"],
                    fallback=pick_url(prog, ["thumbnailUrl", "posterUrl"], fallback=ch_logo),
                )

                channels_meta.setdefault(
                    p_ch_id,
                    {
                        "id": p_ch_id,
                        "title": p_ch_id,
                        "logo": ch_logo,
                        "genre": ch_genre,
                        "order": ch_order,
                    },
                )

                slot_key = (p_ch_id, dt_start_jst.isoformat())
                vod_entries_by_key[slot_key] = {
                    "ch_id": p_ch_id,
                    "prog_id": prog_id,
                    "title": prog_title,
                    "logo": prog_logo,
                    "dt_start": dt_start_jst,
                    "dt_end": dt_end_jst,
                    "playable_url": playable_url,
                    "drm": drm_info,
                }

    def entry_sort_key(item: dict) -> tuple[int, int, str, datetime]:
        meta = channels_meta.get(item["ch_id"], {})
        ch_order = meta.get("order", 999999)
        raw_ch = item["ch_id"]
        ch_num = int(raw_ch) if raw_ch.isdigit() else 999999
        return (ch_order, ch_num, raw_ch, item["dt_start"])

    sorted_entries = sorted(vod_entries_by_key.values(), key=entry_sort_key)

    lines: list[str] = []
    if epg_url:
        lines.append(f'#EXTM3U x-tvg-url="{escape_attr(epg_url)}"')
    else:
        lines.append("#EXTM3U")

    drm_count = 0
    for item in sorted_entries:
        ch_meta = channels_meta.get(item["ch_id"], {})
        ch_name = ch_meta.get("title") or item["ch_id"]
        stamp = item["dt_start"].strftime("%m/%d %H:%M")
        display_title = f"[{stamp}] {item['title']}"

        if group_mode == "vod":
            group_title = "Rakuten VOD / Catchup"
        else:
            group_title = f"VOD - {ch_name}"

        extinf_parts = [
            "#EXTINF:-1",
            f'tvg-id="{escape_attr(item["ch_id"])}"',
            f'tvg-name="{escape_attr(display_title)}"',
        ]
        if item["logo"]:
            extinf_parts.append(f'tvg-logo="{escape_attr(item["logo"])}"')
        extinf_parts.append(f'group-title="{escape_attr(group_title)}"')

        lines.append(f"{' '.join(extinf_parts)},{display_title}")

        drm_info = item["drm"]
        if drm_info["has_drm"]:
            drm_count += 1
            lines.append("#KODIPROP:inputstream=inputstream.adaptive")
            lines.append(f"#KODIPROP:inputstream.adaptive.manifest_type={drm_info['manifest_type']}")
            lines.append("#KODIPROP:inputstream.adaptive.license_type=com.widevine.alpha")
            if drm_info["license_key"]:
                lines.append(f"#KODIPROP:inputstream.adaptive.license_key={drm_info['license_key']}")

        lines.append(item["playable_url"])
        lines.append("")

    return "\n".join(lines).strip() + "\n", len(sorted_entries), drm_count, missing_vod_cache


def main():
    parser = argparse.ArgumentParser(description="Generate VOD/Catchup M3U playlist from cached EPG & VOD JSON")
    parser.add_argument("--anchor-date", default="", help="Tanggal acuan YYYY-MM-DD (default: hari ini JST)")
    parser.add_argument("--past-days", type=int, default=7, help="Hari ke belakang (default: 7 -> H-7)")
    parser.add_argument("--future-days", type=int, default=1, help="Hari ke depan (default: 1 -> H+1)")
    parser.add_argument("--cache-dir", default="data/epg_cache", help="Direktori cache jadwal & VOD")
    parser.add_argument("--epg-url", default="", help="URL EPG XML/GZ opsional untuk x-tvg-url")
    parser.add_argument(
        "--group-mode",
        choices=["channel", "vod"],
        default="channel",
        help="Pengelompokan grup M3U: 'channel' (VOD - Nama Channel) atau 'vod' (satu grup)",
    )
    parser.add_argument("--out-m3u", default="rakuten_vod.m3u", help="Path output file M3U VOD")
    args = parser.parse_args()

    window_dates = get_window_dates(args.anchor_date, args.past_days, args.future_days)
    m3u_content, total_items, drm_items, missing_cache = build_vod_m3u(
        cache_dir=args.cache_dir,
        window_dates=window_dates,
        epg_url=args.epg_url.strip(),
        group_mode=args.group_mode,
    )

    out_dir = os.path.dirname(args.out_m3u)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    with open(args.out_m3u, "w", encoding="utf-8") as f:
        f.write(m3u_content)

    print(
        f"[DONE] {args.out_m3u} ({total_items} acara VOD, DRM: {drm_items}"
        f"{f', belum ter-cache: {missing_cache}' if missing_cache else ''})"
    )


if __name__ == "__main__":
    main()
  
