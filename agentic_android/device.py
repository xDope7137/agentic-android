"""Higher-level device view: screenshots (optionally downscaled) and input
with coordinate translation back to real device pixels.

Claude is shown the (possibly downscaled) screenshot and works in that image's
coordinate space. `scale` maps those coordinates back to physical pixels so
taps land where Claude intended.

This layer is shared by both execution paths (the API agent loop in agent.py and
the claude-cli MCP server), so the "Reliable Runs" safety net lives here:
  * blank/black screenshot detection + automatic UI-tree fallback (`observe`)
  * settle-until-idle waiting instead of a blind fixed sleep (`wait_until_idle`)
  * a destructive-action classifier for the confirmation gate (`is_destructive`)
"""

from __future__ import annotations

import base64
import hashlib
import io
import re
import time

try:  # defusedxml hardens against XXE / billion-laughs; stdlib fallback is fine
    from defusedxml.ElementTree import fromstring as _xml_fromstring  # type: ignore
except Exception:  # pragma: no cover - optional dependency
    from xml.etree.ElementTree import fromstring as _xml_fromstring

from .adb import ADB, ADBError

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")

try:  # Pillow is optional — only needed to downscale large screenshots.
    from PIL import Image

    _HAVE_PIL = True
except Exception:  # pragma: no cover - import guard
    _HAVE_PIL = False


# Labels that match one of these (case-insensitive) are treated as high-risk by
# the confirmation gate. Override per-deployment via [agent].destructive_keywords.
DEFAULT_DESTRUCTIVE = (
    "uninstall", "delete", "factory reset", "erase", "buy", "purchase",
    "place order", "pay", "checkout", "confirm payment", "subscribe",
    "unfollow", "deactivate", "log out", "sign out",
)

# How many times the configured passcode may be typed in one process. Android
# escalates on repeated wrong entries (long lockouts, and a wipe on devices with
# "auto factory reset" enabled), so a wrong passcode must fail loudly and stop
# rather than retry forever.
MAX_PASSCODE_ATTEMPTS = 3


def _png_size(data: bytes) -> tuple[int, int]:
    """Read width/height from a PNG's IHDR chunk without decoding the image."""
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG screenshot")
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    return width, height


def _is_blank_png(data: bytes, byte_threshold: int) -> bool:
    """Heuristic "dead screen" detector.

    Primary signal is PIL-free: a solid/black screen compresses to a tiny PNG
    (~6 KB observed) while a real screen is hundreds of KB, so a PNG smaller than
    `byte_threshold` is suspect. When Pillow is available, a suspect PNG is
    confirmed only if its pixels are near-uniform (low variance) — so a small but
    genuinely detailed dark screen isn't a false positive. Large PNGs never touch
    PIL. Set `byte_threshold <= 0` to disable detection entirely.
    """
    if byte_threshold <= 0:
        return False
    if len(data) >= byte_threshold:
        return False
    if not _HAVE_PIL:
        return True  # PIL-free: trust the size heuristic
    try:
        img = Image.open(io.BytesIO(data)).convert("L").resize((32, 32))
        px = list(img.getdata())
        mean = sum(px) / len(px)
        var = sum((p - mean) ** 2 for p in px) / len(px)
        return var < 5.0  # near-uniform ⇒ genuinely blank
    except Exception:
        return True  # an undecodable tiny PNG is as good as dead


def is_destructive(label: str | None, keywords) -> str | None:
    """Return the matched high-risk keyword if `label` looks destructive, else None."""
    if not label:
        return None
    low = label.lower()
    return next((k for k in keywords if k in low), None)


class Device:
    def __init__(self, adb: ADB | None = None, max_long_edge: int = 1568,
                 settle: float = 0.8, blank_png_bytes: int = 20000,
                 auto_ui_fallback: bool = True, wait_idle: bool = True,
                 settle_timeout: float = 4.0, destructive_keywords=DEFAULT_DESTRUCTIVE,
                 passcode: str = "", unlock_method: str = "pin", auto_unlock: bool = True):
        self.adb = adb or ADB()
        self.max_long_edge = max_long_edge
        self.settle = settle
        self.blank_png_bytes = blank_png_bytes
        self.auto_ui_fallback = auto_ui_fallback
        self.wait_idle = wait_idle
        self.settle_timeout = settle_timeout
        self.destructive_keywords = tuple(destructive_keywords)
        # unlocking — the passcode comes from the environment (.env), never from
        # the model, and is never printed, logged or put in a tool result.
        self.passcode = (passcode or "").strip()
        self.unlock_method = unlock_method if unlock_method in ("pin", "password") else "pin"
        self.auto_unlock = auto_unlock
        self._passcode_attempts = 0
        self._unlock_checked = False
        # scale = shown_image_pixels / real_device_pixels  (<= 1.0)
        self.scale = 1.0
        # elements from the most recent ui_elements(): [{index,label,id,cx,cy,...}]
        self._last_elements: list[dict] = []

    # -- lock screen --------------------------------------------------------

    def lock_state(self) -> dict:
        """{'on': bool|None, 'locked': bool|None} — is the screen awake, and is
        the keyguard in the way? None means "couldn't tell on this device"."""
        return self.adb.screen_state()

    def unlock(self, state: dict | None = None) -> dict:
        """Wake the device and get past the lock screen.

        Returns {"ok", "on", "locked", "note"} — `note` is a human/model-readable
        explanation and never contains the passcode. The sequence is: wake, swipe
        the keyguard curtain away (enough on a swipe-only lock), then type the
        configured passcode. Unknown lock state is treated as "do nothing": typing
        a passcode into a screen that isn't the keyguard would leak it into an app.
        """
        st = state or self.lock_state()
        if not st["on"]:  # asleep, or a device that won't tell us — WAKEUP is a no-op if awake
            self.adb.wake()
            time.sleep(0.6)
            st = self.lock_state()

        def result(ok: bool, note: str) -> dict:
            return {"ok": ok, "on": st.get("on"), "locked": st.get("locked"), "note": note}

        if st["locked"] is False:
            return result(True, "Device is awake and unlocked.")
        if st["locked"] is None:
            return result(False, "Couldn't read the lock state of this device — not "
                                 "attempting an unlock. Wake/unlock the phone by hand.")

        self.adb.dismiss_keyguard()  # a non-secure keyguard is gone after this
        time.sleep(0.5)
        st = self.lock_state()
        if st["locked"] is False:
            return result(True, "Unlocked (swipe-only lock screen).")

        if not self.passcode:
            return result(False, "Device is locked and no passcode is configured. Set "
                                 "AGENTIC_ANDROID_PASSCODE in .env to let the agent unlock it.")
        while self._passcode_attempts < MAX_PASSCODE_ATTEMPTS:
            self._passcode_attempts += 1
            try:
                self.adb.enter_passcode(self.passcode, self.unlock_method)
            except ADBError as exc:
                return result(False, f"Couldn't enter the passcode: {exc}")
            self.wait_until_idle(timeout=3.0)
            st = self.lock_state()
            if st["locked"] is False:
                self._passcode_attempts = 0  # it worked; forget earlier misses
                return result(True, "Unlocked with the configured passcode.")
            if self._passcode_attempts >= MAX_PASSCODE_ATTEMPTS:
                break
            self.adb.dismiss_keyguard()  # bring the entry pad back up and retry
            time.sleep(0.5)
        return result(False, "Still locked after entering the configured passcode "
                             f"({self._passcode_attempts} attempt(s)). Not trying again — "
                             "repeated wrong entries lock the device out. Check "
                             "AGENTIC_ANDROID_PASSCODE and the unlock method (pin/password).")

    def ensure_unlocked(self) -> dict | None:
        """Unlock only if auto-unlock is on and the device actually needs it.
        Returns the unlock result, or None when nothing was attempted."""
        if not self.auto_unlock:
            return None
        self._unlock_checked = True
        st = self.lock_state()
        if st["on"] and st["locked"] is False:
            return None
        return self.unlock(st)

    def _auto_unlock_once(self) -> None:
        """First look at the screen in a session: wake and unlock the phone so the
        agent doesn't start its run staring at a lock screen. Best-effort."""
        if self._unlock_checked or not self.auto_unlock:
            return
        try:
            self.ensure_unlocked()
        except ADBError:
            self._unlock_checked = True  # device trouble — let the normal path report it

    # -- screen -------------------------------------------------------------

    def screenshot(self) -> dict:
        """Capture the screen.

        Returns a dict with base64 PNG `data`, the `width`/`height` of the image
        Claude will see, and a `blank` flag (True if the capture looks dead/black).
        Updates `self.scale` for coordinate mapping.
        """
        png = self.adb.screencap()
        try:
            ow, oh = _png_size(png)
        except ValueError as exc:
            # A screen that's off or still waking hands back a truncated buffer
            # instead of a PNG. Report it as an ADBError like any other device
            # failure, so callers (and `observe`, which retries after unlocking)
            # handle it on the normal path instead of blowing up mid-turn.
            raise ADBError(f"screencap returned {len(png)} bytes that aren't a PNG — "
                           "the screen is probably off; wake/unlock the device") from exc
        blank = _is_blank_png(png, self.blank_png_bytes)  # on the ORIGINAL bytes
        long_edge = max(ow, oh)

        if self.max_long_edge and long_edge > self.max_long_edge and _HAVE_PIL:
            scale = self.max_long_edge / long_edge
            img = Image.open(io.BytesIO(png)).convert("RGB")
            img = img.resize((round(ow * scale), round(oh * scale)), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            png = buf.getvalue()
            self.scale = scale
            w, h = img.size
        else:
            # No resize (small enough, or Pillow unavailable). 1:1 coordinates.
            self.scale = 1.0
            w, h = ow, oh

        return {
            "data": base64.standard_b64encode(png).decode("ascii"),
            "width": w,
            "height": h,
            "blank": blank,
        }

    def _try_screenshot(self) -> dict | None:
        """`screenshot()` but None instead of an error, for paths that have a
        fallback (unlock and retry, or read the UI tree)."""
        try:
            return self.screenshot()
        except ADBError:
            return None

    def observe(self, vision: bool = True) -> dict:
        """The current screen as the model should perceive it, with a dead-screen
        safety net. Returns {"text", "image"|None, "blank"}.

        Text mode returns the element list (already image-free). Vision mode
        returns the screenshot; if it comes back blank/black and `auto_ui_fallback`
        is on, the returned text becomes the UI element list (a note + the parsed
        elements) so the model isn't stranded on a black image. `ui_elements()`
        also repopulates `_last_elements`, so `tap_element` keeps working.

        A sleeping/locked phone is handled here too: the first observation of a
        session wakes and unlocks it, and later on a blank capture (what a screen
        that went to sleep mid-run looks like) triggers one unlock + retry.
        """
        self._auto_unlock_once()
        if not vision:
            return {"text": self.ui_elements(), "image": None, "blank": False}
        shot = self._try_screenshot()
        if (shot is None or shot["blank"]) and self.auto_unlock:
            res = self.ensure_unlocked()
            if res and res["ok"]:
                shot = self._try_screenshot() or shot
        if shot is None:
            raise ADBError("couldn't capture the screen — the device is asleep or locked "
                           "and it couldn't be unlocked (see unlock_device).")
        out = {"text": f"Screen {shot['width']}x{shot['height']} px.",
               "image": shot["data"], "blank": shot["blank"]}
        if shot["blank"] and self.auto_ui_fallback:
            out["text"] = (
                "Screenshot came back blank/black — the screen is off/locked, or this "
                "surface can't be captured as an image (a protected or not-yet-rendered "
                "view). If the phone looks locked, call unlock_device. Otherwise read the "
                "screen from the UI element list below and act with tap_element:\n"
                + self.ui_elements()
            )
        return out

    def ui_xml(self) -> str:
        return self.adb.ui_dump()

    def foreground_app(self) -> str | None:
        """Package name of the app currently in the foreground (or None)."""
        return self.adb.foreground_package()

    def foreground_activity(self) -> str | None:
        """Full 'pkg/activity' component in the foreground (or None)."""
        return self.adb.top_activity()

    def list_apps(self, name_filter: str | None = None, launchable_only: bool = True,
                  limit: int = 200) -> str:
        """Installed app package names (for use with launch_app), optionally
        filtered by a case-insensitive substring like 'clock'."""
        scope = "launchable apps"
        pkgs = self.adb.launchable_packages() if launchable_only else []
        if not pkgs:
            pkgs = self.adb.list_packages()
            scope = "packages"
        if name_filter:
            f = name_filter.lower()
            pkgs = [p for p in pkgs if f in p.lower()]
        total = len(pkgs)
        if not pkgs:
            return f"No {scope}" + (f" match '{name_filter}'." if name_filter else " found.")
        head = (f"{total} {scope}" + (f" matching '{name_filter}'" if name_filter else "")
                + (f" (showing first {limit})" if total > limit else "") + ":\n")
        return head + "\n".join(pkgs[:limit])

    def ui_elements(self, max_items: int = 150) -> str:
        """Text view of the screen for models that can't see images: a numbered
        list of on-screen elements with a tap point @(x,y) in device pixels.

        Built from the uiautomator hierarchy (the DopeGram approach). Coordinates
        are real device pixels, so in text mode the screen is never downscaled and
        taps use these coordinates directly.
        """
        try:
            root = _xml_fromstring(self.ui_xml())
        except Exception:
            return "(could not parse the UI tree)"

        self.scale = 1.0  # text mode: no image scaling, coords are device pixels
        self._last_elements = []
        lines: list[str] = []
        sw = sh = 0
        idx = 0
        for node in root.iter("node"):
            a = node.attrib
            text = (a.get("text") or "").strip()
            desc = (a.get("content-desc") or "").strip()
            clickable = a.get("clickable") == "true"
            scrollable = a.get("scrollable") == "true"
            editable = a.get("class", "").endswith("EditText")
            m = _BOUNDS_RE.match(a.get("bounds", ""))
            if not m:
                continue
            x1, y1, x2, y2 = map(int, m.groups())
            sw, sh = max(sw, x2), max(sh, y2)
            if not (text or desc or clickable or scrollable or editable):
                continue
            cls = a.get("class", "").split(".")[-1] or "View"
            label = text or desc
            rid = a.get("resource-id", "").split("/")[-1]
            cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
            self._last_elements.append({"index": idx, "label": label, "id": rid,
                                        "cx": cx, "cy": cy, "clickable": clickable})
            flags = []
            if clickable:
                flags.append("tap")
            if editable:
                flags.append("input")
            if scrollable:
                flags.append("scroll")
            if a.get("selected") == "true":
                flags.append("selected")
            parts = [f"#{idx}", f"[{cls}]"]
            if label:
                parts.append(f'"{label[:50]}"')
            if rid:
                parts.append(f"id={rid}")
            parts.append(f"@({cx},{cy})")
            if flags:
                parts.append("[" + ",".join(flags) + "]")
            lines.append(" ".join(parts))
            idx += 1
            if idx >= max_items:
                lines.append("…(more elements truncated)")
                break

        if not lines:
            return "(no interactable elements found on screen)"
        header = (f"Screen {sw}x{sh}px — {idx} elements. Tap with the @(x,y) point. "
                  "Flags: tap=clickable, input=text field, scroll=scrollable.\n")
        return header + "\n".join(lines)

    # -- waiting ------------------------------------------------------------

    def _screen_sig(self) -> str | None:
        """A cheap signature of the current screen (hash of a screencap). Used to
        detect when the screen has stopped changing. screencap is much faster than
        a uiautomator dump on real devices (~0.5s vs ~2s), so polling stays snappy.
        Returns None if it can't be read, which counts as "not yet stable"."""
        try:
            return hashlib.sha1(self.adb.screencap()).hexdigest()
        except Exception:
            return None

    def wait_until_idle(self, *, timeout: float | None = None,
                        poll: float = 0.25, stable_needed: int = 2) -> bool:
        """Block until the screen is stable (N consecutive identical signatures)
        or `timeout` elapses. Returns True if it settled, False on timeout. Uses a
        fast screencap hash, so a constantly-animating screen (e.g. a video) won't
        settle — that's why it's capped, so it can never hang the agent."""
        timeout = self.settle_timeout if timeout is None else timeout
        deadline = time.monotonic() + timeout
        last = None
        stable = 0
        time.sleep(min(poll, 0.2))  # let the just-issued action begin to take effect
        while time.monotonic() < deadline:
            sig = self._screen_sig()
            if sig is not None and sig == last:
                stable += 1
                if stable >= stable_needed:
                    return True
            else:
                stable = 0
            last = sig
            time.sleep(poll)
        return False

    def _settle(self, *, timeout: float | None = None) -> None:
        if self.wait_idle:
            self.wait_until_idle(timeout=timeout)
        else:
            time.sleep(self.settle)

    # -- input (coords are in shown-image space) ----------------------------

    def _to_device(self, x: int, y: int) -> tuple[int, int]:
        if self.scale == 1.0:
            return int(x), int(y)
        return round(x / self.scale), round(y / self.scale)

    def tap(self, x: int, y: int) -> None:
        dx, dy = self._to_device(x, y)
        self.adb.tap(dx, dy)
        self._settle()

    def resolve_element(self, index: int | None = None, text: str | None = None) -> dict:
        """Find (without tapping) an element from the latest element list by its
        #index or by its text/label (case-insensitive substring). Returns the
        element. Pure lookup so callers (e.g. the confirmation gate) can inspect
        a target's label before acting."""
        elements = self._last_elements
        if not elements:
            self.ui_elements()  # refresh (e.g. in vision mode where it wasn't built)
            elements = self._last_elements
        if index is not None:
            target = next((e for e in elements if e["index"] == int(index)), None)
            if target is None:
                rng = f"0..{len(elements) - 1}" if elements else "none"
                raise ADBError(f"no element #{index} on screen (valid: {rng})")
            return target
        if text:
            t = text.lower()
            matches = [e for e in elements
                       if t in (e["label"] or "").lower() or t in (e["id"] or "").lower()]
            pool = [e for e in matches if e["clickable"]] or matches
            if not pool:
                raise ADBError(f"no element matching text {text!r} on screen")
            return pool[0]
        raise ADBError("tap_element needs an index or text")

    def tap_element(self, index: int | None = None, text: str | None = None) -> dict:
        """Tap an element from the latest element list by its #index or by its
        text/label. More reliable than raw coordinates — no arithmetic for the
        model. Returns the element tapped."""
        target = self.resolve_element(index=index, text=text)
        self.adb.tap(target["cx"], target["cy"])  # _last_elements coords are device px
        self._settle()
        return target

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        a = self._to_device(x1, y1)
        b = self._to_device(x2, y2)
        self.adb.swipe(a[0], a[1], b[0], b[1], duration_ms)
        self._settle()

    def type_text(self, text: str) -> None:
        self.adb.input_text(text)
        self._settle()

    def key(self, keycode: str) -> None:
        self.adb.key(keycode)
        self._settle()

    def launch_app(self, package: str) -> str:
        out = self.adb.launch_app(package)
        # App cold-start can be slow; wait longer for it to render (idle) or fall
        # back to a fixed minimum when polling is disabled.
        if self.wait_idle:
            self.wait_until_idle(timeout=max(self.settle_timeout, 6.0))
        else:
            time.sleep(max(self.settle, 1.5))
        return out
