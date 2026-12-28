/** Small stroke icons drawn on a 16 grid. Paths are ours; no icon package is needed for two dozen glyphs. */
const PATHS = {
  close: "M4 4l8 8M12 4l-8 8",
  plus: "M8 3v10M3 8h10",
  check: "M3 8.500l3.200 3.200L13 4.800",
  cross: "M4.500 4.500l7 7M11.500 4.500l-7 7",
  bell: "M4 11V7.500a4 4 0 0 1 8 0V11l1.200 1.500H2.800zM6.700 14.500h2.600",
  play: "M5 3.500v9l7-4.500z",
  pause: "M5.500 3.500v9M10.500 3.500v9",
  stop: "M4.500 4.500h7v7h-7z",
  clock: "M8 2.500a5.500 5.500 0 1 1 0 11a5.500 5.500 0 0 1 0-11M8 5v3.200l2.200 1.300",
  skip: "M3.500 8h9",
  dot: "M8 5.500a2.500 2.500 0 1 1 0 5a2.500 2.500 0 0 1 0-5",
  spin: "M8 2.500a5.500 5.500 0 1 1-5.200 3.700",
  up: "M8 13V3.500M4 7.500l4-4l4 4",
  down: "M8 3v9.500M4 8.500l4 4l4-4",
  left: "M10 3.500L5.500 8L10 12.500",
  right: "M6 3.500L10.500 8L6 12.500",
  gear: "M8 5.800a2.200 2.200 0 1 1 0 4.400a2.200 2.200 0 0 1 0-4.400M8 1.800v2M8 12.200v2M1.800 8h2M12.200 8h2M3.600 3.600l1.400 1.400M11 11l1.400 1.400M12.400 3.600L11 5M5 11l-1.400 1.400",
  folder: "M2 4.500h4.200l1.300 1.700H14v6.800H2z",
  file: "M4 2h5l3 3v9H4zM9 2v3h3",
  terminal: "M2 3h12v10H2zM4.500 6l2 2l-2 2M8.500 10.200h3",
  merge: "M4.500 5.500v5M4.500 7.500c0 2.500 3 3 5 3M4.500 2.500a1.500 1.500 0 1 1 0 3a1.500 1.500 0 0 1 0-3M4.500 10.500a1.500 1.500 0 1 1 0 3a1.500 1.500 0 0 1 0-3M11 9a1.500 1.500 0 1 1 0 3a1.500 1.500 0 0 1 0-3",
  pipe: "M2 5h4v6H2zM10 2.500h4v4h-4zM10 9.500h4v4h-4zM6 8h2M8 4.500v7M8 4.500h2M8 11.500h2",
  agents: "M8 2L10 4L8 6L6 4zM4 9L6 11L4 13L2 11zM12 9L14 11L12 13L10 11zM7.200 5.800L4.800 9.200M8.800 5.800L11.200 9.200",
  lead: "M3 3h10v10H3zM3 6.500h10M6.500 6.500V13",
  product: "M4 3h8v10H4zM6 2h4v2H6zM6 6h4M6 8.500h4M6 11h2.500",
  architect: "M2 13.500h12M4 13.500V5l4-2.500L12 5v8.500M6.500 13.500V9.500h3v4",
  design: "M2.500 8a5.500 5.500 0 1 1 11 0a5.500 5.500 0 0 1-11 0M8 5v6M5 8h6",
  build: "M3 13l1-3.500L10.500 3L13 5.500L6.500 12zM9.500 4l2.500 2.500M4.500 10.500l1 1",
  qa: "M3 3h10v10H3zM5.200 8l1.800 1.800L10.800 6.500",
  security: "M8 2l5 1.800v3.500c0 3-2 5.200-5 6.700c-3-1.500-5-3.700-5-6.700V3.800zM5.700 8l1.500 1.500L10.500 6.300",
  release: "M2.500 13.500h11M4 10.500h8M8 2.500v6M5.500 5L8 2.500L10.500 5",
  review: "M7 2.500a4.500 4.500 0 1 1 0 9a4.500 4.500 0 0 1 0-9M10.500 10.500l3.200 3.200M5 7l1.500 1.500L9 5.800",
  intake: "M2.500 4h11v8h-11zM2.500 4l5.500 4.500L13.500 4",
  lock: "M4 7.500h8v6H4zM5.500 7.500V5.300a2.500 2.500 0 0 1 5 0v2.200",
  copy: "M5.500 5.500h8v8h-8zM10.500 5.500v-3h-8v8h3",
  edit: "M3 13l.8-3L11 2.800l2.200 2.200L6 12.200z",
  trash: "M3 4.500h10M6 4.500V3h4v1.500M4.500 4.500l.6 9h5.800l.6-9",
  search: "M7 2.500a4.500 4.500 0 1 1 0 9a4.500 4.500 0 0 1 0-9M10.500 10.500l3.200 3.200",
  send: "M2.500 8L13.500 3L10 13.500L7.500 9z",
  warn: "M8 2.500l6 11H2zM8 6.500v3.300M8 11.500v.6",
  key: "M5.500 7.500a3 3 0 1 1 0 .1M8.300 7.500H14v2.500M11.500 7.500v2",
  sun: "M8 5.200a2.800 2.800 0 1 1 0 5.600a2.800 2.800 0 0 1 0-5.600M8 1.500v1.500M8 13v1.500M1.500 8H3M13 8h1.500",
  moon: "M12.800 9.800A5.500 5.500 0 0 1 6.200 3.200a5.500 5.500 0 1 0 6.600 6.600z",
  list: "M5.500 4h8M5.500 8h8M5.500 12h8M2.500 4h.5M2.500 8h.5M2.500 12h.5",
  import: "M8 2v7.500M4.800 6.500L8 9.700l3.200-3.200M3 13h10",
  export: "M8 10V2.500M4.800 5.500L8 2.300l3.200 3.200M3 13h10",
  chat: "M2.500 3h11v8H7l-3 2.500V11H2.500z",
} as const;

export type IconName = keyof typeof PATHS;
export const ICON_PATHS = PATHS;

export function Icon({ name, size = 16 }: { name: IconName; size?: number }) {
  return (
    <svg className={name === "spin" ? "icon icon-spin" : "icon"} width={size} height={size} viewBox="0 0 16 16" fill="none"
      stroke="currentColor" strokeWidth="1.600" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
      <path d={PATHS[name]} />
    </svg>
  );
}
