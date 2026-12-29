# Test Track Notes for Music Assistant

A [Music Assistant](https://music-assistant.io) plugin that turns any article that names
songs into a playlist, with a note beside each song on what to listen for.

Give it the address or the text of a list of test tracks, a hi-fi review or anything else written
about good recordings, from sites such as What Hi-Fi? and Headphonesty. Your AI engine lists the
songs and writes a short note for each from what the article says. The plugin then finds
the songs in your own music sources and makes the playlist.

![The page while a song plays: its note in large text, the songs of the article below it and the player controls at the bottom](docs/images/playing.png)

- **Only lossless copies.** A copy in a lossy format, such as those of YouTube Music, is never used.
  Between lossless ones, it picks the recording the article means in the best quality. It tells
  when it only found another version, such as a live one, or no lossless copy.
- **A page to listen with.** The note of the song that plays is large enough to read from your
  seat, in the colour of what to listen for: bass, mids, treble, soundstage or dynamics.
- **Transport controls** for the player you choose: play, pause, skip, seek, repeat and volume. The
  times in a note are buttons that play the song from there.
- **The audio chain** from the source to the player, as Music Assistant reports it: the format,
  volume levelling, crossfade, EQ and other DSP, and whether the result is bit-perfect. The plugin
  only shows it, and changes nothing about the sound.
- **Headroom.** The chain estimates how close the peaks of the song come to clipping after volume
  levelling and EQ, and warns when it may clip.
- **Save to your streaming service.** Add the song that plays, or all of them, to a playlist of
  your choice at Tidal, Qobuz, Apple Music, YouTube Music or another service, to listen outside of
  Music Assistant.
- **Your own notes** on how each song sounded.
- **What to listen for** in the menu of any track shows its note anywhere in the app.

![The audio chain of a song, from the source through volume levelling and an EQ to the player](docs/images/chain.png)

<p>
  <img src="docs/images/start.png" alt="The start page, with the form for an article and the list of articles" width="68%">
  <img src="docs/images/phone.png" alt="The page on a phone, in dark mode" width="27%">
</p>

The songs, covers and notes in the pictures are made up.

This project is not affiliated with any of the sites it can read.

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
extra folders. It works for every other kind of server too. The plugin is listed in the
[community catalog](https://github.com/music-assistant/community-catalog).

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

Any page or text that names songs will do: a list of test tracks, a review, a column or a forum
thread. Albums named without a song are left out. When a page links to more lists on the same site,
they show up with its notes, or in place of them when it names no songs itself. Choose one to make
its playlist.

Some sites refuse to give a page to a server, or only show it in a browser. The plugin does not try
to get around that. It asks you to paste the text instead: open the article in your browser, select
everything, copy it and paste it in the same box.

The page with the songs names the author and the site when the article tells them, and links to the
original. For pasted text, fill in the address of the article to give that credit.

**Look for songs again** searches for all songs of an article once more, for example after you
added a music source. It replaces the playlist and keeps the notes, yours included. Use it once for
articles you made with version 0.1, as that also took lossy copies.

**Save songs to** works with each connected streaming service where Music Assistant can add songs to
a playlist. Choose the service and the playlist: a new one, named after the article, or one of your
own. Your own show once Music Assistant has synced them to its library. At some services, such as
YouTube Music and Apple Music, it can not make a playlist, so make one there first. Deleting an
article leaves these playlists alone. A song is looked for at the service you save to, and saved
there in whatever quality it has.

![Songs are saved to a playlist of your choice](docs/images/save.png)

**Headroom** in the audio chain is an estimate, not a meter. It adds what levelling, EQ and other
DSP can do at most to the peak Music Assistant measured in the song, so it is not known until the
song was measured. It says nothing about clipping in the player itself, or about distortion that is
part of the recording.

The keys space, N, P and the left and right arrows play or pause, skip, and seek by 10 seconds.

The panel of the song that plays warns when your music source sends it in a lossy format after
all. That happens when the quality is set too low in the settings of that source. To use lossy
copies on purpose, turn on **Allow lossy copies** in the settings of the plugin.

To make a playlist again with the same AI, delete it on the page first.

## Privacy

- The text of the article goes to the AI engine you picked, which can be one on your own network.
  Nothing about you or your music does.
- Only the page you give the address of is fetched, or the list you choose on it. Addresses on your
  own network are refused.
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
| `engine.py` | Asks the AI engine, and keeps to the waits it asks for |
| `matching.py` | Picks the right version of a song from the search results |
| `chain.py` | Tells what happens to the audio on its way to the player |
| `headroom.py` | Estimates how close a song comes to clipping |
| `library.py` | Finds the songs, and makes the playlists here and at streaming services |
| `playback.py` | Controls the player and tells what it plays |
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
