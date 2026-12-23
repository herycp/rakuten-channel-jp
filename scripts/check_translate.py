import json
import sys
import urllib.error
import urllib.parse
import urllib.request

URL = (
    "https://translate.googleapis.com/translate_a/single?"
    + urllib.parse.urlencode({"client": "gtx", "sl": "ja", "tl": "en", "dt": "t"})
)


def main() -> None:
    body = urllib.parse.urlencode({"q": "テスト"}).encode("utf-8")
    req = urllib.request.Request(
        URL,
        data=body,
        method="POST",
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
            ),
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, list) and data and isinstance(data[0], list):
                print(f"[OK] Google Translate API dapat digunakan (HTTP {resp.status}).")
                sys.exit(0)
            print("[FAIL] Respons Google Translate tidak valid.")
            sys.exit(1)
    except urllib.error.HTTPError as e:
        print(f"[FAIL] Google Translate HTTP {e.code}")
        sys.exit(1)
    except Exception as e:
        print(f"[FAIL] Google Translate error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
