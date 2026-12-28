#!/usr/bin/env python3
"""Скачивает архив с базой PRNR/VPT с Яндекс Диска, достаёт из него JSON,
проверяет формат и кладёт результат в каталог сайта (по умолчанию site/).

Переменные окружения:
  YANDEX_DISK_URL   публичная ссылка на файл (или папку) на Яндекс Диске (обязательно).
                    С паролем ссылка должна включать путь: https://disk.yandex.ru/d/<ключ>/папка/файл.zip
  YANDEX_DISK_PATH  путь к файлу внутри публичной папки, например /db.zip (только без пароля)
  YANDEX_DISK_PASSWORD  пароль публичной ссылки (необязательно, включает неофициальный веб-режим)
  SITE_DIR          каталог результата (по умолчанию site)

В zip-архиве ожидаются ODIS_PROJECT_VIN_Viewer.html (станет index.html) и
ODIS_PROJECT_VIN_DB.js (база, подключается страницей скриптом из той же папки).
"""
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile

API = "https://cloud-api.yandex.net/v1/disk/public/resources/download"
ALLOWED_FORMATS = ("prnr-info-database", "vpt-index-database", "ODIS_PROJECT_VIN_DB")
VIEWER_NAME = "ODIS_PROJECT_VIN_Viewer.html"
DB_NAME = "ODIS_PROJECT_VIN_DB.js"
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


def read_member(z, wanted):
    """Читает из zip файл с нужным именем (без учёта папок и регистра)."""
    names = [n for n in z.namelist() if not n.endswith("/")]
    for n in names:
        if os.path.basename(n).lower() == wanted.lower():
            return z.read(n)
    fail("в архиве нет файла %s (есть: %s)" % (wanted, ", ".join(names) or "пусто"))


def extract_site_files(data):
    """Достаёт из zip страницу Viewer и файл базы."""
    buf = io.BytesIO(data)
    if not zipfile.is_zipfile(buf):
        fail("скачанный файл не является zip-архивом")
    with zipfile.ZipFile(buf) as z:
        return read_member(z, VIEWER_NAME), read_member(z, DB_NAME)


def validate_viewer(raw):
    low = raw.lower()
    if b"</html>" not in low or DB_NAME.encode() not in raw:
        fail("%s не похож на страницу Viewer (нет </html> или ссылки на %s)" % (VIEWER_NAME, DB_NAME))


def validate_db(raw):
    """Проверяет, что DB.js имеет вид window.__ODIS_PROJECT_VIN_DB__ = {...}; и внутри корректная база."""
    text = raw.decode("utf-8-sig")
    m = re.match(r"\s*window\.__ODIS_PROJECT_VIN_DB__\s*=\s*", text)
    if not m:
        fail("%s не начинается с window.__ODIS_PROJECT_VIN_DB__ =" % DB_NAME)
    body = text[m.end():].strip()
    if body.endswith(";"):
        body = body[:-1]
    try:
        db = json.loads(body)
    except ValueError as e:
        fail("JSON внутри %s не разбирается: %s" % (DB_NAME, e))
    if not isinstance(db, dict) or db.get("format") not in ALLOWED_FORMATS:
        fail("неожиданное поле format в базе")
    if not (db.get("data") or db.get("vpt") or db.get("vptEngineering") or db.get("vptService")):
        fail("в базе нет данных PRNR и VPT")
    return db.get("metadata") or {}


def main():
    public_key = os.environ.get("YANDEX_DISK_URL", "").strip()
    if not public_key:
        fail("не задан YANDEX_DISK_URL (секрет репозитория)")
    path = os.environ.get("YANDEX_DISK_PATH", "").strip()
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

    viewer, db = extract_site_files(data)
    validate_viewer(viewer)
    meta = validate_db(db)
    print("База создана: %s, моделей: %s" % (meta.get("createdLocalized") or meta.get("created"), meta.get("models")))

    os.makedirs(site, exist_ok=True)
    with open(os.path.join(site, "index.html"), "wb") as f:
        f.write(viewer)
    with open(os.path.join(site, DB_NAME), "wb") as f:
        f.write(db)
    print("Сайт собран в " + site)


if __name__ == "__main__":
    main()

