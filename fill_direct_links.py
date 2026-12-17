import json
import re
import sys
from pathlib import Path

from bs4 import BeautifulSoup, Comment

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

CACHE_FILE = Path("artist_links_cache.json")
UNMATCHED_FILE = Path("unmatched.txt")
DIRECT_LINKS_STRICT_RE = re.compile(
    r"var DIRECT_LINKS = \{.*?\};(?=\s*function getCleanName)",
    flags=re.S,
)
DIRECT_LINKS_FALLBACK_RE = re.compile(r"var DIRECT_LINKS = \{.*?\};", flags=re.S)


def clean_artist_name(li) -> str:
    parts = []
    for child in li.children:
        if isinstance(child, Comment):
            continue
        tag_name = getattr(child, "name", None)
        if tag_name == "i":
            continue
        if tag_name == "span" and "links" in (child.get("class") or []):
            continue
        parts.append(child.get_text() if tag_name else str(child))
    text = "".join(parts).strip()
    text = text.split(" (")[0].split(" / ")[0]
    return re.sub(r"\.\.\.$", "", text).strip()


def replace_direct_links(html: str, direct_map: dict) -> str:
    payload = (
        json.dumps(direct_map, ensure_ascii=False)
        .replace("</", "<\\/")
        .replace("<!--", "<\\!--")
    )
    repl = lambda _: f"var DIRECT_LINKS = {payload};"
    if DIRECT_LINKS_STRICT_RE.search(html):
        return DIRECT_LINKS_STRICT_RE.sub(repl, html, count=1)
    return DIRECT_LINKS_FALLBACK_RE.sub(repl, html, count=1)


def main():
    in_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("atlas.html")
    out_path = in_path.with_name(f"{in_path.stem}_direct{in_path.suffix}")

    if not in_path.exists():
        print(f"Не найден файл: {in_path}")
        sys.exit(1)
    if not CACHE_FILE.exists():
        print(f"Не найден кэш: {CACHE_FILE} — сначала запусти fill_direct_links.py.")
        sys.exit(1)

    html = in_path.read_text(encoding="utf-8-sig")
    cache = json.loads(CACHE_FILE.read_text(encoding="utf-8-sig"))

    if not (DIRECT_LINKS_STRICT_RE.search(html) or DIRECT_LINKS_FALLBACK_RE.search(html)):
        print("В HTML не найдена строка 'var DIRECT_LINKS = {};'.")
        sys.exit(1)

    soup = BeautifulSoup(html, "html.parser")
    seen, names = set(), []
    for li in soup.select("main li"):
        name = clean_artist_name(li)
        if name and name not in seen:
            seen.add(name)
            names.append(name)

    bad_urls = []
    counts = {"sp": 0, "am": 0, "ym": 0}
    full_3 = 0
    zero = 0
    missing = []

    for n in names:
        vals = cache.get(n, {}) if isinstance(cache.get(n), dict) else {}
        found_here = 0
        miss_here = []
        for p in ("sp", "am", "ym"):
            url = vals.get(p)
            if isinstance(url, str) and url:
                if not url.startswith("https://"):
                    bad_urls.append(f"{n} [{p}]: {url}")
                counts[p] += 1
                found_here += 1
            else:
                miss_here.append(p)
        if found_here == 3:
            full_3 += 1
        if found_here == 0:
            zero += 1
        if miss_here:
            missing.append(f"{n}: {', '.join(miss_here)}")

    direct_map = {
        k: {pk: pv for pk, pv in v.items() if isinstance(pv, str) and pv}
        for k, v in cache.items()
        if isinstance(v, dict) and any(isinstance(pv, str) and pv for pv in v.values())
    }
    out_path.write_text(replace_direct_links(html, direct_map), encoding="utf-8")
    UNMATCHED_FILE.write_text("\n".join(missing), encoding="utf-8")

    print(f"Пересобрано: {out_path}")
    print(f"Уникальных артистов: {len(names)}")
    print(f"  Spotify (sp):       {counts['sp']}")
    print(f"  Apple Music (am):   {counts['am']}")
    print(f"  Яндекс Музыка (ym): {counts['ym']}")
    print(f"  Все 3 площадки:     {full_3}")
    print(f"  Ни одной площадки:  {zero}")
    print(f"Неполных записей: {len(missing)} -> {UNMATCHED_FILE}")
    if bad_urls:
        print("\nПодозрительные ссылки (не начинаются с https://):")
        for line in bad_urls[:20]:
            print(" ", line)


if __name__ == "__main__":
    main()
