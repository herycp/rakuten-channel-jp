import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request

VOD_DETAIL_API_URL = "https://backendapi.channel.rakuten.co.jp/platform/content/vod"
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


def is_manifest_url(val: str) -> bool:
    if not val.startswith(("http://", "https://")):
        return False
    lower = val.lower()
    return (
        ".m3u8" in lower
        or ".mpd" in lower
        or "/vod/" in lower
        or "manifest" in lower
    )


def extract_vod_stream_url(item: dict) -> str:
    if not isinstance(item, dict):
        return ""
    for key in ("_vodUrl", "vodUrl", "streamUrl", "hlsUrl", "playUrl"):
        val = clean_text(item.get(key))
        if val.startswith(("http://", "https://")):
            return val

    generic_url = clean_text(item.get("url"))
    if is_manifest_url(generic_url):
        return generic_url

    return ""


def is_vod_enabled(prog: dict) -> bool:
    if not isinstance(prog, dict):
        return False

    vod_status = prog.get("vodStatus")
    if vod_status not in (None, False, 0, "0", "", "NONE", "DISABLED", "FALSE"):
        return True

    vod_obj = prog.get("vod")
    if isinstance(vod_obj, dict) and vod_obj:
        return True

    if clean_text(prog.get("vodId")):
        return True

    if extract_vod_stream_url(prog):
        return True

    return False


def get_vod_lookup_id(prog: dict) -> str:
    if not isinstance(prog, dict):
        return ""
    vod_obj = prog.get("vod")
    if isinstance(vod_obj, dict):
        for key in ("id", "vodId", "contentId", "programId"):
            val = clean_text(vod_obj.get(key))
            if val:
                return val
    for key in ("vodId", "id"):
        val = clean_text(prog.get(key))
        if val:
            return val
    return ""


def parse_iso_dt(iso_str: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso_str)
    except (ValueError, TypeError):
        return None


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


def extract_vod_drm(vod_item: dict, vod_url: str, container_data: dict | None = None) -> dict:
    if not isinstance(vod_item, dict):
        vod_item = {}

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

    drm_dict: dict = {}
    if isinstance(container_data, dict) and isinstance(container_data.get("drm"), dict):
        drm_dict.update(container_data["drm"])
    drm_raw = vod_item.get("drm")
    if isinstance(drm_raw, dict):
        drm_dict.update(drm_raw)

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


def http_get_json(url: str, timeout: float = 15.0, retries: int = 2, backoff_sec: float = 0.5) -> dict:
    last_exc: Exception | None = None
    attempts = max(1, retries + 1)
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": DEFAULT_USER_AGENT,
                    "Accept": "application/json, text/plain, */*",
                    "Referer": DEFAULT_REFERER,
                    "Connection": "close",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_exc = exc
            if attempt < attempts:
                time.sleep(backoff_sec * attempt)
    assert last_exc is not None
    raise last_exc


def fetch_vod_by_id(
    vod_id: str,
    platform: str = "WEB",
    timeout: float = 15.0,
    retries: int = 2,
    backoff_sec: float = 0.5,
) -> dict | None:
    query = urllib.parse.urlencode({"platform": platform})
    url = f"{VOD_DETAIL_API_URL}/{urllib.parse.quote(str(vod_id))}?{query}"
    payload = http_get_json(url, timeout=timeout, retries=retries, backoff_sec=backoff_sec)
    data = payload.get("data")

    container = data if isinstance(data, dict) else {}
    selected: dict | None = None

    if isinstance(container.get("vods"), list) and container["vods"]:
        for item in container["vods"]:
            if isinstance(item, dict) and str(item.get("id", "")).strip() == str(vod_id).strip():
                selected = dict(item)
                break
        if selected is None and isinstance(container["vods"][0], dict):
            selected = dict(container["vods"][0])
    elif isinstance(data, list) and data and isinstance(data[0], dict):
        selected = dict(data[0])
    elif isinstance(container, dict) and extract_vod_stream_url(container):
        selected = dict(container)

    if not selected:
        return None

    vod_url = extract_vod_stream_url(selected)
    drm_info = extract_vod_drm(selected, vod_url, container)
    playable_url = build_stream_url(vod_url)

    selected["_vodUrl"] = vod_url
    selected["_playableUrl"] = playable_url
    selected["_drm"] = {
        "has_drm": drm_info["has_drm"],
        "licenseKey": drm_info["license_key"],
    }
    return selected


def load_json_if_exists(path: str) -> dict | None:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def resolve_vod_item(
    lookup_id: str,
    cache_dir: str,
    allow_api_fallback: bool,
    platform: str,
    timeout: float,
    retries: int,
    backoff_sec: float,
) -> tuple[str, dict | None]:
    vod_file = os.path.join(cache_dir, f"vod_{lookup_id}.json") if cache_dir else ""
    cached = load_json_if_exists(vod_file)
    if cached and extract_vod_stream_url(cached):
        return lookup_id, cached

    if not allow_api_fallback:
        return lookup_id, None

    try:
        fetched = fetch_vod_by_id(
            vod_id=lookup_id,
            platform=platform,
            timeout=timeout,
            retries=retries,
            backoff_sec=backoff_sec,
        )
        if fetched and extract_vod_stream_url(fetched) and vod_file:
            os.makedirs(cache_dir, exist_ok=True)
            with open(vod_file, "w", encoding="utf-8") as f:
                json.dump(fetched, f, ensure_ascii=False, indent=2)
        return lookup_id, fetched
    except Exception:
        return lookup_id, None


def build_vod_m3u(
    cache_dir: str,
    window_dates: list[date],
    epg_url: str = "",
    group_mode: str = "channel",
    allow_api_fallback: bool = True,
    platform: str = "WEB",
    workers: int = 16,
    timeout: float = 15.0,
    retries: int = 2,
    backoff_sec: float = 0.5,
) -> tuple[str, int, int, int]:
    window_start_jst = datetime.combine(window_dates[0], datetime.min.time(), tzinfo=JST)
    window_end_jst = datetime.combine(window_dates[-1] + timedelta(days=1), datetime.min.time(), tzinfo=JST)

    channels_meta: dict[str, dict] = {}
    candidate_programs: list[dict] = []
    vod_ids_to_resolve: set[str] = set()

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
                if not is_vod_enabled(prog):
                    continue

                p_ch_id = clean_text(prog.get("channelId")) or ch_id
                lookup_id = get_vod_lookup_id(prog)
                start_raw = clean_text(prog.get("start"))
                end_raw = clean_text(prog.get("end"))
                if not p_ch_id or not start_raw or not end_raw:
                    continue

                dt_start = parse_iso_dt(start_raw)
                dt_end = parse_iso_dt(end_raw)
                if not dt_start or not dt_end:
                    continue

                dt_start_jst = dt_start.astimezone(JST)
                dt_end_jst = dt_end.astimezone(JST)
                if dt_end_jst <= window_start_jst or dt_start_jst >= window_end_jst:
                    continue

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

                candidate_programs.append(
                    {
                        "p_ch_id": p_ch_id,
                        "lookup_id": lookup_id,
                        "prog": prog,
                        "ch_logo": ch_logo,
                        "dt_start": dt_start_jst,
                        "dt_end": dt_end_jst,
                    }
                )
                if lookup_id and not extract_vod_stream_url(prog):
                    vod_ids_to_resolve.add(lookup_id)

    resolved_vods: dict[str, dict] = {}
    if vod_ids_to_resolve:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [
                pool.submit(
                    resolve_vod_item,
                    vid,
                    cache_dir,
                    allow_api_fallback,
                    platform,
                    timeout,
                    retries,
                    backoff_sec,
                )
                for vid in sorted(vod_ids_to_resolve)
            ]
            for fut in as_completed(futures):
                vid, item = fut.result()
                if item:
                    resolved_vods[vid] = item

    vod_entries_by_key: dict[tuple[str, str], dict] = {}
    unresolved_count = 0

    for cand in candidate_programs:
        p_ch_id = cand["p_ch_id"]
        lookup_id = cand["lookup_id"]
        prog = cand["prog"]
        ch_logo = cand["ch_logo"]
        dt_start_jst = cand["dt_start"]
        dt_end_jst = cand["dt_end"]

        vod_item = resolved_vods.get(lookup_id) if lookup_id else None
        source_obj = vod_item if vod_item else prog

        vod_url = extract_vod_stream_url(source_obj)
        if not vod_url:
            unresolved_count += 1
            continue

        drm_info = extract_vod_drm(source_obj, vod_url)
        playable_url = clean_text(source_obj.get("_playableUrl")) or build_stream_url(vod_url)
        prog_title = clean_text(prog.get("title")) or clean_text(source_obj.get("title")) or f"VOD {lookup_id}"
        prog_logo = pick_url(
            source_obj,
            ["thumbnailUrl", "posterUrl"],
            fallback=pick_url(prog, ["thumbnailUrl", "posterUrl"], fallback=ch_logo),
        )

        slot_key = (p_ch_id, dt_start_jst.isoformat())
        vod_entries_by_key[slot_key] = {
            "ch_id": p_ch_id,
            "lookup_id": lookup_id,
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

    return "\n".join(lines).strip() + "\n", len(sorted_entries), drm_count, unresolved_count


def main():
    parser = argparse.ArgumentParser(description="Generate VOD/Catchup M3U playlist from cached EPG & VOD JSON")
    parser.add_argument("--anchor-date", default="", help="Tanggal acuan YYYY-MM-DD (default: hari ini JST)")
    parser.add_argument("--past-days", type=int, default=7, help="Hari ke belakang (default: 7 -> H-7)")
    parser.add_argument("--future-days", type=int, default=1, help="Hari ke depan (default: 1 -> H+1)")
    parser.add_argument("--cache-dir", default="data/epg_cache", help="Direktori cache jadwal & VOD")
    parser.add_argument("--epg-url", default="", help="URL EPG XML/GZ opsional untuk x-tvg-url")
    parser.add_argument("--platform", default="WEB", help="Platform API (default: WEB)")
    parser.add_argument("--workers", type=int, default=16, help="Worker paralel saat fallback API VOD (default: 16)")
    parser.add_argument("--timeout", type=float, default=15.0, help="Timeout HTTP detik (default: 15.0)")
    parser.add_argument("--retries", type=int, default=2, help="Jumlah retry HTTP (default: 2)")
    parser.add_argument("--backoff", type=float, default=0.5, help="Jeda backoff detik (default: 0.5)")
    parser.add_argument("--no-api", action="store_true", help="Hanya pakai cache lokal tanpa fallback API VOD")
    parser.add_argument(
        "--group-mode",
        choices=["channel", "vod"],
        default="channel",
        help="Pengelompokan grup M3U: 'channel' (VOD - Nama Channel) atau 'vod' (satu grup)",
    )
    parser.add_argument("--out-m3u", default="rakuten_vod.m3u", help="Path output file M3U VOD")
    args = parser.parse_args()

    window_dates = get_window_dates(args.anchor_date, args.past_days, args.future_days)
    m3u_content, total_items, drm_items, unresolved_count = build_vod_m3u(
        cache_dir=args.cache_dir,
        window_dates=window_dates,
        epg_url=args.epg_url.strip(),
        group_mode=args.group_mode,
        allow_api_fallback=not args.no_api,
        platform=args.platform,
        workers=args.workers,
        timeout=args.timeout,
        retries=args.retries,
        backoff_sec=args.backoff,
    )

    out_dir = os.path.dirname(args.out_m3u)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    with open(args.out_m3u, "w", encoding="utf-8") as f:
        f.write(m3u_content)

    print(
        f"[DONE] {args.out_m3u} ({total_items} acara VOD, DRM: {drm_items}"
        f"{f', tanpa stream VOD: {unresolved_count}' if unresolved_count else ''})"
    )


if __name__ == "__main__":
    main()
