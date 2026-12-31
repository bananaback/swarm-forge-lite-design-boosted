import { memo } from "react";
import type { ChannelInfo, SwarmSummary } from "../../types";
import type { ConnectionStatus } from "../../state/watchStore";

export interface SidebarProps {
  swarms: SwarmSummary[];
  activeSwarmId: string | null;
  onSelectSwarm: (id: string) => void;
  channels: ChannelInfo[];
  channelCounts: Readonly<Record<string, number>>;
  activeChannel: string;
  onSelectChannel: (channel: string) => void;
  collapsed: boolean;
  onToggleCollapsed: () => void;
  connection: ConnectionStatus;
  connectionReason?: string | null;
  onOpenModels: () => void;
}

function connectionLabel(connection: ConnectionStatus): string {
  switch (connection) {
    case "connected":
      return "Live";
    case "connecting":
      return "Connecting…";
    case "reconnecting":
      return "Reconnecting…";
    case "error":
      return "Error";
    case "disconnected":
      return "Offline";
    default:
      return "Idle";
  }
}

export const Sidebar = memo(function Sidebar({
  swarms,
  activeSwarmId,
  onSelectSwarm,
  channels,
  channelCounts,
  activeChannel,
  onSelectChannel,
  collapsed,
  onToggleCollapsed,
  connection,
  connectionReason,
  onOpenModels,
}: SidebarProps) {
  if (collapsed) {
    return (
      <aside className="sidebar sidebar-collapsed">
        <button
          className="sidebar-rail"
          type="button"
          title="Show sidebar"
          aria-expanded={false}
          onClick={onToggleCollapsed}
        >
          ›
        </button>
      </aside>
    );
  }

  const totalPosts = Object.values(channelCounts).reduce((sum, n) => sum + (Number(n) || 0), 0);
  const connected = connection === "connected";
  const badgeTitle = connectionReason || connectionLabel(connection);

  return (
    <aside className="sidebar">
      <div className="sidebar-head">
        <div className="brand">swarm-forge</div>
        <span className={`live-badge${connected ? "" : " offline"}`} title={badgeTitle}>
          <span className={`live-dot${connected ? " pulse" : ""}`} />
          <span>{connectionLabel(connection)}</span>
        </span>
        <button
          className="right-icon-btn"
          type="button"
          title="Collapse sidebar"
          aria-expanded={true}
          onClick={onToggleCollapsed}
        >
          ‹
        </button>
      </div>
      <div className="sidebar-body">
        <div className="sec-label">Swarm</div>
        <select
          className="swarm-select"
          aria-label="Swarm"
          value={activeSwarmId ?? ""}
          onChange={(e) => {
            if (e.target.value) onSelectSwarm(e.target.value);
          }}
        >
          {swarms.length === 0 ? <option value="">No swarms</option> : null}
          {swarms.map((s) => (
            <option key={s.id} value={s.id}>
              {s.id} · {s.workingCount} live
            </option>
          ))}
        </select>
        <div className="sec-label">Channels</div>
        <div className="channel-list" role="list">
          <button
            type="button"
            className={`chan-btn${activeChannel === "*" ? " active" : ""}`}
            onClick={() => onSelectChannel("*")}
          >
            <span className="chan-name">All</span>
            <span className="chan-count">{totalPosts}</span>
          </button>
          {channels.map((ch) => (
            <button
              key={ch.name}
              type="button"
              className={`chan-btn${activeChannel === ch.name ? " active" : ""}`}
              title={ch.topic || `#${ch.name}`}
              onClick={() => onSelectChannel(ch.name)}
            >
              <span className="chan-name">#{ch.name}</span>
              <span className="chan-count">{channelCounts[ch.name] ?? 0}</span>
            </button>
          ))}
        </div>
      </div>
      <div className="sidebar-foot">
        <button
          type="button"
          className="sidebar-foot-btn"
          title="Providers & Models"
          onClick={onOpenModels}
        >
          ⚙ Providers &amp; Models
        </button>
      </div>
    </aside>
  );
});
