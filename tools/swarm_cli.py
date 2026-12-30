#!/usr/bin/env python3
"""SwarmForge Lite multi-agent task board CLI (`sf swarm ...`).

Provides the full `dsh-swarm` workflow over pure stdlib + Markdown rules so
DeepSeek `planner-lead` inside `dsh web` can coordinate parallel `dsh` headless
workers with a live SSE Task Board Web UI — zero MCP server required.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

_TOOLS = Path(__file__).resolve().parent
PACK = _TOOLS.parent
for _candidate in (_TOOLS / "shared", _TOOLS):
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

import packconfig
from swarm.board import DEFAULT_CHANNEL, format_post_line
from swarm.diagnostics import format_diagnosis_text
from swarm.manager import SwarmManager
from swarm.store import SwarmStore, default_swarm_home
from swarm.watch import serve_watch

SUBCOMMANDS = (
    "title",
    "models",
    "add",
    "post",
    "read",
    "wait",
    "status",
    "logs",
    "model",
    "channel",
    "resource",
    "kill",
    "reset",
    "roster",
    "swarms",
    "diagnose",
    "export",
    "archive",
    "steer",
    "wake-in",
    "timers",
    "rotate",
    "ticker",
    "watch",
)


def _err(detail: str, *, expected: str, next_cmd: str) -> int:
    print(
        packconfig.format_cli_error(
            "swarm",
            detail,
            expected=expected,
            next_cmd=next_cmd,
        ),
        file=sys.stderr,
    )
    return 2


def _emit(data: Any, *, as_json: bool, text: str) -> int:
    if as_json:
        print(json.dumps(data, indent=2))
    else:
        print(text)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sf.py swarm",
        description="Coordinate parallel dsh workers on a shared task board with live SSE Web UI.",
    )
    parser.add_argument(
        "--home",
        default="",
        help="override swarm board storage dir (default: SWARM_BOARD_HOME or <PACK>/tmp/swarm)",
    )
    parser.add_argument(
        "--dsh-home",
        default="",
        help="override DSH_HOME for model discovery (default: $DSH_HOME or ~/.dsh)",
    )
    parser.add_argument(
        "--swarm",
        default="",
        help="target a specific swarm id instead of the active one (read logs of older swarms)",
    )
    sub = parser.add_subparsers(dest="command")

    p_title = sub.add_parser("title", help="set the active swarm title")
    p_title.add_argument("text", help="short swarm title")
    p_title.add_argument("--json", action="store_true")

    p_models = sub.add_parser("models", help="list discovered dsh models (redacts secrets)")
    p_models.add_argument("--all", action="store_true")
    p_models.add_argument("--json", action="store_true")

    p_add = sub.add_parser("add", help="spawn one or more dsh headless workers")
    p_add.add_argument(
        "name",
        nargs="?",
        default="auto",
        help="distinct worker callsign (e.g. knox, vera, dante) or omit/'auto' to auto-pick",
    )
    p_add.add_argument("--brief", required=True, help="assignment brief for the worker")
    p_add.add_argument("--role", default="", help="short role description")
    p_add.add_argument("--model", default="", help="provider/model[:effort]")
    p_add.add_argument(
        "--workspace",
        default="inherit",
        choices=("inherit", "share", "branch"),
        help="inherit cwd or isolate in a git worktree (share/branch)",
    )
    p_add.add_argument("--cwd", default="", help="target repository or working directory")
    p_add.add_argument("--base-ref", default="HEAD", help="git ref for worktree creation")
    p_add.add_argument("--wb", default="", help="bind worker natively to an existing SwarmForge MVCC workbench id")
    p_add.add_argument("--project", default="", help="SwarmForge project key (used with --wb for brief minting)")
    p_add.add_argument(
        "--permission-mode",
        default="danger-full-access",
        help="dsh permission mode (read-only, workspace-write, danger-full-access; default: danger-full-access)",
    )
    p_add.add_argument("--channel", action="append", default=[], help="channel to subscribe/post")
    p_add.add_argument("--n", type=int, default=1, help="spawn N identical workers (<name>-1..N)")
    p_add.add_argument("--task", action="append", default=[], help="per-worker slice (repeatable)")
    p_add.add_argument("--fork", default="", help="include recent context from an existing worker")
    p_add.add_argument("--json", action="store_true")

    p_post = sub.add_parser("post", help="post a message to the board and wake @mentioned workers")
    p_post.add_argument("text", help="message text (use @name, @group, @#channel, @all)")
    p_post.add_argument("--channel", default=DEFAULT_CHANNEL)
    p_post.add_argument(
        "--from",
        dest="from_name",
        default=os.environ.get("SWARM_WORKER") or "coordinator",
        help="post author (defaults to $SWARM_WORKER for workers, else coordinator)",
    )
    p_post.add_argument(
        "--hop",
        type=int,
        default=int(os.environ.get("SWARM_HOP") or 0),
        help="current hop depth (defaults to $SWARM_HOP for workers, else 0)",
    )
    p_post.add_argument("--json", action="store_true")

    p_read = sub.add_parser("read", help="read board posts since a sequence number")
    p_read.add_argument("--since", type=int, default=0)
    p_read.add_argument("--channel", default="*")
    p_read.add_argument("--limit", type=int, default=100)
    p_read.add_argument("--json", action="store_true")

    p_wait = sub.add_parser("wait", help="wait for new board posts or all workers idle")
    p_wait.add_argument("--since", type=int, default=0)
    p_wait.add_argument("--timeout", type=float, default=110.0)
    p_wait.add_argument("--until-idle", action="store_true")
    p_wait.add_argument("--channel", default="*")
    p_wait.add_argument("--json", action="store_true")

    p_status = sub.add_parser("status", help="show active swarm status, workers, and metrics")
    p_status.add_argument("--json", action="store_true")

    p_logs = sub.add_parser("logs", help="inspect tail of a worker's JSONL event stream")
    p_logs.add_argument("name", help="worker name")
    p_logs.add_argument("--tail", type=int, default=40)
    p_logs.add_argument("--errors", action="store_true", help="show error/timeout events only")
    p_logs.add_argument("--json", action="store_true")

    p_model = sub.add_parser("model", help="switch a worker/group/all model")
    p_model.add_argument("name", help="worker name, group prefix, or all")
    p_model.add_argument("model_spec", help="provider/model[:effort]")
    p_model.add_argument("--resume", action="store_true", help="resume waiting/stopped workers")
    p_model.add_argument("--json", action="store_true")

    p_ch = sub.add_parser("channel", help="manage board channels")
    p_ch.add_argument(
        "op",
        choices=("create", "list", "subscribe", "unsubscribe", "archive"),
    )
    p_ch.add_argument("channel", nargs="?", default="")
    p_ch.add_argument("--topic", default="")
    p_ch.add_argument("--worker", default="", help="worker name, group, or all")
    p_ch.add_argument("--json", action="store_true")

    p_res = sub.add_parser("resource", help="manage GPU/CPU compute board slots and queues")
    p_res.add_argument(
        "op",
        nargs="?",
        default="list",
        choices=("list", "define", "remove", "request", "grant", "release", "cancel"),
    )
    p_res.add_argument("slot", nargs="?", default="", help="slot id (e.g. gpu, cpu, gpu-0)")
    p_res.add_argument("--kind", default="gpu", choices=("gpu", "cpu", "other"))
    p_res.add_argument("--label", default="")
    p_res.add_argument("--worker", default="", help="worker name")
    p_res.add_argument("--task", default="", help="short task description")
    p_res.add_argument("--priority", default="normal", choices=("high", "normal", "low"))
    p_res.add_argument("--eta", type=int, default=None, help="estimated hold seconds")
    p_res.add_argument("--force", action="store_true")
    p_res.add_argument("--handoff", action="store_true", help="grant & wake next queued worker on release")
    p_res.add_argument("--wake", action="store_true", help="post @worker [resource-granted] on grant")
    p_res.add_argument("--channel", default=DEFAULT_CHANNEL)
    p_res.add_argument("--json", action="store_true")

    p_kill = sub.add_parser("kill", help="terminate a worker/group/all and remove managed worktrees")
    p_kill.add_argument("name", help="worker name, group prefix, or all")
    p_kill.add_argument("--json", action="store_true")

    p_reset = sub.add_parser("reset", help="start a fresh active swarm (preserves old history)")
    p_reset.add_argument("--title", default="")
    p_reset.add_argument("--cwd", default="")
    p_reset.add_argument("--json", action="store_true")

    p_roster = sub.add_parser(
        "roster", help="list who is in the room (active workers and what they are running)"
    )
    p_roster.add_argument("--json", action="store_true")

    p_swarms = sub.add_parser("swarms", help="list all swarms (including archived ones) and their logs")
    p_swarms.add_argument("--json", action="store_true")

    p_diag = sub.add_parser("diagnose", help="summarize issues, error logs, and file paths for a swarm")
    p_diag.add_argument("--worker", default="", help="limit to one worker")
    p_diag.add_argument("--json", action="store_true")

    p_export = sub.add_parser("export", help="archive all logs/state for a swarm (alias: archive)")
    p_export.add_argument("--out", default="", help="destination root dir (default: <home>/archive/)")
    p_export.add_argument("--no-session", action="store_true", help="skip copying DSH session .zstd logs")
    p_export.add_argument("--json", action="store_true")
    p_archive = sub.add_parser("archive", help="alias for export")
    p_archive.add_argument("--out", default="", help="destination root dir (default: <home>/archive/)")
    p_archive.add_argument("--no-session", action="store_true", help="skip copying DSH session .zstd logs")
    p_archive.add_argument("--json", action="store_true")

    p_steer = sub.add_parser(
        "steer", help="interrupt a working worker's turn so queued tutor/steer messages are read now"
    )
    p_steer.add_argument("name", help="worker name")
    p_steer.add_argument("--message", default="", help="steer/tutor message (auto-mentions the worker)")
    p_steer.add_argument("--channel", default="main")
    p_steer.add_argument(
        "--from",
        dest="from_name",
        default=os.environ.get("SWARM_WORKER") or "coordinator",
        help="post author (defaults to $SWARM_WORKER for workers, else coordinator)",
    )
    p_steer.add_argument("--wait", type=float, default=3.0, help="seconds to wait for the turn to yield")
    p_steer.add_argument("--json", action="store_true")

    p_rotate = sub.add_parser(
        "rotate",
        help="detach a worker from its current DSH session (old log kept); next wake starts a fresh context with the initial brief",
    )
    p_rotate.add_argument("worker", help="worker name")
    p_rotate.add_argument("--json", action="store_true")

    p_wake = sub.add_parser(
        "wake-in", help="schedule a real wake for a worker after N seconds (fired by ticker; shown on dashboard)"
    )
    p_wake.add_argument("worker", help="worker name")
    p_wake.add_argument("seconds", type=float, help="delay in seconds (>0, <=86400)")
    p_wake.add_argument("--message", default="", help="message delivered with the timer wake")
    p_wake.add_argument("--channel", default="main")
    p_wake.add_argument("--json", action="store_true")

    p_timers = sub.add_parser("timers", help="list scheduled wake-in timers and remaining seconds")
    p_timers.add_argument("--json", action="store_true")

    p_ticker = sub.add_parser(
        "ticker", help="dispatch wake-in timers and periodically wake a watcher worker (e.g. sentinel)"
    )
    p_ticker.add_argument("--worker", default="sentinel", help="watcher worker name (default: sentinel)")
    p_ticker.add_argument("--interval", type=float, default=90.0, help="watcher tick interval seconds (0 = timers only)")
    p_ticker.add_argument("--poll", type=float, default=2.0, help="timer dispatch poll interval seconds")
    p_ticker.add_argument("--channel", default=os.environ.get("SWARM_TICK_CHANNEL") or "main")
    p_ticker.add_argument("--message", default="", help="override the tick message")
    p_ticker.add_argument("--once", action="store_true", help="fire due timers, tick once, and exit")
    p_ticker.add_argument("--include-busy", action="store_true", help="tick even while the watcher is working")
    p_ticker.add_argument(
        "--always",
        action="store_true",
        help="tick on every interval even when nothing changed (default: only on state change; avoids no-op watcher turns)",
    )
    p_ticker.add_argument("--json", action="store_true")

    p_watch = sub.add_parser("watch", help="start the live SSE Task Board Web UI server")
    p_watch.add_argument("--host", default=os.environ.get("HOST") or "127.0.0.1")
    p_watch.add_argument("--port", type=int, default=int(os.environ.get("PORT") or 4177))
    p_watch.add_argument("--worker", default="", help="pre-select a worker in the UI")
    p_watch.add_argument(
        "--operator-name",
        default="",
        help="author name for Taskboard chat posts (default: $SWARM_OPERATOR_NAME or 'operator')",
    )
    p_watch.add_argument(
        "--operator-role",
        default="",
        help="role pill shown next to the operator name (default: $SWARM_OPERATOR_ROLE or 'Operator')",
    )

    return parser


def _format_activity(activity: list[dict[str, Any]] | None) -> list[str]:
    lines: list[str] = []
    if activity:
        lines.append("  running:")
        for a in activity:
            kind = str(a.get("kind") or "cpu").upper()
            lines.append(f"    - @{a.get('worker')} [{kind}] {a.get('task') or '(command)'}")
            cmd = " ".join(str(a.get("command") or "").split())[:160]
            if cmd:
                lines.append(f"        $ {cmd}")
    return lines


def _format_resources(
    slots: list[dict[str, Any]], activity: list[dict[str, Any]] | None = None
) -> str:
    if not slots:
        text = "compute: (no slots defined)"
        return "\n".join([text, *_format_activity(activity)])
    lines = ["compute:"]
    cpu_running = [a for a in (activity or []) if a.get("kind") != "gpu"]
    for s in slots:
        if s.get("holder"):
            held = f" ({s['heldSec']}s)" if s.get("heldSec") is not None else ""
            task = f" — {s['task']}" if s.get("task") else ""
            auto = " (auto)" if s.get("autoHeld") else ""
            holder = f"HELD by @{s['holder']}{held}{task}{auto}"
        elif s.get("id") == "cpu" and cpu_running:
            names = ", ".join(f"@{a.get('worker')}" for a in cpu_running[:4])
            holder = f"BUSY ({len(cpu_running)} running: {names})"
        else:
            holder = "FREE"
        q = s.get("queue") or []
        q_part = (
            "  queue=[" + ", ".join(
                f"@{item['worker']}({item['priority']})" if item.get("priority") not in (None, "", "normal") else f"@{item['worker']}"
                for item in q
            ) + "]"
            if q
            else ""
        )
        lines.append(f"  - {s['id']} [{str(s.get('kind') or 'other').upper()}]: {holder}{q_part}")
    lines.extend(_format_activity(activity))
    return "\n".join(lines)


def _format_status(st: dict[str, Any]) -> str:
    lines = [
        f"swarm: {st['swarmId']}  title={st['title']!r}  headSeq={st['headSeq']}",
        f"watch: {st['watchCommand']}  home={st['homeDir']}",
        "channels: " + ", ".join(f"#{c['name']}" for c in st["channels"]),
    ]
    if st.get("resources") is not None:
        lines.append(_format_resources(st["resources"], st.get("activity")))
    if not st["members"]:
        lines.append("workers: (none)")
        return "\n".join(lines)
    lines.append("workers:")
    for m in st["members"]:
        metrics = []
        working = m.get("state") == "working"
        if working and m.get("tokPerSec") is not None:
            metrics.append(f"{m['tokPerSec']} tok/s")
        if working and m.get("ttftMs") is not None:
            metrics.append(f"TTFT {m['ttftMs']}ms")
        metrics.append(f"t{m.get('turnCount', 0)}/s{m.get('stepCount', 0)}")
        if m.get("lastTool"):
            metrics.append(str(m["lastTool"]))
        wb_part = f" wb={m['wbId']}" if m.get("wbId") else ""
        br = f" branch={m['branch']}" if m.get("branch") else ""
        lines.append(
            f"  - {m['name']} [{m['state']}] {m['model']} ({', '.join(metrics)}){wb_part}{br}"
        )
        standby = m.get("standby")
        if isinstance(standby, dict) and standby.get("note"):
            lines.append(f"      standby: {standby['note']}")
    return "\n".join(lines)


def _format_models(cat: dict[str, Any]) -> str:
    default = (cat.get("defaultModel") or {}).get("spec") or "(none)"
    lines = [
        f"dshHome: {cat.get('dshHome')}  profiles: {', '.join(cat.get('profilesScanned') or [])}",
        f"default: {default}",
    ]
    for m in cat.get("models") or []:
        efforts = ",".join(m.get("efforts") or []) or "-"
        lines.append(f"  - {m['id']}  efforts=[{efforts}]  ({m.get('sourceProfile')})")
    return "\n".join(lines)


def _format_posts(posts: list[dict[str, Any]]) -> str:
    if not posts:
        return "(no posts)"
    return "\n".join(format_post_line(p) for p in posts)


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    # Provide helpful ERROR/EXPECTED/NEXT guidance for unknown subcommands before argparse exits.
    if raw and not raw[0].startswith("-") and raw[0] not in SUBCOMMANDS:
        matches = difflib.get_close_matches(raw[0], SUBCOMMANDS, n=2, cutoff=0.45)
        hint = f" (did you mean: {', '.join(matches)}?)" if matches else ""
        return _err(
            f"unknown subcommand {raw[0]!r}{hint}",
            expected="one of: " + ", ".join(SUBCOMMANDS),
            next_cmd="python3 tools/sf.py swarm --help",
        )

    parser = _build_parser()
    try:
        args = parser.parse_args(raw)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if not args.command:
        parser.print_help()
        return 0

    home_dir = Path(args.home).expanduser().resolve() if args.home else default_swarm_home(PACK)
    store = SwarmStore(home_dir)

    if args.command == "watch":
        serve_watch(
            store,
            host=args.host,
            port=args.port,
            default_worker=args.worker or None,
            operator_name=args.operator_name or None,
            operator_role=args.operator_role or None,
        )
        return 0

    dsh_home = Path(args.dsh_home).expanduser() if args.dsh_home else None
    read_only_swarm_cmds = {"swarms", "diagnose", "export", "archive", "reset", "ticker", "wake-in", "timers"}
    try:
        mgr = SwarmManager(
            store,
            swarm_id=args.swarm or None,
            dsh_home=dsh_home,
            create_if_missing=args.command not in read_only_swarm_cmds,
        )
    except (ValueError, RuntimeError) as exc:
        return _err(
            str(exc),
            expected="a valid swarm id or an initialized board",
            next_cmd="python3 tools/sf.py swarm swarms",
        )

    try:
        if args.command == "title":
            res = mgr.set_title(args.text)
            return _emit(res, as_json=args.json, text=f"title set: {res['swarmId']} -> {res['title']!r}")

        if args.command == "models":
            res = mgr.list_models(all_models=args.all)
            return _emit(res, as_json=args.json, text=_format_models(res))

        if args.command == "add":
            res = mgr.add(
                name=args.name,
                brief=args.brief,
                role=args.role,
                model=args.model or None,
                workspace=args.workspace,
                cwd=args.cwd or None,
                base_ref=args.base_ref,
                wb_id=args.wb or None,
                project=args.project or None,
                pack_root=PACK,
                permission_mode=args.permission_mode,
                channels=args.channel or None,
                n=args.n,
                tasks=args.task or None,
                fork=args.fork or None,
            )
            names = ", ".join(a["name"] for a in res["added"])
            return _emit(res, as_json=args.json, text=f"added ({res['swarmId']}): {names}")

        if args.command == "post":
            res = mgr.post_message(
                text=args.text,
                from_name=args.from_name,
                channel=args.channel,
                hop=args.hop,
            )
            if not res.get("post"):
                # Standby note: stored as worker status for dashboard/status only.
                return _emit(
                    res,
                    as_json=args.json,
                    text="standby recorded (dashboard/status only; not posted, no @mentions, no wakes)",
                )
            extra = []
            if res.get("woken"):
                extra.append(f"woken={','.join(res['woken'])}")
            if res.get("queued"):
                extra.append(f"queued={','.join(res['queued'])}")
            if res.get("hopLimitReached"):
                extra.append("hopLimitReached=true")
            suffix = f" ({'; '.join(extra)})" if extra else ""
            return _emit(res, as_json=args.json, text=f"posted #{res['post']['seq']}{suffix}")

        if args.command == "read":
            res = mgr.read_board(since=args.since, channel=args.channel, limit=args.limit)
            return _emit(res, as_json=args.json, text=_format_posts(res["posts"]))

        if args.command == "wait":
            res = mgr.wait(
                since=args.since,
                timeout_s=args.timeout,
                until_idle=args.until_idle,
                channel=args.channel,
            )
            header = f"[{res['reason']}] headSeq={res['headSeq']} working={len(res['working'])}"
            body = _format_posts(res["posts"])
            return _emit(res, as_json=args.json, text=f"{header}\n{body}")

        if args.command == "status":
            res = mgr.status()
            return _emit(res, as_json=args.json, text=_format_status(res))

        if args.command == "logs":
            res = mgr.logs(args.name, tail=args.tail)
            lines = [
                f"{res['name']} [{res['state']}] model={res['model']}",
                f"events:  {res['logPath']}",
                f"runner:  {res['runnerLogPath']}",
                f"prompts: {res['promptsLogPath']}",
            ]
            events = res["errorEvents"] if args.errors else res["events"]
            for ev in events:
                lines.append(f"  {json.dumps(ev)}")
            if res["stderr"]:
                lines.append("stderr:\n" + res["stderr"].strip())
            return _emit(res, as_json=args.json, text="\n".join(lines))

        if args.command == "model":
            res = mgr.switch_model(name=args.name, model=args.model_spec, resume=args.resume)
            sw = ", ".join(f"{x['name']}->{x['model']}" for x in res["switched"])
            return _emit(res, as_json=args.json, text=f"switched: {sw} (resumed={len(res['resumed'])})")

        if args.command == "channel":
            res = mgr.channel(
                args.op,
                channel=args.channel or None,
                topic=args.topic,
                name=args.worker or None,
            )
            if args.op == "list":
                txt = "\n".join(
                    f"  #{c['name']} ({c['subscriberCount']}) {c['topic']}".rstrip()
                    for c in res["channels"]
                )
            else:
                txt = json.dumps(res)
            return _emit(res, as_json=args.json, text=txt)

        if args.command == "resource":
            res = mgr.resource(
                args.op,
                slot=args.slot or None,
                kind=args.kind,
                label=args.label,
                name=args.worker or None,
                task=args.task,
                priority=args.priority,
                eta_sec=args.eta,
                force=args.force,
                handoff=args.handoff,
                wake=args.wake,
                channel=args.channel,
            )
            if args.op == "list":
                txt = _format_resources(res["resources"], res.get("activity"))
            else:
                txt = _format_resources(res["resources"], res.get("activity"))
            return _emit(res, as_json=args.json, text=txt)

        if args.command == "swarms":
            res = mgr.list_swarms()
            lines = [f"active: {res['activeSwarmId']}", f"swarms ({len(res['swarms'])}):"]
            for item in res["swarms"]:
                states = ", ".join(f"{n}:{st}" for n, st in item["workers"].items()) or "-"
                marker = " *" if item["active"] else ""
                lines.append(
                    f"  - {item['id']}{marker} headSeq={item['headSeq']} workers=[{states}] "
                    f"title={item['title']!r}"
                )
                if item.get("archivePath"):
                    lines.append(f"      archive: {item['archivePath']}")
            return _emit(res, as_json=args.json, text="\n".join(lines))

        if args.command == "steer":
            res = mgr.steer(
                args.name,
                message=args.message or None,
                channel=args.channel,
                wait_s=args.wait,
                from_name=args.from_name,
            )
            txt = (
                f"steer: @{args.name} interrupted={res['interrupted']} "
                f"skipped={res.get('skipped')} (post #{res.get('post', {}).get('seq')} "
                f"woken={res['woken']} queued={res['queued']})"
            )
            return _emit(res, as_json=args.json, text=txt)

        if args.command == "rotate":
            try:
                res = mgr.rotate_session(args.worker)
            except ValueError as exc:
                return _err(
                    str(exc),
                    expected="rotate <worker> (worker must exist and not be working)",
                    next_cmd="python3 tools/sf.py swarm status",
                )
            txt = (
                f"rotated @{res['worker']}: previous session {res.get('previousSessionId') or '(none)'} "
                f"detached after {res.get('previousTurns')} turns; next wake starts a fresh DSH session. "
                "Old session log stays on disk for forensics."
            )
            return _emit(res, as_json=args.json, text=txt)

        if args.command == "wake-in":
            res = mgr.schedule_wake(
                args.worker,
                args.seconds,
                message=args.message or None,
                channel=args.channel,
                from_name=os.environ.get("SWARM_WORKER") or "coordinator",
            )
            txt = (
                f"timer {res['id']}: @{res['worker']} wakes in {res['seconds']:.0f}s "
                f"(due {res['dueAt']}) — ticker dispatches it"
            )
            return _emit(res, as_json=args.json, text=txt)

        if args.command == "timers":
            res = mgr.timers()
            if not res["timers"]:
                txt = "timers: (none)"
            else:
                lines = [f"timers ({len(res['timers'])}):"]
                for t in res["timers"]:
                    m, sec = divmod(int(t.get("remainingSec") or 0), 60)
                    need = f"in {m}m{sec:02d}s" if m else f"in {sec}s"
                    lines.append(
                        f"  - {t['id']} @{t['worker']} {need} (due {t.get('dueAt')}) — {t.get('message')}"
                    )
                txt = "\n".join(lines)
            return _emit(res, as_json=args.json, text=txt)

        if args.command == "ticker":
            def _tick_once() -> dict[str, Any]:
                return mgr.tick(
                    args.worker,
                    channel=args.channel,
                    message=args.message or None,
                    skip_if_working=not args.include_busy,
                    only_on_change=not args.always,
                )

            def _fire_timers(*, verbose: bool = True) -> dict[str, Any]:
                fired = mgr.dispatch_timers()
                if verbose:
                    for r in fired.get("results", []):
                        if r.get("skipped"):
                            print(f"[ticker] timer {r.get('timerId')} skipped @{r.get('worker')}", flush=True)
                        else:
                            print(
                                f"[ticker] timer {r.get('timerId')} fired @{r['worker']} "
                                f"post #{r.get('seq')} woken={r.get('woken')} queued={r.get('queued')}",
                                flush=True,
                            )
                return fired

            def _fire_launches(*, verbose: bool = True) -> dict[str, Any]:
                launched = mgr.dispatch_pending_launches()
                if verbose:
                    for x in launched.get("launched", []):
                        print(
                            f"[ticker] launched @{x['worker']} run={x['runId']} pid={x['pid']}",
                            flush=True,
                        )
                return launched

            if args.once:
                fired = _fire_timers(verbose=False)
                launches = _fire_launches(verbose=False)
                res = _tick_once()
                if res.get("skipped"):
                    why = "still working" if res.get("reason") == "working" else "no state change (no DSH turn)"
                    txt = f"ticker: @{args.worker} skipped — {why}"
                else:
                    txt = (
                        f"ticker: woke @{args.worker} (post #{(res.get('post') or {}).get('seq')} "
                        f"woken={res.get('woken')} queued={res.get('queued')})"
                    )
                if fired.get("results"):
                    txt += f"; timers fired: {[r.get('worker') for r in fired['results']]}"
                return _emit({"timers": fired, "tick": res}, as_json=args.json, text=txt)
            # SIGTERM = graceful stop (finish the current timer/launch dispatch,
            # then exit). SIGHUP = graceful reload for a room-update: re-exec in
            # place after the current loop so the new code runs in the same
            # persistent scope/PID; a detached child started from a worker turn
            # would be killed when that DSH turn ends.
            ctl = {"stop": False, "reload": False}

            def _on_term(_signum: int, _frame: Any) -> None:
                ctl["stop"] = True

            def _on_hup(_signum: int, _frame: Any) -> None:
                ctl["reload"] = True

            signal.signal(signal.SIGTERM, _on_term)
            signal.signal(signal.SIGHUP, _on_hup)
            try:
                last_tick = 0.0
                while not ctl["stop"]:
                    _fire_timers()
                    _fire_launches()
                    now_m = time.monotonic()
                    if args.interval > 0 and now_m - last_tick >= args.interval:
                        last_tick = now_m
                        res = _tick_once()
                        if res.get("skipped"):
                            if res.get("reason") == "working":
                                line = f"[ticker] @{args.worker} still working — skipped"
                            else:
                                line = f"[ticker] @{args.worker} skipped — no state change (no DSH turn)"
                        else:
                            line = (
                                f"[ticker] woke @{args.worker} post #{(res.get('post') or {}).get('seq')} "
                                f"woken={res.get('woken')} queued={res.get('queued')}"
                            )
                        print(line, flush=True)
                    if ctl["reload"] or ctl["stop"]:
                        break
                    time.sleep(max(0.2, float(args.poll)))
            except KeyboardInterrupt:
                return 0
            if ctl["reload"]:
                print("[ticker] SIGHUP — re-exec reload", flush=True)
                os.execv(sys.executable, [sys.executable, *sys.argv])
            return 0

        if args.command == "diagnose":
            res = mgr.diagnose(worker=args.worker or None)
            return _emit(res, as_json=args.json, text=format_diagnosis_text(res))

        if args.command in {"export", "archive"}:
            res = mgr.export(out_dir=args.out or None, include_session=not args.no_session)
            txt = (
                f"archived {res['swarmId']} -> {res['archivePath']} "
                f"({res['fileCount']} files, {res['bytes']} bytes, diagnosisOk={res['diagnosisOk']})"
            )
            return _emit(res, as_json=args.json, text=txt)

        if args.command == "roster":
            res = mgr.roster()
            lines = [f"room ({len(res['roster'])}):"]
            for p in res["roster"]:
                running = p.get("activity") or []
                run_txt = ""
                if running:
                    run_txt = " — running: " + "; ".join(
                        f"{str(a.get('kind') or 'cpu').upper()}: {a.get('task') or '?'}"
                        for a in running
                    )
                lines.append(
                    f"  - @{p['name']} [{p.get('state') or 'waiting'}] "
                    f"{p.get('role') or '-'}{run_txt}"
                )
            text = "\n".join(lines) if res["roster"] else "room: (empty)"
            return _emit(res, as_json=args.json, text=text)

        if args.command == "kill":
            res = mgr.kill(args.name)
            names = ", ".join(x["name"] for x in res["killed"]) or "(none)"
            return _emit(res, as_json=args.json, text=f"killed: {names}")

        if args.command == "reset":
            res = mgr.reset(title=args.title, cwd=args.cwd or None)
            return _emit(res, as_json=args.json, text=f"new swarm: {res['swarmId']} title={res['title']!r}")

    except (ValueError, RuntimeError) as exc:
        return _err(
            str(exc),
            expected=f"valid arguments for `sf swarm {args.command}`",
            next_cmd=f"python3 tools/sf.py swarm {args.command} --help",
        )

    return _err(
        f"unhandled subcommand {args.command!r}",
        expected="one of: " + ", ".join(SUBCOMMANDS),
        next_cmd="python3 tools/sf.py swarm --help",
    )


if __name__ == "__main__":
    raise SystemExit(main())
