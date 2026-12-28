"""Tests of the plugin, loaded by a real server."""

import asyncio
import contextlib
import json
import sys
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass, replace
from importlib.util import find_spec
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import MediaType, PlaybackState, ProviderTier
from music_assistant_models.media_items import SearchResults, Track

from music_assistant.mass import MusicAssistant
from tests import DOMAIN

ARTICLE = """Bass test tracks
"Deep River" - The Examples
The bass falls at 2:45 and should stay clean.
"Glass" - Sample Band
Cymbals should shimmer.
"Lost Song" - Nobody
A song no service has."""
ANSWER = json.dumps(
    {
        "tracks": [
            {"title": "Deep River", "artist": "The Examples", "tests": "Sub-bass", "listen_for": "Wait for 2:45."},
            {"title": "Glass", "artist": "Sample Band", "tests": "Treble", "listen_for": "Hear the shimmer."},
            {"title": "Lost Song", "artist": "Nobody", "tests": "", "listen_for": ""},
        ]
    }
)  # fmt: skip


@dataclass
class Plugin:
    """The loaded plugin, its page and the fakes behind it."""

    mass: MusicAssistant
    provider: Any
    ai_query: AsyncMock
    page: str
    session: aiohttp.ClientSession

    async def ask(self, path: str, body: Any = None) -> tuple[int, Any]:
        """Send a request of the page and return the status and the answer."""
        method = "GET" if body is None else "POST"
        async with self.session.request(method, f"{self.page}{path}", json=body) as response:
            return response.status, await response.json()

    async def build(self, **values: str) -> dict[str, Any]:
        """Make a playlist and return the finished job."""
        status, answer = await self.ask("api/build", values)
        assert status == 200, answer
        async with asyncio.timeout(30):
            while True:
                job: dict[str, Any] = (await self.ask("api/state"))[1]["job"]
                if job["stage"] in {"done", "failed", "cancelled"}:
                    return job
                await asyncio.sleep(0.05)


@contextlib.asynccontextmanager
async def _ai_service(ai_query: AsyncMock) -> AsyncGenerator[str]:
    """Run a service with the API of OpenAI that answers what the mock returns for the prompt."""

    async def models(_request: web.Request) -> web.Response:
        return web.json_response({"data": [{"id": "fake-model"}]})

    async def chat(request: web.Request) -> web.Response:
        prompt = (await request.json())["messages"][-1]["content"]
        reply = {"role": "assistant", "content": await ai_query(prompt)}
        return web.json_response({"choices": [{"message": reply, "finish_reason": "stop"}]})

    app = web.Application()
    app.add_routes([web.get("/v1/models", models), web.post("/v1/chat/completions", chat)])
    async with TestServer(app) as server:
        yield str(server.make_url("/v1"))


async def _add_engine(mass: MusicAssistant, url: str) -> None:
    """Add the AI service to the server, the way a user does."""
    step = await mass.config.setup_provider("openai_compatible")
    forms: tuple[dict[str, Any], ...] = (
        {"service": "custom"},
        {"base_url": url},
        {"models": ["fake-model"], "image_models": []},
    )
    for values in forms:
        assert step.flow_id is not None
        step = await mass.config.submit_setup_flow(step.flow_id, values)
    assert step.result is not None, step


@pytest.fixture
async def user(mass: MusicAssistant) -> User:
    """Give the server an administrator."""
    return await mass.webserver.auth.create_user("admin", role=UserRole.ADMIN)


@pytest.fixture
async def plugin(mass: MusicAssistant, user: User) -> AsyncGenerator[Plugin]:
    """Load the plugin with an AI engine and a music source that both answer from memory."""
    music = await mass.config.setup_provider("test")
    step = await mass.config.setup_provider(DOMAIN)
    assert music.result is not None
    assert step.result is not None
    source: Any = mass.get_provider(music.result["instance_id"])
    provider: Any = mass.get_provider(step.result["instance_id"])

    async def search(query: str, *_: Any) -> SearchResults:
        """Find the songs under the name the article gives them."""
        results = SearchResults()
        for number, name in enumerate(("The Examples - Deep River", "Sample Band - Glass")):
            if query == name:
                track: Track = await source.get_track(f"0_0_{number}")
                artist, title = name.split(" - ")
                found = replace(track, name=title)
                found.artists[0].name = artist
                results.tracks = [found]
        return results

    # the engine is the server's own plugin for AI services, with a service made up here
    ai_query = AsyncMock(return_value=ANSWER)
    address = mass.webserver.provider_pages.create_address(
        user.user_id, provider, provider.manifest.page.scope
    )
    async with aiohttp.ClientSession() as session, _ai_service(ai_query) as service_url:
        await _add_engine(mass, service_url)
        with (
            patch.object(mass.music, "search", search),
            patch(f"music_assistant.providers.{DOMAIN}.engine.RETRY_WAIT", 0),
        ):
            page = f"http://127.0.0.1:{mass.webserver.publish_port}/{address}"
            yield Plugin(mass, provider, ai_query, page, session)


async def test_provider_loads(mass: MusicAssistant) -> None:
    """The server loads the plugin from this repository as a community provider."""
    assert mass.get_provider_manifest(DOMAIN).tier == ProviderTier.COMMUNITY


async def test_article_becomes_playlist(plugin: Plugin) -> None:
    """An article gives a playlist in its order, with a note per song, that survives a restart."""
    job = await plugin.build(text=ARTICLE, title="Bass test tracks")
    assert job["stage"] == "done", job
    _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
    assert guide["title"] == "Bass test tracks"
    assert guide["warnings"] == []
    songs = [(track["title"], track["listen_for"]) for track in guide["tracks"]]
    assert songs[:2] == [("Deep River", "Wait for 2:45."), ("Glass", "Hear the shimmer.")]
    assert [bool(track["uri"]) for track in guide["tracks"]] == [True, True, False]

    playlist_id = guide["playlist_uri"].removeprefix("library://playlist/")
    tracks = await plugin.mass.music.playlists.tracks(playlist_id, "library")
    assert [track.item_id for track in tracks] == ["0_0_0", "0_0_1"]

    store = plugin.provider._store  # noqa: SLF001
    before = dict(store.guides)
    store.load()
    assert store.guides == before


async def test_menu_action(plugin: Plugin) -> None:
    """The menu of a track tells its note, and says so when it has none."""
    job = await plugin.build(text=ARTICLE, title="Bass test tracks")
    _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
    uri = guide["tracks"][0]["uri"]
    result = await plugin.provider.handle_menu_action("listening_notes", uri, None)
    assert result.message == "Wait for 2:45."
    other = uri.replace("0_0_0", "3_3_3")
    result = await plugin.provider.handle_menu_action("listening_notes", other, None)
    assert result.translation_key == "no_notes"


async def test_delete_removes_the_playlist(plugin: Plugin) -> None:
    """Deleting the notes deletes their playlist too, also when that is already gone."""
    for playlist_gone in (False, True):
        job = await plugin.build(text=ARTICLE, title="Bass test tracks")
        _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
        if playlist_gone:
            playlist_id = guide["playlist_uri"].removeprefix("library://playlist/")
            await plugin.mass.music.remove_item_from_library(MediaType.PLAYLIST, playlist_id)
            _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
            assert guide["playlist_uri"] == ""
        assert (await plugin.ask("api/delete", {"id": job["guide_id"]}))[0] == 200
        assert (await plugin.ask("api/state"))[1]["guides"] == []
        names = [item.name for item in await plugin.mass.music.playlists.library_items()]
        assert "Bass test tracks" not in names


async def test_delete_spares_other_playlists(plugin: Plugin) -> None:
    """After the library was rebuilt, the number of the playlist may belong to another one."""
    playlists = plugin.mass.music.playlists
    job = await plugin.build(text=ARTICLE, title="Bass test tracks")
    _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
    number = guide["playlist_uri"].removeprefix("library://playlist/")
    await plugin.mass.music.remove_item_from_library(MediaType.PLAYLIST, number)
    other = await playlists.create_playlist("Dinner")
    await plugin.mass.music.database.execute(
        "UPDATE playlists SET item_id = :number WHERE item_id = :other",
        {"number": int(number), "other": int(other.item_id)},
    )
    assert (await playlists.get_library_item(number)).name == "Dinner"
    assert (await plugin.ask("api/delete", {"id": job["guide_id"]}))[0] == 200
    assert (await playlists.get_library_item(number)).name == "Dinner"


async def test_engine_gets_a_second_attempt(plugin: Plugin) -> None:
    """One bad answer is asked again; an engine that keeps failing fails the job."""
    plugin.ai_query.side_effect = ["Sorry, no.", ANSWER]
    assert (await plugin.build(text=ARTICLE, title="Bass test tracks"))["stage"] == "done"
    plugin.ai_query.side_effect = ["Sorry, no.", "Sorry, no."]
    job = await plugin.build(text=ARTICLE, title="Bass test tracks")
    assert (job["stage"], job["blocked"]) == ("failed", False)
    assert job["error"]


def _asks_to_wait(seconds: str) -> web.HTTPTooManyRequests:
    return web.HTTPTooManyRequests(headers={"Retry-After": seconds})


# enough text for four parts
LONG_ARTICLE = "\n".join([ARTICLE, *(f"Paragraph {i}. {'Words. ' * 60}" for i in range(55))])


async def test_long_wait_stops_the_article(plugin: Plugin) -> None:
    """An engine that asks for a long wait is asked nothing more, not even for a new article."""
    plugin.ai_query.side_effect = [ANSWER, _asks_to_wait("600")]
    job = await plugin.build(text=LONG_ARTICLE, title="Long")
    assert job["stage"] == "done", job
    assert job["total"] == 0
    assert plugin.ai_query.await_count == 2
    _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
    assert len(guide["tracks"]) == 3
    assert "Try again in 10 minutes" in guide["warnings"][0]
    assert "Only the first 1 of the 4 parts" in guide["warnings"][0]

    status, answer = await plugin.ask("api/build", {"text": ARTICLE, "title": "Next"})
    assert status == 400
    assert "Try again in 10 minutes" in answer["error"]
    assert plugin.ai_query.await_count == 2


async def test_failing_engine_stops_the_article(plugin: Plugin) -> None:
    """An engine that fails twice in a row is not asked for the other parts."""
    plugin.ai_query.side_effect = web.HTTPInternalServerError
    job = await plugin.build(text=LONG_ARTICLE, title="Long")
    assert job["stage"] == "failed"
    assert "Try again in 1 minute." in job["error"]
    assert plugin.ai_query.await_count == 2


async def test_short_wait_is_kept(plugin: Plugin) -> None:
    """A short wait is sat out before the engine is asked again."""
    asked: list[float] = []

    async def answer(_prompt: str) -> str:
        asked.append(time.monotonic())
        if len(asked) == 1:
            raise _asks_to_wait("1")
        return ANSWER

    plugin.ai_query.side_effect = answer
    with contextlib.ExitStack() as patches:
        patches.enter_context(patch(f"music_assistant.providers.{DOMAIN}.engine.MIN_HOLD", 0))
        # Music Assistant 2.12 and later keep a wait of their own, of a minute at least
        if find_spec("music_assistant.controllers.ai.helpers"):
            backoff = "music_assistant.controllers.ai.helpers.TEXT_ENGINE_BACKOFF"
            patches.enter_context(patch(backoff, 1))
        job = await plugin.build(text=ARTICLE, title="Short")
    assert job["stage"] == "done", job
    assert len(asked) == 2
    assert asked[1] - asked[0] >= 1


async def test_unreadable_part_is_skipped(plugin: Plugin) -> None:
    """A part the engine answers badly is left out, as the engine itself works."""
    plugin.ai_query.side_effect = ["No.", "No.", ANSWER, ANSWER, ANSWER]
    job = await plugin.build(text=LONG_ARTICLE, title="Long")
    assert job["stage"] == "done", job
    _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
    assert "could not read 1 of the 4 parts" in guide["warnings"][0]
    assert plugin.ai_query.await_count == 5


async def test_refused_page_offers_to_paste(plugin: Plugin) -> None:
    """When the site refuses the server, the page learns that pasting the text helps."""
    module = f"music_assistant.providers.{DOMAIN}"
    blocked = sys.modules[f"{module}.article"].ArticleBlockedError("HTTP 403")
    with patch(f"{module}.fetch_article", AsyncMock(side_effect=blocked)):
        job = await plugin.build(url="https://www.headphonesty.com/2025/06/songs/")
    assert (job["stage"], job["blocked"]) == ("failed", True)


async def test_bad_requests(plugin: Plugin) -> None:
    """The page gets an error it can show for what can not be done."""
    for path, body in (
        ("api/build", {}),
        ("api/build", {"text": ARTICLE}),
        ("api/build", {"url": "http://192.168.1.1/x"}),
        ("api/build", ["text"]),
        ("api/play", {"id": "nope", "index": 0}),
        ("api/delete", {"id": "../../settings"}),
    ):
        status, answer = await plugin.ask(path, body)
        assert status == 400, (path, body)
        assert answer["error"]


async def test_guest_can_not_change_anything(plugin: Plugin) -> None:
    """A user who may only read the library can not make or delete playlists."""
    guest = await plugin.mass.webserver.auth.create_user("guest", role=UserRole.GUEST)
    address = plugin.mass.webserver.provider_pages.create_address(
        guest.user_id, plugin.provider, plugin.provider.manifest.page.scope
    )
    plugin.page = f"{plugin.page.split('/provider_page/')[0]}/{address}"
    assert (await plugin.ask("api/build", {"text": ARTICLE}))[0] == 403
    assert (await plugin.ask("api/delete", {"id": "x"}))[0] == 403


async def test_play_and_follow(plugin: Plugin) -> None:
    """Playing from a song queues the found songs from there on."""
    job = await plugin.build(text=ARTICLE, title="Bass test tracks")
    queues = plugin.mass.player_queues
    with (
        patch.object(queues, "get", return_value=object()),
        patch.object(queues, "play_media", AsyncMock()) as play,
    ):
        body = {"id": job["guide_id"], "index": 1, "player_id": "speaker"}
        assert (await plugin.ask("api/play", body))[1] == {"playing": 1}
    assert play.await_args is not None
    assert play.await_args.args[0] == "speaker"
    assert play.await_args.args[1][0].endswith("track/0_0_1")

    now = (await plugin.ask("api/now?player_id=unknown"))[1]
    assert now["guide_id"] is None
    song = await plugin.mass.music.get_item_by_uri(play.await_args.args[1][0])
    queue = Mock(state=PlaybackState.PLAYING, current_item=Mock(media_item=song))
    with (
        patch.object(plugin.mass.players, "all_players", return_value=[Mock(player_id="speaker")]),
        patch.object(queues, "get_active_queue", return_value=queue),
    ):
        now = (await plugin.ask("api/now?player_id=speaker"))[1]
        # the page asks every few seconds, and the notes are only searched once
        with patch(f"music_assistant.providers.{DOMAIN}._find_note") as find_note:
            assert (await plugin.ask("api/now?player_id=speaker"))[1] == now
        find_note.assert_not_called()
    assert now == {"guide_id": job["guide_id"], "index": 1, "playing": True}
