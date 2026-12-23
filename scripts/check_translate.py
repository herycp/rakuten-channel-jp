import sys
from urllib.parse import quote

import requests


def main() -> None:
    url = (
        "https://translate.googleapis.com/translate_a/single"
        f"?client=gtx&sl=ja&tl=en&dt=t&q={quote('テスト')}"
    )
    try:
        resp = requests.get(url, timeout=(5, 12))
        if resp.status_code == 200:
            payload = resp.json()
            if isinstance(payload, list) and payload and isinstance(payload[0], list):
                print(f"[OK] Google Translate API berhasil (HTTP {resp.status_code}).")
                sys.exit(0)
        print(f"[FAIL] HTTP {resp.status_code}: {(resp.text or '')[:160]}")
        sys.exit(1)
    except Exception as e:
        print(f"[FAIL] Error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
