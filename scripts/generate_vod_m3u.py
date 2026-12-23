import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
import gzip
import html
import json
import os
import re
import time
import urllib.error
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
    if not isinstance(item, dict):
        return fallback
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


def get_window_dates(anchor_str: str = "", past_days: int = 7, future_days: int = 1) -> list[date]:
    anchor = date.fromisoformat(anchor_str.strip()) if anchor_str else datetime.now(JST).date()
    return [anchor + timedelta(days=offset) for offset in range(-abs(past_days), abs(future_days) + 1)]


def load_day_payload(cache_dir: str, day_str: str) -> dict | None:
    gz_file = os.path.join(cache_dir, f"programs_{day_str}.json.gz")
    if os.path.isfile(gz_file):
        with gzip.open(gz_file, "rt", encoding="utf-8") as f:
            return json.load(f)

    raw_file = os.path.join(cache_dir, f"programs_{day_str}.json")
    if os.path.isfile(raw_file):
        with open(raw_file, "r", encoding="utf-8") as f:
            return json.load(f)

    return None


def build_stream_url(vod_url: str) -> str:
    if not vod_url:
        return ""
    if "|" in vod_url:
        return vod_url
    return f"{vod_url}|Referer={DEFAULT_REFERER}&User-Agent={DEFAULT_USER_AGENT}"


def build_license_key(license_url: str) -> str:
    if not license_url:
        return ""
    if "|R{SSM}|" in license_url:
        return license_url
    if "Content-Type=" not in license_url:
        return f"{license_url}|Content-Type=application/octet-stream&Referer={DEFAULT_REFERER}|R{{SSM}}|"
    return f"{license_url}|R{{SSM}}|"


def extract_stream_from_obj(obj: dict) -> str:
    if not isinstance(obj, dict):
        return ""
    for key in ("vodUrl", "manifestUrl", "streamUrl", "hlsUrl", "playUrl", "url"):
        val = clean_text(obj.get(key))
        if val.startswith(("http://", "https://")):
            return val
    return ""


def extract_drm_from_obj(vod_item: dict, container_data: dict, vod_url: str) -> dict:
    drm_dict: dict = {}
    if isinstance(container_data, dict) and isinstance(container_data.get("drm"), dict):
        drm_dict.update(container_data["drm"])
    if isinstance(vod_item, dict) and isinstance(vod_item.get("drm"), dict):
        drm_dict.update(vod_item["drm"])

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

    has_drm = bool(
        drm_dict
        or ("hls-drm" in vod_url.lower())
        or ("/drm/" in vod_url.lower())
    )

    if not has_drm:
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


def fetch_vod_api(
    episode_id: str,
    platform: str = "WEB",
    timeout: float = 15.0,
    retries: int = 2,
    backoff_sec: float = 0.5,
) -> tuple[str, dict | None, str]:
    query = urllib.parse.urlencode({"platform": platform})
    url = f"{VOD_DETAIL_API_URL}/{urllib.parse.quote(str(episode_id))}?{query}"

    last_err = ""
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
                raw_body = resp.read().decode("utf-8")
                payload = json.loads(raw_body)
                data = payload.get("data")

                container = data if isinstance(data, dict) else {}
                selected: dict | None = None

                if isinstance(container.get("vods"), list) and container["vods"]:
                    for item in container["vods"]:
                        if not isinstance(item, dict):
                            continue
                        item_ep_id = clean_text(item.get("episodeId"))
                        item_id = clean_text(item.get("id"))
                        if str(episode_id).strip() in (item_ep_id, item_id):
                            selected = dict(item)
                            break
                    if selected is None and isinstance(container["vods"][0], dict):
                        selected = dict(container["vods"][0])
                elif isinstance(data, list) and data and isinstance(data[0], dict):
                    selected = dict(data[0])
                elif isinstance(container, dict) and extract_stream_from_obj(container):
                    selected = dict(container)

                if not selected:
                    return episode_id, None, f"data kosong/tidak ada vods: {raw_body[:220]}"

                vod_url = extract_stream_from_obj(selected) or extract_stream_from_obj(container)
                if not vod_url:
                    return episode_id, None, f"tidak ada vodUrl di respons: {raw_body[:220]}"

                drm_info = extract_drm_from_obj(selected, container, vod_url)
                selected["_vodUrl"] = vod_url
                selected["_playableUrl"] = build_stream_url(vod_url)
                selected["_drm"] = drm_info
                return episode_id, selected, ""

        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="ignore")[:180]
            except Exception:
                pass
            last_err = f"HTTP {e.code}: {err_body}"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"

        if attempt < attempts:
            time.sleep(backoff_sec * attempt)

    return episode_id, None, last_err


def main():
    parser = argparse.ArgumentParser(description="Generate VOD M3U (tanpa EPG) dari program vodStatus == 1")
    parser.add_argument("--anchor-date", default="", help="Tanggal acuan YYYY-MM-DD (default: hari ini JST)")
    parser.add_argument("--past-days", type=int, default=7, help="Hari ke belakang (default: 7 -> H-7)")
    parser.add_argument("--future-days", type=int, default=1, help="Hari ke depan (default: 1 -> H+1)")
    parser.add_argument("--cache-dir", default="data/epg_cache", help="Direktori file programs_YYYY-MM-DD.json.gz/.json")
    parser.add_argument("--platform", default="WEB", help="Platform API (default: WEB)")
    parser.add_argument("--workers", type=int, default=16, help="Worker paralel panggil API VOD (default: 16)")
    parser.add_argument("--timeout", type=float, default=15.0, help="Timeout HTTP detik (default: 15.0)")
    parser.add_argument("--retries", type=int, default=2, help="Jumlah retry HTTP (default: 2)")
    parser.add_argument("--backoff", type=float, default=0.5, help="Jeda backoff detik (default: 0.5)")
    parser.add_argument("--group-mode", choices=["channel", "vod"], default="channel")
    parser.add_argument("--out-m3u", default="rakuten_vod.m3u", help="Path output file M3U VOD")
    args = parser.parse_args()

    window_dates = get_window_dates(args.anchor_date, args.past_days, args.future_days)

    channels_meta: dict[str, dict] = {}
    vod_programs: list[dict] = []
    seen_episode_ids: set[str] = set()
    files_read = 0

    for day in window_dates:
        payload = load_day_payload(args.cache_dir, day.isoformat())
        if not payload:
            continue

        files_read += 1
        for ch in payload.get("data") or []:
            if not isinstance(ch, dict):
                continue

            ch_id = clean_text(ch.get("id"))
            ch_title = clean_text(ch.get("title")) or ch_id
            ch_logo = pick_url(ch, ["thumbnailUrl", "altThumbnailUrl", "posterUrl"])
            try:
                ch_order = int(ch.get("order"))
            except (ValueError, TypeError):
                ch_order = 999999

            if ch_id:
                channels_meta.setdefault(
                    ch_id,
                    {"id": ch_id, "title": ch_title, "logo": ch_logo, "order": ch_order},
                )

            for prog in ch.get("programs") or []:
                if not isinstance(prog, dict):
                    continue

                if prog.get("vodStatus") not in (1, "1", True):
                    continue

                episode_id = clean_text(prog.get("episodeId"))
                if not episode_id or episode_id in seen_episode_ids:
                    continue
                seen_episode_ids.add(episode_id)

                p_ch_id = clean_text(prog.get("channelId")) or ch_id
                dt_start = parse_iso_dt(clean_text(prog.get("start")))
                dt_start_jst = dt_start.astimezone(JST) if dt_start else datetime.min.replace(tzinfo=JST)

                channels_meta.setdefault(
                    p_ch_id,
                    {"id": p_ch_id, "title": p_ch_id, "logo": ch_logo, "order": ch_order},
                )

                vod_programs.append(
                    {
                        "episode_id": episode_id,
                        "ch_id": p_ch_id,
                        "title": clean_text(prog.get("title")) or f"VOD {episode_id}",
                        "logo": pick_url(prog, ["thumbnailUrl", "posterUrl"], fallback=ch_logo),
                        "dt_start": dt_start_jst,
                    }
                )

    print(
        f"[SCAN] File JSON dibaca: {files_read} | Program vodStatus == 1 dengan episodeId: {len(vod_programs)}"
    )

    vod_results: dict[str, dict] = {}
    sample_error = ""

    if vod_programs:
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = [
                pool.submit(
                    fetch_vod_api,
                    item["episode_id"],
                    args.platform,
                    args.timeout,
                    args.retries,
                    args.backoff,
                )
                for item in vod_programs
            ]
            for fut in as_completed(futures):
                ep_id, vod_data, err_msg = fut.result()
                if vod_data:
                    vod_results[ep_id] = vod_data
                elif not sample_error and err_msg:
                    sample_error = f"episodeId {ep_id} -> {err_msg}"

    if sample_error and not vod_results:
        print(f"[WARN] Semua panggilan API VOD gagal. Contoh error pertama: {sample_error}")

    def sort_key(item: dict) -> tuple[int, int, str, datetime]:
        meta = channels_meta.get(item["ch_id"], {})
        ch_order = meta.get("order", 999999)
        raw_ch = item["ch_id"]
        ch_num = int(raw_ch) if raw_ch.isdigit() else 999999
        return (ch_order, ch_num, raw_ch, item["dt_start"])

    sorted_programs = sorted(vod_programs, key=sort_key)

    lines: list[str] = ["#EXTM3U"]
    written_count = 0
    drm_count = 0

    for item in sorted_programs:
        vod_data = vod_results.get(item["episode_id"])
        if not vod_data:
            continue

        ch_meta = channels_meta.get(item["ch_id"], {})
        ch_name = ch_meta.get("title") or item["ch_id"]
        stamp = item["dt_start"].strftime("%m/%d %H:%M") if item["dt_start"].year > 1 else ""
        display_title = f"[{stamp}] {item['title']}" if stamp else item["title"]
        group_title = "Rakuten VOD" if args.group_mode == "vod" else f"VOD - {ch_name}"
        logo = pick_url(vod_data, ["thumbnailUrl", "posterUrl"], fallback=item["logo"])

        extinf = [
            "#EXTINF:-1",
            f'tvg-name="{escape_attr(display_title)}"',
        ]
        if logo:
            extinf.append(f'tvg-logo="{escape_attr(logo)}"')
        extinf.append(f'group-title="{escape_attr(group_title)}"')

        lines.append(f"{' '.join(extinf)},{display_title}")

        drm_info = vod_data.get("_drm") or {}
        if drm_info.get("has_drm"):
            drm_count += 1
            lines.append("#KODIPROP:inputstream=inputstream.adaptive")
            lines.append(f"#KODIPROP:inputstream.adaptive.manifest_type={drm_info.get('manifest_type', 'hls')}")
            lines.append("#KODIPROP:inputstream.adaptive.license_type=com.widevine.alpha")
            if drm_info.get("license_key"):
                lines.append(f"#KODIPROP:inputstream.adaptive.license_key={drm_info['license_key']}")

        lines.append(vod_data["_playableUrl"])
        lines.append("")
        written_count += 1

    out_dir = os.path.dirname(args.out_m3u)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    with open(args.out_m3u, "w", encoding="utf-8") as f:
        f.write("\n".join(lines).strip() + "\n")

    print(f"[DONE] {args.out_m3u} -> Berhasil ditulis: {written_count}/{len(vod_programs)} acara VOD (DRM: {drm_count})")


if __name__ == "__main__":
    main()