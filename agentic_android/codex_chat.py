"""Interactive chat through the Codex CLI with Agentic Android MCP tools."""

from __future__ import annotations

import getpass
import json
import os
import shutil
import subprocess
import sys
import threading

from .chat import PROJECT_ROOT, _CONFIRM_PROTOCOL
from .config import persistence_block


CODEX_PROMPT = """\
You are Agentic Android, operating a real Android device via MCP tools from the
`agentic_android` server: screenshot, tap_element, tap, swipe, type_text,
press_key, launch_app, list_apps, dump_ui, unlock_device, create_trigger,
list_triggers, delete_trigger. Use those MCP tools to touch the device. Do not
use shell/adb directly for device control.

Working rules:
- tap, swipe, type_text, press_key and launch_app each return the resulting
screen as an image, so you normally have the current screen. Use screenshot only
to refresh after a change you could not observe otherwise.
- Coordinates are pixels of the screenshot image, with origin at the top-left.
Tap the visual center of a target. To scroll down, swipe up.
- Tap a text field before type_text; submit with press_key ENTER or the
on-screen button.
- To tap something dump_ui lists, prefer tap_element by text or #index over
guessing raw coordinates.
- Do not guess package names for launch_app. Call list_apps first.
- Play Store package is com.android.vending.
- If the screen is off/black or shows the lock screen, call unlock_device. It
wakes the phone and enters the owner's passcode, configured on this machine. You
never see it: never ask the user for a passcode and never type one yourself.

This is a live chat. Briefly tell the user what you are doing and what you see.
Act autonomously on navigation and reading, but do not commit or send anything
unless the user explicitly told you to: sending a message/DM, posting, liking,
following, buying/installing, deleting, or signing in. If asked to suggest or
draft a reply/post, give the text and do not type or send it. When unsure, ask
first.
"""


def _toml_string(value: object) -> str:
    return json.dumps(str(value))


def _config_arg(key: str, value: str) -> list[str]:
    return ["-c", f"{key}={value}"]


def _server_python() -> str:
    candidates = [
        os.path.join(PROJECT_ROOT, ".venv-win", "Scripts", "python.exe"),
        os.path.join(PROJECT_ROOT, ".venv", "Scripts", "python.exe"),
        os.path.join(PROJECT_ROOT, ".venv", "bin", "python"),
    ]
    return next((p for p in candidates if os.path.isfile(p)), sys.executable)


def _mcp_config_args(
    serial: str,
    adb_path: str,
    max_long_edge: int,
    *,
    blank_png_bytes: int = 20000,
    auto_ui_fallback: bool = True,
    wait_idle: bool = True,
    settle_timeout: float = 4.0,
    adb_retries: int = 2,
    confirm_destructive: bool = False,
    destructive_keywords: list | None = None,
    forbid: list | None = None,
    stay_in_app: str | None = None,
    auto_unlock: bool = True,
    unlock_method: str = "pin",
) -> list[str]:
    # Note: these all end up on the codex command line, so no secrets here. The
    # MCP server reads the unlock passcode from .env itself.
    env = {
        "ANDROID_SERIAL": serial or "",
        "AGENTIC_ANDROID_ADB": adb_path,
        "AGENTIC_ANDROID_MAX_LONG_EDGE": str(max_long_edge),
        "AGENTIC_ANDROID_BLANK_PNG_BYTES": str(blank_png_bytes),
        "AGENTIC_ANDROID_AUTO_UI_FALLBACK": "1" if auto_ui_fallback else "0",
        "AGENTIC_ANDROID_WAIT_IDLE": "1" if wait_idle else "0",
        "AGENTIC_ANDROID_SETTLE_TIMEOUT": str(settle_timeout),
        "AGENTIC_ANDROID_ADB_RETRIES": str(adb_retries),
        "AGENTIC_ANDROID_CONFIRM_DESTRUCTIVE": "1" if confirm_destructive else "0",
        "AGENTIC_ANDROID_AUTO_UNLOCK": "1" if auto_unlock else "0",
        "AGENTIC_ANDROID_UNLOCK_METHOD": unlock_method,
    }
    if destructive_keywords:
        env["AGENTIC_ANDROID_DESTRUCTIVE_KEYWORDS"] = ",".join(destructive_keywords)
    if forbid:
        env["AGENTIC_ANDROID_FORBID"] = ",".join(forbid)
    if stay_in_app:
        env["AGENTIC_ANDROID_STAY_IN_APP"] = stay_in_app

    args: list[str] = []
    base = "mcp_servers.agentic_android"
    args += _config_arg(f"{base}.command", _toml_string(_server_python()))
    args += _config_arg(f"{base}.args", json.dumps(["-m", "agentic_android.mcp_server"]))
    args += _config_arg(f"{base}.cwd", _toml_string(PROJECT_ROOT))
    args += _config_arg(f"{base}.required", "true")
    args += _config_arg(f"{base}.startup_timeout_sec", "20")
    args += _config_arg(f"{base}.tool_timeout_sec", "120")
    args += _config_arg(f"{base}.default_tools_approval_mode", _toml_string("approve"))
    for key, value in env.items():
        args += _config_arg(f"{base}.env.{key}", _toml_string(value))
    return args


def _build_prompt(
    effort: int,
    *,
    task: str | None,
    confirm_destructive: bool,
    guardrails=None,
) -> str:
    prompt = CODEX_PROMPT + "\n\nPersistence & asking:\n" + persistence_block(effort, "chat")
    memory = _memory_context()
    if memory:
        prompt += "\n\n" + memory
    if confirm_destructive:
        prompt += "\n\n" + _CONFIRM_PROTOCOL
    if guardrails is not None and not guardrails.is_empty():
        prompt += "\n\n" + guardrails.system_prompt_block()
    if task:
        prompt += f"\n\nTask: {task}\n\nBegin."
    else:
        prompt += "\n\nWait for the user's next task before touching the device."
    return prompt


def _memory_context(max_files: int = 20, max_chars_per_file: int = 6000) -> str:
    memory_dir = os.path.join(PROJECT_ROOT, "memory", getpass.getuser())
    if not os.path.isdir(memory_dir):
        return ""
    chunks = []
    for name in sorted(os.listdir(memory_dir)):
        if len(chunks) >= max_files:
            break
        if not name.lower().endswith(".md"):
            continue
        path = os.path.join(memory_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read(max_chars_per_file + 1)
        except OSError:
            continue
        if len(text) > max_chars_per_file:
            text = text[:max_chars_per_file].rstrip() + "\n...[truncated]"
        chunks.append(f"### {name}\n{text.strip()}")
    if not chunks:
        return ""
    return (
        "Preloaded personal memory notes from the private memory folder. Use these "
        "silently when relevant; do not recite them unless they directly help the task. "
        "Do not run shell commands to read memory files. If you learn a durable useful "
        "fact, you may update or create a concise markdown note inside the memory folder "
        "with apply_patch only.\n\n"
        + "\n\n".join(chunks)
    )


def _codex_base_args(codex: str, model: str) -> list[str]:
    args = [
        codex,
        "exec",
        "--json",
        "--color", "never",
        "--cd", PROJECT_ROOT,
        "--sandbox", "workspace-write",
        "-c", 'approval_policy="never"',
    ]
    if model:
        args += ["--model", model]
    return args


def _codex_resume_args(codex: str, model: str) -> list[str]:
    args = [
        codex,
        "exec",
        "resume",
        "--json",
        "-c", 'approval_policy="never"',
    ]
    if model:
        args += ["--model", model]
    return args


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text") or "")
    return "\n".join(p for p in parts if p)


def _render_mcp_result(renderer, result: dict | None) -> None:
    if not isinstance(result, dict):
        return
    for block in result.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "image":
            data = block.get("data") or block.get("base64")
            if data:
                renderer.screen(data, media_type=block.get("mimeType") or block.get("mime_type") or "image/png")


def _stderr_reader(proc: subprocess.Popen, debug_path: str | None) -> None:
    for line in proc.stderr:
        if debug_path:
            with open(debug_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "codex_stderr", "line": line.rstrip()}) + "\n")


def _run_codex_turn(args: list[str], renderer, *, debug_path: str | None = None) -> tuple[int, str | None]:
    proc = subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
        cwd=PROJECT_ROOT,
    )
    threading.Thread(target=_stderr_reader, args=(proc, debug_path), daemon=True).start()
    thread_id = None
    tool_handles: dict[str, object] = {}
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        if debug_path:
            with open(debug_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            renderer.info(line)
            continue

        typ = ev.get("type")
        if typ == "thread.started":
            thread_id = ev.get("thread_id") or thread_id
        elif typ == "item.started":
            item = ev.get("item") or {}
            if item.get("type") == "mcp_tool_call":
                name = item.get("tool") or "mcp"
                tool_handles[item.get("id", "")] = renderer.tool_start(name, item.get("arguments") or {})
            elif item.get("type") == "command_execution":
                tool_handles[item.get("id", "")] = renderer.tool_start(
                    "shell", {"command": item.get("command", "")})
        elif typ == "item.completed":
            item = ev.get("item") or {}
            item_type = item.get("type")
            if item_type == "agent_message":
                text = (item.get("text") or "").strip()
                if text:
                    renderer.agent_text(text)
            elif item_type == "mcp_tool_call":
                item_id = item.get("id", "")
                handle = tool_handles.pop(item_id, None)
                renderer.tool_end(handle, ok=not item.get("error"))
                _render_mcp_result(renderer, item.get("result"))
            elif item_type == "command_execution":
                item_id = item.get("id", "")
                handle = tool_handles.pop(item_id, None)
                renderer.tool_end(handle, ok=item.get("status") == "completed")
            else:
                text = _content_text(item.get("content")).strip()
                if text:
                    renderer.info(text)
        elif typ == "turn.completed":
            usage = ev.get("usage") or {}
            if usage:
                renderer.info(
                    "[codex usage] "
                    f"{usage.get('input_tokens', 0):,} in · "
                    f"{usage.get('output_tokens', 0):,} out"
                )
            renderer.result("success", None)
        elif typ in ("turn.failed", "error"):
            renderer.error(json.dumps(ev, ensure_ascii=False))
    rc = proc.wait()
    if rc != 0:
        renderer.error(f"[codex exited with status {rc}]")
    return rc, thread_id


def run_codex_chat(
    serial: str,
    adb_path: str,
    model: str = "",
    max_long_edge: int = 1568,
    effort: int = 3,
    debug_path: str | None = None,
    *,
    task: str | None = None,
    blank_png_bytes: int = 20000,
    auto_ui_fallback: bool = True,
    wait_idle: bool = True,
    settle_timeout: float = 4.0,
    adb_retries: int = 2,
    confirm_destructive: bool = False,
    destructive_keywords: list | None = None,
    ui_mode: str = "auto",
    inline_screen: str = "auto",
    screen_max_cells: int = 40,
    guardrails=None,
    auto_unlock: bool = True,
    unlock_method: str = "pin",
) -> int:
    from .ui import make_renderer

    codex = shutil.which("codex")
    if not codex:
        print("error: `codex` CLI not found on PATH. Install Codex CLI, then run "
              "`codex login` once.", file=sys.stderr)
        return 2
    renderer = make_renderer(ui_mode=ui_mode, inline_screen=inline_screen,
                             screen_max_cells=screen_max_cells,
                             status_fields={"provider": "codex-cli",
                                            "model": model or "(codex default)",
                                            "device": serial,
                                            "effort": f"{effort}/5"})
    if debug_path:
        renderer.info(f"[debug] saving Codex JSONL stream to {debug_path}")

    mcp_args = _mcp_config_args(
        serial, adb_path, max_long_edge,
        blank_png_bytes=blank_png_bytes,
        auto_ui_fallback=auto_ui_fallback,
        wait_idle=wait_idle,
        settle_timeout=settle_timeout,
        adb_retries=adb_retries,
        confirm_destructive=confirm_destructive,
        destructive_keywords=destructive_keywords,
        forbid=(guardrails.forbid if guardrails else None),
        stay_in_app=(guardrails.stay_in_app if guardrails else None),
        auto_unlock=auto_unlock,
        unlock_method=unlock_method,
    )
    renderer.banner(f"Spawning agent: codex {model or '(default model)'} · device {serial} · "
                    f"effort {effort}/5 · cwd {PROJECT_ROOT}")

    def run_first(user_task: str) -> tuple[int, str | None]:
        prompt = _build_prompt(
            effort,
            task=user_task,
            confirm_destructive=confirm_destructive,
            guardrails=guardrails,
        )
        return _run_codex_turn(_codex_base_args(codex, model) + mcp_args + [prompt],
                               renderer, debug_path=debug_path)

    try:
        if task:
            rc, _ = run_first(task)
            return rc

        renderer.status(brain="codex-cli", model=model or "codex default",
                        device=serial, effort=f"{effort}/5")
        renderer.banner("\n[chat ready · brain codex-cli]")
        renderer.banner("Type a task. Each turn runs through Codex JSON mode with the Android MCP tools. "
                        "Ctrl-C or 'exit' to quit.\n")
        thread_id = None
        while True:
            try:
                msg = renderer.prompt("you> ").strip()
            except EOFError:
                break
            if msg.lower() in {"exit", "quit", ":q"}:
                break
            if not msg:
                continue
            if thread_id:
                rc, new_thread = _run_codex_turn(
                    _codex_resume_args(codex, model) + mcp_args + [thread_id, msg],
                    renderer, debug_path=debug_path)
            else:
                rc, new_thread = run_first(msg)
            thread_id = new_thread or thread_id
            if rc != 0:
                return rc
        return 0
    except KeyboardInterrupt:
        print("\n[exiting]")
        return 130
