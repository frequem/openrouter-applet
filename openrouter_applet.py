#!/usr/bin/env python3
"""OpenRouter spend & usage applet for X11 (GTK3).

Polls GET https://openrouter.ai/api/v1/key and shows current spend,
limits, and usage parameters in a small always-on-top window that you
can drag anywhere on screen. Optionally fires desktop notifications
(via notify-send) when spend crosses percentage thresholds of the
key's limit.

API key resolution (first found wins):
  1. --api-key KEY
  2. $OPENROUTER_API_KEY
  3. first line of ~/.config/openrouter-applet/key

All monetary values from the API are USD (1 credit = $1).
"""

import argparse
import json
import math
import os
import signal
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk, GLib, Pango, GdkPixbuf  # noqa: E402
import cairo  # noqa: E402

# The tray icon is a hand-rolled StatusNotifierItem (SNI) exported over
# GDBus — the same protocol libappindicator speaks, implemented in-process
# so Activate (left-click) reaches the widget instead of being swallowed.
# Dbusmenu (com.canonical.dbusmenu) serves the right-click menu.
try:
    gi.require_version("Gio", "2.0")
    gi.require_version("Dbusmenu", "0.4")
    from gi.repository import Gio, Dbusmenu  # noqa: E402

    HAVE_SNI = True
except Exception:  # noqa: BLE001 - tray is optional
    HAVE_SNI = False

API_URL = "https://openrouter.ai/api/v1/key"
CREDITS_URL = "https://openrouter.ai/api/v1/credits"
KEY_FILE = os.path.expanduser("~/.config/openrouter-applet/key")
TRAY_ICON_BASE = "openrouter-applet"
LOGO_SRC = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "openrouter-logo.png")
TRAY_CACHE_DIR = os.path.expanduser("~/.cache/openrouter-applet")
STATUS_KEYS = {
    "#7fd88f": "ok",
    "#f5c542": "warn",
    "#ff6b6b": "err",
    "#99a0ae": "idle",
}

RESET_NAMES = {"daily": "day", "weekly": "week", "monthly": "month"}

CSS = b"""
window { background: transparent; }
.osw-root {
  background-color: rgba(21, 23, 30, 0.94);
  border-radius: 14px;
  padding: 16px 18px;
}
.osw-title { color: #eceef4; font-weight: 700; font-size: 10.5pt; }
.osw-dim   { color: #99a0ae; font-size: 9pt; }
.osw-sep   { background-color: rgba(255, 255, 255, 0.08); min-height: 1px; }
.osw-bar trough { background-color: rgba(255, 255, 255, 0.10);
                  min-height: 6px; border-radius: 3px; }
.osw-bar progress { min-height: 6px; border-radius: 3px; }
.osw-bar-ok   progress { background-color: #7fd88f; }
.osw-bar-warn progress { background-color: #f5c542; }
.osw-bar-err  progress { background-color: #ff6b6b; }
.osw-btn   { padding: 0 4px; background: none; border: none; box-shadow: none;
             color: #99a0ae; }
.osw-btn:hover { color: #eceef4; }
"""


class ApiError(Exception):
    """Raised when the OpenRouter API call fails."""


def resolve_api_key(cli_key):
    """Return the API key from CLI, env, or key file (or None)."""
    if cli_key:
        return cli_key.strip()
    env_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env_key:
        return env_key
    try:
        with open(KEY_FILE, "r", encoding="utf-8") as fh:
            line = fh.readline().strip()
            if line:
                return line
    except OSError:
        pass
    return None


def _get_json(url, api_key, timeout=15):
    """GET `url` with the bearer key; returns parsed JSON or raises ApiError."""
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": "Bearer " + api_key,
            "Accept": "application/json",
            "User-Agent": "openrouter-applet/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as err:
        try:
            body = err.read().decode("utf-8", "replace")[:200]
        except Exception:
            body = ""
        if err.code == 401:
            raise ApiError("Invalid or revoked API key") from None
        if err.code == 403:
            raise ApiError("Access denied (403)") from None
        if err.code == 429:
            raise ApiError("Rate limited by OpenRouter (429)") from None
        raise ApiError("HTTP %d: %s" % (err.code, body or err.reason)) from None
    except urllib.error.URLError as err:
        raise ApiError("Network error: %s" % getattr(err, "reason", err)) from None
    except TimeoutError:
        raise ApiError("Request timed out") from None
    except json.JSONDecodeError:
        raise ApiError("Invalid JSON in response") from None


def fetch_key(api_key, timeout=15):
    """Fetch and return the parsed JSON body of GET /api/v1/key."""
    return _get_json(API_URL, api_key, timeout)


def fetch_credits(api_key, timeout=15):
    """Account-wide credit balance as {"total", "used"}; None when the
    key lacks access (403) or the fields are missing."""
    try:
        payload = _get_json(CREDITS_URL, api_key, timeout)
    except ApiError:
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    total = data.get("total_credits")
    used = data.get("total_usage")
    if not isinstance(total, (int, float)) or not isinstance(used, (int, float)):
        return None
    return {"total": total, "used": used}


def mock_credits():
    return {"total": 50.0, "used": 12.45}


def mock_response():
    """Plausible fake /api/v1/key payload for --mock testing."""
    return {
        "data": {
            "label": "applet-demo-key",
            "limit": 50.0,
            "limit_reset": "weekly",
            "limit_remaining": 11.7,
            "usage": 42.006262049,
            "usage_daily": 3.21,
            "usage_weekly": 12.45,
            "usage_monthly": 42.006,
            "byok_usage": 0.0,
            "is_free_tier": False,
            "free_model_daily_requests": {"used": 87, "limit": 1000},
            "effective_budget": {
                "scope": "member",
                "limit_usd": 50,
                "spend_usd": 38.3,
                "remaining_usd": 11.7,
            },
        }
    }


def money(value):
    if value is None:
        return "—"
    return "$%.2f" % value



def status_color(percent, has_error=False):
    if has_error:
        return "#ff6b6b"
    if percent >= 100:
        return "#ff6b6b"
    if percent >= 80:
        return "#f5c542"
    return "#7fd88f"


def _paint_glyph(cr, color):
    """Draw the 48x48 status glyph into the context."""
    r, size = 10, 48
    cr.new_sub_path()
    cr.arc(size - r, r, r, -math.pi / 2, 0)
    cr.arc(size - r, size - r, r, 0, math.pi / 2)
    cr.arc(r, size - r, r, math.pi / 2, math.pi)
    cr.arc(r, r, r, math.pi, 1.5 * math.pi)
    cr.close_path()
    cr.set_source_rgba(0.09, 0.10, 0.13, 0.95)
    cr.fill()
    hex_color = color.lstrip("#")
    rgb = [int(hex_color[i * 2:i * 2 + 2], 16) / 255.0 for i in range(3)]
    cr.set_source_rgb(*rgb)
    base = 38.0
    for i, height in enumerate((12.0, 19.0, 26.0)):
        x = 11.0 + i * 9.5
        cr.rectangle(x, base - height, 6.0, height)
    cr.fill()


def draw_tray_icon(color, name):
    """Install the tray icon into the user's hicolor theme dir and
    return its name (the tray host resolves names, not files): the
    bundled OpenRouter logo scaled per size, or the drawn status glyph
    as a fallback."""
    hicolor = os.path.expanduser("~/.local/share/icons/hicolor")
    sizes = (16, 22, 24, 32, 48)
    if os.path.exists(LOGO_SRC):
        try:
            src = GdkPixbuf.Pixbuf.new_from_file(LOGO_SRC)
            for size in sizes:
                apps_dir = os.path.join(hicolor, "%dx%d" % (size, size),
                                        "apps")
                os.makedirs(apps_dir, exist_ok=True)
                src.scale_simple(size, size,
                                 GdkPixbuf.InterpType.BILINEAR).savev(
                    os.path.join(apps_dir, name + ".png"), "png")
            return name
        except Exception:  # noqa: BLE001 - fall back to the glyph
            pass
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 48, 48)
    _paint_glyph(cairo.Context(surface), color)
    for tray_size in sizes:
        apps_dir = os.path.join(hicolor, "%dx%d" % (tray_size, tray_size),
                                "apps")
        os.makedirs(apps_dir, exist_ok=True)
        target = cairo.ImageSurface(cairo.FORMAT_ARGB32, tray_size, tray_size)
        tcr = cairo.Context(target)
        tcr.scale(tray_size / 48.0, tray_size / 48.0)
        tcr.set_source_surface(surface)
        tcr.paint()
        target.write_to_png(os.path.join(apps_dir, name + ".png"))
    return name


# --- raw StatusNotifierItem (SNI) tray backend -------------------------
#
# The panel's tray host speaks the StatusNotifierItem D-Bus protocol;
# libappindicator was a library wrapping it (and swallowing Activate).
# Below the protocol is implemented directly over GDBus, marshalled with
# GVariant — the same stack libappindicator itself uses — so the host
# renders the item exactly as before, but Activate (left-click) and the
# dbusmenu callbacks now reach this process.

SNI_WATCHER_NAME = "org.kde.StatusNotifierWatcher"
SNI_WATCHER_PATH = "/StatusNotifierWatcher"
SNI_ITEM_PATH = "/StatusNotifierItem"
SNI_ITEM_IFACE = "org.kde.StatusNotifierItem"

# Introspection XML for the exported interface. Signatures follow the
# SNI reference XML shipped by kf5 (WindowId is "i", ToolTip is
# (sa(iiay)ss)); everything the widget does not populate is served as
# an empty value so hosts never see a missing property.
SNI_ITEM_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionMovieName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <method name="ContextMenu">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Activate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Scroll">
      <arg name="delta" type="i" direction="in"/>
      <arg name="orientation" type="s" direction="in"/>
    </method>
    <method name="ProvideXdgActivationToken">
      <arg name="token" type="s" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewMenu"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus">
      <arg name="status" type="s"/>
    </signal>
  </interface>
</node>
"""


class StatusNotifierItem:
    """A StatusNotifierItem exported in-process over the session bus.

    Owns an ``org.kde.StatusNotifierItem-<pid>-1`` name, exports
    ``/StatusNotifierItem`` and registers with whatever
    StatusNotifierWatcher is on the bus (re-registering if the watcher
    comes and goes). Clicks arrive as D-Bus method calls: Activate
    toggles the widget; the host renders the dbusmenu itself, so
    ContextMenu/Scroll have nothing to do here.
    """

    def __init__(self, widget, menu_path="/", watcher_name=SNI_WATCHER_NAME):
        self._widget = widget
        self._menu_path = menu_path or "/"
        self._watcher_name = watcher_name
        self._status = "Active"
        self._icon_name = TRAY_ICON_BASE
        self._tooltip_title = ""
        self._tooltip_desc = ""
        self._bus = None
        self._node = Gio.DBusNodeInfo.new_for_xml(SNI_ITEM_XML)
        self._name = "org.kde.StatusNotifierItem-%d-1" % os.getpid()
        Gio.bus_own_name(
            Gio.BusType.SESSION,
            self._name,
            Gio.BusNameOwnerFlags.NONE,
            self._on_bus_acquired,
            self._on_name_acquired,
            self._on_name_lost,
        )
        # Re-register whenever a watcher appears (startup ordering or
        # a panel restart taking the watcher name away and back).
        self._watch_id = Gio.bus_watch_name(
            Gio.BusType.SESSION,
            self._watcher_name,
            Gio.BusNameWatcherFlags.NONE,
            self._on_watcher_appeared,
            None,
        )

    def _on_bus_acquired(self, connection, _name):
        # The connection that ends up owning our bus name is the one
        # hosts will reach; export the interface on it.
        self._bus = connection
        connection.register_object(
            SNI_ITEM_PATH,
            self._node.interfaces[0],
            self._on_method_call,
            self._on_get_property,
            None,
        )

    def _on_name_acquired(self, _conn, _name):
        self._register_with_watcher(0)

    # -- D-Bus exports ---------------------------------------------------

    def _props(self, name):
        """GLib.Variant for one exported property, or None if unknown."""
        if name == "Category":
            return GLib.Variant("s", "ApplicationStatus")
        if name == "Id":
            return GLib.Variant("s", "openrouter-applet")
        if name == "Title":
            return GLib.Variant("s", "OpenRouter Applet")
        if name == "Status":
            return GLib.Variant("s", self._status)
        if name == "WindowId":
            return GLib.Variant("i", 0)
        if name == "IconThemePath":
            return GLib.Variant(
                "s", os.path.expanduser("~/.local/share/icons"))
        if name == "Menu":
            return GLib.Variant("o", self._menu_path)
        if name == "ItemIsMenu":
            return GLib.Variant("b", False)
        if name == "IconName":
            return GLib.Variant("s", self._icon_name)
        if name in ("IconPixmap", "OverlayIconPixmap", "AttentionIconPixmap"):
            return GLib.Variant("a(iiay)", [])
        if name in ("OverlayIconName", "AttentionIconName",
                    "AttentionMovieName"):
            return GLib.Variant("s", "")
        if name == "ToolTip":
            return GLib.Variant("(sa(iiay)ss)",
                                ("", [], self._tooltip_title,
                                 self._tooltip_desc))
        return None

    def _on_get_property(self, _conn, _sender, _path, _iface, name):
        return self._props(name)

    def _on_method_call(self, _conn, _sender, _path, _iface, method,
                        _params, invocation):
        if method == "Activate":
            self._widget._tray_activate(None)
        # ContextMenu/SecondaryActivate/Scroll: the host renders our
        # dbusmenu and handles scrolling itself; nothing to do.
        invocation.return_value(None)

    def _emit(self, signal_name, parameter=None):
        try:
            self._bus.emit_signal(None, SNI_ITEM_PATH, SNI_ITEM_IFACE,
                                  signal_name, parameter)
        except Exception:  # noqa: BLE001 - signal loss is non-fatal
            pass

    # -- public state setters ----------------------------------------------

    def set_icon_name(self, name):
        self._icon_name = name
        self._emit("NewIcon")

    def set_status(self, status):
        self._status = status
        self._emit("NewStatus", GLib.Variant("s", status))

    def set_menu_path(self, path):
        self._menu_path = path or "/"
        self._emit("NewMenu")

    def set_tooltip(self, title, description):
        """Show a short summary when the host hovers the bar icon."""
        if (title, description) == (self._tooltip_title,
                                    self._tooltip_desc):
            return
        self._tooltip_title = title
        self._tooltip_desc = description
        self._emit("NewToolTip")

    # -- name ownership / watcher registration ----------------------------

    def _on_name_lost(self, _conn, _name):
        print("tray: lost bus name %s" % self._name, file=sys.stderr)

    def _on_watcher_appeared(self, _conn, _name, _user_data=None):
        self._register_with_watcher(0)

    def _register_with_watcher(self, attempt):
        def done(_conn, result, _user_data=None):
            try:
                result.unpack()
            except Exception as err:  # noqa: BLE001
                self._retry_register(attempt, err)
                return
        try:
            self._bus.call(
                self._watcher_name, SNI_WATCHER_PATH,
                "org.kde.StatusNotifierWatcher",
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (self._name,)),
                None, Gio.DBusCallFlags.NONE, 2000, None, done, None)
        except Exception as err:  # noqa: BLE001 - no watcher yet
            self._retry_register(attempt, err)

    def _retry_register(self, attempt, err):
        if attempt >= 12:
            print("tray: no StatusNotifierWatcher found (%s)" % err,
                  file=sys.stderr)
            return
        GLib.timeout_add_seconds(5, self._retry_tick, attempt + 1)

    def _retry_tick(self, attempt):
        self._register_with_watcher(attempt)
        return False


class TrayMenu:
    """The tray's right-click menu as a com.canonical.dbusmenu server.

    The panel renders dbusmenu layouts itself; item clicks arrive as
    ``event`` signals on the Menuitem and are dispatched back to the
    widget's existing menu actions.
    """

    ITEMS = (
        ("showhide", "Show widget"),
        ("refresh", "Refresh now"),
        ("pause", "Pause updates"),
        ("copy", "Copy summary"),
        (None, None),
        ("quit", "Quit"),
    )

    PATH = "/StatusNotifierMenu"

    def __init__(self, widget):
        self._widget = widget
        self._server = Dbusmenu.Server.new(self.PATH)
        self._root = Dbusmenu.Menuitem.new()
        self._server.set_root(self._root)
        self._items = {}
        for action, label in self.ITEMS:
            item = Dbusmenu.Menuitem.new()
            if action is None:
                item.property_set(Dbusmenu.MENUITEM_PROP_TYPE,
                                  Dbusmenu.CLIENT_TYPES_SEPARATOR)
            else:
                item.property_set(Dbusmenu.MENUITEM_PROP_LABEL, label)
                item.property_set(Dbusmenu.MENUITEM_PROP_TYPE,
                                  Dbusmenu.CLIENT_TYPES_DEFAULT)
                item.connect("event", self._on_event, action)
                self._items[action] = item
            self._root.child_append(item)
        self._path = self._server.get_property("dbus-object") or self.PATH

    @property
    def path(self):
        return self._path

    def _on_event(self, _item, event, _data, _timestamp, action):
        if event == "clicked":
            self._widget._menu_action(action)

    def set_label(self, action, label):
        item = self._items.get(action)
        if item is not None:
            item.property_set(Dbusmenu.MENUITEM_PROP_LABEL, label)


def notify(title, body, urgency="normal"):
    """Send a desktop notification; silently ignore failures."""
    try:
        subprocess.run(
            ["notify-send", "-a", "OpenRouter Applet", "-u", urgency, title, body],
            timeout=10,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def limit_percent(data):
    """Percent of the key limit consumed in the active reset window."""
    limit = data.get("limit")
    if not limit:
        return None
    remaining = data.get("limit_remaining")
    consumed = (limit - remaining) if remaining is not None else limit
    return consumed / limit * 100.0


def format_summary(data, credits=None):
    """Plain-text summary used by --once and Copy summary."""
    lines = ["OpenRouter · %s" % (data.get("label") or "API key")]

    def add(name, value):
        lines.append("%-14s%s" % (name + ":", value))

    add("Today", money(data.get("usage_daily")))
    add("This week", money(data.get("usage_weekly")))
    add("This month", money(data.get("usage_monthly")))
    add("All time", money(data.get("usage")))
    if credits:
        add("Balance", money(credits["total"] - credits["used"]))
    limit = data.get("limit")
    remaining = data.get("limit_remaining")
    if limit:
        reset = data.get("limit_reset") or ""
        rem = (" — %s left" % money(remaining)) if remaining is not None else ""
        add("Limit", "%s%s%s" % (money(limit), "/" + reset if reset else "", rem))
    else:
        add("Limit", "none (unlimited)")
    fq = data.get("free_model_daily_requests")
    if isinstance(fq, dict) and fq.get("limit"):
        add("Free models", "%s/%s used today" % (fq.get("used", "?"), fq["limit"]))
    budget = data.get("effective_budget")
    if isinstance(budget, dict) and budget.get("limit_usd"):
        add("Budget", "%s / %s" % (money(budget.get("spend_usd")), money(budget.get("limit_usd"))))
    add("Updated", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    return "\n".join(lines)


def tray_summary(data, credits, error):
    """Compact (title, description) for the tray icon hover tooltip.

    lxqt-panel's tray shows only ToolTip.title, so the summary goes
    there (multi-line); description carries it as well for hosts that
    render both fields.
    """
    if not data:
        body = error or "Waiting for first update…"
        return "OpenRouter\n" + body, body
    header = "OpenRouter · %s" % (data.get("label") or "API key")
    lines = ["Today %s · week %s · month %s" % (
        money(data.get("usage_daily")),
        money(data.get("usage_weekly")),
        money(data.get("usage_monthly")),
    )]
    if credits:
        lines.append("Balance %s" % money(credits["total"] - credits["used"]))
    percent = limit_percent(data)
    if percent is not None:
        reset = RESET_NAMES.get(data.get("limit_reset") or "", "period")
        lines.append("Limit (%s): %.0f%% used · %s left" % (
            reset, percent, money(data.get("limit_remaining"))))
    else:
        lines.append("No key limit")
    return "\n".join([header] + lines), "\n".join(lines)


class Widget(Gtk.Window):
    def __init__(self, opts):
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.opts = opts
        self.api_key = resolve_api_key(opts.api_key)
        self.data = None
        self.credits = None
        self.error = None
        self.paused = False
        self._fetching = False
        self._fired_alerts = set()
        self._drag = None
        self._placed = False
        self._last_update = None
        self._icon_color = None
        self._icon_installed = False
        self._icon_warned = False
        self._panel_w = None
        self._tray_backend = None
        self._sni = None
        self._tray_menu = None

        self.set_decorated(False)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        self.set_accept_focus(False)

        screen = Gdk.Screen.get_default()
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        rgba = screen.get_rgba_visual()
        if rgba and not opts.no_transparency:
            self.set_visual(rgba)
            self.set_app_paintable(True)
            self.connect("draw", self._on_draw)

        self._root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._root.get_style_context().add_class("osw-root")
        self.add(self._root)

        self._dot = Gtk.Label()
        self._title = Gtk.Label(label="OpenRouter")
        self._title.get_style_context().add_class("osw-title")
        self._key_label = Gtk.Label()
        self._key_label.get_style_context().add_class("osw-dim")
        self._key_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._key_label.set_max_width_chars(16)
        self._xbtn = Gtk.Button(label="✕")
        self._xbtn.set_relief(Gtk.ReliefStyle.NONE)
        self._xbtn.get_style_context().add_class("osw-btn")
        self._xbtn.set_tooltip_text("Hide widget")
        self._xbtn.connect("clicked", self._toggle_widget)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header.pack_start(self._dot, False, False, 0)
        header.pack_start(self._title, False, False, 0)
        header.pack_start(self._key_label, True, True, 0)
        header.pack_end(self._xbtn, False, False, 0)

        self._body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._footer = Gtk.Label(xalign=0.0)
        self._footer.get_style_context().add_class("osw-dim")
        self._footer.set_line_wrap(True)

        self._root.pack_start(header, False, False, 0)
        self._root.pack_start(self._body, True, True, 0)
        self._root.pack_start(self._footer, False, False, 0)

        self.connect("button-press-event", self._on_press)
        self.connect("motion-notify-event", self._on_motion)
        self.connect("button-release-event", self._on_release)
        self.connect("size-allocate", self._on_size_allocate)
        self.connect("delete-event", self._on_delete)
        self.connect("destroy", Gtk.main_quit)

        self._build_menu()
        self.set_default_size(opts.width, -1)
        self.connect("map-event", self._on_map)
        self._init_tray()
        if self._tray_backend is None:
            self.show_all()
        self._render()
        if self._tray_backend is not None:
            # tray mode: the window stays hidden until summoned from the
            # notification-area icon
            self._sync_showhide_label()

    # -- drawing / placement -------------------------------------------

    def _on_map(self, *_args):
        # The WM places freshly mapped windows itself (often at the
        # cursor); re-dock once it has mapped.
        self._place()

    def _on_draw(self, _widget, cr):
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        return False

    def _on_size_allocate(self, _widget, alloc):
        if self._placed or alloc.width < 20:
            return
        self._placed = True
        self._place()

    def _place(self):
        alloc = self.get_allocation()
        if alloc.width < 20:
            return
        display = Gdk.Display.get_default()
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        geo = monitor.get_geometry()
        corner = self.opts.corner
        if corner == "tray" and self._tray_backend is not None:
            # beside the panel, vertically centered on the tray icon
            y = max(0, min(self.opts.icon_y - alloc.height // 2,
                           geo.height - alloc.height))
            self.move(self._panel_width() + 4, y)
            return
        if corner == "tray":
            corner = "top-right"
        off = self.opts.offset
        x = off if "left" in corner else geo.width - alloc.width - off
        y = off if corner.startswith("top") else geo.height - alloc.height - off
        self.move(x, y)

    def _panel_width(self):
        if self._panel_w is not None:
            return self._panel_w
        width = 24
        try:
            out = subprocess.run(
                ["xdotool", "search", "--name", "LXQt Panel",
                 "getwindowgeometry", "--shell"],
                capture_output=True, text=True, timeout=5,
            ).stdout
            for line in out.splitlines():
                if line.startswith("WIDTH="):
                    width = int(line[len("WIDTH="):])
                    break
        except Exception:  # noqa: BLE001 - fallback width is fine
            pass
        self._panel_w = width
        return width

    # -- interaction -----------------------------------------------------

    def _on_press(self, _widget, event):
        if event.button == 3:
            self._menu.popup_at_pointer(event)
            return True
        if event.button == 1:
            pos = self.get_position()
            self._drag = (event.x_root - pos[0], event.y_root - pos[1])
            return True
        return False

    def _on_motion(self, _widget, event):
        if self._drag and (event.state & Gdk.ModifierType.BUTTON1_MASK):
            nx = event.x_root - self._drag[0]
            ny = event.y_root - self._drag[1]
            self.move(nx, ny)
            return True
        return False

    def _on_release(self, _widget, _event):
        self._drag = None
        return False

    def _on_delete(self, *_args):
        # With a tray icon present, closing the window hides it instead of
        # quitting; Quit lives in the context menu.
        if self._tray_backend is not None:
            self.hide()
            self._sync_showhide_label()
            return True
        return False

    def _tray_activate(self, _item=None):
        # SNI Activate (left-click on the bar icon) lands here.
        self._toggle_widget(None)

    def _toggle_widget(self, _item):
        if self.get_visible():
            self.hide()
        else:
            self.show()  # map-event re-docks it
        self._sync_showhide_label()

    def _sync_showhide_label(self):
        label = "Hide widget" if self.get_visible() else "Show widget"
        self._mi_showhide.set_label(label)
        if self._tray_menu is not None:
            self._tray_menu.set_label("showhide", label)

    def _init_tray(self):
        if self.opts.no_tray:
            return
        # Raw StatusNotifierItem over GDBus: the protocol this panel's
        # tray host speaks, implemented in-process instead of through
        # libappindicator — so Activate (left-click) reaches the widget
        # and the right-click menu is a com.canonical.dbusmenu export.
        if not HAVE_SNI:
            print("tray unavailable: Gio/Dbusmenu missing",
                  file=sys.stderr)
            return
        try:
            self._tray_menu = TrayMenu(self)
            self._sni = StatusNotifierItem(self, self._tray_menu.path)
            self._tray_backend = "sni"
        except Exception as err:  # noqa: BLE001 - tray is best-effort
            self._sni = None
            self._tray_menu = None
            print("tray unavailable: %s" % err, file=sys.stderr)

    def _set_tray_icon(self, color):
        if self._sni is None or self._icon_installed:
            return
        self._icon_installed = True
        self._icon_color = color
        try:
            draw_tray_icon(color, TRAY_ICON_BASE)
            self._sni.set_icon_name(TRAY_ICON_BASE)
        except Exception as err:  # noqa: BLE001
            if not self._icon_warned:
                self._icon_warned = True
                print("tray icon update failed: %s" % err, file=sys.stderr)

    def _build_menu(self):
        self._menu = Gtk.Menu()
        self._mi_showhide = Gtk.MenuItem(label="Hide widget")
        self._mi_refresh = Gtk.MenuItem(label="Refresh now")
        self._mi_pause = Gtk.MenuItem(label="Pause updates")
        self._mi_copy = Gtk.MenuItem(label="Copy summary")
        self._mi_quit = Gtk.MenuItem(label="Quit")
        for item, action in (
            (self._mi_showhide, "showhide"),
            (self._mi_refresh, "refresh"),
            (self._mi_pause, "pause"),
            (self._mi_copy, "copy"),
            (None, None),
            (self._mi_quit, "quit"),
        ):
            if item is None:
                self._menu.append(Gtk.SeparatorMenuItem())
                continue
            item.connect(
                "activate", lambda *_a, act=action: self._menu_action(act))
            self._menu.append(item)
        self._menu.show_all()

    def _menu_action(self, action):
        """Single dispatch point for both the window context menu (Gtk)
        and the tray dbusmenu."""
        if action == "showhide":
            self._toggle_widget(None)
        elif action == "refresh":
            self._poll(force=True)
        elif action == "pause":
            self._toggle_pause(None)
        elif action == "copy":
            self._copy_summary(None)
        elif action == "quit":
            Gtk.main_quit()

    def _toggle_pause(self, _item):
        self.paused = not self.paused
        label = "Resume updates" if self.paused else "Pause updates"
        self._mi_pause.set_label(label)
        if self._tray_menu is not None:
            self._tray_menu.set_label("pause", label)
        self._render()

    def _copy_summary(self, _item):
        if not self.data:
            return
        clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clip.set_text(format_summary(self.data, self.credits), -1)
        clip.store()

    # -- data flow -------------------------------------------------------

    def _poll(self, force=False):
        if (self.paused and not force) or self._fetching:
            return True
        if not self.api_key and not self.opts.mock:
            self.error = (
                "No API key. Set OPENROUTER_API_KEY, pass --api-key, "
                "or write it to %s" % KEY_FILE
            )
            self._render()
            return True
        self._fetching = True
        threading.Thread(target=self._fetch_worker, daemon=True).start()
        return True

    def _fetch_worker(self):
        try:
            if self.opts.mock:
                payload = mock_response()
                credits = mock_credits()
            else:
                payload = fetch_key(self.api_key)
                credits = fetch_credits(self.api_key)
            GLib.idle_add(self._on_data, payload, credits)
        except ApiError as err:
            GLib.idle_add(self._on_error, str(err))
        except Exception as err:  # noqa: BLE001 - keep the widget alive
            GLib.idle_add(self._on_error, "Unexpected error: %s" % err)

    def _on_data(self, payload, credits):
        self._fetching = False
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            self._on_error("Unexpected API response shape")
            return False
        self.data = data
        self.credits = credits
        self.error = None
        self._last_update = datetime.now()
        self._check_alerts(data)
        self._render()
        return False

    def _on_error(self, message):
        self._fetching = False
        self.error = message
        self._render()
        return False

    def _check_alerts(self, data):
        percent = limit_percent(data)
        if percent is None:
            return
        for threshold in sorted(self.opts.alerts):
            if percent >= threshold and threshold not in self._fired_alerts:
                self._fired_alerts.add(threshold)
                body = "%.0f%% of your %s limit used (%s of %s)." % (
                    percent,
                    data.get("limit_reset") or "key",
                    money(limit_percent(data) / 100 * data["limit"]),
                    money(data["limit"]),
                )
                notify(
                    "OpenRouter spend alert",
                    body,
                    urgency="critical" if threshold >= 100 else "normal",
                )
            elif percent < threshold and threshold in self._fired_alerts:
                self._fired_alerts.discard(threshold)

    # -- rendering -------------------------------------------------------

    def _row(self, name, value, color="#eceef4", bold=False):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        name_lbl = Gtk.Label(label=name, xalign=0.0)
        name_lbl.get_style_context().add_class("osw-dim")
        val_lbl = Gtk.Label(xalign=1.0)
        weight = ' weight="bold"' if bold else ""
        val_lbl.set_markup(
            '<span foreground="%s"%s>%s</span>'
            % (color, weight, GLib.markup_escape_text(value))
        )
        row.pack_start(name_lbl, False, False, 0)
        row.pack_end(val_lbl, False, False, 0)
        self._body.pack_start(row, False, False, 0)

    def _sep(self):
        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        sep.get_style_context().add_class("osw-sep")
        self._body.pack_start(sep, False, False, 4)

    def _render(self):
        for child in self._body.get_children():
            child.destroy()

        data = self.data
        percent = limit_percent(data) if data else None

        if data:
            self._key_label.set_markup(
                '<span foreground="#99a0ae">%s</span>'
                % GLib.markup_escape_text(data.get("label") or "API key")
            )
            dot_color = status_color(
                percent if percent is not None else 0, bool(self.error)
            )
        elif self.error:
            self._key_label.set_markup(
                '<span foreground="#99a0ae">not connected</span>'
            )
            dot_color = status_color(0, True)
        else:
            dot_color = "#99a0ae"
        self._dot.set_markup('<span foreground="%s">●</span>' % dot_color)
        self._set_tray_icon(dot_color)
        if self._sni is not None:
            self._sni.set_tooltip(*tray_summary(self.data, self.credits,
                                                self.error))

        if not data:
            warn = Gtk.Label(xalign=0.0)
            warn.set_line_wrap(True)
            warn.set_markup(
                '<span foreground="#ff6b6b">%s</span>'
                % GLib.markup_escape_text(self.error or "Waiting for first update…")
            )
            self._body.pack_start(warn, False, False, 0)
        else:
            self._row("Today", money(data.get("usage_daily")))
            self._row("This week", money(data.get("usage_weekly")))
            self._row("This month", money(data.get("usage_monthly")))
            self._row("All time", money(data.get("usage")), bold=True)
            if self.credits:
                self._row(
                    "Remaining Balance",
                    money(self.credits["total"] - self.credits["used"]),
                )
            self._sep()

            limit = data.get("limit")
            remaining = data.get("limit_remaining")
            if limit:
                reset = RESET_NAMES.get(data.get("limit_reset") or "", "period")
                if remaining is not None and limit > 0:
                    frac = max(0.0, min(1.0, (limit - remaining) / limit))
                    pct = frac * 100.0
                    self._row("Limit (%s)" % reset, money(limit))
                    # full-width progress bar with the percentage at the end
                    bar_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                                      spacing=8)
                    bar = Gtk.ProgressBar()
                    bar.set_fraction(frac)
                    bar.set_show_text(False)
                    bar.set_hexpand(True)
                    bar.get_style_context().add_class("osw-bar")
                    bar.get_style_context().add_class(
                        "osw-bar-" + STATUS_KEYS.get(status_color(pct), "idle")
                    )
                    pct_lbl = Gtk.Label(label="%.0f%%" % pct)
                    pct_lbl.get_style_context().add_class("osw-dim")
                    bar_row.pack_start(bar, True, True, 0)
                    bar_row.pack_end(pct_lbl, False, False, 0)
                    self._body.pack_start(bar_row, False, False, 0)
                    self._row("  remaining", money(remaining),
                              color="#99a0ae")
                else:
                    self._row("Limit (%s)" % reset, money(limit))
            else:
                self._row("Limit", "none (unlimited)", color="#99a0ae")

            fq = data.get("free_model_daily_requests")
            if isinstance(fq, dict) and fq.get("limit"):
                self._row(
                    "Free models (day)",
                    "%s/%s" % (fq.get("used", "?"), fq["limit"]),
                )
            budget = data.get("effective_budget")
            if isinstance(budget, dict) and budget.get("limit_usd"):
                scope = budget.get("scope") or "budget"
                self._row(
                    "Budget (%s)" % scope,
                    "%s / %s" % (money(budget.get("spend_usd")), money(budget.get("limit_usd"))),
                )
            byok = data.get("byok_usage")
            if byok:
                self._row("BYOK spend", money(byok), color="#99a0ae")
            expires = data.get("expires_at")
            if expires:
                self._row("Expires", str(expires)[:10], color="#99a0ae")

        if self.error and data:
            self._footer.set_markup(
                '<span foreground="#ff6b6b">⚠ %s</span>'
                % GLib.markup_escape_text(self.error)
            )
        elif self._last_update:
            suffix = " · paused" if self.paused else " · every %ds" % self.opts.interval
            self._footer.set_markup(
                '<span foreground="#99a0ae">Updated %s%s</span>'
                % (self._last_update.strftime("%H:%M:%S"), suffix)
            )
        else:
            self._footer.set_markup(
                '<span foreground="#99a0ae">Starting…</span>'
            )

        # Rows are rebuilt on every update; newly packed widgets stay
        # hidden until shown again. (Scope to the content box so a
        # tray-hidden window is not accidentally re-shown.)
        self._root.show_all()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="OpenRouter spend & usage applet for X11.",
        epilog=(
            "examples:\n"
            "  openrouter_applet.py                      # poll every 60s, top-right\n"
            "  openrouter_applet.py --interval 300 --corner bottom-right\n"
            "  openrouter_applet.py --alert 50,90 --mock\n"
            "  openrouter_applet.py --once               # print stats and exit\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--api-key", help="OpenRouter API key (else $OPENROUTER_API_KEY or %s)" % KEY_FILE)
    parser.add_argument("--interval", type=int, default=60, metavar="SECONDS",
                        help="poll interval in seconds (default: 60)")
    parser.add_argument("--corner", choices=["tray", "top-left", "top-right", "bottom-left", "bottom-right"],
                        default="tray",
                        help="dock next to the tray icon, or in a screen corner (default: tray)")
    parser.add_argument("--icon-y", type=int, default=950, metavar="PX",
                        help="Y position of the tray icon, used to center the widget beside it (default: 950)")
    parser.add_argument("--offset", type=int, default=36, metavar="PX",
                        help="margin from the screen edge in px (default: 36)")
    parser.add_argument("--width", type=int, default=280, metavar="PX",
                        help="widget width in px (default: 280)")
    parser.add_argument("--alert", default="80,100", metavar="PCT[,PCT...]",
                        help="comma-separated limit percentages that trigger notifications (default: 80,100)")
    parser.add_argument("--no-transparency", action="store_true",
                        help="disable the transparent rounded background")
    parser.add_argument("--no-tray", action="store_true",
                        help="do not create a notification-area (tray) icon")
    parser.add_argument("--mock", action="store_true",
                        help="use fake data instead of calling the API (for testing)")
    parser.add_argument("--once", action="store_true",
                        help="fetch once, print a summary, and exit (no GUI)")
    parser.add_argument("--dump", action="store_true",
                        help="fetch once and print the raw key JSON, then exit")
    opts = parser.parse_args(argv)
    try:
        opts.alerts = sorted({float(a) for a in str(opts.alert).split(",") if a.strip()})
    except ValueError:
        parser.error("--alert expects comma-separated numbers, e.g. 80,100")
    return opts


def main(argv=None):
    opts = parse_args(argv)

    if opts.once or opts.dump:
        try:
            key = resolve_api_key(opts.api_key)
            if not opts.mock and not key:
                print(
                    "error: no API key. Set OPENROUTER_API_KEY, pass --api-key, "
                    "or write it to %s" % KEY_FILE,
                    file=sys.stderr,
                )
                return 1
            if opts.mock:
                payload, credits = mock_response(), mock_credits()
            else:
                payload = fetch_key(key)
                credits = fetch_credits(key)
        except ApiError as err:
            print("error: %s" % err, file=sys.stderr)
            return 1
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            print("error: unexpected API response", file=sys.stderr)
            return 1
        if opts.dump:
            print(json.dumps(data, indent=2))
        else:
            print(format_summary(data, credits))
        return 0

    if Gdk.Display.get_default() is None:
        print("error: no X display available (is DISPLAY set?)", file=sys.stderr)
        return 1

    signal.signal(signal.SIGINT, lambda *_: GLib.idle_add(Gtk.main_quit))
    widget = Widget(opts)
    GLib.timeout_add_seconds(max(5, opts.interval), widget._poll)
    widget._poll()
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
