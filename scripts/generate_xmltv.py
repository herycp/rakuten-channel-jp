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

from translator import (
    EpgTranslator,
    load_name_map_file,
    make_slot_fingerprint,
    resolve_channel_name,
    resolve_group_name,
)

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


def load_json_auto(path: str) -> dict | None:
    if not path or not os.path.isfile(path):
        return None
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json_gz(path: str, payload: dict) -> None:
    out_dir = os.path.dirname(path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with gzip.open(tmp_path, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp_path, path)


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
                    "Origin": "https://channel.rakuten.co.jp",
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
    if not isinstance(item, dict):
        return ""
    for key in ("vodUrl", "manifestUrl", "streamUrl", "hlsUrl", "playUrl", "url"):
        val = clean_text(item.get(key))
        if val.startswith(("http://", "https://")):
            return val
    return ""


def fetch_vod_by_episode_id(
    episode_id: str,
    platform: str = "WEB",
    timeout: float = 15.0,
    retries: int = 2,
    backoff_sec: float = 0.5,
) -> dict | None:
    query = urllib.parse.urlencode({"platform": platform})
    url = f"{VOD_DETAIL_API_URL}/{urllib.parse.quote(str(episode_id))}?{query}"
    payload = http_get_json(url, timeout=timeout, retries=retries, backoff_sec=backoff_sec)
    data = payload.get("data")

    container = data if isinstance(data, dict) else {}
    selected: dict | None = None
    target_id = str(episode_id).strip()

    if isinstance(container.get("vods"), list) and container["vods"]:
        for item in container["vods"]:
            if not isinstance(item, dict):
                continue
            item_ep_id = clean_text(item.get("episodeId"))
            item_id = clean_text(item.get("id"))
            if target_id in (item_ep_id, item_id):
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

    vod_url = extract_vod_stream_url(selected) or extract_vod_stream_url(container)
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


def get_prog_episode_id(prog: dict) -> str:
    return clean_text(prog.get("episodeId"))


def extract_rating(title: str, explicit_rating: str = "") -> str:
    if explicit_rating:
        return clean_text(explicit_rating)
    match = re.search(r"\[([^\[\]]+)\]\s*$", title)
    return match.group(1).strip() if match else ""


def strip_trailing_rating(title: str, rating: str) -> tuple[str, str]:
    if not rating:
        return title, ""
    pattern = rf"\s*\[{re.escape(rating)}\]\s*$"
    if re.search(pattern, title):
        return re.sub(pattern, "", title).strip(), f" [{rating}]"
    return title, ""


def get_window_dates(anchor_str: str = "", past_days: int = 7, future_days: int = 1) -> tuple[date, list[date]]:
    anchor = date.fromisoformat(anchor_str.strip()) if anchor_str else datetime.now(JST).date()
    dates = [anchor + timedelta(days=offset) for offset in range(-abs(past_days), abs(future_days) + 1)]
    return anchor, dates


def prune_old_cache(cache_dir: str, active_dates: set[str]) -> None:
    """Hapus programs_*.json / .json.gz di luar window dan semua sisa vod_*.json lama."""
    if not cache_dir or not os.path.isdir(cache_dir):
        return
    for fname in os.listdir(cache_dir):
        fpath = os.path.join(cache_dir, fname)
        if not os.path.isfile(fpath):
            continue

        if fname.startswith("programs_") and fname.endswith(".json.gz"):
            day_key = fname[len("programs_") : -len(".json.gz")]
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_key) and day_key not in active_dates:
                try:
                    os.remove(fpath)
                except OSError:
                    pass
        elif fname.startswith("programs_") and fname.endswith(".json"):
            # Hapus versi mentah tak terkompresi agar tidak memenuhi repo
            try:
                os.remove(fpath)
            except OSError:
                pass
        elif fname.startswith("vod_") and fname.endswith(".json"):
            # Hapus file per-episode lama karena sudah digabung ke vod_cache.json.gz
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
    gz_file = os.path.join(cache_dir, f"programs_{day_str}.json.gz") if cache_dir else ""
    raw_file = os.path.join(cache_dir, f"programs_{day_str}.json") if cache_dir else ""
    is_historical = day <= (anchor - timedelta(days=2))

    if is_historical and cache_dir:
        cached = load_json_auto(gz_file) or load_json_auto(raw_file)
        if cached is not None:
            if gz_file and not os.path.isfile(gz_file):
                save_json_gz(gz_file, cached)
            return idx, cached

    try:
        payload = fetch_programs_by_date(
            day_str,
            platform=platform,
            timeout=timeout,
            retries=retries,
            backoff_sec=backoff_sec,
        )
        if gz_file:
            save_json_gz(gz_file, payload)
        return idx, payload
    except Exception:
        fallback = load_json_auto(gz_file) or load_json_auto(raw_file)
        return idx, fallback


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


def load_vod_cache_bundle(cache_dir: str) -> dict[str, dict]:
    if not cache_dir:
        return {}
    bundle_path = os.path.join(cache_dir, "vod_cache.json.gz")
    data = load_json_auto(bundle_path)
    return data if isinstance(data, dict) else {}


def save_vod_cache_bundle(cache_dir: str, vod_by_ep_id: dict[str, dict]) -> None:
    if not cache_dir:
        return
    bundle_path = os.path.join(cache_dir, "vod_cache.json.gz")
    save_json_gz(bundle_path, vod_by_ep_id)


def collect_needed_episode_ids(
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
                dt_start = parse_iso_dt(clean_text(prog.get("start")))
                dt_end = parse_iso_dt(clean_text(prog.get("end")))
                if not dt_start or not dt_end:
                    continue
                if dt_end <= window_start_jst or dt_start >= window_end_jst:
                    continue
                ep_id = get_prog_episode_id(prog)
                if ep_id:
                    needed.add(ep_id)
    return sorted(needed, key=lambda x: (0, int(x)) if x.isdigit() else (1, x))


def enrich_with_vod(prog: dict, vod_by_ep_id: dict[str, dict]) -> dict:
    enriched = dict(prog)
    ep_id = get_prog_episode_id(prog)
    if not is_vod_enabled(prog) or not ep_id:
        return enriched

    vod_item = vod_by_ep_id.get(ep_id)
    if not vod_item:
        return enriched

    vod_url = clean_text(vod_item.get("_vodUrl")) or extract_vod_stream_url(vod_item)
    playable_url = clean_text(vod_item.get("_playableUrl")) or build_stream_with_headers(vod_url)

    enriched["_vod_matched"] = True
    enriched["_playableUrl"] = playable_url

    vod_thumb = pick_url(vod_item, ["thumbnailUrl", "posterUrl"])
    if vod_thumb:
        enriched["thumbnailUrl"] = vod_thumb

    vod_desc = clean_text(vod_item.get("description"))
    sched_desc = clean_text(enriched.get("description"))
    if vod_desc and len(vod_desc) > len(sched_desc):
        enriched["description"] = vod_desc

    for field in ("genreName", "rating", "copyright"):
        if not enriched.get(field) and vod_item.get(field):
            enriched[field] = vod_item[field]

    return enriched


def collect_schedule_data(
    payloads: list[dict],
    window_dates: list[date],
    vod_by_ep_id: dict[str, dict],
) -> tuple[dict[str, dict[str, str]], dict[str, dict[tuple[str, str], dict[str, object]]], dict[str, dict[str, str]]]:
    window_start_jst = datetime.combine(window_dates[0], datetime.min.time(), tzinfo=JST)
    window_end_jst = datetime.combine(window_dates[-1] + timedelta(days=1), datetime.min.time(), tzinfo=JST)

    channels_meta: dict[str, dict[str, str]] = {}
    programs_by_channel: dict[str, dict[tuple[str, str], dict[str, object]]] = {}
    slots_by_fp: dict[str, dict[str, str]] = {}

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
                dt_start = parse_iso_dt(clean_text(prog.get("start")))
                dt_end = parse_iso_dt(clean_text(prog.get("end")))
                if not p_ch_id or not dt_start or not dt_end:
                    continue

                dt_start_jst = dt_start.astimezone(JST)
                dt_end_jst = dt_end.astimezone(JST)
                if dt_end_jst <= window_start_jst or dt_start_jst >= window_end_jst:
                    continue

                merged_prog = dict(prog)
                merged_prog["channelId"] = p_ch_id
                merged_prog = enrich_with_vod(merged_prog, vod_by_ep_id)

                raw_title = clean_text(merged_prog.get("title")) or "Untitled Programme"
                rating = extract_rating(raw_title, clean_text(merged_prog.get("rating")))
                title_body, rating_suffix = strip_trailing_rating(raw_title, rating)
                raw_desc = clean_text(merged_prog.get("description") or merged_prog.get("synopsis"))
                raw_genre = clean_text(merged_prog.get("genreName") or merged_prog.get("genre"))

                fp = make_slot_fingerprint(title_body, raw_desc, raw_genre)
                if fp not in slots_by_fp:
                    slots_by_fp[fp] = {
                        "title": title_body,
                        "desc": raw_desc,
                        "genre": raw_genre,
                    }

                channels_meta.setdefault(p_ch_id, {"title": p_ch_id, "poster": ""})
                ch_progs = programs_by_channel.setdefault(p_ch_id, {})
                slot_key = (dt_start_jst.isoformat(), dt_end_jst.isoformat())
                ch_progs[slot_key] = {
                    "dt_start": dt_start_jst,
                    "dt_end": dt_end_jst,
                    "prog": merged_prog,
                    "fp": fp,
                    "title_body": title_body,
                    "rating": rating,
                    "rating_suffix": rating_suffix,
                    "raw_desc": raw_desc,
                    "raw_genre": raw_genre,
                }

    return channels_meta, programs_by_channel, slots_by_fp


def build_xmltv(
    channels_meta: dict[str, dict[str, str]],
    programs_by_channel: dict[str, dict[tuple[str, str], dict[str, object]]],
    lang: str = "ja",
    pretty: bool = False,
    translated_slots: dict[str, dict[str, str]] | None = None,
    translator: EpgTranslator | None = None,
    channel_overrides: dict[str, str] | None = None,
    group_overrides: dict[str, str] | None = None,
    bilingual_names: bool = True,
    deduplicate_output: bool = False,
) -> tuple[str, dict[str, int]]:
    now_jst = datetime.now(JST)

    tv = ET.Element(
        "tv",
        attrib={
            "date": to_xmltv_time(now_jst),
            "source-info-name": "Rakuten Channel",
            "generator-info-name": f"rakuten-xmltv-{lang}",
        },
    )

    sorted_ch_ids = sorted(
        channels_meta.keys(),
        key=lambda x: (0, int(x)) if x.isdigit() else (1, x),
    )

    formatted_groups: dict[str, str] = {}

    for ch_id in sorted_ch_ids:
        meta = channels_meta[ch_id]
        disp_name = resolve_channel_name(
            original_title=meta["title"],
            channel_id=ch_id,
            channel_overrides=channel_overrides,
            translator=translator,
            bilingual=bilingual_names,
        )
        ch_el = ET.SubElement(tv, "channel", attrib={"id": ch_id})
        disp = ET.SubElement(ch_el, "display-name", attrib={"lang": lang})
        disp.text = disp_name
        if meta["poster"]:
            ET.SubElement(ch_el, "icon", attrib={"src": meta["poster"]})

    slots_pre_dedup = 0
    slots_post_dedup = 0
    dedup_dropped = 0

    for ch_id in sorted_ch_ids:
        fallback_img = channels_meta[ch_id]["poster"]
        ch_progs = programs_by_channel.get(ch_id, {})
        sorted_items = sorted(ch_progs.values(), key=lambda entry: entry["dt_start"])
        seen_fp_in_channel: set[str] = set()

        for entry in sorted_items:
            slots_pre_dedup += 1
            fp: str = entry["fp"]
            if deduplicate_output:
                if fp in seen_fp_in_channel:
                    dedup_dropped += 1
                    continue
                seen_fp_in_channel.add(fp)
            slots_post_dedup += 1

            dt_start_jst: datetime = entry["dt_start"]
            dt_end_jst: datetime = entry["dt_end"]
            prog: dict = entry["prog"]
            rating: str = entry["rating"]
            rating_suffix: str = entry["rating_suffix"]
            raw_genre: str = entry["raw_genre"]

            tr = (translated_slots or {}).get(fp) if lang != "ja" else None
            prog_title = f"{tr['title']}{rating_suffix}" if (tr and tr.get("title")) else f"{entry['title_body']}{rating_suffix}"
            prog_desc = tr["desc"] if (tr and tr.get("desc")) else entry["raw_desc"]
            translated_genre = tr["genre"] if (tr and tr.get("genre")) else raw_genre

            poster_url = pick_url(prog, ["thumbnailUrl", "posterUrl"], fallback=fallback_img)
            playable_url = clean_text(prog.get("_playableUrl"))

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

            # Penanda dirapikan: cukup "VOD Supported" tanpa tanggal & token DRM mentah
            desc_parts = []
            if prog.get("_vod_matched"):
                desc_parts.append("VOD Supported")
            if prog_desc:
                desc_parts.append(prog_desc)

            if desc_parts:
                d_el = ET.SubElement(prog_el, "desc", attrib={"lang": lang})
                d_el.text = " | ".join(desc_parts) if prog.get("_vod_matched") and prog_desc else desc_parts[0]

            if raw_genre:
                if bilingual_names and lang in ("ja", "en"):
                    if raw_genre not in formatted_groups:
                        formatted_groups[raw_genre] = resolve_group_name(
                            original_group=raw_genre,
                            group_overrides=group_overrides,
                            translator=translator,
                            bilingual=True,
                            fallback=raw_genre,
                        )
                    cat_text = formatted_groups[raw_genre]
                else:
                    cat_text = translated_genre
                c_el = ET.SubElement(prog_el, "category", attrib={"lang": lang})
                c_el.text = cat_text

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
    stats = {
        "slots_pre_dedup": slots_pre_dedup,
        "slots_post_dedup": slots_post_dedup,
        "dedup_dropped": dedup_dropped,
    }
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{body}', stats


def derive_lang_path(base_path: str, lang: str, primary_lang: str = "ja") -> str:
    if not base_path or lang == primary_lang:
        return base_path
    if base_path.endswith(".xml.gz"):
        return f"{base_path[:-7]}_{lang}.xml.gz"
    root, ext = os.path.splitext(base_path)
    return f"{root}_{lang}{ext}"


def write_gzip_xml(xml_bytes: bytes, out_gz_path: str, inner_name: str = "epg.xml") -> None:
    out_dir = os.path.dirname(out_gz_path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(out_gz_path, "wb") as raw_f:
        with gzip.GzipFile(filename=inner_name, mode="wb", fileobj=raw_f, compresslevel=9, mtime=0) as gz_f:
            gz_f.write(xml_bytes)


def main():
    t0 = time.perf_counter()
    parser = argparse.ArgumentParser(description="Parallel H-7..H+1 XMLTV & Gzip generator (JA/EN/ID)")
    parser.add_argument("--anchor-date", default="", help="Tanggal acuan YYYY-MM-DD (default: hari ini JST)")
    parser.add_argument("--past-days", type=int, default=7, help="Hari ke belakang (default: 7 -> H-7)")
    parser.add_argument("--future-days", type=int, default=1, help="Hari ke depan (default: 1 -> H+1)")
    parser.add_argument("--platform", default="WEB", help="Platform API (default: WEB)")
    parser.add_argument("--langs", default="ja,en,id", help="Daftar bahasa dipisah koma (default: ja,en,id)")
    parser.add_argument("--schedule-workers", type=int, default=6, help="Worker paralel fetch jadwal (default: 6)")
    parser.add_argument("--workers", type=int, default=16, help="Worker paralel fetch detail VOD (default: 16)")
    parser.add_argument("--timeout", type=float, default=15.0, help="Timeout HTTP detik (default: 15.0)")
    parser.add_argument("--retries", type=int, default=2, help="Jumlah retry saat gagal (default: 2)")
    parser.add_argument("--backoff", type=float, default=0.5, help="Jeda backoff detik (default: 0.5)")
    parser.add_argument("--no-vod-cache", action="store_true", help="Abaikan cache VOD dan ambil ulang dari API")
    parser.add_argument("--pretty", action="store_true", help="Format XML dengan indentasi")
    parser.add_argument("--cache-dir", default="data/epg_cache", help="Direktori cache harian & VOD")
    parser.add_argument("--out-xml", default="epg.xml", help="Path output dasar XMLTV")
    parser.add_argument("--out-gz", default="epg.xml.gz", help="Path output dasar XMLTV Gzip")
    parser.add_argument("--name-map", default="", help="Path JSON override manual channel/group (opsional)")
    parser.add_argument("--translate-cache", default="", help="Path cache terjemahan JSON")
    parser.add_argument("--translate-workers", type=int, default=4, help="Worker paralel Google Translate")
    parser.add_argument("--translate-delay", type=float, default=0.15, help="Jeda detik per request Google Translate")
    parser.add_argument("--max-translate", type=int, default=0, help="Batas maksimal API call per run (0 = tanpa batas)")
    parser.add_argument("--deduplicate-output", action="store_true", help="Hapus slot duplikat per channel di XMLTV")
    parser.add_argument("--no-bilingual-names", action="store_true", help="Nonaktifkan format 'Nama Inggris (Nama Asli)'")
    parser.add_argument("--no-translate", action="store_true", help="Skip panggilan API Google Translate")
    parser.add_argument("--status-json", default="", help="Simpan ringkasan progres terjemahan ke file JSON")
    args = parser.parse_args()

    target_langs: list[str] = []
    for part in args.langs.split(","):
        code = part.strip().lower()
        if code and code not in target_langs:
            target_langs.append(code)
    if not target_langs:
        target_langs = ["ja"]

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

    needed_episode_ids = collect_needed_episode_ids(payloads, window_start_jst, window_end_jst)
    prune_old_cache(args.cache_dir, active_date_strs)

    vod_cache_bundle = {} if args.no_vod_cache else load_vod_cache_bundle(args.cache_dir)
    vod_by_ep_id: dict[str, dict] = {}
    to_fetch_ids: list[str] = []

    for ep_id in needed_episode_ids:
        cached = vod_cache_bundle.get(ep_id)
        if isinstance(cached, dict):
            vod_url = clean_text(cached.get("_vodUrl")) or extract_vod_stream_url(cached)
            drm_info = cached.get("_drm") or extract_drm_details({}, cached, vod_url)
            if vod_url and not is_drm_expired(drm_info):
                cached["_vodUrl"] = vod_url
                cached["_playableUrl"] = clean_text(cached.get("_playableUrl")) or build_stream_with_headers(vod_url)
                cached["_drm"] = drm_info
                vod_by_ep_id[ep_id] = cached
                continue
        to_fetch_ids.append(ep_id)

    failed_episode_ids: list[str] = []
    if to_fetch_ids:
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as vod_pool:
            vod_futures = {
                vod_pool.submit(
                    fetch_vod_by_episode_id,
                    ep_id,
                    args.platform,
                    args.timeout,
                    args.retries,
                    args.backoff,
                ): ep_id
                for ep_id in to_fetch_ids
            }
            for fut in as_completed(vod_futures):
                ep_id = vod_futures[fut]
                try:
                    item = fut.result()
                    if item:
                        vod_by_ep_id[ep_id] = item
                    else:
                        failed_episode_ids.append(ep_id)
                except Exception:
                    failed_episode_ids.append(ep_id)

    save_vod_cache_bundle(args.cache_dir, vod_by_ep_id)

    channels_meta, programs_by_channel, slots_by_fp = collect_schedule_data(
        payloads=payloads,
        window_dates=window_dates,
        vod_by_ep_id=vod_by_ep_id,
    )

    translate_cache = args.translate_cache.strip() or os.path.join(args.cache_dir, "epg_translate_cache.json")
    channel_overrides, group_overrides = load_name_map_file(args.name_map.strip())
    translator = EpgTranslator(
        cache_path=translate_cache,
        timeout=args.timeout,
        retries=args.retries,
        delay_sec=args.translate_delay,
        max_api_calls=args.max_translate,
        enabled=not args.no_translate,
    )

    status_report: dict[str, object] = {
        "updated_at": datetime.now(JST).isoformat(),
        "window": f"{window_dates[0].isoformat()}..{window_dates[-1].isoformat()}",
        "channels": len(channels_meta),
        "unique_fingerprints": len(slots_by_fp),
        "vod_matched": f"{len(vod_by_ep_id)}/{len(needed_episode_ids)}",
        "deduplicate_output": args.deduplicate_output,
        "languages": {},
    }

    try:
        ordered_langs = [l for l in target_langs if l == "en"] + [l for l in target_langs if l not in ("en", "ja")]
        if "ja" in target_langs:
            ordered_langs.append("ja")

        for lang in ordered_langs:
            translated_slots = None
            tr_stats: dict[str, object] = {}

            if lang != "ja":
                translated_slots, tr_stats = translator.translate_slots(
                    slots_by_fp=slots_by_fp,
                    target_lang=lang,
                    workers=args.translate_workers,
                )

            xml_content, slot_stats = build_xmltv(
                channels_meta=channels_meta,
                programs_by_channel=programs_by_channel,
                lang=lang,
                pretty=args.pretty,
                translated_slots=translated_slots,
                translator=translator,
                channel_overrides=channel_overrides,
                group_overrides=group_overrides,
                bilingual_names=not args.no_bilingual_names,
                deduplicate_output=args.deduplicate_output,
            )
            xml_bytes = xml_content.encode("utf-8")

            out_xml = derive_lang_path(args.out_xml, lang, primary_lang="ja")
            out_dir = os.path.dirname(out_xml)
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)
            with open(out_xml, "wb") as f:
                f.write(xml_bytes)

            out_gz = derive_lang_path(args.out_gz, lang, primary_lang="ja") if args.out_gz else ""
            if out_gz:
                write_gzip_xml(xml_bytes, out_gz, inner_name=os.path.basename(out_xml))

            raw_kb = len(xml_bytes) / 1024
            gz_kb = (os.path.getsize(out_gz) / 1024) if out_gz and os.path.isfile(out_gz) else 0
            status_report["languages"][lang] = {
                "xml": out_xml,
                "gz": out_gz,
                "xml_kb": round(raw_kb, 1),
                "gz_kb": round(gz_kb, 1),
                **slot_stats,
                **tr_stats,
            }

            extra = ""
            if tr_stats:
                extra = (
                    f" | tr: {tr_stats['done']}/{tr_stats['unique_fingerprints']} "
                    f"({tr_stats['percent']}%, hit={tr_stats['cache_hits']}, new={tr_stats['newly_translated']}, "
                    f"pending={tr_stats['pending']})"
                )
            print(
                f"[{lang.upper()}] {out_xml} ({raw_kb:.1f} KB) | {out_gz} ({gz_kb:.1f} KB) | "
                f"slots: {slot_stats['slots_post_dedup']}/{slot_stats['slots_pre_dedup']} "
                f"(drop={slot_stats['dedup_dropped']}){extra}"
            )
    finally:
        translator.save_cache(force=True)

    if args.status_json.strip():
        s_path = args.status_json.strip()
        s_dir = os.path.dirname(s_path)
        if s_dir:
            os.makedirs(s_dir, exist_ok=True)
        with open(s_path, "w", encoding="utf-8") as f:
            json.dump(status_report, f, ensure_ascii=False, indent=2)

    elapsed = time.perf_counter() - t0
    print(
        f"[DONE in {elapsed:.2f}s] VOD: {len(vod_by_ep_id)}/{len(needed_episode_ids)}"
        f"{f' (gagal: {len(failed_episode_ids)})' if failed_episode_ids else ''}"
    )


if __name__ == "__main__":
    main()