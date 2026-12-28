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
- An AI engine in Music Assistant, of your choice: see [Choose your AI](#choose-your-ai).

An article of 50 songs takes around 6 to 10 AI requests. Your AI provider may charge for them.

## Choose your AI

The plugin works with any text engine Music Assistant has. It is not tied to one company, and a
model on your own computer works too.

| To use | Connect it with |
|---|---|
| Claude | The Anthropic integration of Home Assistant, with an AI Task |
| Gemini | The Google Gemini integration of Home Assistant, with an AI Task |
| ChatGPT | The OpenAI integration of Home Assistant, with an AI Task, or the **OpenAI Compatible** plugin of Music Assistant |
| A local model | Ollama or LM Studio, with the **OpenAI Compatible** plugin; or the Ollama integration of Home Assistant, with an AI Task |
| OpenRouter, Groq, Together and others | The **OpenAI Compatible** plugin |

The Music Assistant app for Home Assistant finds the AI Tasks by itself. A server that runs
elsewhere needs its Home Assistant plugin connected first.

Which one is used:

1. The one you pick on the page, for that article. Only users who may see the settings of the
   server can pick.
2. Else the one in the settings of the plugin.
3. Else the default text engine under Settings > AI.

To compare two of them, make a playlist of the same article with each. The page shows which AI
wrote the notes.

A small local model can miss songs, or answer in a way the plugin can not read. It has about two
to three minutes for each part of an article, so a slow computer may run out of time.

## Install

### From the community catalog

This is the way for the Music Assistant app (add-on) in Home Assistant, which can not be given
extra folders. It works for every other kind of server too. It needs the plugin to be listed in
the [community catalog](https://github.com/music-assistant/community-catalog), which it is not yet.

1. In Music Assistant, open the **Marketplace** as an administrator and enable the community
   catalog.
2. Find **Test Track Notes** and install it. A server reads the catalog once a day, so a new
   plugin can take a day to show up.
3. Add it like any other plugin, under Settings > Plugins.
4. Check that Settings > AI has a default text engine, or pick one in the settings of the plugin.

### By hand, in Docker

For a server you run in Docker yourself, such as on Unraid, without the catalog.

1. Copy the folder `test_track_notes` of this repository to your server, for example to
   `/mnt/user/appdata/ma-plugins/test_track_notes`.
2. Add a path to the Music Assistant container, read-only:

   | | |
   |---|---|
   | Host path | `/mnt/user/appdata/ma-plugins/test_track_notes` |
   | Container path | `/app/venv/lib/python3.14/site-packages/music_assistant/providers/test_track_notes` |

   Another image may use another Python version. `ls /app/venv/lib` in the console of the
   container shows which.
3. Restart the container and follow steps 3 and 4 above.

Remove this path again before you install the plugin from the catalog.

## Use

Open **Test Track Notes** under **Extras** in the menu of Music Assistant, paste the address of
an article and choose **Make playlist**.

The page opens in a tab of its own. From Music Assistant inside Home Assistant, that tab uses the
address of Music Assistant on your home network, so it only loads while you are at home. The
playlists, and **What to listen for** in the menu of a track, work everywhere.

Headphonesty may refuse to give the page to a server. The plugin does not try to get around that.
It asks you to paste the text instead: open the article in your browser, select everything, copy
it and paste it. That works for articles from other sites too.

To make a playlist again with the same AI, delete it on the page first.

## Privacy

- The text of the article goes to the AI engine you picked, which can be one on your own network.
  Nothing about you or your music does.
- Only `headphonesty.com` is ever fetched, and only the address you give.
- Notes are kept in the data folder of Music Assistant, in `test_track_notes`. Removing the plugin
  under Settings > Plugins deletes the notes and leaves the playlists. Removing it only in the
  Marketplace keeps the notes, for when you install it again.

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
