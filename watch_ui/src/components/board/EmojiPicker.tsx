import { memo, useEffect, useRef, type RefObject } from "react";
import { EMOJI_GROUPS } from "../../lib/emoji";

export interface EmojiPickerProps {
  onPick: (emoji: string) => void;
  onClose: () => void;
  anchorRef?: RefObject<HTMLElement | null>;
}

export const EmojiPicker = memo(function EmojiPicker({ onPick, onClose, anchorRef }: EmojiPickerProps) {
  const menuRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const onMouseDown = (e: MouseEvent): void => {
      const target = e.target as Node | null;
      if (!target) return;
      if (menuRef.current && menuRef.current.contains(target)) return;
      if (anchorRef?.current && anchorRef.current.contains(target)) return;
      onClose();
    };
    const onKeyDown = (e: KeyboardEvent): void => {
      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
      }
    };
    document.addEventListener("mousedown", onMouseDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onMouseDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [anchorRef, onClose]);

  return (
    <div className="emoji-menu" ref={menuRef} role="dialog" aria-label="Emoji picker">
      <div className="emoji-scroll">
        {EMOJI_GROUPS.map((group) => (
          <div className="emoji-group" key={group.label}>
            <div className="emoji-label">{group.label}</div>
            <div className="emoji-grid">
              {group.emojis.map((emoji) => (
                <button
                  key={emoji}
                  className="emoji-item"
                  type="button"
                  aria-label={`Insert ${emoji}`}
                  onMouseDown={(e) => {
                    e.preventDefault();
                  }}
                  onClick={() => onPick(emoji)}
                >
                  {emoji}
                </button>
              ))}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
});
