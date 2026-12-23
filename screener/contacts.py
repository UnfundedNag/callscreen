"""CardDAV contact sync (Nextcloud, read-only 'screener' account).

Pulls the shared address book as one VCF export, maps phone numbers
(last-10-digit) to display names, caches to disk so a Nextcloud outage
just means a stale-but-working list. NOTE: this NCP drops response bodies
on HTTP/2 - the client pins HTTP/1.1 (httpx default).
"""

import asyncio
import json
import os
import re
import time

import httpx

CARDDAV_URL = os.environ.get("CARDDAV_URL", "").rstrip("/")
CARDDAV_USER = os.environ.get("CARDDAV_USER", "screener")
CARDDAV_PASSWORD = os.environ.get("CARDDAV_PASSWORD", "")
CARDDAV_BOOK = os.environ.get("CARDDAV_BOOK", "contacts")
CACHE_FILE = os.environ.get("CONTACTS_CACHE", "/data/calls/contacts-cache.json")
REFRESH_SECS = int(os.environ.get("CONTACTS_REFRESH_SECS", "3600"))

_numbers: dict = {}   # last-10-digits -> contact dict


def lookup(caller_id):
    """Returns {name, first, last, title, groups} or None."""
    digits = re.sub(r"\D", "", caller_id or "")[-10:]
    c = _numbers.get(digits) if digits else None
    if isinstance(c, str):  # pre-v2 cache format
        c = {"name": c, "first": c.split()[0], "last": "", "title": "", "groups": []}
    return c


def directory(group):
    """{name: [last-10-digit numbers]} for every contact in a vCard group."""
    out = {}
    for num, c in _numbers.items():
        if isinstance(c, dict) and group in c.get("groups", []):
            out.setdefault(c["name"], []).append(num)
    return out


def _parse_vcf(text):
    """Minimal vCard parse: FN/N/TITLE/CATEGORIES/TEL, with line unfolding."""
    text = text.replace("\r\n", "\n").replace("\n ", "").replace("\n\t", "")
    numbers = {}
    for card in text.split("BEGIN:VCARD")[1:]:
        fn = title = ""
        n_family = n_given = ""
        groups = []
        tels = []
        for line in card.splitlines():
            if line.startswith("FN:"):
                fn = line[3:].strip()
            elif line.startswith("N:") or line.startswith("N;"):
                parts = line.partition(":")[2].split(";")
                n_family = parts[0].strip() if parts else ""
                n_given = parts[1].strip() if len(parts) > 1 else ""
            elif line.startswith("TITLE"):
                title = line.partition(":")[2].strip()
            elif line.startswith("CATEGORIES"):
                groups = [g.strip() for g in line.partition(":")[2].split(",") if g.strip()]
            elif line.startswith("TEL"):
                digits = re.sub(r"\D", "", line.partition(":")[2])[-10:]
                if len(digits) >= 7:
                    tels.append(digits)
        if fn:
            contact = {
                "name": fn,
                "first": n_given or fn.split()[0],
                "last": n_family or (fn.split()[-1] if len(fn.split()) > 1 else ""),
                "title": title,
                "groups": groups,
            }
            for t in tels:
                numbers[t] = contact
    return numbers


async def refresh():
    global _numbers
    url = (f"{CARDDAV_URL}/remote.php/dav/addressbooks/users/"
           f"{CARDDAV_USER}/{CARDDAV_BOOK}?export")
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, auth=(CARDDAV_USER, CARDDAV_PASSWORD))
        r.raise_for_status()
    parsed = _parse_vcf(r.text)
    if not parsed:
        raise RuntimeError("vcf export parsed to zero numbers")
    _numbers = parsed
    tmp = CACHE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"updated": time.time(), "numbers": _numbers}, f)
    os.replace(tmp, CACHE_FILE)
    return len(_numbers)


def load_cache():
    global _numbers
    try:
        with open(CACHE_FILE) as f:
            _numbers = json.load(f)["numbers"]
        return len(_numbers)
    except Exception:
        return 0


async def sync_loop():
    n = load_cache()
    if n:
        print(f"[contacts] loaded {n} numbers from cache", flush=True)
    while CARDDAV_URL and CARDDAV_PASSWORD:
        try:
            n = await refresh()
            print(f"[contacts] synced {n} numbers from CardDAV", flush=True)
        except Exception as exc:
            print(f"[contacts] sync failed ({exc!r}); keeping "
                  f"{len(_numbers)} cached", flush=True)
        await asyncio.sleep(REFRESH_SECS)
