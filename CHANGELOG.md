# Changelog

## 0.5.0 - 2026-12-29

- Read articles of any site, not only Headphonesty: paste an address or the text itself in the same
  box. A name for pasted text is optional.
- Find songs in any kind of text, such as reviews, columns and forum threads, and not only in lists
  of test tracks. Songs named in a sentence or below "also listen to" count as well.
- When a page links to other lists of songs on its site, pick one of them to make its playlist.
- Credit the writer: the page with the songs names the author and the site, and links to the
  original article. Give the address along with pasted text to have the link there too.
- Only addresses on the internet are read, also after a redirect.

## 0.4.0 - 2026-12-28

- Choose the playlist that songs are saved to: any playlist of yours at a connected streaming
  service, or a new one named after the article.
- Services where Music Assistant can add songs but not make a playlist, such as YouTube Music and
  Apple Music, can be saved to as well.
- The audio chain estimates the headroom: how close the peaks of the song come to clipping after
  volume levelling, EQ and other DSP. It warns when the song may clip.

## 0.3.0 - 2026-12-28

- See the audio chain of the song that plays: the source and its format, volume levelling,
  crossfade, the EQ or other DSP with its preset and bands, and what the player is sent. It tells
  whether the result is bit-perfect, and what changed it when it is not.
- When volume levelling is turned on but leaves a song as it is, the page tells that too.
- The volume is shown as a number.

## 0.2.0 - 2026-12-28

- New design. The note of the song that plays is shown large, in the colour of what it tests, with
  covers and a filter by bass, mids, treble, soundstage and dynamics.
- Transport controls for the chosen player: play, pause, skip, seek, repeat and volume. Times in a
  note play the song from there. All songs are in the queue, so you can go back as well.
- Only lossless copies are used, unless you allow others in the settings. The page warns when a
  music source sends a lossy format after all.
- Save the song that plays, or all songs, to a playlist at your streaming service.
- Look for the songs of an article again, to replace lossy copies that version 0.1 picked.
- Write down how a song sounded.
- Pick the AI for each article on the page, such as Claude, Gemini, ChatGPT or a local model.
- The page shows which AI wrote the notes.
- An article can be read by more than one AI, to compare their notes.
- The README explains how to connect each kind of AI.

## 0.1.1 - 2026-12-27

- When the AI engine asks to wait or keeps failing, no more of the article is sent to it, and new
  articles are refused until the wait is over. Songs found before that are kept, with a warning.
- Finding the note of the song that plays no longer holds up the server, and is done once per song.

## 0.1.0 - 2026-12-27

- Make a playlist with listening notes from a Headphonesty article, or from pasted text.
- Page with the notes beside each song, playback on a chosen player, and the note of the song
  that plays.
- "What to listen for" in the menu of a track.
