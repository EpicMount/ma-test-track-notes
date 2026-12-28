# Test Track Notes for Music Assistant

A [Music Assistant](https://music-assistant.io) plugin that turns an article about test tracks
into a playlist, with a note beside each song on what to listen for.

Give it the address of a [Headphonesty](https://www.headphonesty.com) article. Your AI engine
lists the songs and writes a short note for each from what the article says. The plugin then finds
the songs in your own music sources and makes the playlist.

- The page shows each song with its note, and plays from any song on the player you choose.
- While you listen, the note of the current song shows in large text at the top.
- **What to listen for** in the menu of any track shows its note anywhere in the app.
- Where a song has several versions, it picks the original recording in the best quality. It says
  so when only another version, such as a live one, was found, or when a song was not found.

This project is not affiliated with Headphonesty.

## What you need

- Music Assistant 2.11 or later. Tested with 2.11.3 and the 2.12 nightly of 27 December 2026.
- An AI engine in Music Assistant, either:
  - **Claude through Home Assistant**: add the Anthropic integration to Home Assistant with an AI
    Task, and connect the Home Assistant plugin in Music Assistant; or
  - the **OpenAI Compatible** plugin of Music Assistant, for OpenAI, OpenRouter, Ollama and others.

An article of 50 songs takes around 6 to 10 AI requests. Your AI provider may charge for them.

## Install

### Music Assistant in Docker, such as on Unraid

1. Copy the folder `test_track_notes` of this repository to your server, for example to
   `/mnt/user/appdata/ma-plugins/test_track_notes`.
2. Add a path to the Music Assistant container, read-only:

   | | |
   |---|---|
   | Host path | `/mnt/user/appdata/ma-plugins/test_track_notes` |
   | Container path | `/app/venv/lib/python3.14/site-packages/music_assistant/providers/test_track_notes` |

3. Restart the container, then add **Test Track Notes** under Settings > Plugins.
4. Pick the AI engine in the settings of the plugin, or keep the default one.

If the plugin is not offered, the image may use another Python version. Check it in the console of
the container with `ls /app/venv/lib`, and use that in the container path.

### Music Assistant as a Home Assistant app (add-on)

An app can not be given an extra folder, so there the plugin has to come from the
[community catalog](https://github.com/music-assistant/community-catalog). This plugin is not
listed there yet; see [Release](#release).

## Use

Open **Test Track Notes** in the main menu of Music Assistant, paste the address of an article and
choose **Make playlist**.

Headphonesty may refuse to give the page to a server. The plugin does not try to get around that.
It asks you to paste the text instead: open the article in your browser, select everything, copy
it and paste it. That works for articles from other sites too.

To make a playlist again, delete it on the page first.

## Privacy

- The text of the article goes to the AI engine you picked. Nothing about you or your music does.
- Only `headphonesty.com` is ever fetched, and only the address you give.
- Notes are kept in the data folder of Music Assistant, in `test_track_notes`. Removing the plugin
  deletes the notes and leaves the playlists.

## Develop

`scripts/run.sh` starts a Music Assistant server with this plugin at <http://localhost:8095>. It
needs [uv](https://docs.astral.sh/uv/) and ffmpeg.

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run codespell
```

| File | What it does |
|---|---|
| `article.py` | Fetches a page, takes its text out and cuts it into parts |
| `extract.py` | The prompt for the AI engine, and the check of its answer |
| `matching.py` | Picks the right version of a song from the search results |
| `store.py` | Keeps the notes on disk |
| `__init__.py` | The plugin: the work from article to playlist, and the API of the page |
| `page.html` | The page |

## Release

1. Describe the changes in [CHANGELOG.md](CHANGELOG.md).
2. Publish a GitHub release with the version as its tag, such as `v0.1.0`.
3. To list the plugin in the community catalog, use its form
   [Submit a provider](https://github.com/music-assistant/community-catalog/issues/new?template=submit-provider.yml).
   The repository has to be public. After that, each release reaches servers by itself.

## Licence

Apache-2.0. Based on the
[community provider template](https://github.com/music-assistant/community-provider-template) of
Music Assistant.
