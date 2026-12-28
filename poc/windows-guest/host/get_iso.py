#!/usr/bin/env python3
"""Resolve a fresh Microsoft Windows 11 ARM64 ISO link and download it.

Replicates the public Microsoft software-download connector flow used by
mido/Fido: register a session, complete the ov-df challenge, look up the
en-US SKU for the current edition, then stream the ISO to the target path
while hashing. The tokenized URL is never printed or persisted.
"""
import hashlib
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import uuid
from http.cookiejar import CookieJar

UA = "Mozilla/5.0 (X11; Linux x86_64; rv:100.0) Gecko/20100101 Firefox/100.0"
PAGE = "https://www.microsoft.com/en-us/software-download/windows11arm64"
PROFILE = "606624d44113"
INSTANCE = "560dc9f3-1aa5-4a2f-b63c-9e18f8d0e175"

opener = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(CookieJar())
)


def get(url, referer=None, binary=False, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    if referer:
        req.add_header("Referer", referer)
    with opener.open(req, timeout=timeout) as r:
        data = r.read()
    return data if binary else data.decode("utf-8", "replace")


def edition_id_from_page():
    html = get(PAGE)
    m = re.findall(
        r"""<option[^>]*value=["'](\d+)["'][^>]*>\s*Windows""", html, re.I
    )
    if not m:
        raise SystemExit("could not find edition id on download page")
    print("edition_id:", m[0])
    return m[0]


def main():
    out_path = sys.argv[1]
    session = str(uuid.uuid4())
    # 1. register session
    get(f"https://vlscppe.microsoft.com/tags?org_id=y6jn8c31&session_id={session}")
    # 2. ov-df challenge
    ov = get(
        f"https://ov-df.microsoft.com/mdt.js?instanceId={INSTANCE}"
        f"&PageId=si&session_id={session}"
    )
    tok = re.search(r"[?&]w=([A-Fa-f0-9]+)", ov)
    ticks = re.search(r'rticks="\+?(\d+)', ov)
    if not tok or not ticks:
        raise SystemExit(f"ov-df parse failed: {ov[:200]!r}")
    time.sleep(0.2)
    mdt = int(time.time() * 1000)
    get(
        f"https://ov-df.microsoft.com/?session_id={session}"
        f"&CustomerId={INSTANCE}&PageId=si&w={tok.group(1)}"
        f"&mdt={mdt}&rticks={ticks.group(1)}"
    )
    # 3. SKU for en-US
    try:
        edition = edition_id_from_page()
    except Exception:
        edition = "3324"  # mido's win11arm64 product id fallback
        print("edition_id fallback:", edition)
    sku_url = (
        "https://www.microsoft.com/software-download-connector/api/"
        f"getskuinformationbyproductedition?profile={PROFILE}"
        f"&ProductEditionId={edition}&SKU=undefined"
        f"&friendlyFileName=undefined&Locale=en-US&sessionID={session}"
    )
    sku_json = json.loads(get(sku_url, referer=PAGE))
    sku_id = None
    for sku in sku_json.get("Skus", []):
        lang = str(sku.get("Language", "")).lower()
        if lang in ("en-us", "english", "english (united states)") or (
            "english" in lang and "united" in lang
        ):
            sku_id = sku.get("Id")
            break
    if not sku_id:
        raise SystemExit(f"en-us sku not found: {str(sku_json)[:300]}")
    print("sku_id:", sku_id)
    # 4. download link (DownloadType 2 = ARM64)
    link_url = (
        "https://www.microsoft.com/software-download-connector/api/"
        f"GetProductDownloadLinksBySku?profile={PROFILE}"
        f"&ProductEditionId=undefined&SKU={sku_id}"
        f"&friendlyFileName=undefined&Locale=en-US&sessionID={session}"
    )
    link_json = json.loads(get(link_url, referer=PAGE))
    if link_json.get("Errors"):
        raise SystemExit(f"link API errors: {link_json['Errors']}")
    uri = None
    for opt in link_json.get("ProductDownloadOptions", []):
        if opt.get("DownloadType") == 2:
            uri = opt.get("Uri")
            break
    if not uri:
        raise SystemExit(f"no ARM64 option: {str(link_json)[:300]}")
    print("filename:", uri.split("?")[0].rsplit("/", 1)[-1])
    # 5. stream download + hash (token URL stays in memory only)
    req = urllib.request.Request(uri, headers={"User-Agent": UA})
    h = hashlib.sha256()
    total = 0
    with opener.open(req, timeout=120) as r, open(out_path, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            h.update(chunk)
            total += len(chunk)
            if total % (500 * 1024 * 1024) < (1 << 20):
                print(f"downloaded {total >> 20} MiB", flush=True)
    print(f"DONE bytes={total} sha256={h.hexdigest()}")


if __name__ == "__main__":
    main()
