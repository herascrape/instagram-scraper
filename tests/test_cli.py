import json
from functools import partial
from pathlib import Path

import httpx
import pytest
from herascrape import AsyncClient
from typer.testing import CliRunner

from instagram_scrapers import __version__, cli
from instagram_scrapers.cli import app
from instagram_scrapers.client import CountingTransport, open_client
from tests.factories import (
    comment,
    comments_page,
    compact_user,
    full_profile,
    grid_page,
    likers_page,
    list_page,
    post_body,
    post_detail,
)
from tests.fakeapi import FakeAPI

runner = CliRunner()


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> FakeAPI:
    """Route every CLI command to a FakeAPI with a dummy key."""
    fake = FakeAPI()

    def fake_open_client(
        *,
        api_key: str | None = None,
        inner: httpx.AsyncBaseTransport | None = None,
    ) -> tuple[AsyncClient, CountingTransport]:
        return open_client(api_key=api_key, inner=fake.transport())

    monkeypatch.setattr(cli, "open_client", fake_open_client)
    monkeypatch.setenv("HERASCRAPE_API_KEY", "hs_test")
    return fake


def test_version_flag() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == f"instagram-scraper {__version__}"


def test_missing_key_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HERASCRAPE_API_KEY", raising=False)
    result = runner.invoke(app, ["fake-followers", "bakery"])
    assert result.exit_code == 2
    assert "HERASCRAPE_API_KEY" in result.stderr
    assert "herascrape.com" in result.stderr


def test_bad_username_is_a_usage_error(api: FakeAPI) -> None:
    result = runner.invoke(app, ["fake-followers", "not a name"])
    assert result.exit_code == 2
    assert api.requests == []


def test_unknown_output_suffix_fails_before_any_call(api: FakeAPI) -> None:
    result = runner.invoke(app, ["fake-followers", "bakery", "-o", "x.xlsx"])
    assert result.exit_code == 2
    assert ".csv, .json, .md" in result.stderr
    assert api.requests == []


def test_cli_private_account_message(api: FakeAPI) -> None:
    api.route(
        "/users/username/bakery",
        full_profile("9", "bakery", is_private=True),
    )
    result = runner.invoke(app, ["fake-followers", "bakery"])
    assert result.exit_code == 1
    assert "never logs in" in result.stderr
    assert "Traceback" not in result.output
    assert api.paths("/users/9") == []


def test_profile_not_found_message(api: FakeAPI) -> None:
    api.error(
        "/users/username/nobody",
        status=404,
        error_code="profile_not_found",
    )
    result = runner.invoke(app, ["fake-followers", "@nobody"])
    assert result.exit_code == 1
    assert "@nobody" in result.stderr


def test_insufficient_balance_message(api: FakeAPI) -> None:
    api.error(
        "/users/username/bakery",
        status=402,
        error_code="insufficient_balance",
    )
    result = runner.invoke(app, ["fake-followers", "bakery"])
    assert result.exit_code == 1
    assert "herascrape.com/payments" in result.stderr


def test_fake_followers_json_flag(api: FakeAPI) -> None:
    api.route("/users/username/bakery", full_profile("9", "bakery"))
    api.route(
        "/users/9/followers",
        list_page([compact_user("1", "fan")], next_cursor=None),
    )
    api.route("/users/1", full_profile("1", "fan"))
    result = runner.invoke(app, ["fake-followers", "bakery", "--json"])
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert body["counts"] == {"real": 1, "ghost": 0, "fake": 0}
    assert body["usage"]["calls"] == 3
    assert "3 API calls" in result.stderr


def _giveaway_api(
    api: FakeAPI, *, comment_count: int = 3, like_count: int | None = None
) -> None:
    owner = compact_user("9", "bakery")
    api.route(
        "/posts/DQSPu0hE_pP",
        post_body(
            "77",
            code="DQSPu0hE_pP",
            owner=owner,
            comment_count=comment_count,
            like_count=like_count,
        ),
    )
    fans = [
        comment(str(n), user=compact_user(str(n), f"fan{n}"), text="@a me")
        for n in range(1, 4)
    ]
    api.route("/posts/77/comments", comments_page(fans, next_min_id=None))


def test_giveaway_json(api: FakeAPI) -> None:
    _giveaway_api(api)
    args = [
        "giveaway",
        "https://www.instagram.com/p/DQSPu0hE_pP/?igsh=x",
        "--seed",
        "s",
        "--min-mentions",
        "1",
        "--until",
        "2030-01-01T00:00Z",
        "--json",
    ]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert body["seed"] == "s"
    assert len(body["winners"]) == 1
    assert body["rules"]["until"] == "2030-01-01T00:00:00Z"


def test_giveaway_must_like(api: FakeAPI) -> None:
    _giveaway_api(api, like_count=1)
    api.route("/posts/77/likers/all", likers_page([compact_user("2", "fan2")]))
    args = ["giveaway", "DQSPu0hE_pP", "--must-like", "--json"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert body["rules"]["must_like"] is True
    assert body["winners"][0]["ticket"]["user"]["username"] == "fan2"


def test_giveaway_must_like_on_a_cut_list_explains(api: FakeAPI) -> None:
    _giveaway_api(api, like_count=90_000)
    api.route("/posts/77/likers/all", likers_page([compact_user("2", "fan2")]))
    result = runner.invoke(app, ["giveaway", "DQSPu0hE_pP", "--must-like"])
    assert result.exit_code == 1
    assert "1 of the post's 90,000 likers" in result.stderr
    assert "without --must-like" in result.stderr


def test_giveaway_bad_until(api: FakeAPI) -> None:
    result = runner.invoke(app, ["giveaway", "ABCDEF", "--until", "soon"])
    assert result.exit_code == 2
    assert api.requests == []


def test_budget_guard_non_interactive(api: FakeAPI) -> None:
    _giveaway_api(api, comment_count=60_000)
    result = runner.invoke(app, ["giveaway", "DQSPu0hE_pP"])
    assert result.exit_code == 2
    assert "4,001 API calls" in result.stderr
    assert "--yes" in result.stderr
    assert api.paths("/posts/77/comments") == []


def test_audit_markdown_output(api: FakeAPI, tmp_path: Path) -> None:
    api.route("/users/username/bakery", full_profile("9", "bakery"))
    api.route("/users/9/posts", grid_page([post_detail("1")], cursor=None))
    api.route(
        "/users/9/followers",
        list_page([compact_user("1", "fan")], next_cursor=None),
    )
    report = tmp_path / "audit.md"
    args = ["audit", "bakery", "--tz", "Europe/Kyiv", "-o", str(report)]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert report.read_text().startswith("# Instagram audit: @bakery")
    assert "Instagram audit" in result.stdout


def test_audit_bad_tz(api: FakeAPI) -> None:
    result = runner.invoke(app, ["audit", "bakery", "--tz", "Mars/Base"])
    assert result.exit_code == 2
    assert api.requests == []


def test_followers_budget_guard_non_interactive(api: FakeAPI) -> None:
    api.route(
        "/users/username/bakery", full_profile("9", "bakery", followers=100_000)
    )
    result = runner.invoke(app, ["followers", "bakery"])
    assert result.exit_code == 2
    assert "32,000 API calls" in result.stderr
    assert api.paths("/users/9/followers") == []


def test_followers_baseline_then_diff(api: FakeAPI, tmp_path: Path) -> None:
    db = str(tmp_path / "f.sqlite3")
    api.route(
        "/users/username/bakery", full_profile("9", "bakery", followers=1)
    )
    api.route(
        "/users/9/followers",
        list_page([compact_user("1", "fan")], next_cursor=None),
    )
    first = runner.invoke(app, ["followers", "bakery", "--db", db])
    assert first.exit_code == 0, first.output
    assert "Baseline saved" in first.stdout
    api.route(
        "/users/9/followers",
        list_page([compact_user("2", "newfan")], next_cursor=None),
    )
    second = runner.invoke(app, ["followers", "bakery", "--db", db, "--json"])
    assert second.exit_code == 0, second.output
    changes = json.loads(second.stdout)["changes"]
    assert [(c["change"], c["account"]["username"]) for c in changes] == [
        ("followed", "newfan"),
        ("unfollowed", "fan"),
    ]


def test_followers_help_states_the_real_cost() -> None:
    result = runner.invoke(app, ["followers", "--help"])
    assert "up to 3,200 calls" in " ".join(result.stdout.split())


def test_giveaway_unknown_must_follow_names_the_handle(api: FakeAPI) -> None:
    _giveaway_api(api)
    api.error(
        "/users/username/sponsor", status=404, error_code="profile_not_found"
    )
    args = ["giveaway", "DQSPu0hE_pP", "--must-follow", "sponsor"]
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert "@sponsor" in result.stderr
    assert "--must-follow" in result.stderr


def test_output_folder_must_exist_before_any_call(api: FakeAPI) -> None:
    result = runner.invoke(
        app, ["audit", "bakery", "-o", "/no-such-folder-x/a.md"]
    )
    assert result.exit_code == 2
    assert "no-such-folder-x" in result.stderr
    assert api.requests == []


def test_db_that_is_a_folder_is_a_message(api: FakeAPI, tmp_path: Path) -> None:
    api.route(
        "/users/username/bakery", full_profile("9", "bakery", followers=1)
    )
    result = runner.invoke(app, ["followers", "bakery", "--db", str(tmp_path)])
    assert result.exit_code == 1
    assert "snapshot database" in result.stderr
    assert "Traceback" not in result.output
    assert "API calls" in result.stderr


def test_report_is_printed_even_if_writing_fails(
    api: FakeAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.route("/users/username/bakery", full_profile("9", "bakery"))
    api.route("/users/9/posts", grid_page([post_detail("1")], cursor=None))
    api.route(
        "/users/9/followers",
        list_page([compact_user("1", "fan")], next_cursor=None),
    )

    def broken(*args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied", str(tmp_path / "a.md"))

    monkeypatch.setattr(cli, "write_outputs", broken)
    result = runner.invoke(
        app, ["audit", "bakery", "-o", str(tmp_path / "a.md")]
    )
    assert result.exit_code == 1
    assert "Instagram audit" in result.stdout
    assert "Permission denied" in result.stderr


def test_download_batch_saves_media_and_reports_failed_line(
    api: FakeAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.route(
        "/posts/TestPhoto",
        {
            "media_type": 1,
            "image_versions2": {
                "candidates": [
                    {
                        "url": "https://media.cdninstagram.com/photo.jpg",
                        "width": 1080,
                        "height": 1080,
                    }
                ]
            },
        },
    )

    def media(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "media.cdninstagram.com"
        return httpx.Response(
            status_code=200,
            headers={"Content-Type": "image/jpeg"},
            content=b"photo",
        )

    monkeypatch.setattr(
        cli,
        "download_posts",
        partial(
            cli.download_posts,
            media_transport=httpx.MockTransport(handler=media),
        ),
    )
    file = tmp_path / "urls.txt"
    file.write_text(
        data="bad\n\nhttps://instagram.com/p/TestPhoto/?igsh=a\n",
        encoding="utf-8",
    )
    output = tmp_path / "output"
    result = runner.invoke(
        app, ["download", "--file", str(file), "--output", str(output)]
    )
    assert result.exit_code == 1, result.output
    assert f"{file}:1" in result.stderr
    assert "1 API calls" in result.stderr
    assert str(output) in result.stdout
    assert (output / "TestPhoto.jpg").read_bytes() == b"photo"
    assert len(api.requests) == 1


def test_download_rejects_both_input_sources_before_calls(
    api: FakeAPI,
    tmp_path: Path,
) -> None:
    file = tmp_path / "urls.txt"
    file.touch()
    result = runner.invoke(
        app,
        ["download", "https://instagram.com/p/TestPhoto/", "--file", str(file)],
    )
    assert result.exit_code == 2
    assert "either an Instagram URL or --file" in result.stderr
    assert api.requests == []
