/** How a crew member is drawn. Stored in the agent document; every field is an enum or a palette index. */
export const HEADS = ["round", "square", "long"] as const;
export const HAIR = ["none", "short", "parted", "curly", "long", "bun", "mohawk"] as const;
export const GEAR = ["none", "helmet", "visor", "loupe", "beret", "headset", "cap", "goggles", "pencil", "glasses"] as const;
export const SHIRTS = ["plain", "stripes", "band", "sash", "halves", "hoops"] as const;
export const FACES = ["calm", "smile", "stern", "moustache", "beard"] as const;

export type Look = {
  head: (typeof HEADS)[number];
  hair: (typeof HAIR)[number];
  gear: (typeof GEAR)[number];
  shirt: (typeof SHIRTS)[number];
  face: (typeof FACES)[number];
  skin: number;
  hairColor: number;
  colorA: number;
  colorB: number;
};

/** Enamel paints. Shirts and gear use them in both themes, so they must hold up on light and dark. */
export const PAINT = [
  "#c8372d", "#e07b1a", "#f0b429", "#3f8f4f", "#1f7a78", "#2f6fc0", "#28388f", "#7a3f98", "#d4608a", "#f3efe2", "#8b9a96", "#23302f",
] as const;
export const SKIN = ["#f3d3b3", "#e2b48a", "#c98f62", "#9c6640", "#6e452c", "#d9c7a0"] as const;
export const HAIR_PAINT = ["#2a211d", "#5b3a22", "#a4622a", "#d9a441", "#b8bcb8", "#8f2f24"] as const;

const pick = <T,>(list: readonly T[], n: number): T => list[((n % list.length) + list.length) % list.length]!;
export const paint = (n: number) => pick(PAINT, n);
export const skin = (n: number) => pick(SKIN, n);
export const hairPaint = (n: number) => pick(HAIR_PAINT, n);

/** The same name always gives the same figure, so a new agent never starts out faceless. */
export function lookFor(seed: string): Look {
  let h = 2166136261;
  for (const c of seed) h = Math.imul(h ^ c.codePointAt(0)!, 16777619) >>> 0;
  const next = (n: number) => {
    h = Math.imul(h ^ (h >>> 13), 1540483477) >>> 0;
    return (h >>> 8) % n;
  };
  const colorA = next(PAINT.length);
  return {
    head: pick(HEADS, next(3)),
    hair: pick(HAIR, next(7)),
    gear: pick(GEAR, next(10)),
    shirt: pick(SHIRTS, next(6)),
    face: pick(FACES, next(5)),
    skin: next(SKIN.length),
    hairColor: next(HAIR_PAINT.length),
    colorA,
    colorB: (colorA + 3 + next(6)) % PAINT.length,
  };
}

/** Stands on empty screens. */
export const CAPTAIN: Look = { head: "round", hair: "short", gear: "headset", shirt: "sash", face: "smile", skin: 1, hairColor: 0, colorA: 9, colorB: 6 };
