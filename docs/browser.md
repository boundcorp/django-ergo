# Browser control

The `browser` plugin lets a bot drive a real Chrome: open pages, read them,
click, type and take screenshots. The bot doesn't start the browser. It
attaches to a Chrome that a person started with remote debugging, over the
Chrome DevTools Protocol (CDP). Because that Chrome is an ordinary window
on someone's machine:

- a person can sign in to sites for the bot (Google, say) in that window,
  and the bot uses those sign-ins;
- traffic leaves from that machine's IP, so a browser on a home connection
  isn't blocked the way datacenter IPs often are;
- Chrome isn't started by an automation driver, so it doesn't carry the
  automation flags that make sign-in pages refuse it.

The trade-off is that the bot can only browse while that machine and its
Chrome are running.

## Set up

Install the extra where Ergonaut runs (`ergonaut/Makefile` and the
Ergonaut image already include it):

```bash
uv pip install 'django-ergo[browser]'
```

Playwright needs no browser download here; it only connects.

Start Chrome with a profile of its own and the debugging port. Chrome
refuses remote debugging on your everyday profile, and a separate profile
keeps the bot out of your own tabs and accounts anyway:

```bash
google-chrome --user-data-dir="$HOME/.config/ergo-chrome" --remote-debugging-port=9222
```

Chrome binds the port to 127.0.0.1. Leave it that way: the port gives
full control of the browser, with every signed-in account, and has no
authentication.

Add the plugin to bot.yaml and the `browser` skill to the chats that
should have it:

```yaml
chats:
  main:
    skills: [browser]
plugins:
  - name: browser
    cdp_url: http://127.0.0.1:9222
    takeover: the Chrome window on rigel   # where a person signs in for the bot
```

Then sign the profile in to whatever the bot needs, in that window.
The profile keeps its cookies across restarts.

### A window of its own

On a desktop someone is using, a Chrome the bot drives can pop up or take
focus. On Wayland, run it inside [cage](https://github.com/cage-kiosk/cage)
(`apt install cage`): cage opens one ordinary window on the desktop and
runs Chrome fullscreen inside it, so Chrome can't raise or focus anything
outside that window. Click into it when the bot asks for a sign-in. Closing
the window ends Chrome;
with `launch_command` the next `ergo_browser_start` opens it again.

```bash
env -u DISPLAY setsid cage -- google-chrome --user-data-dir="$HOME/.config/ergo-chrome" \
    --remote-debugging-port=9222 --no-first-run --ozone-platform=wayland about:blank &
```

On X11, `Xephyr :2` gives the same nested window; start Chrome with
`DISPLAY=:2`. Set `takeover` to say where that window is (for example
"the cage Chrome window on rigel") so the bot sends people there.

### Keep it drawing

Clicks and screenshots need Chrome to draw frames. A Wayland desktop stops
asking a window for them when it can't be seen: the screen is locked or
blanked, and (on most desktops) the window is minimized or on another
workspace. Pages still load and read, but `ergo_browser_click` and
`ergo_browser_screenshot` refuse with `browser_not_drawing`.

So keep the window on a visible workspace and the screen awake while the bot
works. On GNOME, `gsettings set org.gnome.desktop.session idle-delay 0` stops
idle blanking (and the lock that follows it), which leaves the desktop open
to whoever walks up. A cage with its own headless output
(`WLR_BACKENDS=headless`) keeps drawing whatever the desktop does, but no one
can see it or sign in there.

### When Ergonaut runs on another machine

If the Ergonaut host can SSH to the browser machine (as the user Ergonaut
runs as, with keys and no prompts), set `ssh_host` and leave `cdp_url` as
the browser machine sees it:

```yaml
plugins:
  - name: browser
    ssh_host: rigel                 # a name from ~/.ssh/config, or user@host
    cdp_url: http://127.0.0.1:9222  # on rigel
```

The first browser call on a host (or pod) starts an ssh ControlMaster
there that forwards a local port to `cdp_url` (`ssh -fN -M -L`), and later
calls on that host reuse it. Ergonaut runs tool calls in several pods, so
each pod opens its own; none of them has to be kept up by hand. A master
closes when the session stops (that pod's), at the next browser call after
the session ended, or after `idle_minutes` without use. Chrome stays bound
to localhost. Errors from ssh (an unknown host, a refused key) come back
to the bot as the reason the call failed.

The pods need an ssh client, a key the browser machine accepts and a
`known_hosts` entry for it, since ssh runs with `BatchMode=yes`.

Without SSH from the Ergonaut host, bring the port over from the browser
machine instead, with a reverse tunnel that it dials out for:

```bash
ssh -N -o ServerAliveInterval=30 -o ExitOnForwardFailure=yes \
    -R 9222:127.0.0.1:9222 ergonaut-host
```

`cdp_url` is then `http://127.0.0.1:9222` on the Ergonaut host. Use
`autossh` or a systemd user unit (`Restart=always`) to keep it up. A
private network works too; point `cdp_url` at the browser machine's
private IP, not a hostname, because Chrome refuses DevTools requests whose
`Host` header is a name other than `localhost`. Chrome has to listen on
that interface for this, so prefer `ssh_host`. Never expose the port on a
public address.

## How the bot uses it

The bot opens a session with `ergo_browser_start`, which always waits for
the user's approval, and ends it with `ergo_browser_stop`. A session
belongs to the bot, since there is one Chrome. It shows in the chat that
started it as a worker, "Browser on rigel", that checks Chrome answers
every `poll_seconds` and ends the session after `idle_minutes` without a
browser call, closing the tabs it opened. While no session is open the
other browser tools refuse to run. With `launch_command` set, starting a
session runs it (over `ssh_host`) when Chrome doesn't answer; it must
detach, for example
`setsid google-chrome --user-data-dir=$HOME/.config/ergo-chrome --remote-debugging-port=9222 >/dev/null 2>&1 &`.
Over ssh it has no desktop environment, so take `DISPLAY`,
`WAYLAND_DISPLAY` and `XAUTHORITY` from the logged-in session
(`systemctl --user show-environment`) rather than hardcoding them: they
change between logins and between X11 and Wayland, and a Chrome pointed at
a dead display hangs without opening the port. A Chrome already holding the
profile but not answering takes over the new launch through its singleton
lock, so the command should stop it first. A launch command that wraps
Chrome in cage looks like this; it can also be the forced `command=` of the
bot's key in `authorized_keys`, so the key can do nothing else:

```sh
#!/bin/sh
curl -sf -o /dev/null http://127.0.0.1:9222/json/version && exit 0
profile="$HOME/.config/ergo-chrome"
pkill -f -- "--user-data-dir=$profile" && sleep 2
export XDG_RUNTIME_DIR=/run/user/$(id -u)
eval "$(systemctl --user show-environment | grep -E '^(DISPLAY|WAYLAND_DISPLAY|XAUTHORITY)=' | sed 's/^/export /')"
unset DISPLAY
setsid cage -- google-chrome --user-data-dir="$profile" --remote-debugging-port=9222 \
    --no-first-run --ozone-platform=wayland about:blank </dev/null >/dev/null 2>&1 &
```

`sessions: false` drops the start and stop tools for a bot that should
always have the browser.

| Tool | Does | Approval |
| --- | --- | --- |
| `ergo_browser_start` | open a browser session | always |
| `ergo_browser_stop` | end it, close the tabs it opened | no |
| `ergo_browser_tabs` | list open tabs: id, title, URL | no |
| `ergo_browser_open` | go to a URL (current tab or a new one) | no |
| `ergo_browser_snapshot` | the page as an accessibility tree, with refs like `[ref=e12]` | no |
| `ergo_browser_click` | click a ref or Playwright selector | `approve_actions` |
| `ergo_browser_type` | fill a field, optionally press Enter | `approve_actions` |
| `ergo_browser_press` | press a key or chord | `approve_actions` |
| `ergo_browser_wait` | wait (up to 5 minutes) while the user does something in the browser, until the page moves on or some text shows | no |
| `ergo_browser_batch` | several clicks, typing, key presses, page loads or waits in one call | `approve_actions` |
| `ergo_browser_task` | hand a goal to a fast model that drives the tools above and reports back | `approve_actions` |
| `ergo_browser_screenshot` | attach a screenshot to the chat | no |

Opening, reading and the actions all return the page's title, URL and new
snapshot, so the bot sees what changed. Each call connects and disconnects;
Chrome and its tabs stay as they are. Refs only resolve against a snapshot
taken on the same connection, so an action takes a fresh snapshot and
resolves the ref against it: if the page changed in between, the ref may
point somewhere else; set `approve_actions: true` to approve each action
too. Refs in frames carry a frame number (`f1e3`) that Playwright counts
per connection, and once a page has navigated the main frame's refs carry
one too; snapshots the bot gets are renumbered the way the next call's
connection will number them, so the refs it acts on still match.
Each chat's current tab is kept on the session.

### Fewer round trips

A big model that clicks through a page one tool call at a time spends a
model call, and its whole context, on every click. Two tools cut that down:

- `ergo_browser_batch` runs steps the bot already knows (fill these fields,
  click Next) in one call, with one snapshot at the end. It stops at the
  first step that fails and says which.
- `ergo_browser_task` takes a goal and an optional "done when" check. A
  fast model (`driver_model`, by default the providers' `small` tier) drives
  the browser tools in its own loop, up to `driver_steps` calls (`model`
  picks another driver for one task, from what `ergo_models_list` shows), in
  a `browser:task` worker: the tool returns at once, the chat's worker card
  shows each step as it happens and can stop it, and the report (`done`,
  `stopped` or `failed`, a short summary, the step count and the start of
  the final page) arrives in the chat as a message, which the bot answers.
  The bot makes one call instead of twenty. The driver stops and reports
  before a sign-in or captcha, and before paying, submitting, publishing,
  sending, saving or deleting anything the goal doesn't ask for in so many
  words, so the bot names those steps when it wants them done. Its run is
  stored as a `browser_task` structured call, which Ergonaut's Costs page
  counts for the chat that started it and its bot. With `approve_actions` the
  user approves the goal and the steps, not each action inside them.
  Public browser drivers use eligible CLI subscriptions, never a paid API
  fallback. A model named through an API provider resolves to the same model
  on a CLI subscription or fails; a private-pool chat keeps its exact model.

### Working alongside a person

The user can watch the browser and take it over (in a cage window, say).
When a page needs them (a sign-in, a two-factor code, a captcha, a consent
screen), the bot's context tells it to say so in its reply and call
`ergo_browser_wait`, which returns as soon as the tab moves on (or a given
text shows), so a user who is already signing in doesn't have to come
back and say so. If nothing changes, the bot ends its turn and asks. The
task driver waits 90 seconds once before stopping. It never asks for
passwords in chat.

The bot remembers the URL it last saw in each tab, and the page counts the
user's scrolls, clicks and key presses (trusted input while the bot isn't
acting; the bot marks its own). A tab has been taken over when it has gone
to another page since the bot's last look, or when the bot finds the user
used it between its calls 3 times within 5 minutes. Clicks, typing, key
presses and batches then refuse to run in that tab and tell the bot to work
in a new one; the times before that, the result carries a note to check the
page first. After a snapshot the bot may carry on in the tab if the user
handed it back. `ergo_browser_wait` doesn't count, since there the bot asked
the user to act.

All options are in the [bot reference](bots.md#browser).
