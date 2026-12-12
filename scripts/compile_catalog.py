import hashlib
import io
import json
import os
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
# this is like the entire script that compiles the catlog seen in the wallpaperhtml shop, it downloads zips from github releases
import requests
from PIL import Image

Image.MAX_IMAGE_PIXELS = 40_000_000

ROOT = Path(__file__).resolve().parent.parent
SOURCES = ROOT / "sources.json"
CACHE = ROOT / "shop_cache"
THUMBS = CACHE / "thumbs"
CATALOG = CACHE / "catalog.json"
SUMMARY = os.environ.get("GITHUB_STEP_SUMMARY")
TOKEN = os.environ.get("GITHUB_TOKEN")

MAX_ZIP = 100 * 1024 * 1024
MAX_UNPACKED = 500 * 1024 * 1024
MAX_FILES = 5000
MAX_THUMB = 5 * 1024 * 1024
THUMB_WIDTH = 640
SCAN_EXTENSIONS = (".html", ".htm", ".js", ".mjs", ".css", ".svg")
IGNORED_HOSTS = {"www.w3.org"}

DOWNLOAD_RE = re.compile(#using re - the generalised link for github releases download links
    r"^https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9._-]+)/releases/download/([^/]+)/([A-Za-z0-9._-]+\.zip)$"
)
THUMB_HOSTS = {"raw.githubusercontent.com", "cdn.jsdelivr.net", "user-images.githubusercontent.com"} #only urls we need
FLAG_PATTERNS = {
    "remote script tag": re.compile(r"<script[^>]+src=[\"']?https?://", re.I),
    "eval or Function constructor": re.compile(r"\beval\s*\(|new\s+Function\s*\("),
    "network request": re.compile(r"\bfetch\s*\(|XMLHttpRequest|WebSocket|sendBeacon"),
    "pywebview access": re.compile(r"pywebview", re.I),
}
HOST_RE = re.compile(r"https?://([A-Za-z0-9.-]+)")#the most generalised regex for hostnames in urls, we can use this to find all the hosts in the code


class Problem(Exception):# lol
    pass


def emit(text=""):
    print(text)
    if SUMMARY:
        with open(SUMMARY, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def http_get(url, limit):
    headers = {"User-Agent": "wallpaperhtml-shop"} #a sample hhtp get function that downloads a file from a url, with a limit on the size of the file
    try:
        with requests.get(url, headers=headers, stream=True, timeout=60) as response:
            if response.status_code != 200:
                raise Problem(url + " returned HTTP " + str(response.status_code))
            if int(response.headers.get("Content-Length", 0)) > limit:
                raise Problem(url + " is larger than " + str(limit // (1024 * 1024)) + " MB")
            buffer = bytearray()
            for chunk in response.iter_content(65536):
                buffer.extend(chunk)
                if len(buffer) > limit:
                    raise Problem(url + " is larger than " + str(limit // (1024 * 1024)) + " MB")
    except requests.RequestException as error:
        raise Problem("could not download " + url + ": " + str(error))
    return bytes(buffer)


def fetch_stars(owner, repo): #fetch stars from wallpaper repo, i am lazy i dont wanna implement a ratings and reviews system, so stars it is.
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "wallpaperhtml-shop"}
    if TOKEN:
        headers["Authorization"] = "Bearer " + TOKEN
    try:
        response = requests.get("https://api.github.com/repos/" + owner + "/" + repo, headers=headers, timeout=30)
        if response.status_code == 200:
            return response.json().get("stargazers_count")
    except requests.RequestException:
        pass
    return None


def inspect_zip(data): #inspect wallpaper folder coz security, this func was claude, with like me directing it.
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:# if the zip is bad, raise a problem
        raise Problem("the download is not a valid zip file")
    infos = archive.infolist()
    if len(infos) > MAX_FILES:
        raise Problem("zip has more than " + str(MAX_FILES) + " files")#if zip has too many files(its a simple wallpaper man, why do u need 5000+ files)
    total = 0
    names = []
    for info in infos:
        name = info.filename
        parts = name.split("/")
        if name.startswith("/") or "\\" in name or ".." in parts or ":" in parts[0]:
            raise Problem("unsafe path in zip: " + name)# when the zip has unsafe paths, like absolute paths, backslashes, parent directory references, or colons in the first part of the path
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise Problem("symlink in zip: " + name)#oh no a symlink, again why would a wallpaper need one?
        total += info.file_size
        if info.file_size > 10 * 1024 * 1024 and info.compress_size and info.file_size / info.compress_size > 1000:
            raise Problem("suspicious compression ratio: " + name)#hmm well claude did this one idk i didnt ask it to
        if not info.is_dir():
            names.append(name)
    if total > MAX_UNPACKED:
        raise Problem("zip unpacks to more than " + str(MAX_UNPACKED // (1024 * 1024)) + " MB")#if the zip unpacks to more than the maximum allowed size (500MB)

    prefix = None
    if "wallpaper.html" in names:
        prefix = ""
    else:
        tops = {n.split("/")[0] for n in names if "/" in n} - {"__MACOSX"}
        if len(tops) == 1:
            top = next(iter(tops))
            if top + "/wallpaper.html" in names:
                prefix = top + "/"
    if prefix is None:
        raise Problem("wallpaper.html must be at the root of the zip (or inside one single folder)") #it isnt a vlaid wallpaper zip if theres no wallpaper.html..

    text = archive.read(prefix + "wallpaper.html").decode("utf-8", "replace")
    found = re.search(r"<!--\s*manifest\s*(.*?)-->", text, re.S) # it has no manifext comment at the top
    if not found:
        raise Problem("wallpaper.html has no <!--manifest ... --> header")
    manifest = {}
    for line in found.group(1).splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            manifest[key.strip().lower()] = value.strip()
    for key in ("name", "description", "author"):
        if not manifest.get(key):
            raise Problem("manifest is missing '" + key + "'") #when there are no laues in the mnifest

    flags = []
    hosts = set()
    for info in infos:
        if info.is_dir() or not info.filename.lower().endswith(SCAN_EXTENSIONS) or info.file_size > 3 * 1024 * 1024:
            continue
        content = archive.read(info.filename).decode("utf-8", "ignore")
        for label, pattern in FLAG_PATTERNS.items():
            if pattern.search(content):
                flags.append(label + " in " + info.filename)
        hosts.update(h for h in HOST_RE.findall(content) if h not in IGNORED_HOSTS)

    return { #finally return the info about the zip, if valid
        "prefix": prefix,
        "manifest": manifest,
        "files": len(names),
        "unpacked": total,
        "flags": flags,
        "hosts": sorted(hosts),
    }


def process_thumb(url, destination):# this is the thumbnail, the creator proides an https link to a thumbnail, we download it and convert it to webp if needed, and resize it if its too big
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in THUMB_HOSTS:
        raise Problem("thumbnail must be an https link on: " + ", ".join(sorted(THUMB_HOSTS)))
    if parsed.hostname == "cdn.jsdelivr.net" and not parsed.path.startswith("/gh/"):
        raise Problem("jsdelivr thumbnails must use the /gh/ form")
    data = http_get(url, MAX_THUMB)
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception:
        raise Problem("thumbnail is not a readable image")
    if image.format not in {"PNG", "JPEG", "WEBP", "GIF"}:
        raise Problem("thumbnail must be PNG, JPEG, WEBP or GIF")
    image = image.convert("RGB")
    if image.width > THUMB_WIDTH:
        height = round(image.height * THUMB_WIDTH / image.width)
        image = image.resize((THUMB_WIDTH, height), Image.LANCZOS)
    destination.parent.mkdir(parents=True, exist_ok=True)
    image.save(destination, "WEBP", quality=82)


def build_entry(source, previous):
    if not isinstance(source, dict): #builds the entry for the catalog from the source json, checks if the source is a dict, if not raise a problem
        raise Problem("each entry in sources.json must be an object")
    download = str(source.get("download", ""))
    match = DOWNLOAD_RE.match(download)
    if not match:
        raise Problem("download must look like https://github.com/<owner>/<repo>/releases/download/<tag>/<file>.zip")
    owner, repo, tag, filename = match.groups()
    declared = str(source.get("sha256", "")).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", declared):
        raise Problem("sha256 is missing or is not 64 hex characters")
    thumb_url = str(source.get("thumbnail", "")).strip()

    entry_id = slug(owner + "-" + filename[:-4])
    thumb_file = THUMBS / (entry_id + ".webp")
    stars = fetch_stars(owner, repo)
    old = previous.get(entry_id)

    if (
        old
        and old.get("sha256") == declared
        and old.get("download") == download
        and old.get("thumb_source") == thumb_url
        and thumb_file.exists()
    ):
        entry = dict(old)
        if stars is not None:
            entry["stars"] = stars
        return entry, ["`" + entry_id + "`: unchanged, stars refreshed"]

    data = http_get(download, MAX_ZIP)
    actual = hashlib.sha256(data).hexdigest()
    if actual != declared:
        raise Problem("sha256 mismatch: sources.json has " + declared + " but the file is " + actual)
    info = inspect_zip(data)
    process_thumb(thumb_url, thumb_file)

    manifest = info["manifest"]
    entry = {
        "id": entry_id,
        "name": manifest["name"][:60],
        "description": manifest["description"][:400],
        "author": manifest["author"][:60],
        "owner": owner,
        "repo": repo,
        "avatar": "https://github.com/" + owner + ".png",
        "stars": stars if stars is not None else (old or {}).get("stars", 0),
        "version": tag,
        "size": len(data),
        "download": download,
        "sha256": actual,
        "root": info["prefix"],
        "thumb": "/shop_cache/thumbs/" + entry_id + ".webp",
        "thumb_source": thumb_url,
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    }
    notes = [
        "### " + entry["name"] + " (`" + entry_id + "`)",
        "- sha256: `" + actual + "`",
        "- zip: " + str(round(len(data) / 1048576, 2)) + " MB, " + str(info["files"]) + " files, "
        + str(round(info["unpacked"] / 1048576, 2)) + " MB unpacked, wallpaper.html at "
        + ("the zip root" if not info["prefix"] else "`" + info["prefix"] + "`"),
        "- hosts mentioned in code: " + (", ".join(info["hosts"]) if info["hosts"] else "none"),
    ]
    if info["flags"]:
        notes.extend("- flag: " + flag for flag in info["flags"])
    else:
        notes.append("- flags: none")
    return entry, notes


def main():
    try: #main
        sources = json.loads(SOURCES.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        emit("sources.json could not be read: " + str(error))
        return 1
    if not isinstance(sources, list):
        emit("sources.json must be a list")
        return 1

    previous = {}
    if CATALOG.exists():
        try:
            old = json.loads(CATALOG.read_text(encoding="utf-8"))
            previous = {w["id"]: w for w in old.get("wallpapers", [])}
        except (ValueError, KeyError, TypeError):
            previous = {}

    entries = []
    seen = set()
    errors = []
    emit("## Shop catalog build")
    for source in sources:
        label = source.get("download", "?") if isinstance(source, dict) else "?"
        try:
            entry, notes = build_entry(source, previous)
            if entry["id"] in seen:
                raise Problem("duplicate id " + entry["id"])
            seen.add(entry["id"])
            entries.append(entry)
            for line in notes:
                emit(line)
        except Problem as problem:
            errors.append(label + ": " + str(problem))

    if errors:
        emit("")
        emit("## Problems")
        for line in errors:
            emit("- " + line)
        return 1

    entries.sort(key=lambda e: e["id"])
    if THUMBS.exists():
        for file in THUMBS.glob("*.webp"):
            if file.stem not in seen:
                file.unlink()
    CACHE.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"version": 1, "wallpapers": entries}, indent=2, ensure_ascii=False) + "\n"
    if not CATALOG.exists() or CATALOG.read_text(encoding="utf-8") != payload:
        CATALOG.write_text(payload, encoding="utf-8")
    emit("")
    emit("Catalog has " + str(len(entries)) + " wallpaper(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
