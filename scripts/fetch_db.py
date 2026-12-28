#!/usr/bin/env python3
"""Скачивает архив с базой PRNR/VPT с Яндекс Диска, достаёт из него JSON,
проверяет формат и кладёт результат в каталог сайта (по умолчанию site/).

Переменные окружения:
  YANDEX_DISK_URL   публичная ссылка на файл (или папку) на Яндекс Диске (обязательно).
                    С паролем ссылка должна включать путь: https://disk.yandex.ru/d/<ключ>/папка/файл.zip
  YANDEX_DISK_PATH  путь к файлу внутри публичной папки, например /db.zip (только без пароля)
  YANDEX_DISK_PASSWORD  пароль публичной ссылки (необязательно, включает неофициальный веб-режим)
  DB_NAME           имя JSON внутри архива (по умолчанию prnr_database.json)
  SITE_DIR          каталог результата (по умолчанию site)
"""
import io
import json
import os
import shutil
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile

API = "https://cloud-api.yandex.net/v1/disk/public/resources/download"
ALLOWED_FORMATS = ("prnr-info-database", "vpt-index-database", "ODIS_PROJECT_VIN_DB")
MAX_SIZE = 200 * 1024 * 1024  # защита от неожиданно огромного файла
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def fail(msg):
    print("ОШИБКА: " + msg, file=sys.stderr)
    sys.exit(1)


def http_get(url, limit=MAX_SIZE):
    req = urllib.request.Request(url, headers={"User-Agent": "odis-vin-viewer-updater"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = resp.read(limit + 1)
    if len(data) > limit:
        fail("файл больше допустимого размера")
    return data


def get_download_url(public_key, path):
    params = {"public_key": public_key}
    if path:
        params["path"] = path
    try:
        raw = http_get(API + "?" + urllib.parse.urlencode(params), limit=1024 * 1024)
    except urllib.error.HTTPError as e:
        fail("Яндекс Диск вернул HTTP %s при получении ссылки на скачивание" % e.code)
    href = json.loads(raw.decode("utf-8")).get("href")
    if not href:
        fail("в ответе Яндекс Диска нет ссылки href")
    return href


WEB_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"


def web_download(url, password):
    """Скачивание файла по публичной ссылке, защищённой паролем.

    Официальный API Диска такие ссылки не отдаёт (403), поэтому повторяется то,
    что делает веб-страница: check-password -> токен -> download-url.
    Это неофициальный интерфейс, он может измениться. Пароль и токен не печатаются.
    """
    m = urllib.parse.urlparse(url)
    parts = m.path.split("/", 3)  # ['', 'd', 'KEY', 'rest/of/path']
    if len(parts) < 3 or parts[1] != "d":
        fail("ссылка должна иметь вид https://disk.yandex.ru/d/<ключ>[/путь/к/файлу]")
    key = parts[2]
    sub = "/" + urllib.parse.unquote(parts[3]) if len(parts) > 3 and parts[3] else ""
    origin = "%s://%s" % (m.scheme, m.netloc)
    ref = "%s/d/%s" % (origin, key)

    import http.cookiejar
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    opener.addheaders = [("User-Agent", WEB_UA)]

    def read(req, limit):
        with opener.open(req, timeout=120) as resp:
            data = resp.read(limit + 1)
        if len(data) > limit:
            fail("файл больше допустимого размера")
        return data

    import re
    page = read(ref, 5 * 1024 * 1024).decode("utf-8", "replace")
    msk = re.search(r'"sk":"([^"]+)"', page)
    mh = re.search(r'"password-protected":\{[^}]*?"hash":"([^"]+)"', page)
    if not msk or not mh:
        fail("не найдены sk/hash на странице Диска (возможно, ссылка без пароля или Диск изменил страницу)")
    state = {"sk": msk.group(1)}
    root_hash = mh.group(1)

    def api(name, payload):
        for _ in range(2):
            body = dict(payload, sk=state["sk"])
            data = urllib.parse.quote(json.dumps(body, separators=(",", ":")), safe="")
            req = urllib.request.Request(
                origin + "/public/api/" + name,
                data=data.encode("ascii"),
                headers={"Content-Type": "text/plain", "X-Requested-With": "XMLHttpRequest", "X-Retpath-Y": ref},
            )
            try:
                resp = json.loads(read(req, 5 * 1024 * 1024).decode("utf-8"))
            except urllib.error.HTTPError as e:
                fail("Диск вернул HTTP %s на %s" % (e.code, name))
            if resp.get("error") and resp.get("wrongSk") and resp.get("newSk"):
                state["sk"] = resp["newSk"]
                continue
            return resp
        fail("не удалось обновить sk")

    chk = api("check-password", {"hash": root_hash, "password": password, "short_url": "/d/" + key})
    token = chk.get("token")
    if not token:
        fail("Диск не принял пароль (ответ без токена)")
    print("Пароль принят")

    file_hash = root_hash + ":" + sub if sub else root_hash
    dl = api("download-url", {"hash": file_hash, "passToken": token})
    href = (dl.get("data") or {}).get("url")
    if not href:
        fail("Диск не вернул ссылку на скачивание (код %s)" % dl.get("statusCode"))
    return read(href, MAX_SIZE)


def pick_json(names, wanted):
    """Выбирает JSON среди имён файлов в архиве: сначала по имени, потом любой .json."""
    jsons = [n for n in names if n.lower().endswith(".json") and not n.endswith("/")]
    if not jsons:
        fail("в архиве нет .json файлов")
    for n in jsons:
        if os.path.basename(n).lower() == wanted.lower():
            return n
    if len(jsons) > 1:
        print("В архиве несколько JSON, будет выбран первый: " + jsons[0])
    return jsons[0]


def extract_json(data, wanted):
    """Возвращает байты JSON из zip / tar(.gz) / 7z или самих данных, если это уже JSON."""
    head = data[:8].lstrip()
    if head[:1] in (b"{", b"["):
        return data
    buf = io.BytesIO(data)
    if zipfile.is_zipfile(buf):
        with zipfile.ZipFile(buf) as z:
            name = pick_json(z.namelist(), wanted)
            print("Из zip берём: " + name)
            return z.read(name)
    buf.seek(0)
    try:
        with tarfile.open(fileobj=buf) as t:
            members = [m for m in t.getmembers() if m.isfile()]
            name = pick_json([m.name for m in members], wanted)
            print("Из tar берём: " + name)
            return t.extractfile(name).read()
    except tarfile.TarError:
        pass
    if data[:6] == b"7z\xbc\xaf\x27\x1c":
        try:
            import py7zr
        except ImportError:
            fail("архив 7z, но не установлен py7zr (pip install py7zr)")
        with py7zr.SevenZipFile(io.BytesIO(data)) as z:
            name = pick_json(z.getnames(), wanted)
            print("Из 7z берём: " + name)
            return z.read([name])[name].read()
    fail("неизвестный формат архива (поддерживаются zip, tar, tar.gz, 7z и голый json)")


def validate(raw):
    try:
        db = json.loads(raw.decode("utf-8-sig"))
    except ValueError as e:
        fail("JSON не разбирается: %s" % e)
    if not isinstance(db, dict) or db.get("format") not in ALLOWED_FORMATS:
        fail("неожиданное поле format в JSON")
    if not (db.get("data") or db.get("vpt") or db.get("vptEngineering") or db.get("vptService")):
        fail("в JSON нет данных PRNR и VPT")
    return db.get("metadata") or {}


def main():
    public_key = os.environ.get("YANDEX_DISK_URL", "").strip()
    if not public_key:
        fail("не задан YANDEX_DISK_URL (секрет репозитория)")
    path = os.environ.get("YANDEX_DISK_PATH", "").strip()
    wanted = os.environ.get("DB_NAME", "ODIS_PROJECT_VIN_DB.js").strip() or "ODIS_PROJECT_VIN_DB.js"
    site = os.path.join(ROOT, os.environ.get("SITE_DIR", "site"))

    password = os.environ.get("YANDEX_DISK_PASSWORD", "")
    if password:
        print("Скачиваю архив (ссылка с паролем)…")
        data = web_download(public_key, password)
    else:
        print("Получаю ссылку на скачивание…")
        href = get_download_url(public_key, path)
        print("Скачиваю архив…")
        data = http_get(href)
    print("Скачано байт: %d" % len(data))

    raw = extract_json(data, wanted)
    meta = validate(raw)
    print("База создана: %s, моделей: %s" % (meta.get("createdLocalized") or meta.get("created"), meta.get("models")))

    os.makedirs(site, exist_ok=True)
    with open(os.path.join(site, "ODIS_PROJECT_VIN_DB.js"), "wb") as f:
        f.write(raw)
    shutil.copyfile(os.path.join(ROOT, "index.html"), os.path.join(site, "index.html"))
    print("Сайт собран в " + site)


if __name__ == "__main__":
    main()
