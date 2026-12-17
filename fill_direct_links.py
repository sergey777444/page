import argparse
import difflib
import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path

import requests
from bs4 import BeautifulSoup, Comment

try:
    from yandex_music import Client as YMClient
except ImportError:
    YMClient = None

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

CACHE_FILE = Path("artist_links_cache.json")
UNMATCHED_FILE = Path("unmatched.txt")
MIN_RATIO = 0.85

SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
YANDEX_TOKEN = os.getenv("YANDEX_TOKEN", "").strip()

APPLE_DELAY = 0.6
YANDEX_DELAY = 0.3
SPOTIFY_DELAY = 0.15
MAX_YM_CONSECUTIVE_ERRORS = 5
MAX_AM_CONSECUTIVE_ERRORS = 8

DIRECT_LINKS_STRICT_RE = re.compile(
    r"var DIRECT_LINKS = \{.*?\};(?=\s*function getCleanName)",
    flags=re.S,
)
DIRECT_LINKS_FALLBACK_RE = re.compile(r"var DIRECT_LINKS = \{.*?\};", flags=re.S)


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).casefold().strip()
    return re.sub(r"[\s\-_.,'\"’`!?&/\\()\[\]]+", "", s)


def pick_best(query: str, items: list, get_name):
    nq = norm(query)
    if not nq:
        return None
    best_item, best_score = None, 0.0
    for item in items:
        if item is None:
            continue
        name = get_name(item) or ""
        ni = norm(name)
        if not ni:
            continue
        if ni == nq:
            return item
        score = difflib.SequenceMatcher(None, nq, ni).ratio()
        if score > best_score:
            best_item, best_score = item, score
    return best_item if best_score >= MIN_RATIO else None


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


def extract_artist_names(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    seen = set()
    names = []
    for li in soup.select("main li"):
        name = clean_artist_name(li)
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def has_direct_links_slot(html: str) -> bool:
    return bool(
        DIRECT_LINKS_STRICT_RE.search(html) or DIRECT_LINKS_FALLBACK_RE.search(html)
    )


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


def has_cyrillic(s: str) -> bool:
    return bool(re.search(r"[а-яёА-ЯЁ]", s))


def get_spotify_token(session: requests.Session) -> str | None:
    if not (SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET):
        return None
    r = session.post(
        "https://accounts.spotify.com/api/token",
        data={"grant_type": "client_credentials"},
        auth=(SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET),
        timeout=15,
    )
    r.raise_for_status()
    return r.json().get("access_token")


def lookup_spotify(
    session: requests.Session, token: str | None, name: str
) -> tuple[str | None, str | None, bool]:
    if not token:
        return None, token, False
    for attempt in range(3):
        try:
            r = session.get(
                "https://api.spotify.com/v1/search",
                params={"q": name, "type": "artist", "limit": 5},
                headers={"Authorization": f"Bearer {token}"},
                timeout=15,
            )
        except requests.RequestException:
            time.sleep(1.5 * (attempt + 1))
            continue

        if r.status_code == 401:
            try:
                token = get_spotify_token(session)
            except requests.RequestException as e:
                print(f"[!] Не удалось обновить токен Spotify: {e}")
                return None, None, False
            continue

        if r.status_code == 429:
            raw_wait = r.headers.get("Retry-After", "3")
            wait = min(int(raw_wait) + 1 if raw_wait.isdigit() else 4, 60)
            time.sleep(wait)
            continue

        if r.status_code != 200:
            return None, token, False

        try:
            raw_items = r.json().get("artists", {}).get("items", [])
        except ValueError:
            return None, token, False

        items = [x for x in raw_items if isinstance(x, dict)]
        best = pick_best(name, items, lambda x: x.get("name", ""))
        url = best.get("external_urls", {}).get("spotify") if best else None
        return url, token, True

    return None, token, False


def lookup_apple(session: requests.Session, name: str) -> tuple[str | None, bool]:
    countries = ("RU", "US") if has_cyrillic(name) else ("US", "JP", "RU")
    got_valid_response = False

    for country in countries:
        for attempt in range(4):
            try:
                r = session.get(
                    "https://itunes.apple.com/search",
                    params={
                        "term": name,
                        "entity": "musicArtist",
                        "limit": 5,
                        "country": country,
                    },
                    timeout=15,
                )
            except requests.RequestException:
                time.sleep(1.5 * (attempt + 1))
                continue

            if r.status_code in (403, 429):
                time.sleep(3.0 * (attempt + 1))
                continue

            if r.status_code != 200:
                break

            try:
                items = r.json().get("results", [])
            except ValueError:
                break

            got_valid_response = True
            items = [x for x in items if isinstance(x, dict)]
            best = pick_best(name, items, lambda x: x.get("artistName", ""))
            if best and best.get("artistLinkUrl"):
                return best["artistLinkUrl"].split("?")[0], True
            break

    return None, got_valid_response


def lookup_yandex(ym_client, name: str) -> tuple[str | None, bool]:
    if ym_client is None:
        return None, False
    try:
        res = ym_client.search(name, type_="artist")
    except Exception as e:
        print(f"[!] Ошибка Яндекс Музыки для '{name}': {e}")
        return None, False

    if not (res and res.artists and res.artists.results):
        return None, True

    best = pick_best(name, res.artists.results[:5], lambda x: getattr(x, "name", ""))
    if best and getattr(best, "id", None):
        return f"https://music.yandex.ru/artist/{best.id}", True
    return None, True


def load_cache() -> dict:
    if not CACHE_FILE.exists():
        return {}
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError) as e:
        print(f"[!] Не удалось прочитать кэш {CACHE_FILE}: {e}. Начинаю с пустого.")
        return {}


def save_cache(cache: dict) -> None:
    tmp = CACHE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CACHE_FILE)


def export_outputs(
    html: str, names: list[str], cache: dict, out_path: Path
) -> None:
    direct_map = {
        name: {k: v for k, v in vals.items() if isinstance(v, str) and v}
        for name, vals in cache.items()
        if isinstance(vals, dict) and any(isinstance(v, str) and v for v in vals.values())
    }
    updated_html = replace_direct_links(html, direct_map)
    out_path.write_text(updated_html, encoding="utf-8")

    counts = {"sp": 0, "am": 0, "ym": 0}
    missing = []
    for n in names:
        vals = cache.get(n, {}) if isinstance(cache.get(n), dict) else {}
        miss_for_artist = []
        for p in ("sp", "am", "ym"):
            if isinstance(vals.get(p), str) and vals.get(p):
                counts[p] += 1
            else:
                miss_for_artist.append(p)
        if miss_for_artist:
            missing.append(f"{n}: {', '.join(miss_for_artist)}")

    UNMATCHED_FILE.write_text("\n".join(missing), encoding="utf-8")

    print("\n--- Итог ---")
    print(f"Уникальных артистов в HTML: {len(names)}")
    print(f"Прямых ссылок Spotify (sp):       {counts['sp']}")
    print(f"Прямых ссылок Apple Music (am):   {counts['am']}")
    print(f"Прямых ссылок Яндекс Музыка (ym): {counts['ym']}")
    print(f"Сохранено в: {out_path}")
    print(f"Неполных записей: {len(missing)} (список в {UNMATCHED_FILE})")


def parse_args():
    parser = argparse.ArgumentParser(
        description="Сбор прямых ссылок на артистов для Культурно-музыкального атласа"
    )
    parser.add_argument(
        "html_file",
        nargs="?",
        default="atlas.html",
        help="Путь к исходному HTML (по умолчанию: atlas.html)",
    )
    parser.add_argument(
        "--out",
        default="",
        help="Путь к выходному HTML (по умолчанию: <имя>_direct.html)",
    )
    parser.add_argument(
        "--only",
        nargs="+",
        choices=("sp", "am", "ym"),
        help="Обновить только указанные площадки, например: --only ym",
    )
    parser.add_argument(
        "--retry-missing",
        action="store_true",
        help="Повторно проверить артистов, у которых раньше вернулось null",
    )
    return parser.parse_args()


def should_fetch(entry: dict, key: str, retry_missing: bool) -> bool:
    if key not in entry:
        return True
    if retry_missing and not entry.get(key):
        return True
    return False


def main():
    args = parse_args()
    in_path = Path(args.html_file)
    if not in_path.exists():
        print(f"Файл не найден: {in_path}")
        print("Проверь, что html-файл лежит в той же папке и без расширения .txt.")
        sys.exit(1)

    out_path = (
        Path(args.out)
        if args.out
        else in_path.with_name(f"{in_path.stem}_direct{in_path.suffix}")
    )
    html = in_path.read_text(encoding="utf-8-sig")

    if not has_direct_links_slot(html):
        print(
            "В файле не найдена строка 'var DIRECT_LINKS = {};'. "
            "Используй обновлённый HTML с кнопкой YM."
        )
        sys.exit(1)

    enabled = set(args.only) if args.only else {"sp", "am", "ym"}
    names = extract_artist_names(html)
    print(f"Уникальных артистов: {len(names)}")
    print(f"Активные площадки для проверки: {', '.join(sorted(enabled))}")

    cache = load_cache()
    session = requests.Session()
    session.headers.update({"User-Agent": "MusicAtlasLinkBuilder/1.0"})

    sp_token = None
    if "sp" in enabled:
        if SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET:
            try:
                sp_token = get_spotify_token(session)
                print("Spotify: токен получен.")
            except requests.RequestException as e:
                print(f"[!] Spotify отключён (ошибка получения токена): {e}")
        else:
            print("Spotify пропущен (не заданы SPOTIFY_CLIENT_ID и SPOTIFY_CLIENT_SECRET).")

    ym_client = None
    if "ym" in enabled:
        if YMClient is not None:
            try:
                ym_client = (YMClient(YANDEX_TOKEN) if YANDEX_TOKEN else YMClient()).init()
                mode = "с токеном" if YANDEX_TOKEN else "без токена"
                print(f"Яндекс Музыка: инициализация успешна ({mode}).")
            except Exception as e:
                print(f"[!] Яндекс Музыка недоступна: {e}")
        else:
            print("Яндекс Музыка пропущена (не установлен пакет yandex-music).")

    am_active = "am" in enabled
    ym_active = "ym" in enabled and ym_client is not None
    sp_active = "sp" in enabled and sp_token is not None

    am_consecutive_errors = 0
    ym_consecutive_errors = 0
    dirty_since_save = 0

    try:
        for idx, name in enumerate(names, 1):
            entry = cache.get(name)
            if not isinstance(entry, dict):
                entry = {}
                cache[name] = entry

            changed = False

            if am_active and should_fetch(entry, "am", args.retry_missing):
                url, ok = lookup_apple(session, name)
                if ok:
                    entry["am"] = url
                    changed = True
                    am_consecutive_errors = 0
                else:
                    am_consecutive_errors += 1
                    if am_consecutive_errors >= MAX_AM_CONSECUTIVE_ERRORS:
                        print(
                            f"\n[!] Apple Music дал {MAX_AM_CONSECUTIVE_ERRORS} ошибок подряд — "
                            "временно отключаю на этот запуск (лимит запросов). Запусти позже для докачки.\n"
                        )
                        am_active = False
                time.sleep(APPLE_DELAY)

            if ym_active and should_fetch(entry, "ym", args.retry_missing):
                url, ok = lookup_yandex(ym_client, name)
                if ok:
                    entry["ym"] = url
                    changed = True
                    ym_consecutive_errors = 0
                else:
                    ym_consecutive_errors += 1
                    if ym_consecutive_errors >= MAX_YM_CONSECUTIVE_ERRORS:
                        print(
                            f"\n[!] Яндекс Музыка дала {MAX_YM_CONSECUTIVE_ERRORS} ошибок подряд — "
                            "отключаю на этот запуск (возможна капча/лимит, задай YANDEX_TOKEN).\n"
                        )
                        ym_active = False
                time.sleep(YANDEX_DELAY)

            if sp_active and should_fetch(entry, "sp", args.retry_missing):
                url, sp_token, ok = lookup_spotify(session, sp_token, name)
                if ok:
                    entry["sp"] = url
                    changed = True
                if sp_token is None:
                    sp_active = False
                time.sleep(SPOTIFY_DELAY)

            if changed:
                dirty_since_save += 1
                if dirty_since_save >= 15:
                    save_cache(cache)
                    dirty_since_save = 0

            if idx % 20 == 0 or idx == len(names):
                print(f"[{idx}/{len(names)}] {name} -> {entry}")

            if not (am_active or ym_active or sp_active):
                print("\n[!] Все активные площадки отключены или недоступны — останавливаю сбор.")
                break

    except KeyboardInterrupt:
        print("\nОстановлено пользователем (Ctrl+C). Сохраняю уже собранные данные...")
    finally:
        save_cache(cache)
        export_outputs(html, names, cache, out_path)


if __name__ == "__main__":
    main()
