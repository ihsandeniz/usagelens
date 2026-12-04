# Changelog

Release notes for 0.6.2 and earlier live on the
[GitHub releases page](https://github.com/ihsandeniz/usagelens/releases).

## Unreleased

### Added

- **Antigravity card.** If Google's `agy` CLI is installed, the panel shows the weekly
  quota it reports (`agy usage`) as a limit bar with its reset time. No key needed.
- **Meshy card.** If `meshy-cli` is installed, the panel shows the remaining credits and
  the monthly reset (`meshy balance`). Meshy reports only what is left, so there is no
  percentage bar.
- **Manual rows for subscriptions that cannot be measured.** List them in
  `manual_providers.json` in the config directory (see docs/GUIDE.md) and each gets a grey
  card marked "manual", under a new **Manual** tab, instead of being silently absent.
- **`GET /v1/limits`.** One flat row per provider (percentage, level, reset, remaining
  credits) for status bars and widgets. It never carries a money amount.
- **The model-only weekly limit ("Fable only").** The Claude app shows two weekly limits:
  all models, and one model. The second one fills first for heavy users of that model and
  was missing here. It is now the third Claude bar (panel, waybar tooltip, tray, CLI,
  `weeklyModel` in `/v1/usage` and `/v1/limits`) and counts toward the headline percentage.

### Fixed

- **`systemctl status` showed gigabytes for a 240 MB process.** The tracker reads every
  recent transcript once; the kernel kept those pages in its file cache and systemd charged
  them to the service (4.5 GB on a machine with 7 GB of transcripts). Nothing leaked, but
  the tracker now hands those pages back after reading each file. Set
  `USAGE_KEEP_PAGECACHE=1` to keep the old behaviour.
- **A growing transcript is no longer re-read from the start.** Only the appended part is
  parsed, so an open Claude Code session costs kilobytes per refresh instead of its whole
  file.

### Changed

- **The program now calls itself `usagelens`.** `--version` prints `usagelens X.Y.Z`
  (was `usage-tracker X.Y.Z`), and `--help`, the unknown-command error and the CLI usage
  line (`usage: usagelens …`) use the new name too. The `usage-tracker` command still works
  and runs the same program. If a script of yours matches the old `--version` text (for
  example `grep usage-tracker`), match the version number instead; the setup wizard
  already reads only the last word, so it accepts both forms.
- **`--help` in the standalone build names a command you have.** The Linux release file
  and the Windows `.exe` show the file you ran (before setup) or `usage-tracker` (after
  setup) instead of `usagelens`, which only pip/pipx put on your PATH.
- **Aider and Continue are marked experimental.** Their cards carry the "experimental"
  badge (also in demo mode), and the README lists them with the other unverified providers.

## 0.6.3

### Fixed

- **A manual limit reset now shows up.** When Anthropic lowers your usage inside the same
  week (for example after a limit reset) but keeps the same reset time, the status line
  record used to treat the lower number as stale and kept showing the old one (e.g. 98%
  instead of 14%). A large drop inside the same window (at least 10 points and to half or less,
  or down to 0) that is newer than what is stored is now accepted as a reset; readings taken
  before the reset can no longer bring the old number back that week. Small drops are still
  ignored as noise.
- **A stuck window no longer looks fresh.** The status line record's age is now taken from its
  oldest window, not the newest. If one window stops updating, the panel falls back to the
  usage endpoint instead of showing an old % as live.
- **Hidden provider cards send no requests.** A provider you hid in the panel is no longer
  polled in the background. It is queried only when you ask for everything explicitly
  (`usagelens providers --all`, `/v1/usage?all=1`). The settings screen still lists hidden
  providers so you can turn them back on.
- **`guard` no longer reports an expired window as OK.** If a window has expired and has no
  value, `guard` returns `unknown` (exit 3) instead of `ok` (exit 0), as the docs say. A known
  window over its threshold still wins (exit 1/2). Side effect: the waybar badge for Codex
  shows grey ("unknown") instead of green while Codex's 5-hour window is expired.
- **`setup --uninstall` leaves your own status line alone.** It removes only the command
  this install added; a status line script of your own that happens to be called
  `statusline.py` is no longer matched.
- **`start.sh` no longer runs the key file as shell code.** The env file is read line by
  line as `NAME=value` (optional `export `, one layer of quotes stripped); nothing in it is
  expanded or executed.
- **Floating widget toggle finds the window again.** `usage-widget toggle/close` recognise
  the 0.6.2 page title (`usagelens …`) as well as the older `usage-tracker` one.

### Build

- The package workflow compares the wizard steps in the built binaries with the source
  (`usage.wizard.steps()`) instead of a fixed count, and fails if a base step goes missing.
