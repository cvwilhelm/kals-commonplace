#!/usr/bin/env python3
"""Build Kal's Commonplace into ./dist. Needs Python 3.11+, Markdown and Pillow."""

import datetime as dt
import html
import os
import posixpath
import re
import shutil
import sys
import tempfile
import tomllib
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

try:
    import markdown
    from PIL import ExifTags, Image, ImageOps
except ImportError as exc:
    sys.exit(f"Missing dependency ({exc.name}). Run: python -m pip install -r requirements.txt")

from sitecheck import IMAGE_EXTENSIONS, check_site

ROOT = Path(__file__).resolve().parent
CONTENT = ROOT / "content"
BLOGS_DIR = CONTENT / "blogs"
PAGES_DIR = CONTENT / "pages"
PHOTOS_DIR = CONTENT / "gallery" / "photos"
ENTRIES_DIR = CONTENT / "gallery" / "entries"
ASSETS_DIR = ROOT / "assets"
DIST_DIR = ROOT / "dist"

SITE_NAME = "Kal's Commonplace"
CONTACT_EMAIL = "vitug.cvwilhelm@gmail.com"
MARKDOWN_EXTENSIONS = ["fenced_code", "tables", "sane_lists"]
BLOG_FILENAME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})-([a-z0-9]+(?:-[a-z0-9]+)*)")
SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
PHOTO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-")
EXIF_DATE_FORMATS = ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d", "%Y-%m-%d")

# gallery rows aim for this geometry (px) on desktop
ROW_WIDTH = 1080
ROW_HEIGHT = 240
GAP = 14


class BuildError(Exception):
    pass


@dataclass
class Blog:
    title: str
    date: dt.date
    tags: tuple[str, ...]
    body: str
    slug: str
    draft: bool


@dataclass
class Photo:
    title: str
    slug: str
    source: Path
    taken: dt.date | None
    width: int
    height: int
    description_html: str

    @property
    def thumbnail(self) -> str:
        return f"{self.slug}.webp"


def fail(message: str) -> NoReturn:
    raise BuildError(message)


def rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def check_source_layout() -> None:
    folders = (BLOGS_DIR, PAGES_DIR, PHOTOS_DIR, ENTRIES_DIR, ASSETS_DIR)
    missing = [rel(folder) for folder in folders if not folder.is_dir()]
    if missing:
        fail("missing source folders: " + ", ".join(missing))
    for required in (PAGES_DIR / "about.md", ASSETS_DIR / "style.css"):
        if not required.is_file():
            fail(f"missing file: {rel(required)}")

    # README.md and build.py live outside these two trees, so they're exempt
    # from the lowercase rule.
    directories = []
    for base in (CONTENT, ASSETS_DIR):
        directories.append(base)
        for path in base.rglob("*"):
            if any(char.isupper() for char in path.name):
                fail(f"uppercase in source name: {rel(path)}")
            if " " in path.name:
                fail(f"space in source name: {rel(path)}")
            if path.is_dir():
                if not re.fullmatch(r"[a-z0-9._-]+", path.name):
                    fail(f"bad source folder name: {rel(path)}")
                directories.append(path)

    # Linux is fine with two names that differ only by case, but a macOS or
    # Windows checkout of the repo isn't.
    for directory in directories:
        seen = {}
        for child in directory.iterdir():
            key = child.name.casefold()
            if key in seen:
                fail(
                    f"names differ only by case in {rel(directory)}: "
                    f"{seen[key]!r} and {child.name!r}"
                )
            seen[key] = child.name


def read_front_matter(path: Path) -> tuple[dict[str, Any], str]:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        fail(f"{rel(path)}: not valid UTF-8 ({exc})")

    lines = text.splitlines()
    if not lines or lines[0].strip() != "+++":
        fail(f"{rel(path)}: expected TOML front matter starting with +++")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "+++"), None)
    if end is None:
        fail(f"{rel(path)}: front matter is never closed with +++")

    try:
        meta = tomllib.loads("\n".join(lines[1:end]))
    except tomllib.TOMLDecodeError as exc:
        fail(f"{rel(path)}: bad TOML: {exc}")
    return meta, "\n".join(lines[end + 1 :]).lstrip("\n")


def get_title(meta: dict[str, Any], path: Path) -> str:
    title = meta.get("title")
    if not isinstance(title, str) or not title.strip():
        fail(f"{rel(path)}: title is missing or empty")
    return title.strip()


def blog_date(value: Any, path: Path) -> dt.date:
    if isinstance(value, dt.datetime):
        fail(f"{rel(path)}: date should be YYYY-MM-DD with no time")
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        with suppress(ValueError):
            return dt.date.fromisoformat(value)
    fail(f"{rel(path)}: date must be a valid YYYY-MM-DD date")


def read_blog(path: Path) -> Blog:
    where = rel(path)
    match = BLOG_FILENAME_RE.fullmatch(path.stem)
    if match is None:
        fail(f"bad blog filename {path.name}, want YYYY-MM-DD-some-slug.md")

    meta, body = read_front_matter(path)
    title = get_title(meta, path)

    date = blog_date(meta.get("date"), path)
    try:
        filename_date = dt.date.fromisoformat(match.group(1))
    except ValueError:
        fail(f"{where}: the date in the filename isn't a real date")
    if date != filename_date:
        fail(f"{where}: filename date {filename_date} doesn't match date in front matter ({date})")

    raw_tags = meta.get("tags")
    if not isinstance(raw_tags, list) or not all(isinstance(tag, str) for tag in raw_tags):
        fail(f'{where}: tags must be a list of strings, like tags = ["writing"]')
    tags = []
    for raw in raw_tags:
        tag = re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")
        if not tag:
            fail(f"{where}: tag {raw!r} has no letters or numbers in it")
        if tag not in tags:
            tags.append(tag)

    draft = meta.get("draft", False)
    if not isinstance(draft, bool):
        fail(f"{where}: draft must be true or false")

    return Blog(title, date, tuple(tags), body, match.group(2), draft)


def load_blogs() -> list[Blog]:
    blogs = []
    slug_sources = {}
    for path in sorted(BLOGS_DIR.iterdir()):
        if path.is_dir():
            fail(f"{path.name}: folders aren't supported in content/blogs/")
        if path.name == "_template.md":
            continue
        if path.suffix != ".md":
            fail(f"{rel(path)}: blogs must be lowercase .md files")

        blog = read_blog(path)
        # the date isn't part of the URL, so the same slug on two different
        # days would both want /blogs/<slug>/
        if blog.slug in slug_sources:
            fail(f"blog slug {blog.slug!r} is used by both {slug_sources[blog.slug]} and {rel(path)}")
        slug_sources[blog.slug] = rel(path)
        blogs.append(blog)

    published = [blog for blog in blogs if not blog.draft]
    return sorted(published, key=lambda blog: (blog.date, blog.slug), reverse=True)


def exif_date(image: Image.Image) -> dt.date | None:
    tag_id = ExifTags.Base.DateTimeOriginal
    try:
        exif = image.getexif()
        raw = exif.get(tag_id) or exif.get_ifd(ExifTags.IFD.Exif).get(tag_id)
    except Exception:
        return None
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("ascii", errors="ignore")
    for fmt in EXIF_DATE_FORMATS:
        try:
            return dt.datetime.strptime(str(raw).strip(), fmt).date()
        except ValueError:
            continue
    return None


def filename_date(name: str) -> dt.date | None:
    match = PHOTO_DATE_RE.match(name)
    if match is None:
        return None
    try:
        return dt.date.fromisoformat(match.group(1))
    except ValueError:
        fail(f"photo filename has an invalid date: {name}")


def photo_files() -> dict[str, Path]:
    files = {}
    for path in sorted(PHOTOS_DIR.iterdir()):
        if path.name == ".gitkeep":
            continue
        if path.is_dir():
            fail(f"{path.name}: folders aren't supported in content/gallery/photos/")
        if path.suffix not in IMAGE_EXTENSIONS:
            fail(f"unsupported gallery file {rel(path)}, use one of {', '.join(sorted(IMAGE_EXTENSIONS))}")
        if not SLUG_RE.fullmatch(path.stem):
            fail(f"bad photo filename {path.name}: lowercase letters, numbers and hyphens only")
        if path.stem in files:
            fail(f"two photos share the name {path.stem!r}: {files[path.stem].name} and {path.name}")
        files[path.stem] = path
    return files


def entry_files() -> dict[str, Path]:
    files = {}
    for path in sorted(ENTRIES_DIR.iterdir()):
        if path.name in (".gitkeep", "_template.md"):
            continue
        if path.is_dir():
            fail(f"{path.name}: folders aren't supported in content/gallery/entries/")
        if path.suffix != ".md" or not SLUG_RE.fullmatch(path.stem):
            fail(f"bad photo entry filename {path.name}, want <photo-name>.md")
        files[path.stem] = path
    return files


def load_photos() -> list[Photo]:
    images = photo_files()
    entries = entry_files()

    missing = sorted(images.keys() - entries.keys())
    orphans = sorted(entries.keys() - images.keys())
    if missing:
        fail("no entry in content/gallery/entries/ for: " + ", ".join(f"{slug}.md" for slug in missing))
    if orphans:
        fail("entries with no photo in content/gallery/photos/: " + ", ".join(f"{slug}.md" for slug in orphans))

    photos = []
    for slug, image_path in sorted(images.items()):
        entry = entries[slug]
        meta, description = read_front_matter(entry)
        title = get_title(meta, entry)

        try:
            with Image.open(image_path) as image:
                image.load()
                taken = exif_date(image)
                width, height = ImageOps.exif_transpose(image).size
        except Exception as exc:
            fail(f"couldn't read photo {image_path.name}: {exc}")
        if width < 1 or height < 1:
            fail(f"{image_path.name}: image has no size")
        taken = taken or filename_date(image_path.name)

        photos.append(
            Photo(
                title=title,
                slug=slug,
                source=image_path,
                taken=taken,
                width=width,
                height=height,
                # note: markdown's default xhtml output here, to_html() uses html5
                description_html=markdown.markdown(description, extensions=MARKDOWN_EXTENSIONS),
            )
        )

    photos.sort(key=lambda photo: (photo.taken or dt.date.min, photo.slug), reverse=True)
    return photos


# Pages are named by their directory under dist/ ("." is the home page), and
# every one is written as <dir>/index.html.
def page_url(src: str, dst: str) -> str:
    path = posixpath.relpath(dst, src)
    return "./" if path == "." else path + "/"


def asset_url(src: str, path: str) -> str:
    return posixpath.relpath(path, src)


def to_html(text: str) -> str:
    return markdown.markdown(text, extensions=MARKDOWN_EXTENSIONS, output_format="html5")


def date_html(date: dt.date) -> str:
    return f'<time class="date" datetime="{date.isoformat()}">{date.strftime("%m-%d-%Y")}</time>'


def header(page: str) -> str:
    nav = [("Home", "."), ("Tags", "tags"), ("Gallery", "gallery"), ("About", "about")]
    links = "\n".join(f'<a href="{page_url(page, dst)}">{label}</a>' for label, dst in nav)
    home = page_url(page, ".")
    return f"""<a class="skip-link" href="#main-content">Skip to content</a>
<header class="site-header">
  <a class="site-name" href="{home}">{html.escape(SITE_NAME)}</a>
  <nav class="site-nav" aria-label="Main navigation">
    {links}
  </nav>
</header>"""


def footer() -> str:
    return f"""<footer class="site-footer">
  <a href="#top">Back to top</a><span aria-hidden="true"> — </span><span>© {dt.date.today().year}</span>
</footer>"""


def write_page(stage: Path, page: str, title: str, body: str) -> None:
    stylesheet = asset_url(page, "assets/style.css")
    document = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="dark">
  <title>{html.escape(title)} · {html.escape(SITE_NAME)}</title>
  <link rel="stylesheet" href="{stylesheet}">
</head>
<body id="top">
  {header(page)}
  <main id="main-content" class="page-content">
    {body}
  </main>
  {footer()}
</body>
</html>
"""
    out = stage / page / "index.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(document, encoding="utf-8", newline="\n")


def group_by_tag(blogs: list[Blog]) -> dict[str, list[Blog]]:
    by_tag = {}
    for blog in blogs:
        for tag in blog.tags:
            by_tag.setdefault(tag, []).append(blog)
    return by_tag


def tag_sizes(by_tag: dict[str, list[Blog]]) -> dict[str, int]:
    counts = {tag: len(blogs) for tag, blogs in by_tag.items()}
    if not counts:
        return {}
    low, high = min(counts.values()), max(counts.values())
    return {
        tag: 2 if low == high else round(1 + 4 * (n - low) / (high - low))
        for tag, n in counts.items()
    }


def blog_list(blogs: list[Blog], page: str) -> str:
    if not blogs:
        return '<p class="empty-state">No published blogs yet.</p>'

    rows = []
    for blog in blogs:
        href = page_url(page, "blogs/" + blog.slug)
        tags = ""
        if blog.tags:
            links = " ".join(
                f'<a class="list-tag" href="{page_url(page, "tags/" + tag)}">#{tag}</a>'
                for tag in blog.tags
            )
            tags = f'<span class="blog-tags">{links}</span>'
        rows.append(f"""<li class="blog-row">
  <div class="blog-details">
    <a class="blog-title" href="{href}">{html.escape(blog.title)}</a>
    {tags}
  </div>
  {date_html(blog.date)}
</li>""")
    return '<ul class="blog-list">\n' + "\n".join(rows) + "\n</ul>"


def tag_index(by_tag: dict[str, list[Blog]]) -> str:
    if not by_tag:
        return '<p class="empty-state">Tags will appear here when a blog is published.</p>'

    sizes = tag_sizes(by_tag)
    items = [
        f'<li><a class="tag-size-{sizes[tag]}" href="{tag}/">'
        f'#{tag}<span class="tag-count">({len(by_tag[tag])})</span></a></li>'
        for tag in sorted(by_tag)
    ]
    return '<ul class="tag-index">\n' + "\n".join(items) + "\n</ul>"


def gallery_rows(photos: list[Photo]) -> list[list[Photo]]:
    rows = []
    row = []
    aspects = 0.0
    for photo in photos:
        aspect = photo.width / photo.height
        # start a new row when adding this photo overshoots by more than leaving it out undershoots
        with_photo = (aspects + aspect) * ROW_HEIGHT + len(row) * GAP
        without = aspects * ROW_HEIGHT + max(0, len(row) - 1) * GAP
        if row and with_photo > ROW_WIDTH and abs(without - ROW_WIDTH) <= abs(with_photo - ROW_WIDTH):
            rows.append(row)
            row = []
            aspects = 0.0
        row.append(photo)
        aspects += aspect
    if row:
        rows.append(row)
    return rows


def gallery_html(rows: list[list[Photo]], page: str) -> str:
    if not rows:
        return '<p class="empty-state">Empty for now :)</p>'

    out = []
    for n, row in enumerate(rows, start=1):
        classes = f"gallery-row gallery-row-{n}"
        if n == len(rows):
            classes += " gallery-row-last"
        if len(row) == 1:
            classes += " gallery-row-single"

        items = []
        for photo in row:
            href = page_url(page, "gallery/" + photo.slug)
            src = asset_url(page, "assets/gallery/" + photo.thumbnail)
            items.append(f"""<a class="gallery-item" href="{href}">
  <img src="{src}" alt="{html.escape(photo.title)}" loading="lazy" decoding="async" width="{photo.width}" height="{photo.height}">
</a>""")
        out.append(f'<div class="{classes}">\n' + "\n".join(items) + "\n</div>")
    return '<div class="gallery-grid">\n' + "\n".join(out) + "\n</div>"


def generated_css(by_tag: dict[str, list[Blog]], rows: list[list[Photo]]) -> str:
    rules = ["", "/* The following sizing rules are generated by build.py. */"]

    for step in sorted(set(tag_sizes(by_tag).values())):
        size = 0.80 + (step - 1) * 0.07
        rules.append(f".tag-index .tag-size-{step} {{ font-size: {size:.3f}rem; }}")

    for n, row in enumerate(rows, start=1):
        ratios = [photo.width / photo.height for photo in row]
        columns = " ".join(f"{ratio:.4f}fr" for ratio in ratios)
        max_width = max(360.0, sum(ratios) * ROW_HEIGHT + max(0, len(row) - 1) * GAP)
        rules.append(
            f".gallery-row-{n} {{ grid-template-columns: {columns}; "
            f"--row-max-width: {max_width:.0f}px; }}"
        )

    return "\n".join(rules) + "\n"


def write_thumbnail(photo: Photo, destination: Path) -> None:
    try:
        with Image.open(photo.source) as image:
            thumb = ImageOps.exif_transpose(image).copy()
            thumb.thumbnail((1200, 900), Image.Resampling.LANCZOS)
            thumb = thumb.convert("RGBA" if "A" in thumb.getbands() else "RGB")
            thumb.save(destination, format="WEBP", quality=84, method=6)
    except Exception as exc:
        fail(f"couldn't make a thumbnail for {photo.source.name}: {exc}")


def generate_site(stage: Path, blogs: list[Blog], photos: list[Photo]) -> None:
    by_tag = group_by_tag(blogs)
    rows = gallery_rows(photos)

    assets = stage / "assets"
    assets.mkdir(exist_ok=True)
    shutil.copy2(ASSETS_DIR / "style.css", assets / "style.css")
    with (assets / "style.css").open("a", encoding="utf-8", newline="\n") as css:
        css.write(generated_css(by_tag, rows))

    if photos:
        (assets / "photos").mkdir(exist_ok=True)
        (assets / "gallery").mkdir(exist_ok=True)
    for photo in photos:
        shutil.copy2(photo.source, assets / "photos" / photo.source.name)
        write_thumbnail(photo, assets / "gallery" / photo.thumbnail)

    heading = f"Blogs ({len(blogs)})"
    write_page(stage, ".", heading, f"<h1>{heading}</h1>\n{blog_list(blogs, '.')}")

    for blog in blogs:
        page = "blogs/" + blog.slug
        tags = ""
        if blog.tags:
            links = " ".join(f'<a href="{page_url(page, "tags/" + tag)}">#{tag}</a>' for tag in blog.tags)
            tags = f'<p class="article-tags">{links}</p>'
        body = f"""<article class="article">
<h1>{html.escape(blog.title)}</h1>
<p class="article-date">{date_html(blog.date)}</p>
<div class="article-body">{to_html(blog.body)}</div>
{tags}
<p class="return-link"><a href="{page_url(page, '.')}">Return to blogs</a></p>
</article>"""
        write_page(stage, page, blog.title, body)

    heading = f"All tags ({len(by_tag)})"
    write_page(stage, "tags", heading, f"<h1>{heading}</h1>\n{tag_index(by_tag)}")
    for tag in sorted(by_tag):
        page = "tags/" + tag
        heading = f"#{tag} ({len(by_tag[tag])})"
        write_page(stage, page, heading, f"<h1>{html.escape(heading)}</h1>\n{blog_list(by_tag[tag], page)}")

    about = to_html((PAGES_DIR / "about.md").read_text(encoding="utf-8"))
    email = html.escape(CONTACT_EMAIL)
    write_page(
        stage,
        "about",
        "About",
        f"""<h1>About</h1>
<div class="article-body">{about}</div>
<h2>Contact</h2>
<p><a href="mailto:{email}">{email}</a></p>""",
    )

    write_page(stage, "gallery", "Gallery", f"<h1>Gallery</h1>\n{gallery_html(rows, 'gallery')}")
    for photo in photos:
        page = "gallery/" + photo.slug
        src = asset_url(page, "assets/photos/" + photo.source.name)
        title = html.escape(photo.title)
        date = f'<p class="photo-date">{date_html(photo.taken)}</p>' if photo.taken else ""
        description = ""
        if photo.description_html.strip():
            description = f'<div class="article-body photo-description">{photo.description_html}</div>'
        body = f"""<article class="photo-page">
<img class="photo-full" src="{src}" alt="{title}" width="{photo.width}" height="{photo.height}">
<h1>{title}</h1>
{date}
{description}
<p class="return-link"><a href="{page_url(page, 'gallery')}">Return to gallery</a></p>
</article>"""
        write_page(stage, page, photo.title, body)

    (stage / ".nojekyll").write_text("", encoding="utf-8")


def swap_in(stage: Path) -> None:
    # os.replace would swap out the link itself rather than build into its target
    if DIST_DIR.is_symlink():
        fail("dist/ is a symlink. Remove it first, the build won't follow it.")
    if DIST_DIR.exists() and not DIST_DIR.is_dir():
        fail("dist exists but isn't a directory. Move it out of the way first.")

    backup = stage.parent / "previous-dist"
    had_old = DIST_DIR.exists()
    if had_old:
        os.replace(DIST_DIR, backup)
    try:
        os.replace(stage, DIST_DIR)
    except OSError:
        if had_old and not DIST_DIR.exists():
            os.replace(backup, DIST_DIR)
        raise


def main() -> None:
    print("Kal's Commonplace — building static website")
    check_source_layout()
    blogs = load_blogs()
    photos = load_photos()

    with tempfile.TemporaryDirectory(prefix=".kals-commonplace-build-", dir=ROOT) as tmp:
        stage = Path(tmp) / "dist"
        stage.mkdir()
        generate_site(stage, blogs, photos)

        problems = check_site(stage)
        if problems:
            shown = "\n  - ".join(problems[:30])
            more = f"\n  - ... and {len(problems) - 30} more" if len(problems) > 30 else ""
            fail(f"Generated-site validation failed:\n  - {shown}{more}")
        swap_in(stage)

    tags = {tag for blog in blogs for tag in blog.tags}
    print(f"Built {len(blogs)} published blog(s), {len(tags)} tag(s), and {len(photos)} photograph(s).")
    print(f"Output: {DIST_DIR}")
    print("Validation passed: internal links, images, stylesheet paths, capitalization, and zero-JavaScript checks.")


if __name__ == "__main__":
    try:
        main()
    except BuildError as exc:
        sys.exit(f"\n[build error] {exc}")
    except OSError as exc:
        sys.exit(f"\n[build error] file-system operation failed: {exc}")
