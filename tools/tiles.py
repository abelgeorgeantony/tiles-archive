#!/usr/bin/env python3
"""
tiles.py - helper for the floorpaper-tiles content repo.

  python tools/tiles.py add [--category NAME]   sort images from inbox/ into tiles/<category>/
  python tools/tiles.py build [--force|--check] check everything, then generate:
                                                  thumbs/*.webp    (committed)
                                                  metadata.json    (committed)
                                                  dist/packs/*.zip (NOT committed, upload to a Release)

Layout:  tiles/<category>/<tile>.png   <- the only thing you ever edit by hand
"""
import argparse
import hashlib
import json
import re
import shutil
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

# ---------------------------------------------------------------------------
# EDIT THESE TWO LINES after you create the GitHub repo
# ---------------------------------------------------------------------------
GITHUB_USER = "abelgeorgeantony"
GITHUB_REPO = "tiles-archive"
# ---------------------------------------------------------------------------

BRANCH = "main"
RELEASE_TAG = "packs"  # the Release that holds the zips
BASE_URL = f"https://raw.githubusercontent.com/{GITHUB_USER}/{GITHUB_REPO}/{BRANCH}/"
PACKS_BASE_URL = f"https://github.com/{GITHUB_USER}/{GITHUB_REPO}/releases/download/{RELEASE_TAG}/"

ROOT = Path(__file__).resolve().parent.parent
TILES_DIR = ROOT / "tiles"
INBOX_DIR = ROOT / "inbox"
THUMBS_DIR = ROOT / "thumbs"
DIST_DIR = ROOT / "dist" / "packs"
METADATA = ROOT / "metadata.json"
CACHE_FILE = ROOT / ".tiles_cache.json"

EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
INBOX_EXTENSIONS = EXTENSIONS | {".bmp", ".pngpat"}
FORMAT_TO_EXT = {
    "PNG": ".png",
    "JPEG": ".jpg",
    "WEBP": ".webp",
    "GIF": ".gif",
}
THUMB_MAX = 256
SCHEMA_VERSION = 1
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


# ---------------------------------------------------------------- helpers ---

def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pixel_hash_of(img: Image.Image) -> str:
    """Hash decoded RGBA pixel data (and dimensions + frame count) for cross-format dedup."""
    h = hashlib.sha256()
    frames = getattr(img, "n_frames", 1)
    h.update(f"{img.size[0]}x{img.size[1]}x{frames}".encode())
    img.seek(0)
    rgba = normalize_image_mode(img).convert("RGBA")
    h.update(rgba.tobytes())
    return h.hexdigest()


def normalize_image_mode(img: Image.Image) -> Image.Image:
    """Safely down-convert high-bit-depth modes (I;16, I;16B, I;16L, I, F) to 8-bit L."""
    if img.mode in ("I;16", "I;16B", "I;16L", "I;16N"):
        return img.point(lambda v: v / 256.0, "L")
    if img.mode in ("I", "F"):
        extrema = img.getextrema()
        lo, hi = extrema if isinstance(extrema, tuple) else (0, 255)
        if hi > lo:
            scale = 255.0 / (hi - lo)
            return img.point(lambda v: (v - lo) * scale, "L")
        return img.convert("L")
    return img


def slugify(text: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return text or "tile"


def pretty(slug: str) -> str:
    return re.sub(r"[_-]+", " ", slug).strip().title()


def list_categories() -> list[Path]:
    if not TILES_DIR.is_dir():
        return []
    return sorted(p for p in TILES_DIR.iterdir() if p.is_dir() and not p.name.startswith("."))


def list_images(folder: Path, extensions: set[str] = EXTENSIONS) -> list[Path]:
    return sorted(
        p for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in extensions
    )


def existing_stems(folder: Path) -> set[str]:
    if not folder.is_dir():
        return set()
    return {p.stem for p in list_images(folder)}


def load_cache() -> dict:
    if not CACHE_FILE.exists():
        return {}
    try:
        data = json.loads(CACHE_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def save_cache(cache: dict) -> None:
    try:
        tmp = CACHE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, separators=(",", ":")))
        tmp.replace(CACHE_FILE)
    except OSError:
        pass


# -------------------------------------------------------------------- add ---

def _save_lossless_png(img: Image.Image, dest: Path) -> None:
    img = normalize_image_mode(img)
    has_alpha = "A" in img.getbands() or (img.mode == "P" and "transparency" in img.info)
    if has_alpha:
        rgba = img.convert("RGBA")
        amin, _ = rgba.getchannel("A").getextrema()
        out = rgba.convert("RGB") if amin == 255 else rgba
    else:
        out = img.convert("RGB")
    out.save(dest, format="PNG", optimize=True, compress_level=9)


def cmd_add(args) -> int:
    INBOX_DIR.mkdir(exist_ok=True)
    images = list_images(INBOX_DIR, extensions=INBOX_EXTENSIONS)
    if not images:
        print(f"Nothing to do: {INBOX_DIR} has no images.")
        return 0

    # Content hash and pixel hash maps so neither byte-identical nor cross-format
    # pixel-identical duplicates are added twice.
    known_sha: dict[str, Path] = {}
    known_px: dict[str, Path] = {}
    for cat in list_categories():
        for p in list_images(cat):
            known_sha[sha256_of(p)] = p
            try:
                with Image.open(p) as im:
                    known_px[pixel_hash_of(im)] = p
            except Exception:
                pass

    fixed_category = slugify(args.category) if args.category else None
    added = 0

    for src in images:
        digest = sha256_of(src)
        if digest in known_sha:
            print(f"skip  {src.name}: identical to {known_sha[digest].relative_to(ROOT)}")
            continue

        # Validate readability, detect true format, and check pixel-level duplicates.
        try:
            with Image.open(src) as img:
                img.load()
                real_format = (img.format or "").upper()
                frame_count = getattr(img, "n_frames", 1)
                px_hash = pixel_hash_of(img)
        except Exception as e:
            print(f"skip  {src.name}: unreadable image ({e})")
            continue

        if px_hash in known_px:
            print(f"skip  {src.name}: pixel-identical to {known_px[px_hash].relative_to(ROOT)}")
            continue

        category = fixed_category or ask_category(src)
        if category is None:
            print(f"skip  {src.name}")
            continue

        dest_dir = TILES_DIR / category
        dest_dir.mkdir(parents=True, exist_ok=True)

        # Decide target format/extension:
        # - Static 1-frame GIFs and BMPs convert losslessly to PNG.
        # - Multi-frame GIFs stay untouched as .gif.
        # - Extension mismatches (e.g. JPEG saved as .gif) get corrected.
        convert_to_png = (real_format == "BMP") or (real_format == "GIF" and frame_count <= 1)
        if convert_to_png:
            target_ext = ".png"
        elif real_format in FORMAT_TO_EXT:
            target_ext = FORMAT_TO_EXT[real_format]
        else:
            target_ext = ".png"
            convert_to_png = True

        # Ensure stem uniqueness across ALL extensions in dest_dir (tile_id omits ext).
        used_stems = existing_stems(dest_dir)
        base = slugify(src.stem)
        stem = base
        n = 2
        while stem in used_stems:
            stem = f"{base}_{n}"
            n += 1
        dest = dest_dir / f"{stem}{target_ext}"

        if convert_to_png:
            with Image.open(src) as img:
                img.seek(0)
                _save_lossless_png(img, dest)
            src.unlink()
        else:
            shutil.move(str(src), dest)

        known_sha[sha256_of(dest)] = dest
        known_px[px_hash] = dest
        added += 1
        note = " (converted to PNG)" if convert_to_png else ""
        print(f"added {dest.relative_to(ROOT)}{note}")

    print(f"\n{added} image(s) added. Next: python tools/tiles.py build")
    return 0


def ask_category(src: Path) -> str | None:
    cats = [c.name for c in list_categories()]
    print(f"\n{src.name}")
    for i, name in enumerate(cats, 1):
        print(f"  {i}) {name}")
    while True:
        answer = input("  number, or type a new category name (Enter = skip): ").strip()
        if not answer:
            return None
        if answer.isdigit() and 1 <= int(answer) <= len(cats):
            return cats[int(answer) - 1]
        if not answer.isdigit():
            return slugify(answer)
        print("  not a valid number")


# ------------------------------------------------------------------ build ---

def make_thumbnail(src: Path, dest: Path) -> None:
    with Image.open(src) as img:
        is_1bit = img.mode == "1"
        is_tiny = max(img.size) <= 64
        img = normalize_image_mode(img)
        has_alpha = "A" in img.getbands() or (img.mode == "P" and "transparency" in img.info)
        img = img.convert("RGBA" if has_alpha else "RGB")
        img.thumbnail((THUMB_MAX, THUMB_MAX))
        if is_1bit or is_tiny:
            img.save(dest, "WEBP", lossless=True, method=4)
        else:
            img.save(dest, "WEBP", quality=80)


def make_pack(zip_path: Path, files: list[Path]) -> None:
    """Deterministic zip: same input files -> byte-identical zip on any machine.

    Images are already compressed, so entries are STORED (no deflate). That also
    removes any dependence on the zlib version, and the app unpacks it faster.
    """
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for f in sorted(files, key=lambda p: p.name):
            info = zipfile.ZipInfo(f.name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            info.external_attr = 0o644 << 16
            zf.writestr(info, f.read_bytes())


def _pack_fingerprint(cat_tiles: list[dict]) -> str:
    h = hashlib.sha256()
    for t in sorted(cat_tiles, key=lambda item: Path(item["file"]).name):
        h.update(f"{Path(t['file']).name}:{t['sha256']}\n".encode())
    return h.hexdigest()


def cmd_build(args) -> int:
    errors: list[str] = []
    warnings: list[str] = []
    check_only = bool(getattr(args, "check", False))

    categories = list_categories()
    if not categories:
        print(f"No categories found in {TILES_DIR}. Run 'add' first.")
        return 1

    old_tiles: dict[str, dict] = {}
    old_cats: dict[str, dict] = {}
    previous = None
    if METADATA.exists():
        try:
            previous = json.loads(METADATA.read_text())
            old_tiles = {t["id"]: t for t in previous.get("tiles", [])}
            old_cats = {c["id"]: c for c in previous.get("categories", [])}
        except (ValueError, KeyError):
            previous = None

    cache = load_cache()
    file_cache: dict[str, list] = cache.get("files", {}) if isinstance(cache.get("files"), dict) else {}
    pack_cache: dict[str, dict] = cache.get("packs", {}) if isinstance(cache.get("packs"), dict) else {}
    new_file_cache: dict[str, list] = {}
    new_pack_cache: dict[str, dict] = {}

    if not check_only:
        THUMBS_DIR.mkdir(exist_ok=True)

    tiles, cat_entries = [], []
    seen_hashes: dict[str, str] = {}
    seen_ids: dict[str, str] = {}
    wanted_thumbs: set[str] = set()
    packs_rebuilt = 0

    for cat in categories:
        if not SLUG_RE.match(cat.name):
            errors.append(f"category folder '{cat.name}' must be lowercase a-z, 0-9, _ or -")

        for stray in sorted(cat.iterdir()):
            if stray.is_dir():
                errors.append(f"{stray.relative_to(ROOT)}: sub-folders are not supported")
            elif stray.suffix.lower() not in EXTENSIONS and stray.name != ".gitkeep":
                warnings.append(f"{stray.relative_to(ROOT)}: ignored (not an image)")

        files = list_images(cat)
        if not files:
            warnings.append(f"category '{cat.name}' is empty and will be skipped")
            continue

        cat_tiles = []
        for f in files:
            rel = f.relative_to(ROOT).as_posix()
            if not SLUG_RE.match(f.stem):
                errors.append(f"{rel}: file name must be lowercase a-z, 0-9, _ or - (try 'add')")
                continue

            tile_id = f"{cat.name}__{f.stem}"
            if tile_id in seen_ids:
                errors.append(
                    f"{rel}: duplicate tile id '{tile_id}' collides with {seen_ids[tile_id]} "
                    f"(two files in '{cat.name}' share the same stem)"
                )
                continue
            seen_ids[tile_id] = rel

            st = f.stat()
            cached = file_cache.get(rel)
            if (
                not args.force
                and isinstance(cached, list)
                and len(cached) == 6
                and cached[0] == st.st_mtime_ns
                and cached[1] == st.st_size
            ):
                digest, width, height, frame_count = cached[2], cached[3], cached[4], cached[5]
            else:
                digest = sha256_of(f)
                try:
                    with Image.open(f) as img:
                        width, height = img.size
                        frame_count = getattr(img, "n_frames", 1)
                except Exception as e:
                    errors.append(f"{rel}: cannot read image ({e})")
                    continue

            new_file_cache[rel] = [st.st_mtime_ns, st.st_size, digest, width, height, frame_count]

            if digest in seen_hashes:
                warnings.append(f"{rel} is identical to {seen_hashes[digest]}")
            seen_hashes.setdefault(digest, rel)

            thumb_name = f"{tile_id}.webp"
            thumb_path = THUMBS_DIR / thumb_name
            wanted_thumbs.add(thumb_name)

            unchanged = old_tiles.get(tile_id, {}).get("sha256") == digest
            if not check_only and (args.force or not unchanged or not thumb_path.exists()):
                make_thumbnail(f, thumb_path)

            tile_entry = {
                "id": tile_id,
                "name": pretty(f.stem),
                "category": cat.name,
                "file": rel,
                "thumbnail": f"thumbs/{thumb_name}",
                "width": width,
                "height": height,
                "sizeBytes": st.st_size,
                "sha256": digest,
            }
            if frame_count > 1:
                tile_entry["animated"] = True
                tile_entry["frameCount"] = frame_count
            cat_tiles.append(tile_entry)

        if not cat_tiles:
            continue

        pack_file = f"{cat.name}.zip"
        pack_path = DIST_DIR / pack_file
        fp = _pack_fingerprint(cat_tiles)
        cached_pack = pack_cache.get(cat.name)

        if check_only:
            old_pack = old_cats.get(cat.name, {}).get("pack", {})
            pack_size = old_pack.get("sizeBytes", 0)
            pack_sha = old_pack.get("sha256", "")
        elif (
            not args.force
            and pack_path.exists()
            and isinstance(cached_pack, dict)
            and cached_pack.get("fingerprint") == fp
            and cached_pack.get("sizeBytes") == pack_path.stat().st_size
            and cached_pack.get("sha256")
        ):
            pack_size = cached_pack["sizeBytes"]
            pack_sha = cached_pack["sha256"]
        else:
            make_pack(pack_path, [ROOT / t["file"] for t in cat_tiles])
            pack_size = pack_path.stat().st_size
            pack_sha = sha256_of(pack_path)
            packs_rebuilt += 1

        new_pack_cache[cat.name] = {
            "fingerprint": fp,
            "sizeBytes": pack_size,
            "sha256": pack_sha,
        }

        tiles.extend(cat_tiles)
        cat_entries.append({
            "id": cat.name,
            "name": pretty(cat.name),
            "count": len(cat_tiles),
            "pack": {
                "file": pack_file,
                "sizeBytes": pack_size,
                "sha256": pack_sha,
            },
        })

    for w in warnings:
        print(f"warning: {w}")
    if errors:
        for e in errors:
            print(f"ERROR:   {e}")
        print("\nFix the errors above and run build again. metadata.json was not touched.")
        return 1

    if check_only:
        print(f"\nCHECK OK: {len(tiles)} tiles, {len(cat_entries)} categories validated.")
        return 0

    # Remove thumbnails and zips whose tile/category no longer exists
    for t in THUMBS_DIR.glob("*.webp"):
        if t.name not in wanted_thumbs:
            t.unlink()
    wanted_zips = {c["pack"]["file"] for c in cat_entries}
    if DIST_DIR.is_dir():
        for z in DIST_DIR.glob("*.zip"):
            if z.name not in wanted_zips:
                z.unlink()

    metadata = {
        "schemaVersion": SCHEMA_VERSION,
        "updatedAt": "",
        "baseUrl": BASE_URL,
        "packsBaseUrl": PACKS_BASE_URL,
        "categories": cat_entries,
        "tiles": tiles,
    }

    # Keep the old timestamp when nothing changed, so git shows no pointless diff.
    if previous and {**previous, "updatedAt": ""} == metadata:
        metadata["updatedAt"] = previous["updatedAt"]
    else:
        metadata["updatedAt"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    # Compact JSON (saves ~22% size on download and parsing).
    METADATA.write_text(json.dumps(metadata, separators=(",", ":")) + "\n")
    save_cache({"files": new_file_cache, "packs": new_pack_cache})

    print(
        f"\nOK: {len(tiles)} tiles, {len(cat_entries)} categories "
        f"({packs_rebuilt} zip(s) rebuilt)."
    )
    print(f"Zips are in {DIST_DIR.relative_to(ROOT)}/ - upload them to the '{RELEASE_TAG}' release,")
    print("then commit and push thumbs/ and metadata.json (see README).")
    return 0


# ------------------------------------------------------------------- main ---

def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("add", help="sort images from inbox/ into categories")
    p_add.add_argument("-c", "--category", help="put every inbox image in this category (no questions)")
    p_add.set_defaults(func=cmd_add)

    p_build = sub.add_parser("build", help="validate, then make thumbnails, metadata.json and zips")
    p_build.add_argument("--force", action="store_true", help="regenerate all thumbnails and zips")
    p_build.add_argument("--check", action="store_true", help="validate only without writing files")
    p_build.set_defaults(func=cmd_build)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
