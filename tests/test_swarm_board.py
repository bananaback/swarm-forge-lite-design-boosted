"""Tests for tools/swarm/board.py, models.py, and prompts.py."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.board import (
    DEFAULT_CHANNEL,
    append_post,
    archive_channel,
    create_board_state,
    create_channel,
    is_valid_channel_name,
    list_channels,
    parse_mentions,
    read_board,
    resolve_mention_targets,
    subscribe_channel,
    unsubscribe_channel,
)
from swarm.models import (
    discover_models,
    dump_yaml,
    parse_cordis_yaml,
    parse_model_spec,
    public_models_view,
    write_model_patch,
)
from swarm.prompts import (
    STATIC_WORKER_PROTOCOL,
    build_worker_initial_prompt,
    build_worker_wake_prompt,
)


def test_board_channels_and_validation():
    board = create_board_state()
    assert DEFAULT_CHANNEL in board["channels"]
    assert is_valid_channel_name("perf-v2")
    assert not is_valid_channel_name("BadName")
    assert not is_valid_channel_name("")
    assert not is_valid_channel_name("a/b")

    create_channel(board, name="perf", topic="Performance work")
    with pytest.raises(ValueError, match="already exists"):
        create_channel(board, name="perf")

    subscribe_channel(board, "perf", "w1")
    subscribe_channel(board, "perf", "w1")  # idempotent
    subscribe_channel(board, "perf", "w2")
    chs = {c["name"]: c for c in list_channels(board)}
    assert chs["perf"]["subscriberCount"] == 2
    assert chs["main"]["subscriberCount"] == "all"

    unsubscribe_channel(board, "perf", "w2")
    chs = {c["name"]: c for c in list_channels(board)}
    assert chs["perf"]["subscribers"] == ["w1"]

    with pytest.raises(ValueError, match="Cannot archive"):
        archive_channel(board, "main")
    archive_channel(board, "perf")
    with pytest.raises(ValueError, match="archived"):
        append_post(board, from_name="coordinator", channel="perf", text="hello")


def test_parse_mentions_and_resolve_targets():
    board = create_board_state()
    create_channel(board, name="gpu", topic="GPU tuning")
    subscribe_channel(board, "gpu", "kernel-1")
    create_channel(board, name="old", topic="Old")
    archive_channel(board, "old")

    workers = {
        "kernel-1": {"name": "kernel-1", "state": "waiting"},
        "kernel-2": {"name": "kernel-2", "state": "waiting"},
        "auditor": {"name": "auditor", "state": "killed"},
    }
    text = (
        "Email user@example.com should be ignored. "
        "@coordinator @kernel @auditor @#gpu @#old @#main"
    )
    m = parse_mentions(text, worker_names=workers.keys(), channels=board["channels"])
    assert m["coordinator"] is True
    assert m["all"] is False
    assert m["groups"] == ["kernel"]
    assert m["users"] == ["auditor"]
    assert m["channels"] == ["gpu"]
    assert m["rejectedChannels"] == ["main"]

    # Killed worker "auditor" must be excluded from resolved wake targets.
    targets = resolve_mention_targets(m, workers, board["channels"])
    assert set(targets) == {"kernel-1", "kernel-2"}

    # @all wakes every non-killed worker.
    m_all = parse_mentions("@all sync now", worker_names=workers.keys(), channels=board["channels"])
    assert set(resolve_mention_targets(m_all, workers, board["channels"])) == {
        "kernel-1",
        "kernel-2",
    }


def test_coordinator_at_hash_main_rejected_but_worker_ignored():
    board = create_board_state()
    with pytest.raises(ValueError, match="Cannot mention @#main"):
        append_post(board, from_name="coordinator", text="@#main heads up")

    post = append_post(
        board,
        from_name="worker-a",
        text="@#main status ok",
        worker_names=["worker-a"],
    )
    assert post["seq"] == 1
    assert post["mentions"]["channels"] == []


def test_read_board_filters_by_channel_viewer_and_since():
    board = create_board_state()
    create_channel(board, name="api")
    create_channel(board, name="db")
    append_post(board, from_name="coordinator", channel="main", text="p1")
    append_post(board, from_name="coordinator", channel="api", text="p2")
    append_post(board, from_name="coordinator", channel="db", text="p3")

    res_viewer = read_board(board, since=0, viewer="w1", worker_channels=["api"])
    assert [p["seq"] for p in res_viewer["posts"]] == [1, 2]

    res_all = read_board(board, since=1, channel="*")
    assert [p["seq"] for p in res_all["posts"]] == [2, 3]

    res_limit = read_board(board, since=0, channel="*", limit=2)
    assert res_limit["truncated"] is True
    assert [p["seq"] for p in res_limit["posts"]] == [2, 3]


def test_cordis_yaml_discovery_redaction_and_patch_roundtrip(tmp_path: Path):
    dsh_home = tmp_path / ".dsh"
    web_dir = dsh_home / "profiles" / "web"
    headless_dir = dsh_home / "profiles" / "headless"
    web_dir.mkdir(parents=True)
    headless_dir.mkdir(parents=True)

    (web_dir / "cordis.patch.yml").write_text(
        """
# Web profile patch
- id: plugin-manager
  disabled: !!js "!ctx.get('profileContext')"
- id: llm-pi-ai
  name: "@deepseek-ai/dsh-llm-pi-ai"
  config:
    providers:
      webprov:
        apiKey: sk-WEB-SECRET-NEVER-PRINT
        models:
          - id: web-model
            name: Web Model
            input: [text, image]
            reasoningEfforts:
              low: low
              high: high
""",
        encoding="utf-8",
    )

    (headless_dir / "cordis.patch.yml").write_text(
        """
- id: agent-default-model
  name: "@deepseek-ai/dsh-agent-default-model"
  config:
    provider: marin
    model: deepseek-v4.1-flash-1214
    reasoningEffort: low
- id: llm-pi-ai
  name: "@deepseek-ai/dsh-llm-pi-ai"
  config:
    providers:
      opencode-go:
        apiKey: sk-OC-SECRET
        models:
          - id: deepseek-v4.1-flash
            name: DeepSeek V4.1 Flash
            contextWindow: 1000000
            maxTokens: 384000
            reasoningEfforts:
              low: low
              high: high
      marin:
        apiKey: sk-MARIN-SECRET
        baseURL: https://example.invalid/v1
        models:
          - id: deepseek-v4.1-flash-1214
            name: DeepSeek v4.1 Flash 1214 Marin
            reasoningEfforts:
              low: low
              high: high
""",
        encoding="utf-8",
    )

    catalog = discover_models(dsh_home)
    assert catalog["profilesScanned"] == ["web", "headless"]
    assert catalog["defaultModel"]["spec"] == "marin/deepseek-v4.1-flash-1214:low"
    ids = {m["id"] for m in catalog["models"]}
    assert "marin/deepseek-v4.1-flash-1214" in ids
    assert "opencode-go/deepseek-v4.1-flash" in ids

    pub = public_models_view(catalog)
    pub_text = str(pub)
    assert "sk-MARIN-SECRET" not in pub_text
    assert "sk-OC-SECRET" not in pub_text
    assert "sk-WEB-SECRET-NEVER-PRINT" not in pub_text
    assert "providerConfigs" not in pub

    assert parse_model_spec("marin/deepseek-v4.1-flash-1214:high") == {
        "provider": "marin",
        "model": "deepseek-v4.1-flash-1214",
        "reasoningEffort": "high",
    }

    written = write_model_patch(
        tmp_path / "patches",
        "sw-test",
        "w1",
        "marin/deepseek-v4.1-flash-1214:high",
        dsh_home=dsh_home,
    )
    assert written is not None
    raw_patch = Path(written["patchPath"]).read_text(encoding="utf-8")
    parsed_back = parse_cordis_yaml(raw_patch)
    assert isinstance(parsed_back, list)
    assert parsed_back[0]["id"] == "agent-default-model"
    assert parsed_back[0]["config"]["reasoningEffort"] == "high"
    # All llm-pi-ai providers (from both web and headless) preserved for mid-session switching
    providers = parsed_back[1]["config"]["providers"]
    assert set(providers.keys()) == {"webprov", "opencode-go", "marin"}

    # Round-trip complex dump_yaml (including YAML-reserved leading '@' strings)
    sample = [
        {
            "name": "@deepseek-ai/dsh-agent-default-model",
            "a": 1,
            "b": ["x: y", True, None, 3.5],
            "c": {"k": "hello world"},
        }
    ]
    dumped = dump_yaml(sample)
    assert '"@deepseek-ai/dsh-agent-default-model"' in dumped
    assert parse_cordis_yaml(dumped) == sample


def test_prompts_static_prefix_and_protocol_rules():
    assert "planner-lead" in STATIC_WORKER_PROTOCOL
    assert "orchestrator" not in STATIC_WORKER_PROTOCOL.lower()
    assert "standing by" in STATIC_WORKER_PROTOCOL
    assert "@#main" in STATIC_WORKER_PROTOCOL

    p1 = build_worker_initial_prompt(
        worker_name="alpha",
        brief="Do A",
        workspace_path="/tmp/a",
        workspace_mode="share",
        branch="dsh-swarm/sw1/alpha",
    )
    p2 = build_worker_initial_prompt(
        worker_name="beta",
        brief="Do B",
        workspace_path="/tmp/b",
        workspace_mode="inherit",
    )
    assert p1.startswith(STATIC_WORKER_PROTOCOL)
    assert p2.startswith(STATIC_WORKER_PROTOCOL)
    assert "isolated git worktree" in p1

    wake = build_worker_wake_prompt(
        worker_name="alpha",
        unread_posts=[{"seq": 5, "channel": "main", "from": "beta", "text": "@alpha check"}],
    )
    assert "#5 [main] beta: @alpha check" in wake
    assert "[Directed to you / @all" in wake
    assert "[Ambient room posts" not in wake

    # Ambient room posts ride along for awareness, capped + tagged as context.
    long_ambient = "x" * 700
    wake2 = build_worker_wake_prompt(
        worker_name="alpha",
        unread_posts=[{"seq": 8, "channel": "main", "from": "coordinator", "text": "@alpha please review"}],
        ambient_posts=[
            {"seq": 6, "channel": "main", "from": "beta", "text": "untagged room chatter"},
            {"seq": 7, "channel": "main", "from": "gamma", "text": long_ambient},
        ],
        ambient_truncated=True,
    )
    assert "#8 [main] coordinator: @alpha please review" in wake2
    assert "#6 [main] beta: untagged room chatter" in wake2
    assert "Ambient room posts since your last turn" in wake2
    assert "chars omitted" in wake2 and "older ambient posts omitted" in wake2
    assert "never wake workers" in wake2 and "@all" in wake2
