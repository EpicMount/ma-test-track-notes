"""Keeps the notes of each article in a file of its own, in the data folder of the server."""

from __future__ import annotations

import json
import logging
import os
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Final, Self

from .extract import guess_area

LOGGER = logging.getLogger(__name__)
FORMAT: Final = 1


@dataclass
class NotedTrack:
    """A song of an article, its note, and the track it was found as."""

    title: str
    artist: str
    tests: str = ""
    listen_for: str = ""
    # None when no music source has the song
    uri: str | None = None
    # the track as the music source names it
    found_as: str = ""
    quality: str = ""
    # False when only another recording was found, such as a live version
    same_recording: bool = True
    # the ids the track has at each music source, as "instance:item id", to know it while it plays
    ids: list[str] = field(default_factory=list)
    lossless: bool = False
    album: str = ""
    # seconds, 0 when not known
    duration: int = 0
    # where the server finds the cover: a path or address, and the provider that can read it
    image: str = ""
    image_provider: str = ""
    # one of the areas of the prompt
    area: str = ""
    # what the user wrote about how the song sounded
    impression: str = ""


@dataclass
class SavedPlaylist:
    """The playlist of a guide at a streaming service of the user."""

    # the id at the service, "" when it has to be made (again)
    playlist_id: str
    url: str = ""
    # which songs of the guide were saved to it
    songs: list[int] = field(default_factory=list)


@dataclass
class Guide:
    """An article, its playlist and its notes."""

    guide_id: str
    title: str
    url: str | None
    created: str
    tracks: list[NotedTrack]
    # the id Music Assistant keeps the playlist under, None when none of the songs was found; not
    # its number in the library, which names another playlist once the library was rebuilt
    playlist_id: str | None = None
    warnings: list[str] = field(default_factory=list)
    # other lists of songs the article links to, each with a title and a url
    links: list[dict[str, str]] = field(default_factory=list)
    # who to credit for the article, "" when that is not known
    site: str = ""
    author: str = ""
    # the AI engine that wrote the notes, by id and by name; version 0.1.0 did not keep it
    engine: str = ""
    engine_name: str = ""
    # the playlists at streaming services: the one made for the guide by the instance id of the
    # service in Music Assistant, and others of the user as "instance id/playlist id"
    saved: dict[str, SavedPlaylist] = field(default_factory=dict)

    @classmethod
    def from_json(cls, content: dict[str, Any]) -> Self:
        """
        Return the guide in the content of its file.

        :param content: The parsed file.
        """
        values = {key: value for key, value in content.items() if key != "format"}
        values["tracks"] = [NotedTrack(**track) for track in values["tracks"]]
        values["saved"] = {
            service: SavedPlaylist(**saved) for service, saved in values.get("saved", {}).items()
        }
        for track in values["tracks"]:
            # version 0.1 kept the format as text only, with a bit depth just for lossless ones
            track.lossless = track.lossless or "/" in track.quality
            track.area = track.area or guess_area(f"{track.tests} {track.listen_for}")
        return cls(**values)


class GuideStore:
    """The guides, in memory and on disk. Its methods block, but for `guides`."""

    def __init__(self, folder: Path) -> None:
        """
        Initialize without reading anything.

        :param folder: The folder that holds a file per guide.
        """
        self._folder = folder
        self.guides: dict[str, Guide] = {}

    def load(self) -> None:
        """Read all guides; a file that can not be read is left alone and logged."""
        self._folder.mkdir(parents=True, exist_ok=True)
        guides: list[Guide] = []
        for path in self._folder.glob("*.json"):
            try:
                content = json.loads(path.read_text(encoding="utf-8"))
                if content.get("format") != FORMAT:
                    LOGGER.warning("Left out %s: written by another version", path.name)
                    continue
                guides.append(Guide.from_json(content))
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as err:
                LOGGER.warning("Left out %s: %s", path.name, type(err).__name__)
        guides.sort(key=lambda guide: guide.created)
        self.guides = {guide.guide_id: guide for guide in guides}

    def save(self, guide: Guide) -> None:
        """
        Write a guide.

        :param guide: The guide.
        """
        path = self._folder / f"{guide.guide_id}.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"format": FORMAT, **asdict(guide)}, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        # in one step, so a power cut never leaves half a file
        os.replace(temporary, path)  # noqa: PTH105 - as clear as the path method
        self.guides[guide.guide_id] = guide

    def delete(self, guide_id: str) -> None:
        """
        Delete a guide.

        :param guide_id: Its id.
        """
        (self._folder / f"{guide_id}.json").unlink(missing_ok=True)
        self.guides.pop(guide_id, None)

    def delete_all(self) -> None:
        """Delete all guides and their folder."""
        shutil.rmtree(self._folder, ignore_errors=True)
        self.guides = {}
