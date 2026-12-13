"""Download public Instagram photos, videos, reels and carousels."""

from collections.abc import Callable, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar, Literal
from urllib.parse import urljoin, urlsplit

import httpx
from herascrape import (
    AsyncClient,
    AuthenticationError,
    HerascrapeAPIError,
    HerascrapeError,
    NotFoundError,
    PrivateAccountError,
    RateLimitError,
)
from pydantic import BaseModel, ValidationError

from .client import Usage
from .export import Row
from .instagram import (
    DownloadablePost,
    DownloadTarget,
    MediaItem,
    MediaVersion,
    OnProgress,
    parse_download_url,
)

MediaKind = Literal["photo", "video"]
_CDN_SUFFIXES = (".cdninstagram.com", ".fbcdn.net")
_REDIRECTS = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 3
_CHUNK_SIZE = 64 * 1024
_EXTENSIONS: dict[MediaKind, dict[str, str]] = {
    "photo": {
        "image/avif": ".avif",
        "image/gif": ".gif",
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
    },
    "video": {"video/mp4": ".mp4"},
}


class DownloadError(ValueError):
    """A post could not be downloaded."""


class DownloadedPost(BaseModel):
    """Local files written for one post, in download order."""

    shortcode: str
    files: list[Path]


class DownloadFailure(BaseModel):
    """A failed input, with its original line number."""

    line: int
    shortcode: str | None = None
    message: str


class DownloadResult(BaseModel):
    """Outcomes for a set of requested posts."""

    csv_columns: ClassVar[tuple[str, ...]] = ("shortcode", "file", "error")

    downloaded: list[DownloadedPost]
    failures: list[DownloadFailure]
    usage: Usage | None = None

    def csv_rows(self) -> list[Row]:
        rows: list[Row] = [
            {"shortcode": post.shortcode, "file": str(path), "error": None}
            for post in self.downloaded
            for path in post.files
        ]
        rows.extend(
            {
                "shortcode": failure.shortcode,
                "file": None,
                "error": failure.message,
            }
            for failure in self.failures
        )
        return rows

    def markdown(self) -> str:
        files = sum(len(post.files) for post in self.downloaded)
        return (
            f"Downloaded **{len(self.downloaded)}** posts and saved "
            f"**{files}** files. **{len(self.failures)}** failed."
        )


class _Asset(BaseModel):
    kind: MediaKind
    media: MediaVersion
    preview: MediaVersion | None = None


class _SavedAsset(BaseModel):
    index: int
    kind: MediaKind
    file: str
    width: int | None
    height: int | None
    thumbnail: str | None


class _Metadata(BaseModel):
    shortcode: str
    url: str
    media_id: str | None
    username: str | None
    taken_at: int | None
    like_count: int | None
    comment_count: int | None
    play_count: int | None
    assets: list[_SavedAsset]


def _assets(*, post: DownloadablePost) -> list[_Asset]:
    if post.media_type != 8:
        return [_asset(item=post)]
    if not post.carousel_media:
        raise DownloadError("Instagram returned an empty carousel.")
    if (
        post.carousel_media_count is not None
        and len(post.carousel_media) != post.carousel_media_count
    ):
        raise DownloadError("Instagram returned an incomplete carousel.")
    return [_asset(item=item) for item in post.carousel_media]


def _asset(*, item: MediaItem) -> _Asset:
    images = item.images
    if item.media_type == 1:
        if not images:
            raise DownloadError("Instagram returned a photo without images.")
        best = max(images, key=lambda version: version.resolution)
        smaller = [
            image
            for image in images
            if image.url != best.url and image.resolution < best.resolution
        ]
        return _Asset(
            kind="photo", media=best, preview=_preview(images=smaller)
        )
    if item.media_type == 2:
        videos = item.videos
        if not videos:
            raise DownloadError(
                "Instagram returned a video without renditions."
            )
        best = max(
            videos,
            key=lambda version: (version.resolution, version.bitrate or 0),
        )
        return _Asset(kind="video", media=best, preview=_preview(images=images))
    raise DownloadError(f"Unsupported Instagram media type {item.media_type}.")


def _preview(*, images: list[MediaVersion]) -> MediaVersion | None:
    if not images:
        return None
    suitable = [image for image in images if (image.width or 0) >= 480]
    if suitable:
        return min(suitable, key=lambda image: image.resolution)
    return max(images, key=lambda image: image.resolution)


def _check_cdn(*, url: str) -> None:
    if any(character.isspace() for character in url) or "\\" in url:
        raise DownloadError("Instagram returned an invalid media URL.")
    try:
        parts = urlsplit(url=url)
        host = parts.hostname or ""
    except ValueError:
        raise DownloadError(
            "Instagram returned an invalid media URL."
        ) from None
    if (
        parts.scheme != "https"
        or parts.netloc.lower() != host
        or not host.endswith(_CDN_SUFFIXES)
        or not host.isascii()
    ):
        raise DownloadError("Media URL is outside the HTTPS Instagram CDN.")


async def _save_media(
    *,
    media_client: httpx.AsyncClient,
    version: MediaVersion,
    kind: MediaKind,
    staging: Path,
    stem: str,
) -> Path:
    url = version.url
    try:
        for _ in range(_MAX_REDIRECTS + 1):
            _check_cdn(url=url)
            async with media_client.stream(method="GET", url=url) as response:
                if response.status_code in _REDIRECTS:
                    location = response.headers.get("location")
                    if not location:
                        raise DownloadError(
                            "A CDN redirect has no destination."
                        )
                    try:
                        url = urljoin(base=url, url=location)
                    except ValueError:
                        raise DownloadError(
                            "The CDN sent an invalid redirect destination."
                        ) from None
                    continue
                if response.status_code != 200:
                    raise DownloadError(
                        f"Media download returned HTTP {response.status_code}."
                    )
                content_type = response.headers.get("content-type", "")
                mime = content_type.split(";", maxsplit=1)[0].strip().lower()
                extension = _EXTENSIONS[kind].get(mime)
                if extension is None:
                    raise DownloadError(
                        f"The CDN did not return a supported {kind} format."
                    )
                path = staging / f"{stem}{extension}"
                with path.open(mode="xb") as handle:
                    async for chunk in response.aiter_bytes(
                        chunk_size=_CHUNK_SIZE
                    ):
                        handle.write(chunk)
                    if not handle.tell():
                        raise DownloadError("The CDN returned an empty file.")
                return path
    except (httpx.HTTPError, httpx.InvalidURL):
        raise DownloadError(
            "Could not read media from the Instagram CDN."
        ) from None
    raise DownloadError("Too many Instagram CDN redirects.")


def _publish(*, staged: list[Path], output: Path) -> list[Path]:
    files: list[Path] = []
    try:
        for source in staged:
            target = output / source.name
            # Linking publishes each complete file without replacing a name.
            target.hardlink_to(target=source)
            files.append(target)
    except OSError:
        for path in files:
            path.unlink(missing_ok=True)
        raise
    return files


async def _download(
    *,
    client: AsyncClient,
    media_client: httpx.AsyncClient,
    target: DownloadTarget,
    output: Path,
    caption: bool,
    metadata: bool,
    thumbnail: bool,
) -> DownloadedPost:
    data: object = await client.post(post_id=target.shortcode)
    try:
        post = DownloadablePost.model_validate(obj=data)
    except ValidationError:
        raise DownloadError(
            "Instagram returned unreadable media details."
        ) from None
    if post.code is not None and post.code != target.shortcode:
        raise DownloadError("Instagram returned a different post for this URL.")
    assets = _assets(post=post)
    index_width = max(2, len(str(len(assets))))
    with TemporaryDirectory(dir=output, prefix=".instagram-scraper-") as folder:
        staging = Path(folder)
        staged: list[Path] = []
        saved: list[_SavedAsset] = []
        for index, asset in enumerate(assets, start=1):
            stem = target.shortcode
            if post.media_type == 8:
                stem = f"{stem}-{index:0{index_width}d}"
            path = await _save_media(
                media_client=media_client,
                version=asset.media,
                kind=asset.kind,
                staging=staging,
                stem=stem,
            )
            staged.append(path)
            preview = None
            if thumbnail and asset.preview is not None:
                preview = await _save_media(
                    media_client=media_client,
                    version=asset.preview,
                    kind="photo",
                    staging=staging,
                    stem=f"{stem}.thumbnail",
                )
                staged.append(preview)
            saved.append(
                _SavedAsset(
                    index=index,
                    kind=asset.kind,
                    file=path.name,
                    width=asset.media.width,
                    height=asset.media.height,
                    thumbnail=preview.name if preview else None,
                )
            )
        if caption:
            path = staging / f"{target.shortcode}.txt"
            path.write_text(data=post.caption.text, encoding="utf-8")
            staged.append(path)
        if metadata:
            path = staging / f"{target.shortcode}.json"
            details = _Metadata(
                shortcode=target.shortcode,
                url=target.url,
                media_id=post.pk,
                username=post.user.username,
                taken_at=post.taken_at,
                like_count=post.like_count,
                comment_count=post.comment_count,
                play_count=post.play_count,
                assets=saved,
            )
            path.write_text(
                data=details.model_dump_json(indent=2) + "\n", encoding="utf-8"
            )
            staged.append(path)
        files = _publish(staged=staged, output=output)
    return DownloadedPost(shortcode=target.shortcode, files=files)


def _failure_message(*, exc: Exception) -> str:
    if isinstance(exc, FileExistsError):
        file = Path(exc.filename2 or exc.filename or "")
        return f"Output file already exists: {file.name}"
    if isinstance(exc, OSError):
        return f"Could not write files: {exc.strerror or str(exc)}"
    if isinstance(exc, PrivateAccountError):
        return "This post belongs to a private account."
    if isinstance(exc, NotFoundError):
        return "This post was not found on Instagram."
    if isinstance(exc, RateLimitError):
        return "The herascrape API rate limit was reached."
    if isinstance(exc, HerascrapeAPIError):
        return f"The herascrape API returned HTTP {exc.status_code}."
    if isinstance(exc, HerascrapeError):
        return "Could not reach the herascrape API."
    return str(exc)


async def download_posts(
    client: AsyncClient,
    *,
    urls: Sequence[str],
    output: Path = Path("."),
    caption: bool = False,
    metadata: bool = False,
    thumbnail: bool = False,
    on_budget: Callable[[int], None] | None = None,
    on_progress: OnProgress | None = None,
    media_transport: httpx.AsyncBaseTransport | None = None,
) -> DownloadResult:
    """Download each distinct post once and report individual failures.

    Blank input lines are ignored. Authentication and balance errors stop the
    run and propagate to the caller.
    """
    result = DownloadResult(downloaded=[], failures=[])
    targets: dict[str, tuple[int, DownloadTarget]] = {}
    for line, url in enumerate(urls, start=1):
        if not url.strip():
            continue
        try:
            target = parse_download_url(value=url)
        except ValueError as exc:
            result.failures.append(DownloadFailure(line=line, message=str(exc)))
        else:
            targets.setdefault(target.shortcode, (line, target))
    if not targets:
        if not result.failures:
            raise ValueError("No Instagram URLs were provided.")
        return result
    if on_budget is not None:
        on_budget(len(targets))
    output.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(
        transport=media_transport,
        follow_redirects=False,
        trust_env=False,
        timeout=30.0,
    ) as media_client:
        for done, (line, target) in enumerate(targets.values(), start=1):
            try:
                post = await _download(
                    client=client,
                    media_client=media_client,
                    target=target,
                    output=output,
                    caption=caption,
                    metadata=metadata,
                    thumbnail=thumbnail,
                )
            except (DownloadError, HerascrapeError, OSError) as exc:
                if isinstance(exc, AuthenticationError) or (
                    isinstance(exc, HerascrapeAPIError)
                    and exc.error_code == "insufficient_balance"
                ):
                    raise
                result.failures.append(
                    DownloadFailure(
                        line=line,
                        shortcode=target.shortcode,
                        message=_failure_message(exc=exc),
                    )
                )
            else:
                result.downloaded.append(post)
            if on_progress is not None:
                on_progress(done)
    result.failures.sort(key=lambda failure: failure.line)
    return result
