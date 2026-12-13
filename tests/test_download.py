import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from instagram_scrapers import download_posts, open_client
from instagram_scrapers.instagram import JSON, parse_download_url
from tests.factories import compact_user, post_body
from tests.fakeapi import FakeAPI

_CDN = "https://media.cdninstagram.com"
_POST = "https://www.instagram.com/p/TestPhoto/"
_REEL = "https://www.instagram.com/reel/TestReel/"


def _version(
    *, path: str, width: int, height: int, bitrate: float | None = None
) -> JSON:
    return {
        "url": f"{_CDN}/{path}",
        "width": width,
        "height": height,
        "bitrate": bitrate,
    }


def _photo(*, versions: list[JSON]) -> JSON:
    return {"media_type": 1, "image_versions2": {"candidates": versions}}


def _post(*, code: str, media: JSON) -> JSON:
    return {
        **post_body(
            "77", code=code, owner=compact_user(pk="9"), caption="Café ☕"
        ),
        **media,
    }


@pytest.mark.parametrize(
    "url",
    [
        "https://instagram.com.example/p/TestPhoto/",
        "https://instagram.com@other.example/p/TestPhoto/",
        "https://evil.example/instagram.com/p/TestPhoto/",
        "https://instagram.com/accounts/p/TestPhoto/",
        "https://instagram.com/stories/TestPhoto/",
        "https://instagram.com/reel/TestPhoto/extra",
    ],
)
def test_rejects_non_permalink_urls(url: str) -> None:
    with pytest.raises(ValueError, match="Instagram post"):
        parse_download_url(value=url)


async def test_carousel_downloads_best_renditions_in_order(
    tmp_path: Path,
) -> None:
    api = FakeAPI()
    api.route(
        "/posts/TestPhoto",
        _post(
            code="TestPhoto",
            media={
                "media_type": 8,
                "carousel_media_count": 2,
                "carousel_media": [
                    _photo(
                        versions=[
                            _version(path="a-small", width=480, height=480),
                            _version(path="a-large", width=1080, height=1080),
                        ]
                    ),
                    {
                        "media_type": 2,
                        "video_versions": [
                            _version(path="b-small", width=720, height=720),
                            _version(
                                path="b-low-rate",
                                width=1080,
                                height=1080,
                                bitrate=900.5,
                            ),
                            _version(
                                path="b-high-rate",
                                width=1080,
                                height=1080,
                                bitrate=1200.5,
                            ),
                        ],
                        "image_versions2": {
                            "candidates": [
                                _version(path="b-cover", width=640, height=640)
                            ]
                        },
                    },
                ],
            },
        ),
    )
    media_paths: list[str] = []

    def media(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers
        assert "x-api-key" not in request.headers
        media_paths.append(request.url.path)
        mime = (
            "video/mp4" if request.url.path == "/b-high-rate" else "image/webp"
        )
        return httpx.Response(
            status_code=200,
            headers={"Content-Type": mime},
            content=request.url.path.encode(),
        )

    client, usage = open_client(api_key="hs_test", inner=api.transport())
    async with client:
        result = await download_posts(
            client=client,
            urls=[f"{_POST}?img_index=2&igsh=tracking", _POST],
            output=tmp_path,
            caption=True,
            metadata=True,
            thumbnail=True,
            media_transport=httpx.MockTransport(handler=media),
        )

    assert usage.usage().calls == 1
    assert result.failures == []
    assert media_paths == ["/a-large", "/a-small", "/b-high-rate", "/b-cover"]
    assert [file.name for file in result.downloaded[0].files] == [
        "TestPhoto-01.webp",
        "TestPhoto-01.thumbnail.webp",
        "TestPhoto-02.mp4",
        "TestPhoto-02.thumbnail.webp",
        "TestPhoto.txt",
        "TestPhoto.json",
    ]
    assert (tmp_path / "TestPhoto-01.webp").read_bytes() == b"/a-large"
    assert (tmp_path / "TestPhoto-02.mp4").read_bytes() == b"/b-high-rate"
    assert (tmp_path / "TestPhoto.txt").read_text(encoding="utf-8") == "Café ☕"
    metadata = json.loads(
        (tmp_path / "TestPhoto.json").read_text(encoding="utf-8")
    )
    assert metadata["url"] == _POST
    assert metadata["username"] == "user_9"
    assert [
        (asset["index"], asset["file"], asset["thumbnail"])
        for asset in metadata["assets"]
    ] == [
        (1, "TestPhoto-01.webp", "TestPhoto-01.thumbnail.webp"),
        (2, "TestPhoto-02.mp4", "TestPhoto-02.thumbnail.webp"),
    ]


async def test_batches_continue_after_stream_and_input_failures(
    tmp_path: Path,
) -> None:
    api = FakeAPI()
    api.route(
        "/posts/TestPhoto",
        _post(
            code="TestPhoto",
            media=_photo(
                versions=[_version(path="cut", width=1080, height=1080)]
            ),
        ),
    )
    api.route(
        "/posts/TestReel",
        _post(
            code="TestReel",
            media={
                "media_type": 2,
                "video_versions": [
                    _version(path="reel", width=720, height=1280)
                ],
            },
        ),
    )

    class CutStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"x" * (128 * 1024)
            raise httpx.ReadError("connection closed mid-download")

    def media(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cut":
            return httpx.Response(
                status_code=200,
                headers={"Content-Type": "image/jpeg"},
                stream=CutStream(),
            )
        return httpx.Response(
            status_code=200,
            headers={"Content-Type": "video/mp4"},
            content=b"video",
        )

    client, usage = open_client(api_key="hs_test", inner=api.transport())
    confirmed: list[int] = []
    async with client:
        result = await download_posts(
            client=client,
            urls=[_POST, "", "not a link", _REEL],
            output=tmp_path,
            media_transport=httpx.MockTransport(handler=media),
            on_budget=confirmed.append,
        )
    assert confirmed == [2]
    assert usage.usage().calls == 2
    assert [(f.line, f.shortcode) for f in result.failures] == [
        (1, "TestPhoto"),
        (3, None),
    ]
    assert list(tmp_path.iterdir()) == [tmp_path / "TestReel.mp4"]


@pytest.mark.parametrize(
    "destination",
    [
        "http://other.fbcdn.net/asset",
        "https://cdninstagram.com.example/asset",
        "https://cdninstagram.com@other.example/asset",
        "https://127.0.0.1/asset",
    ],
)
async def test_cdn_redirect_stays_on_https_instagram_hosts(
    tmp_path: Path, destination: str
) -> None:
    api = FakeAPI()
    api.route(
        "/posts/TestPhoto",
        _post(
            code="TestPhoto",
            media=_photo(
                versions=[_version(path="redirect", width=1080, height=1080)]
            ),
        ),
    )
    requests: list[str] = []

    def media(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(
            status_code=302, headers={"Location": destination}
        )

    client, _ = open_client(api_key="hs_test", inner=api.transport())
    async with client:
        result = await download_posts(
            client=client,
            urls=[_POST],
            output=tmp_path,
            media_transport=httpx.MockTransport(handler=media),
        )

    assert requests == [f"{_CDN}/redirect"]
    assert "outside the HTTPS Instagram CDN" in result.failures[0].message
    assert list(tmp_path.iterdir()) == []


async def test_existing_sidecar_prevents_replacing_any_files(
    tmp_path: Path,
) -> None:
    api = FakeAPI()
    api.route(
        "/posts/TestPhoto",
        _post(
            code="TestPhoto",
            media=_photo(
                versions=[_version(path="photo", width=1080, height=1080)]
            ),
        ),
    )
    existing = tmp_path / "TestPhoto.txt"
    existing.write_text(data="keep me", encoding="utf-8")

    def media(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=200,
            headers={"Content-Type": "image/jpeg"},
            content=b"photo",
        )

    client, _ = open_client(api_key="hs_test", inner=api.transport())
    async with client:
        result = await download_posts(
            client=client,
            urls=[_POST],
            output=tmp_path,
            caption=True,
            media_transport=httpx.MockTransport(handler=media),
        )

    assert (
        result.failures[0].message
        == "Output file already exists: TestPhoto.txt"
    )
    assert list(tmp_path.iterdir()) == [existing]
    assert existing.read_text(encoding="utf-8") == "keep me"


async def test_wrong_post_response_is_rejected(tmp_path: Path) -> None:
    api = FakeAPI()
    api.route(
        "/posts/123456",
        _post(
            code="WrongPost",
            media=_photo(
                versions=[_version(path="photo", width=1080, height=1080)]
            ),
        ),
    )

    def media(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Unexpected CDN request to {request.url.host}")

    client, _ = open_client(api_key="hs_test", inner=api.transport())
    async with client:
        result = await download_posts(
            client=client,
            urls=["https://instagram.com/p/123456/"],
            output=tmp_path,
            media_transport=httpx.MockTransport(handler=media),
        )
    assert "different post" in result.failures[0].message
    assert list(tmp_path.iterdir()) == []
