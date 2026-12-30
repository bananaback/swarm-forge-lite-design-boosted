// Emoji catalog for the taskboard composer picker (220 emojis in 7 groups).
// Arrays copied verbatim (order and code points) from the legacy watch.py
// EMOJI_GROUPS table so existing behavior and tests stay byte-identical.

export interface EmojiGroup {
  readonly label: string;
  readonly emojis: readonly string[];
}

export const EMOJI_GROUPS: readonly EmojiGroup[] = [
  {
    label: "Favorites",
    emojis: [
      "😀", "😂", "😅", "😊", "😎", "🤔", "😭", "😡", "🥳", "🤝",
      "👍", "👎", "👏", "🙏", "🔥", "✅", "❌", "⚠️", "❤️", "🕯️",
      "🚀", "🎉", "💡", "👀", "🤖", "🧠", "🛠️", "📌", "🐛", "💩",
      "☕", "🍕", "🎯", "⚡", "🧪", "📈", "📉", "🧹", "🫡", "😴",
    ],
  },
  {
    label: "Faces",
    emojis: [
      "😃", "😄", "😁", "😆", "😉", "😋", "😍", "🥰", "😘", "😗",
      "😙", "😚", "🙂", "🙃", "😐", "😑", "😶", "😏", "😒", "🙄",
      "😬", "😮", "😯", "😲", "😳", "🥺", "😦", "😧", "😨", "😰",
      "😥", "😢", "😱", "😖", "😣",
    ],
  },
  {
    label: "People & Gestures",
    emojis: [
      "👋", "🤚", "🖐️", "✋", "🖖", "👌", "🤌", "🤏", "✌️", "🤞",
      "🤟", "🤘", "🤙", "👈", "👉", "👆", "👇", "☝️", "✊", "👊",
      "🤛", "🤜", "💪", "🦾", "🦵", "🦶", "👂", "👃", "🧑‍💻", "👨‍💻",
    ],
  },
  {
    label: "Work & Dev",
    emojis: [
      "💻", "🖥️", "⌨️", "🖱️", "🖨️", "📱", "📟", "☎️", "📞", "📠",
      "📡", "🔋", "🔌", "🔍", "🔎", "🔧", "🔨", "⚙️", "🧰", "🧲",
      "⚗️", "🔬", "🔭", "🩺", "📊", "📋", "📝", "📖", "📚", "📁",
      "📂", "🗂️", "🗃️", "🗄️", "📦", "📫", "📬", "📭", "📮", "🏷️",
      "💬", "💭", "🗯️", "🗨️",
    ],
  },
  {
    label: "Nature & Weather",
    emojis: [
      "✨", "🌟", "⭐", "🌙", "🌛", "🌜", "☀️", "🌤️", "⛅", "🌥️",
      "☁️", "🌦️", "🌧️", "⛈️", "🌩️", "🌨️", "❄️", "☃️", "⛄", "🌬️",
      "💨", "🌪️", "🌫️", "🌈", "☔", "☂️", "💧", "💦", "🌊", "🌋",
      "🌍",
    ],
  },
  {
    label: "Food & Drink",
    emojis: [
      "🍎", "🍏", "🍊", "🍋", "🍌", "🍉", "🍇", "🍓", "🫐", "🍈",
      "🍒", "🍑", "🥭", "🍍", "🥥", "🥝", "🍅", "🍆", "🥑", "🥦",
    ],
  },
  {
    label: "Animals",
    emojis: [
      "🐶", "🐱", "🐭", "🐹", "🐰", "🦊", "🐻", "🐼", "🐨", "🐯",
      "🦁", "🐮", "🐷", "🐸", "🐵", "🙈", "🙉", "🙊", "🐒", "🐔",
    ],
  },
];

/** Flat list of all emojis in group order (220 entries, unique). */
export const EMOJIS: readonly string[] = EMOJI_GROUPS.flatMap((group) => group.emojis);

/** Group labels in display order. */
export const EMOJI_GROUP_LABELS: readonly string[] = EMOJI_GROUPS.map((group) => group.label);

/** Total number of emojis exposed by the picker. */
export const EMOJI_COUNT: number = EMOJIS.length;
