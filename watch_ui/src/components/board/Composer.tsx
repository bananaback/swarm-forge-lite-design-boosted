import { lazy, memo, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ATTACHMENT_MEDIA_TYPES,
  uploadAttachment,
  validateAttachmentBatch,
} from "../../api/client";
import type {
  ChannelInfo,
  OperatorInfo,
  PostAttachment,
  PostResponse,
  WorkerInfo,
} from "../../types";
import {
  filterConfirmedTags,
  filteredCommands,
  filteredMentions,
  highlightMentionSegments,
  isBulkInput,
  mentionContextAt,
  MentionMenu,
  neutralizeUnconfirmedMentions,
  type MentionContext,
  type MentionItem,
} from "./MentionMenu";

const CHAR_LIMIT = 4000;
const EMPTY_MENTIONS: MentionItem[] = [];
const EmojiPicker = lazy(() =>
  import("./EmojiPicker").then((m) => ({ default: m.EmojiPicker })),
);

interface PendingAttachment {
  id: string;
  file: File;
  preview: string;
  status: "uploading" | "ready" | "error";
  ref?: PostAttachment;
  error?: string;
  abort?: AbortController;
}

function filesOf(data: DataTransfer | null): File[] {
  if (!data) return [];
  const files: File[] = [];
  for (const item of Array.from(data.items ?? [])) {
    if (item.kind !== "file") continue;
    const file = item.getAsFile();
    if (file) files.push(file);
  }
  if (files.length === 0) {
    for (const file of Array.from(data.files ?? [])) files.push(file);
  }
  return files;
}

function revokePreview(url: string): void {
  if (url.startsWith("blob:") && typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
    URL.revokeObjectURL(url);
  }
}

export interface ComposerProps {
  channels: ChannelInfo[];
  workers: WorkerInfo[];
  operator?: OperatorInfo | null;
  defaultChannel: string;
  activeChannel: string;
  onSend: (channel: string, text: string, attachments?: PostAttachment[]) => Promise<PostResponse>;
}

export const Composer = memo(function Composer({
  channels,
  workers,
  operator,
  defaultChannel,
  activeChannel,
  onSend,
}: ComposerProps) {
  const [text, setText] = useState("");
  const [channel, setChannel] = useState(defaultChannel);
  const [hint, setHint] = useState("");
  const [hintErr, setHintErr] = useState(false);
  const [sending, setSending] = useState(false);
  const [emojiOpen, setEmojiOpen] = useState(false);
  const [mentionOpen, setMentionOpen] = useState(false);
  const [mentionMode, setMentionMode] = useState<"mention" | "command">("mention");
  const [mentionItems, setMentionItems] = useState<MentionItem[]>([]);
  const [mentionIndex, setMentionIndex] = useState(0);
  const [confirmedTags, setConfirmedTags] = useState<string[]>([]);
  const [attachments, setAttachments] = useState<PendingAttachment[]>([]);
  const [dragActive, setDragActive] = useState(false);

  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const mirrorRef = useRef<HTMLDivElement | null>(null);
  const emojiBtnRef = useRef<HTMLButtonElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const hintTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const blurTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const mentionCtxRef = useRef<MentionContext | null>(null);
  const mentionQueryRef = useRef<string | null>(null);
  const pendingCaretRef = useRef<number | null>(null);
  const mentionItemsRef = useRef<MentionItem[]>([]);
  const mentionIndexRef = useRef(0);
  const confirmedTagsRef = useRef<string[]>([]);
  const attSeqRef = useRef(0);
  const dragDepthRef = useRef(0);
  const attachmentsRef = useRef<PendingAttachment[]>([]);
  attachmentsRef.current = attachments;

  const channelNames = useMemo(() => (channels || []).map((c) => c.name), [channels]);

  useEffect(() => {
    setChannel((prev) => {
      if (activeChannel && activeChannel !== "*" && channelNames.includes(activeChannel)) {
        return activeChannel;
      }
      if (channelNames.includes(prev)) return prev;
      return channelNames.includes(defaultChannel)
        ? defaultChannel
        : channelNames[0] || defaultChannel || "main";
    });
  }, [activeChannel, channelNames, defaultChannel]);

  useEffect(() => {
    const ta = textareaRef.current;
    if (!ta) return;
    // Batch the auto-grow measurement to the next frame so typing never
    // forces a synchronous layout in the keystroke commit path.
    const raf = requestAnimationFrame(() => {
      ta.style.height = "auto";
      const full = ta.scrollHeight;
      ta.style.height = `${Math.min(Math.max(full, 36), 200)}px`;
      ta.style.overflowY = full > 200 ? "auto" : "hidden";
    });
    return () => cancelAnimationFrame(raf);
  }, [text]);

  useEffect(() => {
    if (pendingCaretRef.current === null) return;
    const pos = pendingCaretRef.current;
    pendingCaretRef.current = null;
    const ta = textareaRef.current;
    if (ta) {
      ta.setSelectionRange(pos, pos);
      ta.focus();
    }
  }, [text]);

  useEffect(() => {
    return () => {
      if (hintTimerRef.current) clearTimeout(hintTimerRef.current);
      if (blurTimerRef.current) clearTimeout(blurTimerRef.current);
    };
  }, []);

  useEffect(() => {
    return () => {
      for (const item of attachmentsRef.current) {
        item.abort?.abort();
        revokePreview(item.preview);
      }
    };
  }, []);

  const setComposeHint = useCallback((value: string, isErr = false, holdMs = 8000): void => {
    setHint(value || "");
    setHintErr(isErr);
    if (hintTimerRef.current) {
      clearTimeout(hintTimerRef.current);
      hintTimerRef.current = null;
    }
    if (holdMs !== 0) {
      hintTimerRef.current = setTimeout(() => {
        setHint("");
        setHintErr(false);
        hintTimerRef.current = null;
      }, holdMs || 8000);
    }
  }, []);

  const closeMention = useCallback((): void => {
    if (
      !mentionOpen &&
      mentionCtxRef.current === null &&
      mentionQueryRef.current === null &&
      mentionItemsRef.current.length === 0
    ) {
      return;
    }
    mentionCtxRef.current = null;
    mentionQueryRef.current = null;
    mentionItemsRef.current = EMPTY_MENTIONS;
    mentionIndexRef.current = 0;
    setMentionOpen(false);
    setMentionItems(EMPTY_MENTIONS);
    setMentionIndex(0);
    setMentionMode("mention");
  }, [mentionOpen]);

  const closeEmoji = useCallback((): void => {
    setEmojiOpen(false);
  }, []);

  const hoverMention = useCallback((index: number): void => {
    mentionIndexRef.current = index;
    setMentionIndex(index);
  }, []);

  const updateMention = useCallback((): void => {
    const ta = textareaRef.current;
    if (!ta) return;
    const caret = typeof ta.selectionStart === "number" ? ta.selectionStart : ta.value.length;
    const ctx = mentionContextAt(ta.value, caret);
    if (!ctx) {
      closeMention();
      return;
    }
    if (ctx.query !== mentionQueryRef.current) {
      mentionIndexRef.current = 0;
      mentionQueryRef.current = ctx.query;
      setMentionIndex(0);
    }
    const items =
      ctx.mode === "command"
        ? filteredCommands(ctx.query)
        : filteredMentions(ctx.query, workers, channels);
    const capped = items.slice(0, 30);
    if (mentionIndexRef.current >= capped.length) {
      mentionIndexRef.current = 0;
      setMentionIndex(0);
    }
    mentionCtxRef.current = ctx;
    mentionItemsRef.current = capped;
    setMentionMode(ctx.mode);
    setMentionItems(capped);
    setMentionOpen(true);
  }, [channels, closeMention, workers]);

  const acceptMention = useCallback(
    (index: number): void => {
      const ta = textareaRef.current;
      const item = mentionItemsRef.current[index];
      const ctx = mentionCtxRef.current;
      if (!ta || !item || !ctx) {
        closeMention();
        return;
      }
      const value = ta.value;
      const before = value.slice(0, ctx.start);
      const after = value.slice(ctx.end);
      const insertion = `${ctx.mode === "command" ? "/" : "@"}${item.value} `;
      pendingCaretRef.current = (before + insertion).length;
      if (ctx.mode === "mention") {
        const tag = item.value.toLowerCase();
        if (!confirmedTagsRef.current.includes(tag)) {
          const next = [...confirmedTagsRef.current, tag];
          confirmedTagsRef.current = next;
          setConfirmedTags(next);
        }
      }
      setText(before + insertion + after);
      closeMention();
    },
    [closeMention],
  );

  const moveMention = useCallback((delta: number): void => {
    const len = mentionItemsRef.current.length;
    if (!len) return;
    const next = (mentionIndexRef.current + delta + len) % len;
    mentionIndexRef.current = next;
    setMentionIndex(next);
  }, []);

  const insertEmoji = useCallback((emoji: string): void => {
    const ta = textareaRef.current;
    if (!ta) {
      setText((t) => t + emoji);
      return;
    }
    const start = typeof ta.selectionStart === "number" ? ta.selectionStart : ta.value.length;
    const end = typeof ta.selectionEnd === "number" ? ta.selectionEnd : start;
    const value = ta.value;
    const next = value.slice(0, start) + emoji + value.slice(end);
    pendingCaretRef.current = start + emoji.length;
    setText(next);
  }, []);

  const removeAttachment = useCallback((id: string): void => {
    const item = attachmentsRef.current.find((a) => a.id === id);
    item?.abort?.abort();
    if (item) revokePreview(item.preview);
    attachmentsRef.current = attachmentsRef.current.filter((a) => a.id !== id);
    setAttachments((prev) => prev.filter((a) => a.id !== id));
  }, []);

  const startUpload = useCallback(
    (item: PendingAttachment): void => {
      const abort = new AbortController();
      setAttachments((prev) =>
        prev.map((a) => (a.id === item.id ? { ...a, status: "uploading", error: undefined, abort } : a)),
      );
      uploadAttachment(item.file, abort.signal)
        .then((ref) => {
          setAttachments((prev) =>
            prev.map((a) => (a.id === item.id ? { ...a, status: "ready", ref, abort: undefined } : a)),
          );
        })
        .catch((err: unknown) => {
          if (abort.signal.aborted) return;
          const msg = err instanceof Error ? err.message : "Image upload failed";
          setAttachments((prev) =>
            prev.map((a) => (a.id === item.id ? { ...a, status: "error", abort: undefined, error: msg } : a)),
          );
          setComposeHint(msg || "Image upload failed — retry or remove.", true);
        });
    },
    [setComposeHint],
  );

  const addFiles = useCallback(
    (files: readonly File[]): void => {
      if (files.length === 0) return;
      const existing = attachmentsRef.current;
      const error = validateAttachmentBatch(
        files,
        existing.length,
        existing.reduce((sum, a) => sum + a.file.size, 0),
      );
      if (error) {
        setComposeHint(error, true);
        return;
      }
      const next: PendingAttachment[] = files.map((file) => {
        const id = `att-${++attSeqRef.current}`;
        const preview =
          typeof URL !== "undefined" && typeof URL.createObjectURL === "function"
            ? URL.createObjectURL(file)
            : "";
        return { id, file, preview, status: "uploading" };
      });
      attachmentsRef.current = [...existing, ...next];
      setAttachments((prev) => [...prev, ...next]);
      setComposeHint("", false, 0);
      for (const item of next) startUpload(item);
    },
    [setComposeHint, startUpload],
  );

  useEffect(() => {
    const modalOpen = (): boolean => document.querySelector('[role="dialog"][aria-modal="true"]') !== null;
    const onPaste = (e: ClipboardEvent): void => {
      if (e.defaultPrevented || modalOpen()) return;
      const target = e.target as HTMLElement | null;
      const editable = target?.closest?.("input, textarea, [contenteditable='true']");
      if (editable && target !== textareaRef.current) return;
      const files = filesOf(e.clipboardData);
      if (files.length === 0) return;
      e.preventDefault();
      closeMention();
      addFiles(files);
    };
    const fileDrag = (e: DragEvent): DataTransfer | null => {
      const dt = e.dataTransfer;
      return dt && Array.from(dt.types ?? []).includes("Files") ? dt : null;
    };
    const resetDrag = (): void => {
      dragDepthRef.current = 0;
      setDragActive(false);
    };
    const onEnter = (e: DragEvent): void => {
      const dt = fileDrag(e);
      if (!dt) return;
      if (modalOpen()) {
        resetDrag();
        return;
      }
      e.preventDefault();
      dragDepthRef.current += 1;
      setDragActive(true);
    };
    const onOver = (e: DragEvent): void => {
      const dt = fileDrag(e);
      if (!dt || modalOpen()) return;
      e.preventDefault();
      dt.dropEffect = "copy";
    };
    const onLeave = (e: DragEvent): void => {
      if (!fileDrag(e) || modalOpen()) return;
      dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
      if (dragDepthRef.current === 0) setDragActive(false);
    };
    const onDrop = (e: DragEvent): void => {
      const dt = fileDrag(e);
      if (!dt || modalOpen()) {
        resetDrag();
        return;
      }
      e.preventDefault();
      resetDrag();
      const files = filesOf(dt);
      if (files.length > 0) addFiles(files);
    };
    document.addEventListener("paste", onPaste);
    document.addEventListener("dragenter", onEnter);
    document.addEventListener("dragover", onOver);
    document.addEventListener("dragleave", onLeave);
    document.addEventListener("drop", onDrop);
    return () => {
      document.removeEventListener("paste", onPaste);
      document.removeEventListener("dragenter", onEnter);
      document.removeEventListener("dragover", onOver);
      document.removeEventListener("dragleave", onLeave);
      document.removeEventListener("drop", onDrop);
    };
  }, [addFiles, closeMention]);

  const send = useCallback(async (): Promise<void> => {
    if (sending) return;
    const ta = textareaRef.current;
    const value = text.trim();
    const ready = attachments.flatMap((a) => (a.status === "ready" && a.ref ? [a.ref] : []));
    if (!value) {
      ta?.focus();
      if (ready.length > 0) setComposeHint("Add a message with your images.", true);
      return;
    }
    if (value.length > CHAR_LIMIT) {
      setComposeHint(`message too long (${value.length}/${CHAR_LIMIT})`, true);
      return;
    }
    if (attachments.some((a) => a.status !== "ready")) {
      setComposeHint(
        attachments.some((a) => a.status === "error")
          ? "Retry or remove failed image uploads before sending."
          : "Uploading image…",
        true,
      );
      return;
    }
    const ch = channel || defaultChannel || channelNames[0] || "main";
    const outgoing = neutralizeUnconfirmedMentions(value, confirmedTagsRef.current);
    setSending(true);
    setComposeHint("sending…", false, 0);
    try {
      const res = await onSend(ch, outgoing, ready);
      if (!res || !res.ok || !res.post) {
        setComposeHint((res && res.error) || "send failed", true);
        return;
      }
      const post = res.post;
      setText("");
      for (const item of attachmentsRef.current) {
        item.abort?.abort();
        revokePreview(item.preview);
      }
      attachmentsRef.current = [];
      setAttachments([]);
      if (fileInputRef.current) fileInputRef.current.value = "";
      confirmedTagsRef.current = [];
      setConfirmedTags([]);
      closeMention();
      setEmojiOpen(false);
      const woke = res.woken || [];
      const queued = res.queued || [];
      const wokeTxt = woke.length ? ` — woke ${woke.map((n) => `@${n}`).join(", ")}` : "";
      const queuedTxt = queued.length ? ` — queued for ${queued.map((n) => `@${n}`).join(", ")}` : "";
      setComposeHint(
        `#${post.seq} posted to #${post.channel}${wokeTxt || queuedTxt || " — no @mentions; workers see it on their next wake (use @all to wake now)"}`,
        false,
        8000,
      );
      ta?.focus();
    } catch (e) {
      setComposeHint(`send failed: ${e instanceof Error ? e.message : String(e)}`, true);
    } finally {
      setSending(false);
    }
  }, [attachments, channel, channelNames, closeMention, defaultChannel, onSend, sending, setComposeHint, text]);

  const onKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>): void => {
    if (e.nativeEvent.isComposing) return;
    if (e.key === "Escape" && emojiOpen) {
      e.preventDefault();
      setEmojiOpen(false);
      return;
    }
    if (mentionOpen) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        moveMention(1);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        moveMention(-1);
        return;
      }
      if (e.key === "Tab") {
        if (mentionItemsRef.current.length) {
          e.preventDefault();
          acceptMention(mentionIndexRef.current);
        } else {
          closeMention();
        }
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        closeMention();
        return;
      }
    }
    if (e.key === "Enter" && !e.shiftKey && !e.altKey) {
      e.preventDefault();
      closeMention();
      void send();
    }
  };

  const onInput = (value: string, inputType?: string): void => {
    const pasteLike =
      inputType === "insertFromPaste" ||
      inputType === "insertFromDrop" ||
      inputType === "insertReplacementText";
    const bulk = pasteLike || isBulkInput(text, value, inputType);
    setText(value);
    if (emojiOpen) setEmojiOpen(false);
    if (bulk) {
      // Pasted/dropped/bulk input never auto-opens the mention menu. Existing
      // confirmed tags are kept unless filterConfirmedTags drops removed ones.
      closeMention();
    } else {
      updateMention();
    }
    if (confirmedTagsRef.current.length > 0) {
      const kept = filterConfirmedTags(value, confirmedTagsRef.current);
      if (kept.length !== confirmedTagsRef.current.length) {
        confirmedTagsRef.current = kept;
        setConfirmedTags(kept);
      }
    }
    if (hintErr) setComposeHint("", false, 0);
  };

  const placeholder = `Message the team as ${operator?.name || "operator"} — @ to mention (Tab completes), or /room-update <task>`;
  const inlineSegments = useMemo(
    () => highlightMentionSegments(text, confirmedTags),
    [text, confirmedTags],
  );

  return (
    <div className="compose-wrap">
      {dragActive ? <div className="compose-drop">Drop image to attach</div> : null}
      {mentionOpen ? (
        <MentionMenu
          items={mentionItems}
          activeIndex={mentionIndex}
          mode={mentionMode}
          onPick={acceptMention}
          onHover={hoverMention}
        />
      ) : null}
      {emojiOpen ? (
        <Suspense fallback={null}>
          <EmojiPicker onPick={insertEmoji} onClose={closeEmoji} anchorRef={emojiBtnRef} />
        </Suspense>
      ) : null}
      {attachments.length > 0 ? (
        <div className="compose-atts" role="list" aria-label="Image attachments">
          {attachments.map((item) => (
            <div
              key={item.id}
              className={`att-chip${item.status === "error" ? " err" : ""}`}
              role="listitem"
              title={item.error || item.file.name || "attached image"}
            >
              {item.preview ? <img src={item.preview} alt={item.file.name || "attached image"} /> : null}
              {item.status === "uploading" ? (
                <span className="att-state" aria-busy="true" aria-label="Uploading image">
                  …
                </span>
              ) : null}
              {item.status === "error" ? (
                <button
                  type="button"
                  className="att-retry"
                  aria-label={`Retry upload ${item.file.name || "image"}`}
                  onClick={() => startUpload(item)}
                >
                  ↻
                </button>
              ) : null}
              <button
                type="button"
                className="att-remove"
                aria-label={`Remove ${item.file.name || "image"}`}
                onClick={() => removeAttachment(item.id)}
              >
                ×
              </button>
            </div>
          ))}
        </div>
      ) : null}
      <form
        className="compose-row"
        autoComplete="off"
        onSubmit={(e) => {
          e.preventDefault();
          void send();
        }}
      >
        <div className="compose-input-wrap">
          <div className="compose-input-shell">
            {confirmedTags.length > 0 ? (
              <div className="compose-mirror" aria-hidden="true" ref={mirrorRef}>
                {inlineSegments.map((segment, index) =>
                  segment.mention ? (
                    <span key={index} className="compose-inline-tag">
                      {segment.text}
                    </span>
                  ) : (
                    <span key={index}>{segment.text}</span>
                  ),
                )}
                {text.endsWith("\n") ? "\u200b" : null}
              </div>
            ) : null}
            <textarea
              ref={textareaRef}
              className="compose-input"
              rows={1}
              value={text}
              placeholder={placeholder}
              maxLength={CHAR_LIMIT}
              aria-label="Message"
              onChange={(e) =>
                onInput(e.target.value, (e.nativeEvent as InputEvent).inputType)
              }
              onScroll={(e) => {
                if (mirrorRef.current) mirrorRef.current.scrollTop = e.currentTarget.scrollTop;
              }}
              onPaste={() => {
                closeMention();
              }}
              onDrop={() => {
                closeMention();
              }}
              onClick={() => {
                if (mentionOpen) closeMention();
              }}
              onKeyUp={(e) => {
                if (
                  mentionOpen &&
                  ["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)
                ) {
                  closeMention();
                }
              }}
              onKeyDown={onKeyDown}
              onBlur={() => {
                if (blurTimerRef.current) clearTimeout(blurTimerRef.current);
                blurTimerRef.current = setTimeout(() => {
                  closeMention();
                  blurTimerRef.current = null;
                }, 120);
              }}
            />
          </div>
          {hint ? <div className={`compose-hint${hintErr ? " err" : ""}`}>{hint}</div> : null}
        </div>
        <div className="compose-actions">
          <input
            ref={fileInputRef}
            type="file"
            accept={ATTACHMENT_MEDIA_TYPES.join(",")}
            multiple
            hidden
            onChange={(e) => {
              const picked = e.target.files ? Array.from(e.target.files) : [];
              e.target.value = "";
              addFiles(picked);
            }}
          />
          <select
            className="compose-channel"
            aria-label="Channel"
            value={channel}
            onChange={(e) => setChannel(e.target.value)}
          >
            {channelNames.map((name) => (
              <option key={name} value={name}>
                #{name}
              </option>
            ))}
          </select>
          <button
            className="attach-btn"
            type="button"
            title="Attach images"
            aria-label="Attach images"
            disabled={sending}
            onClick={() => fileInputRef.current?.click()}
          >
            📎
          </button>
          <button
            ref={emojiBtnRef}
            className="emoji-btn"
            type="button"
            title="Insert emoji"
            aria-expanded={emojiOpen}
            onClick={() => setEmojiOpen((v) => !v)}
          >
            😀
          </button>
          <button
            className="compose-send"
            type="submit"
            disabled={sending || attachments.some((a) => a.status !== "ready")}
          >
            {sending ? "Sending…" : "Send"}
          </button>
        </div>
      </form>
    </div>
  );
});
