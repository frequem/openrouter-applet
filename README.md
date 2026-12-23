# OpenRouter Applet

A small always-on-top widget for X11 that keeps an eye on your
[OpenRouter](https://openrouter.ai) spend: it polls your API key every
minute (adjustable), shows what you've spent and what's left in a tidy
dark panel beside your tray, and can nudge you with a desktop
notification when you cross a spending threshold.

![The widget window](screenshot.png)

*All screenshots in this README use demo data (`--mock`).*

## What you see

- **Today / This week / This month / All time** spend, in USD
- **Remaining Balance** — account credits left (hidden if your key can't
  read them)
- **Key limit** with a progress bar, percentage and remaining amount
- **Free-model daily quota**, **effective budget**, BYOK spend, expiry
- A status dot: green below 80% of your limit, amber at 80%, red at 100%
  or when the API complains

## The tray icon

![Tray icon](tray-icon.png)

The widget lives in your panel's tray. It starts **hidden** — click the
icon to summon the window (it docks beside the panel, vertically
centred on the icon).

- **Left-click** the icon: show / hide the window
- **Hover** the icon: a quick summary of your current numbers

  ![Hover tooltip](tooltip.png)

- **Right-click** the icon: the menu

  ![Tray menu](tray-menu.png)

  Show/Hide widget · Refresh now · Pause/Resume updates · Copy summary
  · Quit

- The **✕** in the window header (or closing the window) hides it again;
  the icon stays until you **Quit**.
- Prefer a screen corner? `--corner top-right` & friends dock the window
  there instead of beside the panel.

## Getting started

Requirements: X11, `python3`, `python-gobject`, `gtk3` and
`libdbusmenu-glib`. No pip packages — the tray is implemented directly
over D-Bus with GVariant.

```sh
./openrouter_applet.py                 # poll every 60 s, dock beside tray
./openrouter_applet.py --mock          # fake data, no API call (testing)
```

### API key

The key is read from the first source that exists:

1. `--api-key sk-or-...` on the command line
2. `$OPENROUTER_API_KEY`
3. the first line of `~/.config/openrouter-applet/key`

The key file keeps it out of shell history and autostart files:

```sh
mkdir -p ~/.config/openrouter-applet
printf '%s' 'sk-or-your-key' > ~/.config/openrouter-applet/key
chmod 600 ~/.config/openrouter-applet/key
```

### All options

| Flag | Default | Meaning |
|---|---|---|
| `--api-key KEY` | — | API key (else env/key file) |
| `--interval SECONDS` | `60` | poll interval |
| `--corner` | `tray` | dock beside the tray icon, or `top-left` … `bottom-right` |
| `--icon-y PX` | `950` | tray icon Y position, used to centre the window beside it |
| `--offset PX` | `36` | margin from screen edges in corner mode |
| `--width PX` | `280` | widget width |
| `--alert PCT[,PCT…]` | `80,100` | notify when limit-% crosses these |
| `--no-transparency` | off | opaque background (no compositor) |
| `--no-tray` | off | no tray icon; window shows on startup |
| `--mock` | off | fake data instead of the API |
| `--once` | off | print a text summary and exit (cron/scripting) |
| `--dump` | off | print the raw key JSON and exit |

## Spend alerts

When spend crosses an `--alert` threshold of the key limit, a desktop
notification fires (100% arrives as *critical*). Each threshold fires
once per limit window and re-arms after the limit resets. You need a
notification daemon running (`dunst`, `lxqt-notificationd`, …) for these
to appear.

## Scripting

```sh
./openrouter_applet.py --once        # human-readable summary
./openrouter_applet.py --dump        # raw JSON from /api/v1/key
```

Both work offline with `--mock`, and fit cron jobs or bar scripts
(conky, …) that want text instead of a window.

## Under the hood

- **Tray**: a hand-rolled [StatusNotifierItem](https://www.freedesktop.org/wiki/Specifications/StatusNotifierItem/)
  exported over GDBus — the protocol your panel's tray host speaks —
  with a `com.canonical.dbusmenu` export for the right-click menu. No
  libappindicator: left-click works, and the widget owns every byte of
  the protocol.
- **Tooltip quirk**: lxqt-panel's tray displays only the SNI
  `ToolTip.title` field, so the hover summary is packed into the title
  (multi-line); `description` carries it too for hosts that render
  both.
- **Resilience**: registration is retried until a StatusNotifierWatcher
  appears on the bus and re-issued if the watcher restarts (e.g. after
  a panel restart). If the `Gio`/`Dbusmenu` typelibs are missing the
  widget logs `tray unavailable` and runs window-only.

## Troubleshooting

- **No icon in the bar?** Run from a terminal and read stderr; it says
  why (`tray unavailable: …`). The panel must be running; `--no-tray`
  gives you the window without an icon.
- **No notifications?** No notification daemon is running — install and
  start one (e.g. `sudo pacman -S dunst && dunst &`).
- **Ugly window edges?** Without a compositor the rounded translucent
  background degrades; add `--no-transparency`.
- **API errors in the footer** (bad key, rate limit, network): the last
  good values stay visible and polling keeps retrying on its own.
