"""Tests of the plugin, loaded by a real server."""

import asyncio
import contextlib
import json
import sys
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from music_assistant_models.auth import User, UserRole
from music_assistant_models.dsp import (
    DSPConfig,
    DSPConfigPreset,
    ParametricEQBand,
    ParametricEQFilter,
)
from music_assistant_models.enums import MediaType, ProviderFeature, ProviderTier

from music_assistant.mass import MusicAssistant
from music_assistant.models.audio_analysis import AudioAnalysisData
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
    service: Any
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
        return await self.wait()

    async def wait(self) -> dict[str, Any]:
        """Return the job once it is finished."""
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
        return web.json_response({"data": [{"id": "fake-model"}, {"id": "other-model"}]})

    async def chat(request: web.Request) -> web.Response:
        body = await request.json()
        answer = await ai_query(body["messages"][-1]["content"], body["model"])
        reply = {"role": "assistant", "content": answer}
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
        {"models": ["fake-model", "other-model"], "image_models": []},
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
    music = await mass.config.setup_provider("fake_service")
    step = await mass.config.setup_provider(DOMAIN)
    assert music.result is not None
    assert step.result is not None
    service: Any = mass.get_provider(music.result["instance_id"])
    provider: Any = mass.get_provider(step.result["instance_id"])

    # the engine is the server's own plugin for AI services, with a service made up here
    ai_query = AsyncMock(return_value=ANSWER)
    address = mass.webserver.provider_pages.create_address(
        user.user_id, provider, provider.manifest.page.scope
    )
    async with aiohttp.ClientSession() as session, _ai_service(ai_query) as service_url:
        await _add_engine(mass, service_url)
        with patch(f"music_assistant.providers.{DOMAIN}.engine.RETRY_WAIT", 0):
            page = f"http://127.0.0.1:{mass.webserver.publish_port}/{address}"
            yield Plugin(mass, provider, service, ai_query, page, session)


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
    assert [track["playable"] for track in guide["tracks"]] == [True, True, False]

    playlist_id = guide["playlist_uri"].removeprefix("library://playlist/")
    tracks = await plugin.mass.music.playlists.tracks(playlist_id, "library")
    assert [track.item_id for track in tracks] == ["1", "2"]

    store = plugin.provider._store  # noqa: SLF001
    before = dict(store.guides)
    store.load()
    assert store.guides == before


async def test_menu_action(plugin: Plugin) -> None:
    """The menu of a track tells its note, and says so when it has none."""
    await plugin.build(text=ARTICLE, title="Bass test tracks")
    source = plugin.service.instance_id
    uri = f"{source}://track/1"
    result = await plugin.provider.handle_menu_action("listening_notes", uri, None)
    assert result.message == "Wait for 2:45."
    uri = f"{source}://track/4"
    result = await plugin.provider.handle_menu_action("listening_notes", uri, None)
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


async def test_pick_the_ai(plugin: Plugin) -> None:
    """The user picks the AI per article, and two of them can read the same article."""
    _, state = await plugin.ask("api/state")
    engines = {engine["name"].rpartition(" | ")[2]: engine["id"] for engine in state["engines"]}
    assert set(engines) == {"fake-model", "other-model"}
    assert state["engine"] == engines["fake-model"]
    article = {"url": "https://www.headphonesty.com/songs/", "text": ARTICLE, "title": "Bass"}

    names = []
    for engine, model in (("", "fake-model"), (engines["other-model"], "other-model")):
        job = await plugin.build(**article, engine=engine)
        assert job["stage"] == "done", job
        assert plugin.ai_query.await_args is not None
        assert plugin.ai_query.await_args.args[1] == model
        _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
        assert guide["engine_name"].endswith(f" | {model}")
        names.append((await plugin.mass.music.get_item_by_uri(guide["playlist_uri"])).name)
    assert names == ["Bass", "Bass (other-model)"]

    for engine, message in (("", "by this AI"), ("gone", "no longer available")):
        status, answer = await plugin.ask("api/build", {**article, "engine": engine})
        assert status == 400
        assert message in answer["error"]


async def test_notes_of_the_first_version(plugin: Plugin) -> None:
    """Notes that version 0.1.0 wrote, without the name of the AI, are still read."""
    job = await plugin.build(text=ARTICLE, title="Bass")
    path = Path(plugin.mass.storage_path) / DOMAIN / f"{job['guide_id']}.json"
    content = json.loads(path.read_text(encoding="utf-8"))
    for key in ("engine", "engine_name", "saved"):
        del content[key]
    for track in content["tracks"]:
        for key in ("lossless", "album", "duration", "image", "image_provider", "area"):
            del track[key]
        del track["impression"]
    content["tracks"][1]["quality"] = "M4A"
    path.write_text(json.dumps(content), encoding="utf-8")
    plugin.provider._store.load()  # noqa: SLF001
    _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
    assert guide["engine_name"] == ""
    assert guide["tracks"][0]["listen_for"] == "Wait for 2:45."
    # it took lossy copies, which do not count any more, and did not know what a song tests
    assert [track["playable"] for track in guide["tracks"]] == [True, False, False]
    assert [track["area"] for track in guide["tracks"][:2]] == ["bass", "treble"]
    assert guide["outdated"]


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

    async def answer(_prompt: str, _model: str) -> str:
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


async def test_page_of_links(plugin: Plugin) -> None:
    """A page that only links to lists offers those, and notes keep the links of their page."""
    module = f"music_assistant.providers.{DOMAIN}"
    article = sys.modules[f"{module}.article"]
    url = "https://www.example.com/lists"
    links = (article.Link("The best bass tracks", "https://www.example.com/bass"),)
    page = article.Article("Lists", (article.Block("Our lists."),), url, links)
    wanted = [{"title": "The best bass tracks", "url": "https://www.example.com/bass"}]
    with patch(f"{module}.fetch_article", AsyncMock(return_value=page)):
        plugin.ai_query.side_effect = ['{"tracks": []}']
        job = await plugin.build(url=url)
    assert (job["stage"], job["links"]) == ("failed", wanted)
    assert "Pick one" in job["error"]

    plugin.ai_query.side_effect = None
    page = article.Article(
        "Songs", article.parse_text(ARTICLE, "Songs").blocks, url, links, "Sample Audio", "Ann"
    )
    with patch(f"{module}.fetch_article", AsyncMock(return_value=page)):
        job = await plugin.build(url=url)
    assert job["stage"] == "done", job
    _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
    assert (guide["url"], guide["links"]) == (url, wanted)
    assert (guide["site"], guide["author"]) == ("Sample Audio", "Ann")

    # the address alone tells the site of pasted text
    pasted = "https://www.example.com/pasted"
    job = await plugin.build(text=ARTICLE, url=pasted)
    _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
    assert (guide["url"], guide["site"], guide["author"]) == (pasted, "example.com", "")


async def test_bad_requests(plugin: Plugin) -> None:
    """The page gets an error it can show for what can not be done."""
    for path, body in (
        ("api/build", {}),
        ("api/build", {"text": " "}),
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
    # a guest sees the AI that is used, and not the others of the server
    assert len((await plugin.ask("api/state"))[1]["engines"]) == 1
    assert (await plugin.ask("api/delete", {"id": "x"}))[0] == 403


async def _add_players(plugin: Plugin) -> str:
    """Add the demo players of the server and return the id of one."""
    step = await plugin.mass.config.setup_provider("_demo_player_provider")
    assert step.result is not None
    async with asyncio.timeout(10):
        while not (players := (await plugin.ask("api/state"))[1]["players"]):  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    return str(players[0]["id"])


async def test_audio_chain(plugin: Plugin) -> None:
    """The page tells what the server really does to the audio of a song."""
    job = await plugin.build(text=ARTICLE, title="Bass")
    player_id = await _add_players(plugin)
    mass = plugin.mass
    band = ParametricEQBand(frequency=50, q=5, gain=-6)
    dsp = DSPConfig(enabled=True, filters=[ParametricEQFilter(enabled=True, bands=[band])])
    preset = await mass.config.save_dsp_presets(DSPConfigPreset(name="Warm room", config=dsp))
    dsp.preset_id = preset.preset_id
    await mass.config.save_dsp_config(player_id, dsp)

    path = f"api/player?player_id={player_id}"
    assert (await plugin.ask(path))[1]["chain"] is None
    body = {"id": job["guide_id"], "index": 0, "player_id": player_id}
    assert (await plugin.ask("api/play", body))[0] == 200
    # the demo player fetches no audio, and the server knows the chain once a player does
    queue = mass.player_queues.get(player_id)
    player = mass.players.get_player(player_id)
    assert queue
    assert player
    assert player.own_protocol
    item = queue.current_item
    assert item
    media = await mass.player_queues.player_media_from_queue_item(item)
    url = await mass.streams.resolve_stream_url(player.own_protocol.protocol_id, media)
    # not read, as an ffmpeg older than the server asks for sends nothing
    async with plugin.session.get(url), asyncio.timeout(10):
        while len((chain := (await plugin.ask(path))[1]["chain"])["steps"]) == 1:  # noqa: ASYNC110
            await asyncio.sleep(0.05)
        steps = {step["name"]: step for step in chain["steps"]}
        assert steps["Headroom"]["value"] == "Not known yet"
        await mass.streams.audio_analysis.set_audio_analysis(
            "1",
            plugin.service.instance_id,
            "loudness_analysis",
            AudioAnalysisData(true_peak=1.5),
        )
        chain = (await plugin.ask(path))[1]["chain"]
    steps = {step["name"]: step for step in chain["steps"]}
    assert "The song peaks at +1.5 dB" in steps["Headroom"]["lines"]
    assert steps["Source"]["lines"] == ["PCM 16/8"]
    assert steps["DSP"]["value"] == "Warm room"
    assert steps["DSP"]["lines"] == ["Peak 50 Hz, -6 dB, Q 5"]
    assert chain["bit_perfect"] is False
    assert "EQ" in chain["summary"]


async def test_play_and_control(plugin: Plugin) -> None:
    """The page plays from any song and time, and controls the player."""
    job = await plugin.build(text=ARTICLE, title="Bass")
    player = await _add_players(plugin)
    queues = plugin.mass.player_queues

    async def look(**wanted: Any) -> dict[str, Any]:
        """Return what the page is told, once the player got as far."""
        answer: dict[str, Any] = {}
        try:
            async with asyncio.timeout(10):
                while True:
                    path = f"api/player?player_id={player}&id={job['guide_id']}"
                    answer = (await plugin.ask(path))[1]
                    if all(answer[key] == value for key, value in wanted.items()):
                        return answer
                    await asyncio.sleep(0.05)
        except TimeoutError:
            raise AssertionError(answer) from None

    async def control(action: str, value: Any = None) -> None:
        body = {"player_id": player, "action": action, "value": value}
        status, answer = await plugin.ask("api/control", body)
        assert status == 200, answer

    body = {"id": job["guide_id"], "index": 1, "position": 45, "player_id": player}
    assert (await plugin.ask("api/play", body)) == (200, {"playing": 2})
    now = await look(playing=True, index=1, guide_id=job["guide_id"])
    assert now["elapsed"] >= 44
    assert now["duration"] == 240
    # what is really played, which is silence in a file, and not what the service promised
    assert (now["quality"], now["lossless"]) == ("PCM 16/8", True)
    # the song before it is in the queue as well, so there is a way back
    uris = [item.uri for item in queues.items(player)]
    assert [uri.rpartition("/")[2] for uri in uris] == ["1", "2"]
    assert (await plugin.ask("api/state"))[1]["player"] == player

    items = [item.queue_item_id for item in queues.items(player)]
    assert (await plugin.ask("api/play", {**body, "index": 0, "position": 0}))[0] == 200
    await look(playing=True, index=0)
    # the same songs were there already, so the queue is not made again
    assert [item.queue_item_id for item in queues.items(player)] == items

    await control("next")
    await look(index=1)
    await control("volume", 31)
    await look(volume=31)
    await control("mute", value=True)
    await look(muted=True)
    await control("repeat", value=True)
    await look(repeat=True)
    # the page asks every few seconds, and the notes are only searched once
    with patch(f"music_assistant.providers.{DOMAIN}._find_note") as find_note:
        await look(index=1)
    find_note.assert_not_called()

    for bad in ({"action": "explode"}, {"action": "seek", "value": "x"}, {"player_id": "none"}):
        assert (await plugin.ask("api/control", {"player_id": player, **bad}))[0] == 400


async def test_only_lossless_copies(plugin: Plugin) -> None:
    """A song that only has a lossy copy is not used, unless the settings allow it."""
    songs = [
        {"title": "Muddy Water", "artist": "Mono Mice", "area": "bass", "listen_for": "Mud."},
        {"title": "Night Air", "artist": "Third Act", "tests": "Soundstage width"},
    ]
    plugin.ai_query.return_value = json.dumps({"tracks": songs})
    text = '"Muddy Water" - Mono Mice\n"Night Air" - Third Act'
    job = await plugin.build(text=text, title="Two")
    _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
    muddy, night = guide["tracks"]
    assert (muddy["playable"], muddy["area"]) == (False, "bass")
    assert (night["playable"], night["quality"], night["area"]) == (True, "FLAC 24/96", "space")
    assert not night["same_recording"]

    with patch.object(plugin.provider.config, "get_value", lambda key: key == "allow_lossy"):
        assert (await plugin.ask("api/update", {"id": job["guide_id"]}))[0] == 200
        assert (await plugin.wait())["message"] == "2 of 2 songs found."
        _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
        assert guide["tracks"][0]["quality"] == "M4A 128 kbps"
    # the setting is off again, so the copy that was picked does not count any more
    _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
    assert (guide["tracks"][0]["only_lossy"], guide["outdated"]) == (True, True)


async def test_update_replaces_the_playlist(plugin: Plugin) -> None:
    """Looking for the songs again keeps what the user wrote and leaves one playlist."""
    job = await plugin.build(text=ARTICLE, title="Bass")
    entry = {"id": job["guide_id"], "index": 0}
    assert (await plugin.ask("api/impression", {**entry, "text": " Deep! "}))[0] == 200
    assert (await plugin.ask("api/impression", {**entry, "text": "x" * 501}))[0] == 400
    assert (await plugin.ask("api/update", {"id": job["guide_id"]}))[0] == 200
    assert (await plugin.wait())["stage"] == "done"
    _, guide = await plugin.ask(f"api/guide?id={job['guide_id']}")
    assert guide["tracks"][0]["impression"] == "Deep!"
    assert not guide["outdated"]
    names = [item.name for item in await plugin.mass.music.playlists.library_items()]
    assert names.count("Bass") == 1


async def test_save_to_a_streaming_service(plugin: Plugin) -> None:
    """Songs are added to one playlist at the service, one by one or all at once."""
    job = await plugin.build(text=ARTICLE, title="Bass")
    _, state = await plugin.ask("api/state")
    service = plugin.service.instance_id
    assert [item["id"] for item in state["services"]] == [service]
    body = {"id": job["guide_id"], "service": service}

    status, answer = await plugin.ask("api/save", {**body, "index": 1})
    assert (status, answer["saved"]) == (200, [1])
    assert answer["url"] == "https://service.example/playlist/list1"
    assert plugin.service.playlists == {"list1": ("Bass", ["2"])}

    # a song that was found elsewhere is looked for at the service
    song = plugin.provider._store.guides[job["guide_id"]].tracks[0]  # noqa: SLF001
    song.ids = ["other--1:77"]
    assert (await plugin.ask("api/save", body))[0] == 200
    job = await plugin.wait()
    assert job["message"] == (
        "2 of 3 songs are in your Fake Service playlist. Not on Fake Service: Lost Song."
    )
    assert plugin.service.playlists == {"list1": ("Bass", ["2", "1"])}

    # the user deleted it at the service, which the library did not notice yet
    plugin.service.playlists.clear()
    assert (await plugin.ask("api/save", {**body, "index": 0}))[0] == 200
    assert plugin.service.playlists == {"list1": ("Bass", ["1"])}

    status, answer = await plugin.ask("api/save", {**body, "index": 2})
    assert (status, answer["error"]) == (400, "Fake Service does not have Lost Song.")
    assert (await plugin.ask("api/save", {**body, "service": "builtin"}))[0] == 400


async def test_save_to_a_playlist_of_the_user(plugin: Plugin) -> None:
    """Songs can go to any playlist the user has, also where none can be made."""
    job = await plugin.build(text=ARTICLE, title="Bass")
    service = plugin.service.instance_id
    favorites = await plugin.mass.music.playlists.create_playlist(
        "Favorites", provider_instance_or_domain=service
    )
    [mapping] = favorites.provider_mappings
    where = f"api/playlists?id={job['guide_id']}&service={service}"
    offered = [{"id": mapping.item_id, "name": "Favorites"}]
    assert await plugin.ask(where) == (200, {"playlists": offered})

    body = {"id": job["guide_id"], "service": service, "playlist": mapping.item_id}
    status, answer = await plugin.ask("api/save", {**body, "index": 1})
    assert (status, answer["saved"]) == (200, [1])
    assert plugin.service.playlists == {"list1": ("Favorites", ["2"])}
    assert (await plugin.ask("api/state"))[1]["save_to"] == [service, mapping.item_id]
    # the playlist of the notes is another one, and is not offered twice
    assert (await plugin.ask("api/save", {**body, "playlist": "", "index": 0}))[0] == 200
    assert plugin.service.playlists["list2"] == ("Bass", ["1"])
    assert (await plugin.ask(where))[1] == {"playlists": offered}
    saved = (await plugin.ask(f"api/guide?id={job['guide_id']}"))[1]["saved"]
    assert {key: value["songs"] for key, value in saved.items()} == {
        f"{service}/{mapping.item_id}": [1],
        service: [0],
    }

    # such as YouTube Music and Apple Music
    features = plugin.service.supported_features - {ProviderFeature.PLAYLIST_CREATE}
    with patch.object(type(plugin.service), "supported_features", features):
        assert not (await plugin.ask("api/state"))[1]["services"][0]["can_create"]
        assert (await plugin.ask("api/save", {**body, "index": 0}))[0] == 200
        assert (await plugin.ask("api/save", {**body, "playlist": "", "index": 1}))[0] == 400
    assert plugin.service.playlists["list1"] == ("Favorites", ["2", "1"])

    del plugin.service.playlists["list1"]
    status, answer = await plugin.ask("api/save", {**body, "index": 0})
    assert (status, answer["error"][:13]) == (400, "That playlist")


async def test_cover(plugin: Plugin) -> None:
    """The page gets the cover of a song from the server."""
    job = await plugin.build(text=ARTICLE, title="Bass")
    url = f"{plugin.page}api/cover?id={job['guide_id']}&index="
    async with plugin.session.get(f"{url}0") as response:
        assert response.status == 200
        assert response.content_type.startswith("image/")
    for bad in ("2", "99", "x"):
        async with plugin.session.get(url + bad) as response:
            assert response.status == 404
