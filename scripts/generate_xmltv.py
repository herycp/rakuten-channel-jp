import argparse
from datetime import date, datetime, timedelta, timezone
import html
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

API_URL = "https://backendapi.channel.rakuten.co.jp/platform/content/programs"
JST = timezone(timedelta(hours=9))


def fetch_programs(date_str: str, platform: str = "WEB") -> dict:
    query = urllib.parse.urlencode({"date": date_str, "platform": platform})
    url = f"{API_URL}?{query}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://channel.rakuten.co.jp/",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def clean_text(val: object) -> str:
    if not val:
        return ""
    text = html.unescape(str(val))
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def pick_url(item: dict, keys: list[str], fallback: str = "") -> str:
    for k in keys:
        val = clean_text(item.get(k))
        if val.startswith(("http://", "https://")):
            return val
    return fallback


def parse_iso_dt(iso_str: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso_str)
    except ValueError:
        return None


def to_xmltv_time(iso_str: str) -> str:
    dt = parse_iso_dt(iso_str)
    if not dt:
        return iso_str
    offset = dt.strftime("%z")
    return dt.strftime("%Y%m%d%H%M%S") + (f" {offset}" if offset else "")


def extract_rating(title: str) -> str:
    match = re.search(r"\[([^\[\]]+)\]\s*$", title)
    return match.group(1).strip() if match else ""


def get_three_day_window(anchor_str: str = "") -> list[date]:
    """Mengembalikan [H-1, H-0, H+1] dalam urutan kronologis."""
    if anchor_str:
        anchor = date.fromisoformat(anchor_str.strip())
    else:
        anchor = datetime.now(JST).date()
    return [anchor + timedelta(days=offset) for offset in (-1, 0, 1)]


def prune_old_cache(cache_dir: str, active_dates: set[str]) -> None:
    """Menghapus cache tanggal lama yang sudah keluar dari jendela 3 hari."""
    if not cache_dir or not os.path.isdir(cache_dir):
        return
    for fname in os.listdir(cache_dir):
        if not fname.endswith(".json"):
            continue
        day_key = fname[:-5]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_key) and day_key not in active_dates:
            old_path = os.path.join(cache_dir, fname)
            try:
                os.remove(old_path)
                print(f"[ROTATE] Menghapus cache kedaluwarsa: {day_key}")
            except OSError as exc:
                print(f"[WARN] Gagal menghapus {old_path}: {exc}")


def load_or_fetch_day(day: date, platform: str, cache_dir: str) -> dict | None:
    day_str = day.isoformat()
    cache_file = os.path.join(cache_dir, f"{day_str}.json") if cache_dir else ""

    try:
        payload = fetch_programs(day_str, platform)
        if cache_file:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"[FETCH OK] {day_str}")
        return payload
    except Exception as exc:
        print(f"[WARN] Gagal fetch {day_str}: {exc}")
        if cache_file and os.path.isfile(cache_file):
            print(f"[CACHE HIT] Memakai cache lokal untuk {day_str}")
            with open(cache_file, "r", encoding="utf-8") as f:
                return json.load(f)
        return None


def build_xmltv(payloads: list[dict], window_dates: list[date], lang: str = "ja") -> str:
    window_start_jst = datetime.combine(window_dates[0], datetime.min.time(), tzinfo=JST)
    window_end_jst = datetime.combine(window_dates[-1] + timedelta(days=1), datetime.min.time(), tzinfo=JST)

    tv = ET.Element(
        "tv",
        attrib={
            "date": datetime.now(JST).strftime("%Y%m%d%H%M%S +0900"),
            "source-info-name": "Rakuten Channel",
            "generator-info-name": "rakuten-xmltv-3day-rotator",
        },
    )

    channels_meta: dict[str, dict[str, str]] = {}
    # Menyimpan program per channel: ch_id -> {(start_iso, end_iso): prog_dict}
    programs_by_channel: dict[str, dict[tuple[str, str], dict]] = {}

    for payload in payloads:
        for ch in payload.get("data") or []:
            ch_id = clean_text(ch.get("id"))
            ch_title = clean_text(ch.get("title")) or ch_id
            ch_poster = pick_url(ch, ["thumbnailUrl", "posterUrl", "thumbnail", "imageUrl", "image"])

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

                # Filter agar hanya program yang beririsan dengan jendela [H-1 00:00 JST, H+1 24:00 JST)
                if dt_end <= window_start_jst or dt_start >= window_end_jst:
                    continue

                channels_meta.setdefault(p_ch_id, {"title": p_ch_id, "poster": ""})
                ch_progs = programs_by_channel.setdefault(p_ch_id, {})
                prog_key = (start_raw, end_raw)

                # Rotasi/update: data terbaru menimpa entri pada slot waktu yang sama
                ch_progs[prog_key] = prog

    # Tulis daftar channel terurut berdasarkan ID numerik bila memungkinkan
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

    # Tulis program terurut kronologis per channel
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
            prog_genre = clean_text(
                prog.get("genreName")
                or prog.get("genre")
                or prog.get("categoryName")
                or prog.get("category")
            )
            rating = extract_rating(prog_title)
            poster_url = pick_url(
                prog,
                ["thumbnailUrl", "posterUrl", "thumbnail", "imageUrl", "image"],
                fallback=fallback_img,
            )

            prog_el = ET.SubElement(
                tv,
                "programme",
                attrib={
                    "start": to_xmltv_time(start_raw),
                    "stop": to_xmltv_time(end_raw),
                    "channel": ch_id,
                },
            )

            title_el = ET.SubElement(prog_el, "title", attrib={"lang": lang})
            title_el.text = prog_title

            if prog_desc:
                desc_text = (
                    f"[{rating}] {prog_desc}"
                    if rating and f"[{rating}]" not in prog_desc
                    else prog_desc
                )
                desc_el = ET.SubElement(prog_el, "desc", attrib={"lang": lang})
                desc_el.text = desc_text

            if prog_genre:
                cat_el = ET.SubElement(prog_el, "category", attrib={"lang": lang})
                cat_el.text = prog_genre

            if rating:
                rating_el = ET.SubElement(prog_el, "rating", attrib={"system": "age"})
                val_el = ET.SubElement(rating_el, "value")
                val_el.text = rating

            if poster_url:
                ET.SubElement(prog_el, "icon", attrib={"src": poster_url})

    ET.indent(tv, space="  ")
    return ET.tostring(tv, encoding="unicode", xml_declaration=True)


def main():
    parser = argparse.ArgumentParser(description="Generate 3-day rotating XMLTV EPG")
    parser.add_argument(
        "--anchor-date",
        default="",
        help="Tanggal acuan (YYYY-MM-DD); window otomatis menjadi H-1, H-0, H+1",
    )
    parser.add_argument("--platform", default="WEB", help="Platform API (default: WEB)")
    parser.add_argument("--lang", default="ja", help="Kode bahasa XMLTV (default: ja)")
    parser.add_argument("--cache-dir", default="data/epg_cache", help="Direktori cache harian")
    parser.add_argument("--out-xml", default="epg.xml", help="Path output XMLTV")
    args = parser.parse_args()

    window_dates = get_three_day_window(args.anchor_date)
    active_date_strs = {d.isoformat() for d in window_dates}
    print(f"[WINDOW] 3 Hari Aktif: {[d.isoformat() for d in window_dates]}")

    prune_old_cache(args.cache_dir, active_date_strs)

    payloads = []
    for d in window_dates:
        data = load_or_fetch_day(d, args.platform, args.cache_dir)
        if data is not None:
            payloads.append(data)

    if not payloads:
        raise RuntimeError("Tidak ada data EPG yang berhasil dimuat untuk jendela 3 hari.")

    xml_content = build_xmltv(payloads, window_dates=window_dates, lang=args.lang)
    out_dir = os.path.dirname(args.out_xml)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    with open(args.out_xml, "w", encoding="utf-8") as f:
        f.write(xml_content)

    print(f"[DONE] XMLTV 3 hari tersimpan ke {args.out_xml}")


if __name__ == "__main__":
    main()
