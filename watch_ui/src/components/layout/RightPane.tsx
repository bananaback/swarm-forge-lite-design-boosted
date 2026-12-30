import { useCallback, useRef, useState, type KeyboardEvent, type PointerEvent, type ReactNode } from "react";

export interface RightPaneProps {
  tab: "stream" | "files";
  onTabChange: (tab: "stream" | "files") => void;
  open: boolean;
  width: number;
  onWidthChange: (width: number) => void;
  onClose: () => void;
  onResizeState?: (resizing: boolean) => void;
  stream: ReactNode;
  files: ReactNode;
}

const KEYBOARD_STEP = 24;

export function RightPane({
  tab,
  onTabChange,
  open,
  width,
  onWidthChange,
  onClose,
  onResizeState,
  stream,
  files,
}: RightPaneProps) {
  const [dragging, setDragging] = useState(false);
  const dragRef = useRef<{ startX: number; startWidth: number; pointerId: number } | null>(null);

  const finishDrag = useCallback(
    (e: PointerEvent<HTMLDivElement>): void => {
      const drag = dragRef.current;
      if (!drag) return;
      dragRef.current = null;
      setDragging(false);
      onResizeState?.(false);
      if (e.currentTarget.hasPointerCapture(drag.pointerId)) {
        try {
          e.currentTarget.releasePointerCapture(drag.pointerId);
        } catch {
          // capture already released
        }
      }
    },
    [onResizeState],
  );

  const onPointerDown = (e: PointerEvent<HTMLDivElement>): void => {
    if (e.button !== 0) return;
    e.preventDefault();
    try {
      e.currentTarget.setPointerCapture(e.pointerId);
    } catch {
      // pointer capture unsupported
    }
    dragRef.current = { startX: e.clientX, startWidth: width, pointerId: e.pointerId };
    setDragging(true);
    onResizeState?.(true);
  };

  const onPointerMove = (e: PointerEvent<HTMLDivElement>): void => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== e.pointerId) return;
    const next = drag.startWidth + (drag.startX - e.clientX);
    onWidthChange(next);
  };

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>): void => {
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      onWidthChange(width + KEYBOARD_STEP);
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      onWidthChange(width - KEYBOARD_STEP);
    }
  };

  if (!open) return null;

  return (
    <aside className="right-pane" aria-label="Side panel">
      <div
        className={`right-resize${dragging ? " dragging" : ""}`}
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize right pane"
        aria-valuenow={width}
        tabIndex={0}
        title="Drag to resize right pane"
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={finishDrag}
        onPointerCancel={finishDrag}
        onLostPointerCapture={finishDrag}
        onKeyDown={onKeyDown}
      />
      <div className="right-head">
        <div className="right-tabs" role="tablist" aria-label="Right pane tabs">
          <button
            type="button"
            role="tab"
            aria-selected={tab === "stream"}
            className={`right-tab${tab === "stream" ? " active" : ""}`}
            title="Live worker stream"
            onClick={() => onTabChange("stream")}
          >
            ⚡ Stream
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === "files"}
            className={`right-tab${tab === "files" ? " active" : ""}`}
            title="Workspace files (read-only)"
            onClick={() => onTabChange("files")}
          >
            📁 Files
          </button>
        </div>
        <button className="right-icon-btn" type="button" title="Collapse right pane" onClick={onClose}>
          ✕
        </button>
      </div>
      <div className="right-body">
        {tab === "stream" ? <div className="right-tab-panel">{stream}</div> : null}
        <div className="right-tab-panel" hidden={tab !== "files"}>
          {files}
        </div>
      </div>
    </aside>
  );
}
