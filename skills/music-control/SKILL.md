---
name: music-control
description: "Use when the user wants to control music on macOS, with requests like play Jay Chou or play something relaxing, or wants songs within a mood, genre, language, or era. Also use when the user's contextual music preferences call for proactive playback."
---

# music-control

Controls KuGou Music or Spotify on macOS via CLI and background app automation.
For a playback request or proactive playback allowed by the user's preferences,
choose and play a matching track directly.
Follow any song, artist, version, or scope the user specifies.
Use the conversation context for choices the user leaves open. Return candidates
when the user asks only for search results or recommendations.

KuGou search/play uses the host's desktop interaction tools plus a native
Accessibility helper. It operates the existing KuGou window without raising it.

## Setup

Requirements: macOS, Python 3.10+, KuGou Music or Spotify desktop app installed.

No Spotify API key or OAuth setup needed — search uses the anonymous Web Player API.

## CLI

Resolve `scripts/music_cli.py` from the directory containing this `SKILL.md`.
Run it by absolute path from any working directory. Set `MUSIC_CLI` to that path
in the same shell invocation as the command, or pass the absolute path directly.

```bash
MUSIC_CLI="/absolute/path/to/music-control/scripts/music_cli.py"
python3 "$MUSIC_CLI" --provider kugou status
```

| Command | Description |
|---------|-------------|
| `status` | Current track info (JSON) |
| `play` | Toggle play/pause |
| `next` | Skip to next |
| `prev` | Previous track |
| `play-by <title>...` | Spotify search/play; multi-song with `\|\|\|` |
| `search <query> [--page N]` | Spotify search; KuGou reads its current result page |
| `prepare-search <query>` | Internal: prepare a background KuGou search |
| `recommend <mood>` | Get Spotify candidates by mood. Use the desktop search workflow for KuGou. |
| `queue-show` | Display current queue |
| `queue-add <title>...` | Add songs to queue; multi-song with `\|\|\|` |
| `queue-play [index]` | Start playing from queue |
| `queue-next` | Skip to next in queue |
| `queue-clear` | Clear the queue |

`--provider` defaults to `kugou`. Use Spotify only when the user explicitly
requests it or sets `MUSIC_PROVIDER=spotify`.

## KuGou Background Workflow

For KuGou search/play, use an available desktop tool that can inspect the app
window, send a key to it, and click its controls without raising it. If the host
lacks these capabilities, report that KuGou search/play is unavailable there.
The CLI still handles playback controls and status. Do not use KuGou HTTP search
APIs, guessed URL schemes, AppleScript menu automation, or private MediaRemote.

1. If KuGou is not running, open `/Applications/KugouMusic.app` normally and
   wait for its main window to finish loading. A visible launch is expected.
   Once running, inspect the window for bundle ID `com.kugou.mac.Music` and
   keep it in the background.
2. Build the query from the requested track, artist, mood, or scope using
   [Mood Keywords](#mood-keywords). Enter it in KuGou's search field with the
   desktop tool. The native helper is an optional shortcut:

   ```bash
   python3 "$MUSIC_CLI" --provider kugou prepare-search "<query>"
   ```

   Read back the search field or the results heading after using the shortcut.
   If neither shows the requested query, enter it with the desktop tool.
3. If KuGou already shows results for this query, use them. Otherwise confirm
   the search field contains the query, send `Return`, and wait for `加载中` to
   clear in the results section. Verify the results heading matches the query.
4. For a specific track, match its title, artist, and requested version. For
   a mood or scope, choose from the new results only after checking the track,
   album, or playlist context against the requested criteria. If needed, try an
   equivalent query that keeps the scope. If no candidate fits, report that.
5. Click the selected row once to expose its inline controls, then click the
   triangle play control shown on that row in the current screenshot. Do not
   click the adjacent heart or download controls.
6. Verify the bottom player shows the chosen track and its playback time is
   advancing. If a download dialog appears, close it and retry the row's
   triangle play control.

For play/pause, next, previous, and status, use the CLI directly. These commands
call the native Accessibility helper and do not raise KuGou:

```bash
python3 "$MUSIC_CLI" --provider kugou status
python3 "$MUSIC_CLI" --provider kugou play
python3 "$MUSIC_CLI" --provider kugou next
python3 "$MUSIC_CLI" --provider kugou prev
```

## Mood Keywords

Search for the supplied title and artist, the artist alone, or terms that
describe the requested mood and scope. For example, `放点适合专注的纯音乐`
maps to `专注 纯音乐`, and `放一首 90 年代的粤语歌` maps to `90年代 粤语`.
Combine the mood with any explicit genre, language, era, or other constraint.
For an unspecified mood, use the conversation context.

| Mood | When to use | Example search |
|------|-------------|----------------|
| `focused` | Deep work, coding in flow, reading | `专注背景音乐` |
| `relaxed` | Casual chat, breaks, light tasks | `轻音乐放松` |
| `hyped` | Feature shipped, bug fixed, wins | `运动励志音乐` |
| `sad` | User venting, stuck on a problem | `治愈系音乐` |
| `debug` | Frustrated, chasing a tricky bug | `摇滚发泄` |

For KuGou, submit these queries using the desktop workflow. For Spotify, use
`search` for explicit constraints or `recommend <mood>` for mood-only requests.
Then choose and play a matching result when playback was requested or allowed.

## Proactive Trigger Rules

Follow the user's contextual music preferences for when to start or switch
music. Act on explicit requests. Use the following cues when the user's
preferences call for proactive playback.

| Signal in conversation | Action |
|------------------------|--------|
| User is in a sustained coding or reading session | Search and play `focused` music |
| User celebrates a fix or release | Search and play `hyped` music |
| User is frustrated / stuck | Search and play `relaxed` or `debug` music |
| User mentions needing to relax | Search and play `relaxed` music |
| User mentions a specific song or artist | Use the KuGou background workflow |
| Long silence / idle in conversation | Wait for a clear mood or activity cue |
| User asks "play something" with no detail | Infer from recent conversation mood |

## Queue & Multi-Song

Multi-song separator: `|||`

```bash
python3 "$MUSIC_CLI" play-by '逆战 ||| 天下 ||| 这就是爱'
python3 "$MUSIC_CLI" queue-add '逆战 ||| 天下'
python3 "$MUSIC_CLI" queue-play
python3 "$MUSIC_CLI" queue-next
python3 "$MUSIC_CLI" search 周杰伦 --page 2
```

## Response Format

```json
{"ok": true, "title": "晴天", "artist": "周杰伦", "playing": true}
{"ok": true, "results": [{"title":"...", "artist":"...", "id":"..."}]}
{"ok": true, "action": "next"}
{"ok": true, "action": "queue_next", "current": 1, "has_next": true}
{"ok": false, "error": "no_player", "message": "..."}
```

## Notes

- Spotify: uses anonymous Web Player API for search — no login or API key needed
- KuGou: requires KuGou Music macOS app installed and Accessibility permission
- KuGou is opened normally when absent; only subsequent operations are silent
- KuGou search changes its internal page but does not raise the window
- If `status` returns `no_player`, the app may still be loading — wait 3s and retry
- Queue is persisted to `~/.config/music-cli/queue.json`
