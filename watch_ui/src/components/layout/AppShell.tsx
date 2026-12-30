import type { CSSProperties, ReactNode } from "react";
import { RightPane, type RightPaneProps } from "./RightPane";
import { Sidebar, type SidebarProps } from "./Sidebar";
import "./app.css";

export interface AppShellProps {
  sidebar: SidebarProps;
  resources: ReactNode;
  workers: ReactNode;
  board: ReactNode;
  right: RightPaneProps;
  resizingRight?: boolean;
}

export function AppShell({ sidebar, resources, workers, board, right, resizingRight = false }: AppShellProps) {
  const classes = ["app"];
  if (sidebar.collapsed) classes.push("sidebar-collapsed");
  if (!right.open) classes.push("right-collapsed");
  if (resizingRight) classes.push("resizing");
  const style = {
    "--right-w": right.open ? `${right.width}px` : "0px",
  } as CSSProperties;

  return (
    <div className={classes.join(" ")} style={style}>
      <Sidebar {...sidebar} />
      {resources}
      {workers}
      {board}
      {right.open ? <RightPane {...right} /> : null}
    </div>
  );
}
