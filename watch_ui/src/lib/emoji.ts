// Emoji catalog for the taskboard composer picker (220 emojis in 7 groups).
// Encoded as one delimiter-joined string per group to keep the lazy chunk small.

export interface EmojiGroup {
  readonly label: string;
  readonly emojis: readonly string[];
}

const GROUPS: ReadonlyArray<readonly [string, string]> = [
  ["Favorites", "😀|😂|😅|😊|😎|🤔|😭|😡|🥳|🤝|👍|👎|👏|🙏|🔥|✅|❌|⚠️|❤️|🕯️|🚀|🎉|💡|👀|🤖|🧠|🛠️|📌|🐛|💩|☕|🍕|🎯|⚡|🧪|📈|📉|🧹|🫡|😴"],
  ["Faces", "😃|😄|😁|😆|😉|😋|😍|🥰|😘|😗|😙|😚|🙂|🙃|😐|😑|😶|😏|😒|🙄|😬|😮|😯|😲|😳|🥺|😦|😧|😨|😰|😥|😢|😱|😖|😣"],
  ["People & Gestures", "👋|🤚|🖐️|✋|🖖|👌|🤌|🤏|✌️|🤞|🤟|🤘|🤙|👈|👉|👆|👇|☝️|✊|👊|🤛|🤜|💪|🦾|🦵|🦶|👂|👃|🧑‍💻|👨‍💻"],
  ["Work & Dev", "💻|🖥️|⌨️|🖱️|🖨️|📱|📟|☎️|📞|📠|📡|🔋|🔌|🔍|🔎|🔧|🔨|⚙️|🧰|🧲|⚗️|🔬|🔭|🩺|📊|📋|📝|📖|📚|📁|📂|🗂️|🗃️|🗄️|📦|📫|📬|📭|📮|🏷️|💬|💭|🗯️|🗨️"],
  ["Nature & Weather", "✨|🌟|⭐|🌙|🌛|🌜|☀️|🌤️|⛅|🌥️|☁️|🌦️|🌧️|⛈️|🌩️|🌨️|❄️|☃️|⛄|🌬️|💨|🌪️|🌫️|🌈|☔|☂️|💧|💦|🌊|🌋|🌍"],
  ["Food & Drink", "🍎|🍏|🍊|🍋|🍌|🍉|🍇|🍓|🫐|🍈|🍒|🍑|🥭|🍍|🥥|🥝|🍅|🍆|🥑|🥦"],
  ["Animals", "🐶|🐱|🐭|🐹|🐰|🦊|🐻|🐼|🐨|🐯|🦁|🐮|🐷|🐸|🐵|🙈|🙉|🙊|🐒|🐔"],
];

export const EMOJI_GROUPS: readonly EmojiGroup[] = GROUPS.map(([label, raw]) => ({
  label,
  emojis: raw.split("|"),
}));

/** Flat list of all emojis in group order (220 entries, unique). */
export const EMOJIS: readonly string[] = EMOJI_GROUPS.flatMap((group) => group.emojis);

/** Group labels in display order. */
export const EMOJI_GROUP_LABELS: readonly string[] = EMOJI_GROUPS.map((group) => group.label);

/** Total number of emojis exposed by the picker. */
export const EMOJI_COUNT: number = EMOJIS.length;
