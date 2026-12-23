from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

JST = timezone(timedelta(hours=9))
GOOGLE_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)

HAS_JAPANESE_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]")

# Group unik dari rakuten.m3u
GROUP_NAME_OVERRIDES: dict[str, str] = {
    "ニュース／報道": "News & Reports",
    "情報／ワイドショー": "Info & Variety Shows",
    "趣味／教育": "Hobbies & Education",
    "スポーツ": "Sports",
    "アニメ／特撮": "Anime & Tokusatsu",
    "キッズ": "Kids",
    "ドラマ": "Drama",
    "バラエティ": "Variety",
    "映画": "Movies",
    "ドキュメンタリー／教養": "Documentary & Culture",
    "音楽": "Music",
    "その他（年齢制限）": "Adult / Age-Restricted",
}

# Mapping berdasarkan tvg-id (utama) dan nama asli (fallback jika ID berubah)
CHANNEL_NAME_OVERRIDES: dict[str, str] = {
    # --- News & Reports / Info ---
    "47": "Nippon TV News",
    "日テレNEWS": "Nippon TV News",
    "108": "FNN Prime Online",
    "FNNプライムオンライン": "FNN Prime Online",
    "115": "MBS News",
    "MBSニュース": "MBS News",
    "45": "Weathernews LiVE",
    "ウェザーニュースLiVE": "Weathernews LiVE",
    "92": "MX Tokyo",
    "TOKYO MX チャンネル": "MX Tokyo",
    "56": "Kyodo News",
    "共同通信News": "Kyodo News",
    "101": "Nippon TV News Select",
    "日テレNEWSセレクト グルメや生活情報、ニュース解説満載！": "Nippon TV News Select",
    "54": "Oricon News",
    "オリコンニュース": "Oricon News",
    "103": "NewsWorld",
    "70": "Bloomberg TV+ [EN]",
    "[英語]ﾌﾞﾙｰﾑﾊﾞｰｸﾞTV＋": "Bloomberg TV+ [EN]",
    "90": "Euronews [EN]",
    "[英語]ユーロニュース": "Euronews [EN]",
    "120": "Reuters 60 [EN]",
    "[英語]Reuters 60": "Reuters 60 [EN]",
    "140": "Hometown Channel",
    "ふるさとチャンネル": "Hometown Channel",
    "102": "QVC",
    "112": "GSTV Jewelry",
    "GSTV（宝石専門ch）": "GSTV Jewelry",
    # --- Sports ---
    "89": "TOP BARÇA",
    "63": "Pacific League Special",
    "パ・リーグSpecial": "Pacific League Special",
    "75": "Golf",
    "ゴルフ": "Golf",
    "97": "Nippon TV Pro Wrestling Archive",
    "日ﾃﾚﾌﾟﾛﾚｽ ｱｰｶｲ部": "Nippon TV Pro Wrestling Archive",
    "129": "Sky A Supplement",
    "スカイA サプリ": "Sky A Supplement",
    "132": "GAORA ZERO",
    "64": "FUEL TV",
    "117": "SPORTS",
    # --- Anime & Kids ---
    "52": "Anime",
    "アニメ": "Anime",
    "58": "Showa Anime",
    "昭和アニメ": "Showa Anime",
    "73": "Tezuka Productions TV",
    "手塚プロダクションTV": "Tezuka Productions TV",
    "69": "Tatsunoko Pro",
    "タツノコプロ": "Tatsunoko Pro",
    "53": "Family Anime",
    "ファミリーアニメ": "Family Anime",
    "99": "Fujio Akatsuka TV",
    "赤塚不二夫TV": "Fujio Akatsuka TV",
    "128": "Kids",
    "キッズ": "Kids",
    # --- Drama, Movies & Variety ---
    "57": "Asian Drama",
    "アジアドラマ": "Asian Drama",
    "94": "NEW KPOP",
    "62": "Movies & Drama 1",
    "映画＆ドラマ１": "Movies & Drama 1",
    "60": "Movies & Drama 2",
    "映画＆ドラマ２": "Movies & Drama 2",
    "138": "Movie & Drama TV",
    "ムビドラTV": "Movie & Drama TV",
    "130": "Entermei-Tele DEEP",
    "エンタメ～テレDEEP": "Entermei-Tele DEEP",
    # --- Documentary, Hobbies & Games ---
    "131": "HISTORY",
    "126": "Military & Technology",
    "ミリタリー＆テクノロジー": "Military & Technology",
    "135": "Trains & Travel",
    "鉄道・旅": "Trains & Travel",
    "141": "Kyushu & Okinawa Local",
    "九州・沖縄 街ネタ": "Kyushu & Okinawa Local",
    "142": "Hokkaido & Tohoku Local",
    "北海道・東北 街ネタ": "Hokkaido & Tohoku Local",
    "137": "Pets Channel",
    "ワンニャンチャンネル": "Pets Channel",
    "143": "Playba! Gaming Channel",
    "ぷれいば！ ～ゲーム専門チャンネル～": "Playba! Gaming Channel",
    "136": "Fishing",
    "釣り": "Fishing",
    "133": "Go & Shogi Lite",
    "囲碁・将棋ライト": "Go & Shogi Lite",
    "144": "Shogi",
    "将棋": "Shogi",
    "139": "Mahjong",
    "麻雀": "Mahjong",
    "134": "Pachinko & Pachislot",
    "パチンコ・パチスロ": "Pachinko & Pachislot",
    # --- Music ---
    "104": "that’s 70s",
    "105": "that’s 80s",
    "106": "that’s 90s00s",
    "107": "that’s Rock",
    "85": "Enka & Kayokyoku",
    "演歌・歌謡": "Enka & Kayokyoku",
    # --- Adult / Age-Restricted ---
    "125": "Sexy Entertainment Channel",
    "セクシーエンタメチャンネル": "Sexy Entertainment Channel",
    "124": "Adult Nightlife by MEN'S NECO",
    "おとなの歓楽街 by MEN’S NECO": "Adult Nightlife by MEN'S NECO",
    "121": "Idol & Gravure",
    "アイドル・グラビア": "Idol & Gravure",
    "123": "Shigeki Strong",
    "刺激ストロング": "Shigeki Strong",
    "122": "Movies (Age-Restricted)",
    "映画（年齢制限あり）": "Movies (Age-Restricted)",
}


def normalize_text(val: object) -> str:
    if val is None:
        return ""
    text = html.unescape(str(val))
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def has_japanese(text: str) -> bool:
    return bool(text and HAS_JAPANESE_RE.search(text))


def make_text_key(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()[:24]


def make_slot_fingerprint(title: str, desc: str = "", genre: str = "") -> str:
    """Fingerprint unik tanpa timestamp (mengikuti algoritma epg-Abema)."""
    raw = "\x1f".join(
        [
            normalize_text(title),
            normalize_text(desc),
            normalize_text(genre),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def split_text_chunks(text: str, max_chars: int = 1200) -> list[str]:
    text = normalize_text(text)
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    parts = re.split(r"(?<=[。！？.!?\n])", text)
    chunks: list[str] = []
    buf = ""
    for part in parts:
        if not part:
            continue
        if len(buf) + len(part) <= max_chars:
            buf += part
            continue
        if buf:
            chunks.append(buf.strip())
            buf = ""
        while len(part) > max_chars:
            chunks.append(part[:max_chars].strip())
            part = part[max_chars:]
        buf = part
    if buf.strip():
        chunks.append(buf.strip())
    return chunks


def load_name_map_file(path: str) -> tuple[dict[str, str], dict[str, str]]:
    """
    Memuat override manual dari file JSON opsional:
    {
      "channels": {"92": "MX Tokyo", "TOKYO MX チャンネル": "MX Tokyo"},
      "groups": {"アニメ／特撮": "Anime & Tokusatsu"}
    }
    """
    channels = dict(CHANNEL_NAME_OVERRIDES)
    groups = dict(GROUP_NAME_OVERRIDES)
    if not path or not os.path.isfile(path):
        return channels, groups

    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)

    if isinstance(raw, dict):
        if isinstance(raw.get("channels"), dict):
            for k, v in raw["channels"].items():
                ck, cv = normalize_text(k), normalize_text(v)
                if ck and cv:
                    channels[ck] = cv
        if isinstance(raw.get("groups"), dict):
            for k, v in raw["groups"].items():
                gk, gv = normalize_text(k), normalize_text(v)
                if gk and gv:
                    groups[gk] = gv
    return channels, groups


class EpgTranslator:
    """
    Translator Google Translate gratis dengan cache persisten JSON,
    fingerprint slot tanpa jam tayang, rate-limit guard, dan statistik progres.
    """

    def __init__(
        self,
        cache_path: str = "data/epg_cache/epg_translate_cache.json",
        source_lang: str = "ja",
        timeout: float = 12.0,
        retries: int = 2,
        delay_sec: float = 0.15,
        max_api_calls: int = 0,
        enabled: bool = True,
        flush_every: int = 20,
        user_agent: str = DEFAULT_USER_AGENT,
    ):
        self.cache_path = cache_path
        self.source_lang = source_lang
        self.timeout = timeout
        self.retries = retries
        self.delay_sec = max(0.0, delay_sec)
        self.max_api_calls = max(0, max_api_calls)
        self.enabled = enabled
        self.flush_every = max(1, flush_every)
        self.user_agent = user_agent

        self._lock = threading.Lock()
        self._dirty_count = 0
        self._api_calls_made = 0
        self._consecutive_429 = 0
        self._stopped_reason = ""
        self._errors_logged = 0

        self.cache = self._load_cache()

    def _empty_cache(self) -> dict:
        return {
            "version": 1,
            "updated_at": "",
            "slots": {},
            "texts": {},
        }

    def _load_cache(self) -> dict:
        if not self.cache_path or not os.path.isfile(self.cache_path):
            return self._empty_cache()
        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return self._empty_cache()
            data.setdefault("version", 1)
            data.setdefault("updated_at", "")
            data.setdefault("slots", {})
            data.setdefault("texts", {})
            return data
        except Exception as exc:
            print(f"[WARN] Gagal membaca cache terjemahan ({self.cache_path}): {exc}")
            return self._empty_cache()

    def save_cache(self, force: bool = False) -> None:
        if not self.cache_path:
            return
        with self._lock:
            if not force and self._dirty_count == 0:
                return
            self.cache["updated_at"] = datetime.now(JST).isoformat()
            out_dir = os.path.dirname(self.cache_path)
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)
            tmp_path = f"{self.cache_path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self.cache, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp_path, self.cache_path)
            self._dirty_count = 0

    def _can_call_api(self) -> bool:
        with self._lock:
            if not self.enabled or self._stopped_reason:
                return False
            if self.max_api_calls > 0 and self._api_calls_made >= self.max_api_calls:
                self._stopped_reason = f"batas --max-translate ({self.max_api_calls}) tercapai"
                return False
            return True

    def _call_google_translate_chunk(self, chunk: str, target_lang: str) -> str | None:
        params = urllib.parse.urlencode(
            {
                "client": "gtx",
                "sl": self.source_lang,
                "tl": target_lang,
                "dt": "t",
            }
        )
        url = f"{GOOGLE_TRANSLATE_URL}?{params}"
        body = urllib.parse.urlencode({"q": chunk}).encode("utf-8")

        attempts = max(1, self.retries + 1)
        for attempt in range(1, attempts + 1):
            if not self._can_call_api():
                return None

            if self.delay_sec > 0:
                time.sleep(self.delay_sec)

            with self._lock:
                self._api_calls_made += 1

            try:
                req = urllib.request.Request(
                    url,
                    data=body,
                    method="POST",
                    headers={
                        "User-Agent": self.user_agent,
                        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                        "Accept": "application/json, text/plain, */*",
                    },
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))

                segments: list[str] = []
                if isinstance(payload, list) and payload and isinstance(payload[0], list):
                    for seg in payload[0]:
                        if isinstance(seg, list) and seg and isinstance(seg[0], str):
                            segments.append(seg[0])

                translated = normalize_text("".join(segments))
                if translated:
                    with self._lock:
                        self._consecutive_429 = 0
                    return translated
                return None
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    with self._lock:
                        self._consecutive_429 += 1
                        if self._consecutive_429 >= 3:
                            self._stopped_reason = "HTTP 429 berulang dari Google Translate"
                            return None
                    time.sleep(min(8.0, 2.0 * attempt))
                else:
                    if attempt < attempts:
                        time.sleep(1.0 * attempt)
                    else:
                        self._log_error(f"HTTP {exc.code} saat translate -> {target_lang}")
            except Exception as exc:
                if attempt < attempts:
                    time.sleep(1.0 * attempt)
                else:
                    self._log_error(f"Error translate -> {target_lang}: {exc}")
        return None

    def _log_error(self, msg: str) -> None:
        with self._lock:
            if self._errors_logged < 5:
                print(f"[WARN] {msg}")
            self._errors_logged += 1

    def translate_text(self, text: str, target_lang: str, allow_api: bool = True) -> tuple[str, bool]:
        norm = normalize_text(text)
        if not norm:
            return "", True
        if target_lang == self.source_lang or not has_japanese(norm):
            return norm, True

        tkey = make_text_key(norm)
        with self._lock:
            lang_texts = self.cache["texts"].setdefault(target_lang, {})
            cached = lang_texts.get(tkey)
        if isinstance(cached, str) and cached:
            return cached, True

        if not allow_api or not self._can_call_api():
            return norm, False

        chunks = split_text_chunks(norm, max_chars=1200)
        translated_chunks: list[str] = []
        for ch in chunks:
            res = self._call_google_translate_chunk(ch, target_lang)
            if not res:
                return norm, False
            translated_chunks.append(res)

        final_text = normalize_text(" ".join(translated_chunks))
        if not final_text:
            return norm, False

        should_flush = False
        with self._lock:
            self.cache["texts"].setdefault(target_lang, {})[tkey] = final_text
            self._dirty_count += 1
            should_flush = self._dirty_count >= self.flush_every

        if should_flush:
            self.save_cache()
        return final_text, True

    def get_cached_slot(self, fingerprint: str, target_lang: str) -> dict[str, str] | None:
        with self._lock:
            entry = self.cache["slots"].get(fingerprint)
            if isinstance(entry, dict):
                lang_entry = entry.get(target_lang)
                if isinstance(lang_entry, dict):
                    return lang_entry
        return None

    def _translate_one_slot(
        self,
        fp: str,
        src_fields: dict[str, str],
        target_lang: str,
    ) -> tuple[str, dict[str, str], bool]:
        t_res, t_ok = self.translate_text(src_fields["title"], target_lang)
        d_res, d_ok = self.translate_text(src_fields["desc"], target_lang)
        g_res, g_ok = self.translate_text(src_fields["genre"], target_lang)

        translated = {
            "title": t_res,
            "desc": d_res,
            "genre": g_res,
        }
        all_ok = t_ok and d_ok and g_ok
        if all_ok:
            should_flush = False
            with self._lock:
                slot_bucket = self.cache["slots"].setdefault(fp, {})
                slot_bucket[target_lang] = translated
                self._dirty_count += 1
                should_flush = self._dirty_count >= self.flush_every
            if should_flush:
                self.save_cache()
        return fp, translated, all_ok

    def translate_slots(
        self,
        slots_by_fp: dict[str, dict[str, str]],
        target_lang: str,
        workers: int = 4,
    ) -> tuple[dict[str, dict[str, str]], dict[str, object]]:
        results: dict[str, dict[str, str]] = {}
        to_translate: list[tuple[str, dict[str, str]]] = []
        cache_hits = 0

        for fp, fields in slots_by_fp.items():
            cached = self.get_cached_slot(fp, target_lang)
            if cached and all(
                (not normalize_text(fields.get(k, ""))) or bool(cached.get(k))
                for k in ("title", "desc", "genre")
            ):
                results[fp] = {
                    "title": cached.get("title") or fields["title"],
                    "desc": cached.get("desc") or fields["desc"],
                    "genre": cached.get("genre") or fields["genre"],
                }
                cache_hits += 1
            else:
                to_translate.append((fp, fields))

        newly_translated = 0
        pending = 0
        calls_before = self._api_calls_made

        if to_translate:
            try:
                max_workers = max(1, workers)
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    futures = [
                        pool.submit(self._translate_one_slot, fp, fields, target_lang)
                        for fp, fields in to_translate
                    ]
                    for fut in as_completed(futures):
                        fp, translated, ok = fut.result()
                        results[fp] = translated
                        if ok:
                            newly_translated += 1
                        else:
                            pending += 1
            finally:
                self.save_cache(force=True)

        total_unique = len(slots_by_fp)
        done_count = cache_hits + newly_translated
        percent = (done_count / total_unique * 100.0) if total_unique else 100.0

        stats = {
            "lang": target_lang,
            "unique_fingerprints": total_unique,
            "cache_hits": cache_hits,
            "newly_translated": newly_translated,
            "pending": pending,
            "done": done_count,
            "percent": round(percent, 2),
            "api_calls": self._api_calls_made - calls_before,
            "stopped_reason": self._stopped_reason,
        }
        return results, stats


def lookup_override(
    original: str,
    item_id: str,
    override_map: dict[str, str] | None,
) -> str:
    if not override_map:
        return ""
    if item_id and item_id in override_map:
        return normalize_text(override_map[item_id])
    if original in override_map:
        return normalize_text(override_map[original])

    orig_lower = original.lower()
    for k, v in override_map.items():
        if normalize_text(k).lower() == orig_lower:
            return normalize_text(v)
    return ""


def format_bilingual_name(
    original: str,
    item_id: str = "",
    override_map: dict[str, str] | None = None,
    translator: EpgTranslator | None = None,
    target_lang: str = "en",
) -> str:
    """
    Format output: 'Nama versi Inggris (Nama asli)'.
    - Prioritas 1: override manual (match berdasarkan ID atau nama asli).
    - Prioritas 2: cache / API Google Translate gratis jika teks mengandung huruf Jepang.
    - Jika tidak mengandung huruf Jepang atau sama dengan nama asli, kembalikan nama asli saja.
    """
    orig = normalize_text(original)
    if not orig:
        return normalize_text(item_id)

    mapped = lookup_override(orig, normalize_text(item_id), override_map)
    en_name = mapped

    if not en_name and has_japanese(orig) and translator is not None:
        translated, _ = translator.translate_text(orig, target_lang=target_lang, allow_api=translator.enabled)
        en_name = normalize_text(translated)

    if not en_name:
        return orig

    if f"({orig})" in en_name or en_name.lower() == orig.lower():
        return en_name

    return f"{en_name} ({orig})"


def resolve_channel_name(
    original_title: str,
    channel_id: str = "",
    channel_overrides: dict[str, str] | None = None,
    translator: EpgTranslator | None = None,
    bilingual: bool = True,
) -> str:
    if not bilingual:
        return normalize_text(original_title) or normalize_text(channel_id) or "Unknown Channel"
    return (
        format_bilingual_name(
            original=original_title,
            item_id=channel_id,
            override_map=channel_overrides,
            translator=translator,
            target_lang="en",
        )
        or "Unknown Channel"
    )


def resolve_group_name(
    original_group: str,
    group_overrides: dict[str, str] | None = None,
    translator: EpgTranslator | None = None,
    bilingual: bool = True,
    fallback: str = "Rakuten Channel",
) -> str:
    orig = normalize_text(original_group) or fallback
    if not bilingual:
        return orig
    return format_bilingual_name(
        original=orig,
        item_id="",
        override_map=group_overrides,
        translator=translator,
        target_lang="en",
    )
