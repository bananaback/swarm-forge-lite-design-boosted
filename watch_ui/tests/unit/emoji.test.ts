import { describe, expect, it } from "vitest";
import {
  EMOJI_COUNT,
  EMOJI_GROUPS,
  EMOJI_GROUP_LABELS,
  EMOJIS,
} from "../../src/lib/emoji";

// Exact catalog copied from legacy watch.py EMOJI_GROUPS (order + code points).
const EXPECTED_GROUPS: ReadonlyArray<{ label: string; emojis: readonly string[] }> = [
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

describe("emoji catalog", () => {
  it("has exactly 7 groups in legacy order with exact labels", () => {
    expect(EMOJI_GROUPS).toHaveLength(7);
    expect(EMOJI_GROUP_LABELS).toEqual([
      "Favorites",
      "Faces",
      "People & Gestures",
      "Work & Dev",
      "Nature & Weather",
      "Food & Drink",
      "Animals",
    ]);
    expect(EMOJI_GROUPS.map((g) => g.label)).toEqual(EXPECTED_GROUPS.map((g) => g.label));
  });

  it("keeps the exact 220 emojis per group (order and code points)", () => {
    expect(EMOJI_GROUPS.map((g) => g.emojis)).toEqual(EXPECTED_GROUPS.map((g) => g.emojis));
    expect(EMOJI_GROUPS.map((g) => g.emojis.length)).toEqual([40, 35, 30, 44, 31, 20, 20]);
    expect(EMOJI_GROUPS.reduce((n, g) => n + g.emojis.length, 0)).toBe(220);
  });

  it("flattens to 220 unique non-empty emojis matching group order", () => {
    expect(EMOJI_COUNT).toBe(220);
    expect(EMOJIS).toHaveLength(220);
    expect(EMOJIS).toEqual(EMOJI_GROUPS.flatMap((g) => [...g.emojis]));
    expect(new Set(EMOJIS).size).toBe(220);
    for (const emoji of EMOJIS) {
      expect(typeof emoji).toBe("string");
      expect(emoji.length).toBeGreaterThan(0);
    }
  });

  it("keeps Favorites 40 with the legacy first/last entries", () => {
    const favorites = EMOJI_GROUPS[0];
    expect(favorites).toBeDefined();
    expect(favorites?.emojis[0]).toBe("😀");
    expect(favorites?.emojis[39]).toBe("😴");
    expect(favorites?.emojis).toContain("🕯️");
    expect(favorites?.emojis).toContain("✅");
  });
});
