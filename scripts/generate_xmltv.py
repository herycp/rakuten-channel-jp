import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
import gzip
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

PROGRAMS_API_URL = "https://backendapi.channel.rakuten.co.jp/platform/content/programs"
VOD_DETAIL_API_URL = "https://backendapi.channel.rakuten.co.jp/platform/content/vod"
JST = timezone(timedelta(hours=9))

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)
DEFAULT_REFERER = "https://channel.rakuten.co.jp/"
EZDRM_PX = "97B7F0"


def http_get_json(
    url: str,
    timeout: float = 15.0,
    retries: int = 2,
    backoff_sec: float = 0.5,
) -> dict:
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


def fetch_programs_by_date(
    date_str: str,
    platform: str = "WEB",
    timeout: float = 15.0,
    retries: int = 2,
    backoff_sec: float = 0.5,
) -> dict:
    query = urllib.parse.urlencode({"date": date_str, "platform": platform})
    return http_get_json(
        f"{PROGRAMS_API_URL}?{query}",
        timeout=timeout,
        retries=retries,
        backoff_sec=backoff_sec,
    )


def clean_text(val: object) -> str:
    if val is None:
        return ""
    text = html.unescape(str(val))
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def build_ezdrm_license_url(widevine_token: str, px: str = EZDRM_PX) -> str:
    if not widevine_token:
        return ""
    return (
        f"https://widevine-dash.ezdrm.com/proxy?pX={urllib.parse.quote(px)}"
        f"&token={urllib.parse.quote(widevine_token)}"
    )


def build_kodi_license_key(license_url: str, referer: str = DEFAULT_REFERER) -> str:
    if not license_url:
        return ""
    return f"{license_url}|Content-Type=application/octet-stream&Referer={referer}|R{{SSM}}|"


def build_stream_with_headers(
    vod_url: str,
    referer: str = DEFAULT_REFERER,
    user_agent: str = DEFAULT_USER_AGENT,
) -> str:
    if not vod_url:
        return ""
    if "|" in vod_url:
        return vod_url
    return f"{vod_url}|Referer={referer}&User-Agent={user_agent}"


def extract_drm_details(container_data: dict, vod_item: dict, vod_url: str) -> dict:
    drm_obj: dict = {}
    if isinstance(container_data, dict) and isinstance(container_data.get("drm"), dict):
        drm_obj.update(container_data["drm"])
    if isinstance(vod_item, dict) and isinstance(vod_item.get("drm"), dict):
        drm_obj.update(vod_item["drm"])

    widevine_token = clean_text(drm_obj.get("widevineToken"))
    playready_token = clean_text(drm_obj.get("playreadyToken"))
    fairplay_token = clean_text(drm_obj.get("fairplayToken"))
    expiry = clean_text(drm_obj.get("expiry"))

    schemes: list[str] = []
    if widevine_token:
        schemes.append("Widevine")
    if playready_token:
        schemes.append("PlayReady")
    if fairplay_token:
        schemes.append("FairPlay")

    has_drm = bool(
        schemes
        or drm_obj
        or "hls-drm" in vod_url.lower()
        or "/drm/" in vod_url.lower()
    )

    license_url = build_ezdrm_license_url(widevine_token) if has_drm else ""
    license_key = build_kodi_license_key(license_url) if license_url else ""

    return {
        "has_drm": has_drm,
        "schemes": "/".join(schemes) if schemes else ("Widevine" if has_drm else ""),
        "widevineToken": widevine_token,
        "playreadyToken": playready_token,
        "fairplayToken": fairplay_token,
        "expiry": expiry,
        "licenseUrl": license_url,
        "licenseKey": license_key,
    }


def extract_vod_stream_url(item: dict) -> str:
    for key in ("vodUrl", "streamUrl", "hlsUrl", "playUrl", "url"):
        val = clean_text(item.get(key))
        if val.startswith(("http://", "https://")):
            return val
    return ""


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
    drm_info = extract_drm_details(container, selected, vod_url)
    playable_url = build_stream_with_headers(vod_url)

    selected["_vodUrl"] = vod_url
    selected["_playableUrl"] = playable_url
    selected["_drm"] = drm_info
    return selected


def pick_url(item: dict, keys: list[str], fallback: str = "") -> str:
    for k in keys:
        val = clean_text(item.get(k))
        if val.startswith(("http://", "https://")):
            return val
    return fallback


def parse_iso_dt(iso_str: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso_str)
    except (ValueError, TypeError):
        return None


def to_xmltv_time(iso_str: str) -> str:
    dt = parse_iso_dt(iso_str)
    if not dt:
        return iso_str
    return dt.astimezone(JST).strftime("%Y%m%d%H%M%S %z")


def is_vod_enabled(prog: dict) -> bool:
    return prog.get("vodStatus") in (1, "1", True)


def extract_rating(title: str, explicit_rating: str = "") -> str:
    if explicit_rating:
        return clean_text(explicit_rating)
    match = re.search(r"\[([^\[\]]+)\]\s*$", title)
    return match.group(1).strip() if match else ""


def get_window_dates(anchor_str: str = "", past_days: int = 7, future_days: int = 1) -> tuple[date, list[date]]:
    anchor = date.fromisoformat(anchor_str.strip()) if anchor_str else datetime.now(JST).date()
    dates = [anchor + timedelta(days=offset) for offset in range(-abs(past_days), abs(future_days) + 1)]
    return anchor, dates


def prune_old_cache(cache_dir: str, active_dates: set[str], active_vod_ids: set[str]) -> None:
    if not cache_dir or not os.path.isdir(cache_dir):
        return
    for fname in os.listdir(cache_dir):
        fpath = os.path.join(cache_dir, fname)
        if not os.path.isfile(fpath):
            continue

        if fname.startswith("programs_") and fname.endswith(".json"):
            day_key = fname[len("programs_") : -len(".json")]
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_key) and day_key not in active_dates:
                try:
                    os.remove(fpath)
                except OSError:
                    pass

        elif fname.startswith("vod_") and fname.endswith(".json"):
            vod_key = fname[len("vod_") : -len(".json")]
            if vod_key not in active_vod_ids:
                try:
                    os.remove(fpath)
                except OSError:
                    pass


def load_or_fetch_day(
    idx: int,
    day: date,
    anchor: date,
    platform: str,
    cache_dir: str,
    timeout: float,
    retries: int,
    backoff_sec: float,
) -> tuple[int, dict | None]:
    day_str = day.isoformat()
    cache_file = os.path.join(cache_dir, f"programs_{day_str}.json") if cache_dir else ""
    is_historical = day <= (anchor - timedelta(days=2))

    if is_historical and cache_file and os.path.isfile(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                return idx, json.load(f)
        except Exception:
            pass

    try:
        payload = fetch_programs_by_date(
            day_str,
            platform=platform,
            timeout=timeout,
            retries=retries,
            backoff_sec=backoff_sec,
        )
        if cache_file:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        return idx, payload
    except Exception:
        if cache_file and os.path.isfile(cache_file):
            with open(cache_file, "r", encoding="utf-8") as f:
                return idx, json.load(f)
        return idx, None


def is_drm_expired(drm_info: dict) -> bool:
    expiry_str = clean_text((drm_info or {}).get("expiry"))
    if not expiry_str:
        return False
    dt_exp = parse_iso_dt(expiry_str)
    if not dt_exp:
        return False
    if dt_exp.tzinfo is None:
        dt_exp = dt_exp.replace(tzinfo=JST)
    return datetime.now(JST) >= dt_exp


def load_or_fetch_vod(
    vod_id: str,
    platform: str,
    cache_dir: str,
    timeout: float,
    retries: int,
    backoff_sec: float,
    no_cache: bool = False,
) -> tuple[str, dict | None]:
    cache_file = os.path.join(cache_dir, f"vod_{vod_id}.json") if cache_dir else ""
    if not no_cache and cache_file and os.path.isfile(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                cached = json.load(f)
            if isinstance(cached, dict):
                vod_url = clean_text(cached.get("_vodUrl")) or extract_vod_stream_url(cached)
                drm_info = cached.get("_drm") or extract_drm_details({}, cached, vod_url)
                if vod_url and not is_drm_expired(drm_info):
                    playable_url = clean_text(cached.get("_playableUrl")) or build_stream_with_headers(vod_url)
                    cached["_vodUrl"] = vod_url
                    cached["_playableUrl"] = playable_url
                    cached["_drm"] = drm_info
                    return vod_id, cached
        except Exception:
            pass

    try:
        vod_item = fetch_vod_by_id(
            vod_id,
            platform=platform,
            timeout=timeout,
            retries=retries,
            backoff_sec=backoff_sec,
        )
        if vod_item and cache_file:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(vod_item, f, ensure_ascii=False, indent=2)
        return vod_id, vod_item
    except Exception:
        if cache_file and os.path.isfile(cache_file):
            try:
                with open(cache_file, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if isinstance(cached, dict):
                    vod_url = clean_text(cached.get("_vodUrl")) or extract_vod_stream_url(cached)
                    drm_info = cached.get("_drm") or extract_drm_details({}, cached, vod_url)
                    playable_url = clean_text(cached.get("_playableUrl")) or build_stream_with_headers(vod_url)
                    cached["_vodUrl"] = vod_url
                    cached["_playableUrl"] = playable_url
                    cached["_drm"] = drm_info
                    return vod_id, cached
            except Exception:
                pass
        return vod_id, None


def collect_needed_vod_ids(
    payloads: list[dict],
    window_start_jst: datetime,
    window_end_jst: datetime,
) -> list[str]:
    needed: set[str] = set()
    for payload in payloads:
        for ch in payload.get("data") or []:
            for prog in ch.get("programs") or []:
                if not is_vod_enabled(prog):
                    continue
                start_raw = clean_text(prog.get("start"))
                end_raw = clean_text(prog.get("end"))
                dt_start = parse_iso_dt(start_raw)
                dt_end = parse_iso_dt(end_raw)
                if not dt_start or not dt_end:
                    continue
                if dt_end <= window_start_jst or dt_start >= window_end_jst:
                    continue

                prog_id = clean_text(prog.get("id"))
                if prog_id:
                    needed.add(prog_id)

    return sorted(needed, key=lambda x: (0, int(x)) if x.isdigit() else (1, x))


def enrich_with_vod(prog: dict, vod_by_id: dict[str, dict]) -> dict:
    enriched = dict(prog)
    prog_id = clean_text(prog.get("id"))
    if not is_vod_enabled(prog) or not prog_id:
        return enriched

    vod_item = vod_by_id.get(prog_id)
    if not vod_item:
        return enriched

    vod_url = clean_text(vod_item.get("_vodUrl")) or extract_vod_stream_url(vod_item)
    drm_info = vod_item.get("_drm") or extract_drm_details({}, vod_item, vod_url)
    playable_url = clean_text(vod_item.get("_playableUrl")) or build_stream_with_headers(vod_url)

    enriched["_vod_matched"] = True
    enriched["_vodUrl"] = vod_url
    enriched["_playableUrl"] = playable_url
    enriched["_drm"] = drm_info

    vod_thumb = pick_url(vod_item, ["thumbnailUrl", "posterUrl"])
    if vod_thumb:
        enriched["thumbnailUrl"] = vod_thumb

    vod_desc = clean_text(vod_item.get("description"))
    sched_desc = clean_text(enriched.get("description"))
    if vod_desc and len(vod_desc) > len(sched_desc):
        enriched["description"] = vod_desc

    for field in ("genreName", "rating", "vodStart", "vodEnd", "copyright"):
        if not enriched.get(field) and vod_item.get(field):
            enriched[field] = vod_item[field]

    return enriched


def build_xmltv(
    payloads: list[dict],
    window_dates: list[date],
    vod_by_id: dict[str, dict],
    lang: str = "ja",
    pretty: bool = False,
) -> str:
    window_start_jst = datetime.combine(window_dates[0], datetime.min.time(), tzinfo=JST)
    window_end_jst = datetime.combine(window_dates[-1] + timedelta(days=1), datetime.min.time(), tzinfo=JST)
    now_jst = datetime.now(JST)

    tv = ET.Element(
        "tv",
        attrib={
            "date": now_jst.strftime("%Y%m%d%H%M%S %z"),
            "source-info-name": "Rakuten Channel",
            "generator-info-name": "rakuten-xmltv-parallel-h7-h1",
        },
    )

    channels_meta: dict[str, dict[str, str]] = {}
    programs_by_channel: dict[str, dict[tuple[str, str], dict]] = {}

    for payload in payloads:
        for ch in payload.get("data") or []:
            ch_id = clean_text(ch.get("id"))
            ch_title = clean_text(ch.get("title")) or ch_id
            ch_poster = pick_url(ch, ["thumbnailUrl", "altThumbnailUrl", "posterUrl"])

            if ch_id:
                meta = channels_meta.setdefault(ch_id, {"title": ch_title, "poster": ""})
                if ch_title and meta["title"] == ch_id:
                    meta["title"] = ch_title
                if ch_poster and not meta["poster"]:
                    meta["poster"] = ch_poster
                programs_by_channel.setdefault(ch_id, {})

            for prog in ch.get("programs") or []:
                p_ch_id = clean_text(prog.get("channelId")) or ch_id
                start_raw = clean_text(prog.get("start"))
                end_raw = clean_text(prog.get("end"))
                if not p_ch_id or not start_raw or not end_raw:
                    continue

                dt_start = parse_iso_dt(start_raw)
                dt_end = parse_iso_dt(end_raw)
                if not dt_start or not dt_end:
                    continue

                if dt_end <= window_start_jst or dt_start >= window_end_jst:
                    continue

                merged_prog = dict(prog)
                merged_prog["channelId"] = p_ch_id
                merged_prog = enrich_with_vod(merged_prog, vod_by_id)

                channels_meta.setdefault(p_ch_id, {"title": p_ch_id, "poster": ""})
                ch_progs = programs_by_channel.setdefault(p_ch_id, {})
                ch_progs[(start_raw, end_raw)] = merged_prog

    sorted_ch_ids = sorted(
        channels_meta.keys(),
        key=lambda x: (0, int(x)) if x.isdigit() else (1, x),
    )

    for ch_id in sorted_ch_ids:
        meta = channels_meta[ch_id]
        ch_el = ET.SubElement(tv, "channel", attrib={"id": ch_id})
        disp = ET.SubElement(ch_el, "display-name", attrib={"lang": lang})
        disp.text = meta["title"]
        if meta["poster"]:
            ET.SubElement(ch_el, "icon", attrib={"src": meta["poster"]})

    for ch_id in sorted_ch_ids:
        fallback_img = channels_meta[ch_id]["poster"]
        ch_progs = programs_by_channel.get(ch_id, {})

        sorted_items = sorted(
            ch_progs.items(),
            key=lambda kv: parse_iso_dt(kv[0][0]) or datetime.min.replace(tzinfo=JST),
        )

        for (start_raw, end_raw), prog in sorted_items:
            prog_title = clean_text(prog.get("title")) or "Untitled Programme"
            prog_desc = clean_text(prog.get("description") or prog.get("synopsis"))
            prog_genre = clean_text(prog.get("genreName") or prog.get("genre"))
            rating = extract_rating(prog_title, clean_text(prog.get("rating")))
            poster_url = pick_url(prog, ["thumbnailUrl", "posterUrl"], fallback=fallback_img)

            playable_url = clean_text(prog.get("_playableUrl"))
            drm_info = prog.get("_drm") or {}
            has_drm = bool(drm_info.get("has_drm"))
            license_key = clean_text(drm_info.get("licenseKey"))

            prog_el = ET.SubElement(
                tv,
                "programme",
                attrib={
                    "start": to_xmltv_time(start_raw),
                    "stop": to_xmltv_time(end_raw),
                    "channel": ch_id,
                },
            )

            t_el = ET.SubElement(prog_el, "title", attrib={"lang": lang})
            t_el.text = prog_title

            info_badges = []
            rating_tag = f"[{rating}]" if rating else ""
            if rating_tag and rating_tag not in prog_title and rating_tag not in prog_desc:
                info_badges.append(rating_tag)
            if prog.get("_vod_matched"):
                v_start = clean_text(prog.get("vodStart"))[:10]
                v_end = clean_text(prog.get("vodEnd"))[:10]
                if v_start and v_end:
                    info_badges.append(f"[VOD: {v_start} ~ {v_end}]")
                else:
                    info_badges.append("[VOD]")
            if has_drm and license_key:
                info_badges.append(f"[DRM Widevine Key: {license_key}]")

            desc_parts = []
            if info_badges:
                desc_parts.append(" ".join(info_badges))
            if prog_desc:
                desc_parts.append(prog_desc)
            copyright_txt = clean_text(prog.get("copyright"))
            if copyright_txt:
                desc_parts.append(f"({copyright_txt})")

            if desc_parts:
                d_el = ET.SubElement(prog_el, "desc", attrib={"lang": lang})
                d_el.text = " ".join(desc_parts)

            if prog_genre:
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
import gzip
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

PROGRAMS_API_URL = "https://backendapi.channel.rakuten.co.jp/platform/content/programs"
VOD_DETAIL_API_URL = "https://backendapi.channel.rakuten.co.jp/platform/content/vod"
JST = timezone(timedelta(hours=9))

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)
DEFAULT_REFERER = "https://channel.rakuten.co.jp/"
EZDRM_PX = "97B7F0"


def http_get_json(
    url: str,
    timeout: float = 15.0,
    retries: int = 2,
    backoff_sec: float = 0.5,
) -> dict:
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


def fetch_programs_by_date(
    date_str: str,
    platform: str = "WEB",
    timeout: float = 15.0,
    retries: int = 2,
    backoff_sec: float = 0.5,
) -> dict:
    query = urllib.parse.urlencode({"date": date_str, "platform": platform})
    return http_get_json(
        f"{PROGRAMS_API_URL}?{query}",
        timeout=timeout,
        retries=retries,
        backoff_sec=backoff_sec,
    )


def clean_text(val: object) -> str:
    if val is None:
        return ""
    text = html.unescape(str(val))
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def build_ezdrm_license_url(widevine_token: str, px: str = EZDRM_PX) -> str:
    if not widevine_token:
        return ""
    return (
        f"https://widevine-dash.ezdrm.com/proxy?pX={urllib.parse.quote(px)}"
        f"&token={urllib.parse.quote(widevine_token)}"
    )


def build_kodi_license_key(license_url: str, referer: str = DEFAULT_REFERER) -> str:
    if not license_url:
        return ""
    return f"{license_url}|Content-Type=application/octet-stream&Referer={referer}|R{{SSM}}|"


def build_stream_with_headers(
    vod_url: str,
    referer: str = DEFAULT_REFERER,
    user_agent: str = DEFAULT_USER_AGENT,
) -> str:
    if not vod_url:
        return ""
    if "|" in vod_url:
        return vod_url
    return f"{vod_url}|Referer={referer}&User-Agent={user_agent}"


def extract_drm_details(container_data: dict, vod_item: dict, vod_url: str) -> dict:
    drm_obj: dict = {}
    if isinstance(container_data, dict) and isinstance(container_data.get("drm"), dict):
        drm_obj.update(container_data["drm"])
    if isinstance(vod_item, dict) and isinstance(vod_item.get("drm"), dict):
        drm_obj.update(vod_item["drm"])

    widevine_token = clean_text(drm_obj.get("widevineToken"))
    playready_token = clean_text(drm_obj.get("playreadyToken"))
    fairplay_token = clean_text(drm_obj.get("fairplayToken"))
    expiry = clean_text(drm_obj.get("expiry"))

    schemes: list[str] = []
    if widevine_token:
        schemes.append("Widevine")
    if playready_token:
        schemes.append("PlayReady")
    if fairplay_token:
        schemes.append("FairPlay")

    has_drm = bool(
        schemes
        or drm_obj
        or "hls-drm" in vod_url.lower()
        or "/drm/" in vod_url.lower()
    )

    license_url = build_ezdrm_license_url(widevine_token) if has_drm else ""
    license_key = build_kodi_license_key(license_url) if license_url else ""

    return {
        "has_drm": has_drm,
        "schemes": "/".join(schemes) if schemes else ("Widevine" if has_drm else ""),
        "widevineToken": widevine_token,
        "playreadyToken": playready_token,
        "fairplayToken": fairplay_token,
        "expiry": expiry,
        "licenseUrl": license_url,
        "licenseKey": license_key,
    }


def extract_vod_stream_url(item: dict) -> str:
    for key in ("vodUrl", "streamUrl", "hlsUrl", "playUrl", "url"):
        val = clean_text(item.get(key))
        if val.startswith(("http://", "https://")):
            return val
    return ""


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
    drm_info = extract_drm_details(container, selected, vod_url)
    playable_url = build_stream_with_headers(vod_url)

    selected["_vodUrl"] = vod_url
    selected["_playableUrl"] = playable_url
    selected["_drm"] = drm_info
    return selected


def pick_url(item: dict, keys: list[str], fallback: str = "") -> str:
    for k in keys:
        val = clean_text(item.get(k))
        if val.startswith(("http://", "https://")):
            return val
    return fallback


def parse_iso_dt(iso_str: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso_str)
    except (ValueError, TypeError):
        return None


def to_xmltv_time(dt: datetime) -> str:
    return dt.astimezone(JST).strftime("%Y%m%d%H%M%S %z")


def is_vod_enabled(prog: dict) -> bool:
    return prog.get("vodStatus") in (1, "1", True)


def extract_rating(title: str, explicit_rating: str = "") -> str:
    if explicit_rating:
        return clean_text(explicit_rating)
    match = re.search(r"\[([^\[\]]+)\]\s*$", title)
    return match.group(1).strip() if match else ""


def get_window_dates(anchor_str: str = "", past_days: int = 7, future_days: int = 1) -> tuple[date, list[date]]:
    anchor = date.fromisoformat(anchor_str.strip()) if anchor_str else datetime.now(JST).date()
    dates = [anchor + timedelta(days=offset) for offset in range(-abs(past_days), abs(future_days) + 1)]
    return anchor, dates


def prune_old_cache(cache_dir: str, active_dates: set[str], active_vod_ids: set[str]) -> None:
    if not cache_dir or not os.path.isdir(cache_dir):
        return
    for fname in os.listdir(cache_dir):
        fpath = os.path.join(cache_dir, fname)
        if not os.path.isfile(fpath):
            continue

        if fname.startswith("programs_") and fname.endswith(".json"):
            day_key = fname[len("programs_") : -len(".json")]
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_key) and day_key not in active_dates:
                try:
                    os.remove(fpath)
                except OSError:
                    pass

        elif fname.startswith("vod_") and fname.endswith(".json"):
            vod_key = fname[len("vod_") : -len(".json")]
            if vod_key not in active_vod_ids:
                try:
                    os.remove(fpath)
                except OSError:
                    pass


def load_or_fetch_day(
    idx: int,
    day: date,
    anchor: date,
    platform: str,
    cache_dir: str,
    timeout: float,
    retries: int,
    backoff_sec: float,
) -> tuple[int, dict | None]:
    day_str = day.isoformat()
    cache_file = os.path.join(cache_dir, f"programs_{day_str}.json") if cache_dir else ""
    is_historical = day <= (anchor - timedelta(days=2))

    if is_historical and cache_file and os.path.isfile(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                return idx, json.load(f)
        except Exception:
            pass

    try:
        payload = fetch_programs_by_date(
            day_str,
            platform=platform,
            timeout=timeout,
            retries=retries,
            backoff_sec=backoff_sec,
        )
        if cache_file:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        return idx, payload
    except Exception:
        if cache_file and os.path.isfile(cache_file):
            with open(cache_file, "r", encoding="utf-8") as f:
                return idx, json.load(f)
        return idx, None


def is_drm_expired(drm_info: dict) -> bool:
    expiry_str = clean_text((drm_info or {}).get("expiry"))
    if not expiry_str:
        return False
    dt_exp = parse_iso_dt(expiry_str)
    if not dt_exp:
        return False
    if dt_exp.tzinfo is None:
        dt_exp = dt_exp.replace(tzinfo=JST)
    return datetime.now(JST) >= dt_exp


def load_or_fetch_vod(
    vod_id: str,
    platform: str,
    cache_dir: str,
    timeout: float,
    retries: int,
    backoff_sec: float,
    no_cache: bool = False,
) -> tuple[str, dict | None]:
    cache_file = os.path.join(cache_dir, f"vod_{vod_id}.json") if cache_dir else ""
    if not no_cache and cache_file and os.path.isfile(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                cached = json.load(f)
            if isinstance(cached, dict):
                vod_url = clean_text(cached.get("_vodUrl")) or extract_vod_stream_url(cached)
                drm_info = cached.get("_drm") or extract_drm_details({}, cached, vod_url)
                if vod_url and not is_drm_expired(drm_info):
                    playable_url = clean_text(cached.get("_playableUrl")) or build_stream_with_headers(vod_url)
                    cached["_vodUrl"] = vod_url
                    cached["_playableUrl"] = playable_url
                    cached["_drm"] = drm_info
                    return vod_id, cached
        except Exception:
            pass

    try:
        vod_item = fetch_vod_by_id(
            vod_id,
            platform=platform,
            timeout=timeout,
            retries=retries,
            backoff_sec=backoff_sec,
        )
        if vod_item and cache_file:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(vod_item, f, ensure_ascii=False, indent=2)
        return vod_id, vod_item
    except Exception:
        if cache_file and os.path.isfile(cache_file):
            try:
                with open(cache_file, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if isinstance(cached, dict):
                    vod_url = clean_text(cached.get("_vodUrl")) or extract_vod_stream_url(cached)
                    drm_info = cached.get("_drm") or extract_drm_details({}, cached, vod_url)
                    playable_url = clean_text(cached.get("_playableUrl")) or build_stream_with_headers(vod_url)
                    cached["_vodUrl"] = vod_url
                    cached["_playableUrl"] = playable_url
                    cached["_drm"] = drm_info
                    return vod_id, cached
            except Exception:
                pass
        return vod_id, None


def collect_needed_vod_ids(
    payloads: list[dict],
    window_start_jst: datetime,
    window_end_jst: datetime,
) -> list[str]:
    needed: set[str] = set()
    for payload in payloads:
        for ch in payload.get("data") or []:
            for prog in ch.get("programs") or []:
                if not is_vod_enabled(prog):
                    continue
                start_raw = clean_text(prog.get("start"))
                end_raw = clean_text(prog.get("end"))
                dt_start = parse_iso_dt(start_raw)
                dt_end = parse_iso_dt(end_raw)
                if not dt_start or not dt_end:
                    continue
                if dt_end <= window_start_jst or dt_start >= window_end_jst:
                    continue

                prog_id = clean_text(prog.get("id"))
                if prog_id:
                    needed.add(prog_id)

    return sorted(needed, key=lambda x: (0, int(x)) if x.isdigit() else (1, x))


def enrich_with_vod(prog: dict, vod_by_id: dict[str, dict]) -> dict:
    enriched = dict(prog)
    prog_id = clean_text(prog.get("id"))
    if not is_vod_enabled(prog) or not prog_id:
        return enriched

    vod_item = vod_by_id.get(prog_id)
    if not vod_item:
        return enriched

    vod_url = clean_text(vod_item.get("_vodUrl")) or extract_vod_stream_url(vod_item)
    drm_info = vod_item.get("_drm") or extract_drm_details({}, vod_item, vod_url)
    playable_url = clean_text(vod_item.get("_playableUrl")) or build_stream_with_headers(vod_url)

    enriched["_vod_matched"] = True
    enriched["_vodUrl"] = vod_url
    enriched["_playableUrl"] = playable_url
    enriched["_drm"] = drm_info

    vod_thumb = pick_url(vod_item, ["thumbnailUrl", "posterUrl"])
    if vod_thumb:
        enriched["thumbnailUrl"] = vod_thumb

    vod_desc = clean_text(vod_item.get("description"))
    sched_desc = clean_text(enriched.get("description"))
    if vod_desc and len(vod_desc) > len(sched_desc):
        enriched["description"] = vod_desc

    for field in ("genreName", "rating", "vodStart", "vodEnd", "copyright"):
        if not enriched.get(field) and vod_item.get(field):
            enriched[field] = vod_item[field]

    return enriched


def build_xmltv(
    payloads: list[dict],
    window_dates: list[date],
    vod_by_id: dict[str, dict],
    lang: str = "ja",
    pretty: bool = False,
) -> str:
    window_start_jst = datetime.combine(window_dates[0], datetime.min.time(), tzinfo=JST)
    window_end_jst = datetime.combine(window_dates[-1] + timedelta(days=1), datetime.min.time(), tzinfo=JST)
    now_jst = datetime.now(JST)

    tv = ET.Element(
        "tv",
        attrib={
            "date": to_xmltv_time(now_jst),
            "source-info-name": "Rakuten Channel",
            "generator-info-name": "rakuten-xmltv-parallel-h7-h1",
        },
    )

    channels_meta: dict[str, dict[str, str]] = {}
    programs_by_channel: dict[str, dict[tuple[str, str], dict[str, object]]] = {}

    for payload in payloads:
        for ch in payload.get("data") or []:
            ch_id = clean_text(ch.get("id"))
            ch_title = clean_text(ch.get("title")) or ch_id
            ch_poster = pick_url(ch, ["thumbnailUrl", "altThumbnailUrl", "posterUrl"])

            if ch_id:
                meta = channels_meta.setdefault(ch_id, {"title": ch_title, "poster": ""})
                if ch_title and meta["title"] == ch_id:
                    meta["title"] = ch_title
                if ch_poster and not meta["poster"]:
                    meta["poster"] = ch_poster
                programs_by_channel.setdefault(ch_id, {})

            for prog in ch.get("programs") or []:
                p_ch_id = clean_text(prog.get("channelId")) or ch_id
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

                merged_prog = dict(prog)
                merged_prog["channelId"] = p_ch_id
                merged_prog = enrich_with_vod(merged_prog, vod_by_id)

                channels_meta.setdefault(p_ch_id, {"title": p_ch_id, "poster": ""})
                ch_progs = programs_by_channel.setdefault(p_ch_id, {})
                slot_key = (dt_start_jst.isoformat(), dt_end_jst.isoformat())
                ch_progs[slot_key] = {
                    "dt_start": dt_start_jst,
                    "dt_end": dt_end_jst,
                    "prog": merged_prog,
                }

    sorted_ch_ids = sorted(
        channels_meta.keys(),
        key=lambda x: (0, int(x)) if x.isdigit() else (1, x),
    )

    for ch_id in sorted_ch_ids:
        meta = channels_meta[ch_id]
        ch_el = ET.SubElement(tv, "channel", attrib={"id": ch_id})
        disp = ET.SubElement(ch_el, "display-name", attrib={"lang": lang})
        disp.text = meta["title"]
        if meta["poster"]:
            ET.SubElement(ch_el, "icon", attrib={"src": meta["poster"]})

    for ch_id in sorted_ch_ids:
        fallback_img = channels_meta[ch_id]["poster"]
        ch_progs = programs_by_channel.get(ch_id, {})

        sorted_items = sorted(
            ch_progs.values(),
            key=lambda entry: entry["dt_start"],
        )

        for entry in sorted_items:
            dt_start_jst: datetime = entry["dt_start"]
            dt_end_jst: datetime = entry["dt_end"]
            prog: dict = entry["prog"]

            prog_title = clean_text(prog.get("title")) or "Untitled Programme"
            prog_desc = clean_text(prog.get("description") or prog.get("synopsis"))
            prog_genre = clean_text(prog.get("genreName") or prog.get("genre"))
            rating = extract_rating(prog_title, clean_text(prog.get("rating")))
            poster_url = pick_url(prog, ["thumbnailUrl", "posterUrl"], fallback=fallback_img)

            playable_url = clean_text(prog.get("_playableUrl"))
            drm_info = prog.get("_drm") or {}
            has_drm = bool(drm_info.get("has_drm"))
            license_key = clean_text(drm_info.get("licenseKey"))

            prog_el = ET.SubElement(
                tv,
                "programme",
                attrib={
                    "start": to_xmltv_time(dt_start_jst),
                    "stop": to_xmltv_time(dt_end_jst),
                    "channel": ch_id,
                },
            )

            t_el = ET.SubElement(prog_el, "title", attrib={"lang": lang})
            t_el.text = prog_title

            info_badges = []
            rating_tag = f"[{rating}]" if rating else ""
            if rating_tag and rating_tag not in prog_title and rating_tag not in prog_desc:
                info_badges.append(rating_tag)
            if prog.get("_vod_matched"):
                v_start = clean_text(prog.get("vodStart"))[:10]
                v_end = clean_text(prog.get("vodEnd"))[:10]
                if v_start and v_end:
                    info_badges.append(f"[VOD: {v_start} ~ {v_end}]")
                else:
                    info_badges.append("[VOD]")
            if has_drm and license_key:
                info_badges.append(f"[DRM Widevine Key: {license_key}]")

            desc_parts = []
            if info_badges:
                desc_parts.append(" ".join(info_badges))
            if prog_desc:
                desc_parts.append(prog_desc)
            copyright_txt = clean_text(prog.get("copyright"))
            if copyright_txt:
                desc_parts.append(f"({copyright_txt})")

            if desc_parts:
                d_el = ET.SubElement(prog_el, "desc", attrib={"lang": lang})
                d_el.text = " ".join(desc_parts)

            if prog_genre:
                c_el = ET.SubElement(prog_el, "category", attrib={"lang": lang})
                c_el.text = prog_genre

            if rating:
                r_el = ET.SubElement(prog_el, "rating", attrib={"system": "age"})
                v_el = ET.SubElement(r_el, "value")
                v_el.text = rating

            if poster_url:
                ET.SubElement(prog_el, "icon", attrib={"src": poster_url})

            if playable_url.startswith(("http://", "https://")):
                u_el = ET.SubElement(prog_el, "url")
                u_el.text = playable_url

    if pretty:
        ET.indent(tv, space="  ")
    body = ET.tostring(tv, encoding="unicode", xml_declaration=False)
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{body}'


def write_gzip_xml(xml_bytes: bytes, out_gz_path: str) -> None:
    out_dir = os.path.dirname(out_gz_path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(out_gz_path, "wb") as raw_f:
        with gzip.GzipFile(filename="epg.xml", mode="wb", fileobj=raw_f, compresslevel=9, mtime=0) as gz_f:
            gz_f.write(xml_bytes)


def main():
    t0 = time.perf_counter()
    parser = argparse.ArgumentParser(description="Parallel H-7..H+1 XMLTV & Gzip generator")
    parser.add_argument("--anchor-date", default="", help="Tanggal acuan YYYY-MM-DD (default: hari ini JST)")
    parser.add_argument("--past-days", type=int, default=7, help="Hari ke belakang (default: 7 -> H-7)")
    parser.add_argument("--future-days", type=int, default=1, help="Hari ke depan (default: 1 -> H+1)")
    parser.add_argument("--platform", default="WEB", help="Platform API (default: WEB)")
    parser.add_argument("--lang", default="ja", help="Kode bahasa XMLTV (default: ja)")
    parser.add_argument("--schedule-workers", type=int, default=6, help="Worker paralel fetch jadwal (default: 6)")
    parser.add_argument("--workers", type=int, default=16, help="Worker paralel fetch detail VOD (default: 16)")
    parser.add_argument("--timeout", type=float, default=15.0, help="Timeout HTTP detik (default: 15.0)")
    parser.add_argument("--retries", type=int, default=2, help="Jumlah retry saat gagal (default: 2)")
    parser.add_argument("--backoff", type=float, default=0.5, help="Jeda backoff detik (default: 0.5)")
    parser.add_argument("--no-vod-cache", action="store_true", help="Abaikan cache VOD dan ambil ulang dari API")
    parser.add_argument("--pretty", action="store_true", help="Format XML dengan indentasi")
    parser.add_argument("--cache-dir", default="data/epg_cache", help="Direktori cache harian & VOD")
    parser.add_argument("--out-xml", default="epg.xml", help="Path output XMLTV")
    parser.add_argument("--out-gz", default="epg.xml.gz", help="Path output XMLTV Gzip")
    args = parser.parse_args()

    anchor_date, window_dates = get_window_dates(args.anchor_date, args.past_days, args.future_days)
    active_date_strs = {d.isoformat() for d in window_dates}
    window_start_jst = datetime.combine(window_dates[0], datetime.min.time(), tzinfo=JST)
    window_end_jst = datetime.combine(window_dates[-1] + timedelta(days=1), datetime.min.time(), tzinfo=JST)

    ordered_payloads: list[dict | None] = [None] * len(window_dates)
    with ThreadPoolExecutor(max_workers=max(1, args.schedule_workers)) as sched_pool:
        sched_futures = [
            sched_pool.submit(
                load_or_fetch_day,
                idx,
                day,
                anchor_date,
                args.platform,
                args.cache_dir,
                args.timeout,
                args.retries,
                args.backoff,
            )
            for idx, day in enumerate(window_dates)
        ]
        for fut in as_completed(sched_futures):
            idx, data = fut.result()
            ordered_payloads[idx] = data

    payloads = [p for p in ordered_payloads if p is not None]
    if not payloads:
        raise RuntimeError("Tidak ada data EPG yang berhasil dimuat.")

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
import gzip
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

PROGRAMS_API_URL = "https://backendapi.channel.rakuten.co.jp/platform/content/programs"
VOD_DETAIL_API_URL = "https://backendapi.channel.rakuten.co.jp/platform/content/vod"
JST = timezone(timedelta(hours=9))

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)
DEFAULT_REFERER = "https://channel.rakuten.co.jp/"
EZDRM_PX = "97B7F0"


def http_get_json(
    url: str,
    timeout: float = 15.0,
    retries: int = 2,
    backoff_sec: float = 0.5,
) -> dict:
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


def fetch_programs_by_date(
    date_str: str,
    platform: str = "WEB",
    timeout: float = 15.0,
    retries: int = 2,
    backoff_sec: float = 0.5,
) -> dict:
    query = urllib.parse.urlencode({"date": date_str, "platform": platform})
    return http_get_json(
        f"{PROGRAMS_API_URL}?{query}",
        timeout=timeout,
        retries=retries,
        backoff_sec=backoff_sec,
    )


def clean_text(val: object) -> str:
    if val is None:
        return ""
    text = html.unescape(str(val))
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def build_ezdrm_license_url(widevine_token: str, px: str = EZDRM_PX) -> str:
    if not widevine_token:
        return ""
    return (
        f"https://widevine-dash.ezdrm.com/proxy?pX={urllib.parse.quote(px)}"
        f"&token={urllib.parse.quote(widevine_token)}"
    )


def build_kodi_license_key(license_url: str, referer: str = DEFAULT_REFERER) -> str:
    if not license_url:
        return ""
    return f"{license_url}|Content-Type=application/octet-stream&Referer={referer}|R{{SSM}}|"


def build_stream_with_headers(
    vod_url: str,
    referer: str = DEFAULT_REFERER,
    user_agent: str = DEFAULT_USER_AGENT,
) -> str:
    if not vod_url:
        return ""
    if "|" in vod_url:
        return vod_url
    return f"{vod_url}|Referer={referer}&User-Agent={user_agent}"


def extract_drm_details(container_data: dict, vod_item: dict, vod_url: str) -> dict:
    drm_obj: dict = {}
    if isinstance(container_data, dict) and isinstance(container_data.get("drm"), dict):
        drm_obj.update(container_data["drm"])
    if isinstance(vod_item, dict) and isinstance(vod_item.get("drm"), dict):
        drm_obj.update(vod_item["drm"])

    widevine_token = clean_text(drm_obj.get("widevineToken"))
    playready_token = clean_text(drm_obj.get("playreadyToken"))
    fairplay_token = clean_text(drm_obj.get("fairplayToken"))
    expiry = clean_text(drm_obj.get("expiry"))

    schemes: list[str] = []
    if widevine_token:
        schemes.append("Widevine")
    if playready_token:
        schemes.append("PlayReady")
    if fairplay_token:
        schemes.append("FairPlay")

    has_drm = bool(
        schemes
        or drm_obj
        or "hls-drm" in vod_url.lower()
        or "/drm/" in vod_url.lower()
    )

    license_url = build_ezdrm_license_url(widevine_token) if has_drm else ""
    license_key = build_kodi_license_key(license_url) if license_url else ""

    return {
        "has_drm": has_drm,
        "schemes": "/".join(schemes) if schemes else ("Widevine" if has_drm else ""),
        "widevineToken": widevine_token,
        "playreadyToken": playready_token,
        "fairplayToken": fairplay_token,
        "expiry": expiry,
        "licenseUrl": license_url,
        "licenseKey": license_key,
    }


def extract_vod_stream_url(item: dict) -> str:
    for key in ("vodUrl", "streamUrl", "hlsUrl", "playUrl", "url"):
        val = clean_text(item.get(key))
        if val.startswith(("http://", "https://")):
            return val
    return ""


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
    drm_info = extract_drm_details(container, selected, vod_url)
    playable_url = build_stream_with_headers(vod_url)

    selected["_vodUrl"] = vod_url
    selected["_playableUrl"] = playable_url
    selected["_drm"] = drm_info
    return selected


def pick_url(item: dict, keys: list[str], fallback: str = "") -> str:
    for k in keys:
        val = clean_text(item.get(k))
        if val.startswith(("http://", "https://")):
            return val
    return fallback


def parse_iso_dt(iso_str: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso_str)
    except (ValueError, TypeError):
        return None


def to_xmltv_time(dt: datetime) -> str:
    return dt.astimezone(JST).strftime("%Y%m%d%H%M%S %z")


def is_vod_enabled(prog: dict) -> bool:
    return prog.get("vodStatus") in (1, "1", True)


def extract_rating(title: str, explicit_rating: str = "") -> str:
    if explicit_rating:
        return clean_text(explicit_rating)
    match = re.search(r"\[([^\[\]]+)\]\s*$", title)
    return match.group(1).strip() if match else ""


def get_window_dates(anchor_str: str = "", past_days: int = 7, future_days: int = 1) -> tuple[date, list[date]]:
    anchor = date.fromisoformat(anchor_str.strip()) if anchor_str else datetime.now(JST).date()
    dates = [anchor + timedelta(days=offset) for offset in range(-abs(past_days), abs(future_days) + 1)]
    return anchor, dates


def prune_old_cache(cache_dir: str, active_dates: set[str], active_vod_ids: set[str]) -> None:
    if not cache_dir or not os.path.isdir(cache_dir):
        return
    for fname in os.listdir(cache_dir):
        fpath = os.path.join(cache_dir, fname)
        if not os.path.isfile(fpath):
            continue

        if fname.startswith("programs_") and fname.endswith(".json"):
            day_key = fname[len("programs_") : -len(".json")]
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_key) and day_key not in active_dates:
                try:
                    os.remove(fpath)
                except OSError:
                    pass

        elif fname.startswith("vod_") and fname.endswith(".json"):
            vod_key = fname[len("vod_") : -len(".json")]
            if vod_key not in active_vod_ids:
                try:
                    os.remove(fpath)
                except OSError:
                    pass


def load_or_fetch_day(
    idx: int,
    day: date,
    anchor: date,
    platform: str,
    cache_dir: str,
    timeout: float,
    retries: int,
    backoff_sec: float,
) -> tuple[int, dict | None]:
    day_str = day.isoformat()
    cache_file = os.path.join(cache_dir, f"programs_{day_str}.json") if cache_dir else ""
    is_historical = day <= (anchor - timedelta(days=2))

    if is_historical and cache_file and os.path.isfile(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                return idx, json.load(f)
        except Exception:
            pass

    try:
        payload = fetch_programs_by_date(
            day_str,
            platform=platform,
            timeout=timeout,
            retries=retries,
            backoff_sec=backoff_sec,
        )
        if cache_file:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        return idx, payload
    except Exception:
        if cache_file and os.path.isfile(cache_file):
            with open(cache_file, "r", encoding="utf-8") as f:
                return idx, json.load(f)
        return idx, None


def is_drm_expired(drm_info: dict) -> bool:
    expiry_str = clean_text((drm_info or {}).get("expiry"))
    if not expiry_str:
        return False
    dt_exp = parse_iso_dt(expiry_str)
    if not dt_exp:
        return False
    if dt_exp.tzinfo is None:
        dt_exp = dt_exp.replace(tzinfo=JST)
    return datetime.now(JST) >= dt_exp


def load_or_fetch_vod(
    vod_id: str,
    platform: str,
    cache_dir: str,
    timeout: float,
    retries: int,
    backoff_sec: float,
    no_cache: bool = False,
) -> tuple[str, dict | None]:
    cache_file = os.path.join(cache_dir, f"vod_{vod_id}.json") if cache_dir else ""
    if not no_cache and cache_file and os.path.isfile(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                cached = json.load(f)
            if isinstance(cached, dict):
                vod_url = clean_text(cached.get("_vodUrl")) or extract_vod_stream_url(cached)
                drm_info = cached.get("_drm") or extract_drm_details({}, cached, vod_url)
                if vod_url and not is_drm_expired(drm_info):
                    playable_url = clean_text(cached.get("_playableUrl")) or build_stream_with_headers(vod_url)
                    cached["_vodUrl"] = vod_url
                    cached["_playableUrl"] = playable_url
                    cached["_drm"] = drm_info
                    return vod_id, cached
        except Exception:
            pass

    try:
        vod_item = fetch_vod_by_id(
            vod_id,
            platform=platform,
            timeout=timeout,
            retries=retries,
            backoff_sec=backoff_sec,
        )
        if vod_item and cache_file:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(vod_item, f, ensure_ascii=False, indent=2)
        return vod_id, vod_item
    except Exception:
        if cache_file and os.path.isfile(cache_file):
            try:
                with open(cache_file, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if isinstance(cached, dict):
                    vod_url = clean_text(cached.get("_vodUrl")) or extract_vod_stream_url(cached)
                    drm_info = cached.get("_drm") or extract_drm_details({}, cached, vod_url)
                    playable_url = clean_text(cached.get("_playableUrl")) or build_stream_with_headers(vod_url)
                    cached["_vodUrl"] = vod_url
                    cached["_playableUrl"] = playable_url
                    cached["_drm"] = drm_info
                    return vod_id, cached
            except Exception:
                pass
        return vod_id, None


def collect_needed_vod_ids(
    payloads: list[dict],
    window_start_jst: datetime,
    window_end_jst: datetime,
) -> list[str]:
    needed: set[str] = set()
    for payload in payloads:
        for ch in payload.get("data") or []:
            for prog in ch.get("programs") or []:
                if not is_vod_enabled(prog):
                    continue
                start_raw = clean_text(prog.get("start"))
                end_raw = clean_text(prog.get("end"))
                dt_start = parse_iso_dt(start_raw)
                dt_end = parse_iso_dt(end_raw)
                if not dt_start or not dt_end:
                    continue
                if dt_end <= window_start_jst or dt_start >= window_end_jst:
                    continue

                prog_id = clean_text(prog.get("id"))
                if prog_id:
                    needed.add(prog_id)

    return sorted(needed, key=lambda x: (0, int(x)) if x.isdigit() else (1, x))


def enrich_with_vod(prog: dict, vod_by_id: dict[str, dict]) -> dict:
    enriched = dict(prog)
    prog_id = clean_text(prog.get("id"))
    if not is_vod_enabled(prog) or not prog_id:
        return enriched

    vod_item = vod_by_id.get(prog_id)
    if not vod_item:
        return enriched

    vod_url = clean_text(vod_item.get("_vodUrl")) or extract_vod_stream_url(vod_item)
    drm_info = vod_item.get("_drm") or extract_drm_details({}, vod_item, vod_url)
    playable_url = clean_text(vod_item.get("_playableUrl")) or build_stream_with_headers(vod_url)

    enriched["_vod_matched"] = True
    enriched["_vodUrl"] = vod_url
    enriched["_playableUrl"] = playable_url
    enriched["_drm"] = drm_info

    vod_thumb = pick_url(vod_item, ["thumbnailUrl", "posterUrl"])
    if vod_thumb:
        enriched["thumbnailUrl"] = vod_thumb

    vod_desc = clean_text(vod_item.get("description"))
    sched_desc = clean_text(enriched.get("description"))
    if vod_desc and len(vod_desc) > len(sched_desc):
        enriched["description"] = vod_desc

    for field in ("genreName", "rating", "vodStart", "vodEnd", "copyright"):
        if not enriched.get(field) and vod_item.get(field):
            enriched[field] = vod_item[field]

    return enriched


def build_xmltv(
    payloads: list[dict],
    window_dates: list[date],
    vod_by_id: dict[str, dict],
    lang: str = "ja",
    pretty: bool = False,
) -> str:
    window_start_jst = datetime.combine(window_dates[0], datetime.min.time(), tzinfo=JST)
    window_end_jst = datetime.combine(window_dates[-1] + timedelta(days=1), datetime.min.time(), tzinfo=JST)
    now_jst = datetime.now(JST)

    tv = ET.Element(
        "tv",
        attrib={
            "date": to_xmltv_time(now_jst),
            "source-info-name": "Rakuten Channel",
            "generator-info-name": "rakuten-xmltv-parallel-h7-h1",
        },
    )

    channels_meta: dict[str, dict[str, str]] = {}
    programs_by_channel: dict[str, dict[tuple[str, str], dict[str, object]]] = {}

    for payload in payloads:
        for ch in payload.get("data") or []:
            ch_id = clean_text(ch.get("id"))
            ch_title = clean_text(ch.get("title")) or ch_id
            ch_poster = pick_url(ch, ["thumbnailUrl", "altThumbnailUrl", "posterUrl"])

            if ch_id:
                meta = channels_meta.setdefault(ch_id, {"title": ch_title, "poster": ""})
                if ch_title and meta["title"] == ch_id:
                    meta["title"] = ch_title
                if ch_poster and not meta["poster"]:
                    meta["poster"] = ch_poster
                programs_by_channel.setdefault(ch_id, {})

            for prog in ch.get("programs") or []:
                p_ch_id = clean_text(prog.get("channelId")) or ch_id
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

                merged_prog = dict(prog)
                merged_prog["channelId"] = p_ch_id
                merged_prog = enrich_with_vod(merged_prog, vod_by_id)

                channels_meta.setdefault(p_ch_id, {"title": p_ch_id, "poster": ""})
                ch_progs = programs_by_channel.setdefault(p_ch_id, {})
                slot_key = (dt_start_jst.isoformat(), dt_end_jst.isoformat())
                ch_progs[slot_key] = {
                    "dt_start": dt_start_jst,
                    "dt_end": dt_end_jst,
                    "prog": merged_prog,
                }

    sorted_ch_ids = sorted(
        channels_meta.keys(),
        key=lambda x: (0, int(x)) if x.isdigit() else (1, x),
    )

    for ch_id in sorted_ch_ids:
        meta = channels_meta[ch_id]
        ch_el = ET.SubElement(tv, "channel", attrib={"id": ch_id})
        disp = ET.SubElement(ch_el, "display-name", attrib={"lang": lang})
        disp.text = meta["title"]
        if meta["poster"]:
            ET.SubElement(ch_el, "icon", attrib={"src": meta["poster"]})

    for ch_id in sorted_ch_ids:
        fallback_img = channels_meta[ch_id]["poster"]
        ch_progs = programs_by_channel.get(ch_id, {})

        sorted_items = sorted(
            ch_progs.values(),
            key=lambda entry: entry["dt_start"],
        )

        for entry in sorted_items:
            dt_start_jst: datetime = entry["dt_start"]
            dt_end_jst: datetime = entry["dt_end"]
            prog: dict = entry["prog"]

            prog_title = clean_text(prog.get("title")) or "Untitled Programme"
            prog_desc = clean_text(prog.get("description") or prog.get("synopsis"))
            prog_genre = clean_text(prog.get("genreName") or prog.get("genre"))
            rating = extract_rating(prog_title, clean_text(prog.get("rating")))
            poster_url = pick_url(prog, ["thumbnailUrl", "posterUrl"], fallback=fallback_img)

            playable_url = clean_text(prog.get("_playableUrl"))
            drm_info = prog.get("_drm") or {}
            has_drm = bool(drm_info.get("has_drm"))
            license_key = clean_text(drm_info.get("licenseKey"))

            prog_el = ET.SubElement(
                tv,
                "programme",
                attrib={
                    "start": to_xmltv_time(dt_start_jst),
                    "stop": to_xmltv_time(dt_end_jst),
                    "channel": ch_id,
                },
            )

            t_el = ET.SubElement(prog_el, "title", attrib={"lang": lang})
            t_el.text = prog_title

            info_badges = []
            rating_tag = f"[{rating}]" if rating else ""
            if rating_tag and rating_tag not in prog_title and rating_tag not in prog_desc:
                info_badges.append(rating_tag)
            if prog.get("_vod_matched"):
                v_start = clean_text(prog.get("vodStart"))[:10]
                v_end = clean_text(prog.get("vodEnd"))[:10]
                if v_start and v_end:
                    info_badges.append(f"[VOD: {v_start} ~ {v_end}]")
                else:
                    info_badges.append("[VOD]")
            if has_drm and license_key:
                info_badges.append(f"[DRM Widevine Key: {license_key}]")

            desc_parts = []
            if info_badges:
                desc_parts.append(" ".join(info_badges))
            if prog_desc:
                desc_parts.append(prog_desc)
            copyright_txt = clean_text(prog.get("copyright"))
            if copyright_txt:
                desc_parts.append(f"({copyright_txt})")

            if desc_parts:
                d_el = ET.SubElement(prog_el, "desc", attrib={"lang": lang})
                d_el.text = " ".join(desc_parts)

            if prog_genre:
                c_el = ET.SubElement(prog_el, "category", attrib={"lang": lang})
                c_el.text = prog_genre

            if rating:
                r_el = ET.SubElement(prog_el, "rating", attrib={"system": "age"})
                v_el = ET.SubElement(r_el, "value")
                v_el.text = rating

            if poster_url:
                ET.SubElement(prog_el, "icon", attrib={"src": poster_url})

            if playable_url.startswith(("http://", "https://")):
                u_el = ET.SubElement(prog_el, "url")
                u_el.text = playable_url

    if pretty:
        ET.indent(tv, space="  ")
    body = ET.tostring(tv, encoding="unicode", xml_declaration=False)
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{body}'


def write_gzip_xml(xml_bytes: bytes, out_gz_path: str) -> None:
    out_dir = os.path.dirname(out_gz_path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(out_gz_path, "wb") as raw_f:
        with gzip.GzipFile(filename="epg.xml", mode="wb", fileobj=raw_f, compresslevel=9, mtime=0) as gz_f:
            gz_f.write(xml_bytes)


def main():
    t0 = time.perf_counter()
    parser = argparse.ArgumentParser(description="Parallel H-7..H+1 XMLTV & Gzip generator")
    parser.add_argument("--anchor-date", default="", help="Tanggal acuan YYYY-MM-DD (default: hari ini JST)")
    parser.add_argument("--past-days", type=int, default=7, help="Hari ke belakang (default: 7 -> H-7)")
    parser.add_argument("--future-days", type=int, default=1, help="Hari ke depan (default: 1 -> H+1)")
    parser.add_argument("--platform", default="WEB", help="Platform API (default: WEB)")
    parser.add_argument("--lang", default="ja", help="Kode bahasa XMLTV (default: ja)")
    parser.add_argument("--schedule-workers", type=int, default=6, help="Worker paralel fetch jadwal (default: 6)")
    parser.add_argument("--workers", type=int, default=16, help="Worker paralel fetch detail VOD (default: 16)")
    parser.add_argument("--timeout", type=float, default=15.0, help="Timeout HTTP detik (default: 15.0)")
    parser.add_argument("--retries", type=int, default=2, help="Jumlah retry saat gagal (default: 2)")
    parser.add_argument("--backoff", type=float, default=0.5, help="Jeda backoff detik (default: 0.5)")
    parser.add_argument("--no-vod-cache", action="store_true", help="Abaikan cache VOD dan ambil ulang dari API")
    parser.add_argument("--pretty", action="store_true", help="Format XML dengan indentasi")
    parser.add_argument("--cache-dir", default="data/epg_cache", help="Direktori cache harian & VOD")
    parser.add_argument("--out-xml", default="epg.xml", help="Path output XMLTV")
    parser.add_argument("--out-gz", default="epg.xml.gz", help="Path output XMLTV Gzip")
    args = parser.parse_args()

    anchor_date, window_dates = get_window_dates(args.anchor_date, args.past_days, args.future_days)
    active_date_strs = {d.isoformat() for d in window_dates}
    window_start_jst = datetime.combine(window_dates[0], datetime.min.time(), tzinfo=JST)
    window_end_jst = datetime.combine(window_dates[-1] + timedelta(days=1), datetime.min.time(), tzinfo=JST)

    ordered_payloads: list[dict | None] = [None] * len(window_dates)
    with ThreadPoolExecutor(max_workers=max(1, args.schedule_workers)) as sched_pool:
        sched_futures = [
            sched_pool.submit(
                load_or_fetch_day,
                idx,
                day,
                anchor_date,
                args.platform,
                args.cache_dir,
                args.timeout,
                args.retries,
                args.backoff,
            )
            for idx, day in enumerate(window_dates)
        ]
        for fut in as_completed(sched_futures):
            idx, data = fut.result()
            ordered_payloads[idx] = data

    payloads = [p for p in ordered_payloads if p is not None]
    if not payloads:
        raise RuntimeError("Tidak ada data EPG yang berhasil dimuat.")

    needed_vod_ids = collect_needed_vod_ids(payloads, window_start_jst, window_end_jst)
    prune_old_cache(args.cache_dir, active_date_strs, set(needed_vod_ids))

    vod_by_id: dict[str, dict] = {}
    failed_vod_ids: list[str] = []
    if needed_vod_ids:
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as vod_pool:
            vod_futures = [
                vod_pool.submit(
                    load_or_fetch_vod,
                    vid,
                    args.platform,
                    args.cache_dir,
                    args.timeout,
                    args.retries,
                    args.backoff,
                    args.no_vod_cache,
                )
                for vid in needed_vod_ids
            ]
            for fut in as_completed(vod_futures):
                vid, item = fut.result()
                if item:
                    vod_by_id[vid] = item
                else:
                    failed_vod_ids.append(vid)

    xml_content = build_xmltv(
        payloads=payloads,
        window_dates=window_dates,
        vod_by_id=vod_by_id,
        lang=args.lang,
        pretty=args.pretty,
    )
    xml_bytes = xml_content.encode("utf-8")

    out_dir = os.path.dirname(args.out_xml)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.out_xml, "wb") as f:
        f.write(xml_bytes)

    if args.out_gz:
        write_gzip_xml(xml_bytes, args.out_gz)

    elapsed = time.perf_counter() - t0
    raw_kb = len(xml_bytes) / 1024
    gz_kb = (os.path.getsize(args.out_gz) / 1024) if args.out_gz and os.path.isfile(args.out_gz) else 0
    print(
        f"[DONE in {elapsed:.2f}s] {args.out_xml} ({raw_kb:.1f} KB) | "
        f"{args.out_gz} ({gz_kb:.1f} KB) | VOD: {len(vod_by_id)}/{len(needed_vod_ids)}"
        f"{f' (gagal: {len(failed_vod_ids)})' if failed_vod_ids else ''}"
    )


if __name__ == "__main__":
    main()

    xml_content = build_xmltv(
        payloads=payloads,
        window_dates=window_dates,
        vod_by_id=vod_by_id,
        lang=args.lang,
        pretty=args.pretty,
    )
    xml_bytes = xml_content.encode("utf-8")

    out_dir = os.path.dirname(args.out_xml)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.out_xml, "wb") as f:
        f.write(xml_bytes)

    if args.out_gz:
        write_gzip_xml(xml_bytes, args.out_gz)

    elapsed = time.perf_counter() - t0
    raw_kb = len(xml_bytes) / 1024
    gz_kb = (os.path.getsize(args.out_gz) / 1024) if args.out_gz and os.path.isfile(args.out_gz) else 0
    print(
        f"[DONE in {elapsed:.2f}s] {args.out_xml} ({raw_kb:.1f} KB) | "
        f"{args.out_gz} ({gz_kb:.1f} KB) | VOD: {len(vod_by_id)}/{len(needed_vod_ids)}"
        f"{f' (gagal: {len(failed_vod_ids)})' if failed_vod_ids else ''}"
    )


if __name__ == "__main__":
    main()

