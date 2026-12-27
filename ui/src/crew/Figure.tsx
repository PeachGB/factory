import { useId } from "react";
import { hairPaint, paint, skin, type Look } from "./look";

export type Pose = "idle" | "working" | "calling" | "off";

const HEAD = {
  round: { x: 30, y: 12, w: 36, h: 37, r: 18 },
  square: { x: 30, y: 13, w: 36, h: 36, r: 9 },
  long: { x: 32, y: 8, w: 32, h: 42, r: 16 },
} as const;

const BODY = "M22 66c0-7 6-12 14-12h24c8 0 14 5 14 12l-3 37a5 5 0 0 1-5 5H30a5 5 0 0 1-5-5z";

/** A painted table-football player. `bust` crops it for lists and pipeline nodes. */
export function Figure({
  look, size = 48, bust = true, pose = "idle", rod = false, title,
}: { look: Look; size?: number; bust?: boolean; pose?: Pose; rod?: boolean; title?: string }) {
  const id = useId();
  const box = bust ? { x: 8, y: 0, w: 80, h: 80 } : { x: 0, y: 0, w: 96, h: 150 };
  return (
    <svg
      className={`figure figure-${pose} ${bust ? "" : "figure-full"}`}
      width={size} height={(size * box.h) / box.w}
      viewBox={`${box.x} ${box.y} ${box.w} ${box.h}`}
      role={title ? "img" : undefined} aria-label={title} aria-hidden={title ? undefined : true}
    >
      <defs>
        <clipPath id={`${id}b`}><path d={BODY} /></clipPath>
      </defs>
      {rod && <><rect x="-4" y="76" width="104" height="7" fill="var(--rod)" /><rect x="-4" y="77.5" width="104" height="1.6" fill="var(--rod-lit)" /></>}
      <g className="figure-body">
        {!bust && <Legs look={look} />}
        <rect x="41" y="44" width="14" height="14" fill={skin(look.skin)} />
        <rect x="41" y="48" width="14" height="5" fill="#000" opacity=".16" />
        <g clipPath={`url(#${id}b)`}><Shirt look={look} /></g>
        <path d="M33 70v34M63 70v34" stroke="#000" strokeOpacity=".22" strokeWidth="2" strokeLinecap="round" />
        <path d="M41 54c1 5 13 5 14 0" fill="none" stroke="#000" strokeOpacity=".25" strokeWidth="2" />
        <g className="figure-head"><Head look={look} /></g>
      </g>
    </svg>
  );
}

function Legs({ look }: { look: Look }) {
  return (
    <>
      <path d="M32 104h32l1 16H31z" fill={paint(look.colorB)} />
      <path d="M33 120h30v14H33z" fill={skin(look.skin)} />
      <path d="M33 126h30v8H33z" fill={paint(look.colorA)} />
      <path d="M31 134h34l3 9a3 3 0 0 1-3 3H31a3 3 0 0 1-3-3z" fill="#1c2625" />
      <path d="M48 120v14" stroke="#000" strokeOpacity=".25" strokeWidth="2" />
    </>
  );
}

function Shirt({ look }: { look: Look }) {
  const a = paint(look.colorA);
  const b = paint(look.colorB);
  const base = <rect x="18" y="50" width="60" height="62" fill={a} />;
  switch (look.shirt) {
    case "plain": return <>{base}<path d="M36 54h24l-3 7H39z" fill={b} /></>;
    case "stripes": return <>{base}{[24, 40, 56, 72].map((x) => <rect key={x} x={x - 4} y="50" width="8" height="62" fill={b} />)}</>;
    case "band": return <>{base}<rect x="18" y="72" width="60" height="16" fill={b} /></>;
    case "sash": return <>{base}<path d="M22 52h14l40 50v14H66z" fill={b} /></>;
    case "halves": return <>{base}<rect x="48" y="50" width="30" height="62" fill={b} /></>;
    case "hoops": return <>{base}{[60, 78, 96].map((y) => <rect key={y} x="18" y={y} width="60" height="8" fill={b} />)}</>;
  }
}

function Head({ look }: { look: Look }) {
  const h = HEAD[look.head];
  const hair = hairPaint(look.hairColor);
  const gear = paint(look.colorA);
  const covered = look.gear === "helmet" || look.gear === "cap" || look.gear === "beret";
  const cap = `M${h.x} 29V${h.y + h.r}a${h.r} ${h.r} 0 0 1 ${h.r}-${h.r}h${h.w - 2 * h.r}a${h.r} ${h.r} 0 0 1 ${h.r} ${h.r}V29`;
  return (
    <>
      {look.hair === "long" && <path d={`M${h.x - 3} 26h${h.w + 6}v26q-4 4-9 2V30h-${h.w - 12}v24q-6 2-9-2z`} fill={hair} />}
      {look.hair === "bun" && !covered && <circle cx="48" cy={h.y - 2} r="7" fill={hair} />}
      <rect x={h.x} y={h.y} width={h.w} height={h.h} rx={h.r} fill={skin(look.skin)} />
      <path d={`M${h.x + h.w - 6} ${h.y + 8}q6 14 0 ${h.h - 14}q-3 5-8 6q8-14 8-${h.h - 8}z`} fill="#000" opacity=".1" />
      {look.hair === "short" && <path d={`${cap}q-6-7-${h.w / 2}-7t-${h.w / 2} 7z`} fill={hair} />}
      {(look.hair === "parted" || look.hair === "bun") && <path d={`${cap}q-14 0-${h.w - 9}-11q-3 8-9 11z`} fill={hair} />}
      {look.hair === "long" && <path d={`${cap}q-4-9-${h.w / 2}-10t-${h.w / 2} 10z`} fill={hair} />}
      {look.hair === "curly" && !covered && [31, 38, 48, 58, 65].map((x, i) => <circle key={x} cx={x} cy={[22, 14, 11, 14, 22][i]} r="7.5" fill={hair} />)}
      {look.hair === "curly" && covered && <path d={`M${h.x - 3} 22h7v10h-7zM${h.x + h.w - 4} 22h7v10h-7z`} fill={hair} />}
      {look.hair === "mohawk" && !covered && <path d="M43 3h10l1 18H42z" fill={hair} />}
      <Face look={look} hair={hair} />
      <Gear look={look} color={gear} accent={paint(look.colorB)} h={h} />
    </>
  );
}

function Face({ look, hair }: { look: Look; hair: string }) {
  const ink = "#1b1512";
  return (
    <>
      {look.face === "beard" && <path d="M31 34q2 5 8 4q9-3 18 0q6 1 8-4q0 17-17 17T31 34z" fill={hair} />}
      <g className="figure-eyes" fill={ink}><ellipse cx="41" cy="31" rx="2.3" ry="2.9" /><ellipse cx="55" cy="31" rx="2.3" ry="2.9" /></g>
      {look.face === "stern" && <path d="M36.500 26l7 2M59.500 26l-7 2" stroke={ink} strokeWidth="2" strokeLinecap="round" />}
      {look.face === "smile" && <path d="M42 39q6 5 12 0" fill="none" stroke={ink} strokeWidth="2" strokeLinecap="round" />}
      {(look.face === "calm" || look.face === "stern") && <path d="M44 41h8" stroke={ink} strokeWidth="2" strokeLinecap="round" />}
      {look.face === "moustache" && <path d="M48 37q-3-2-7 1q-3 2-5 1q2 5 7 4q3 0 5-3q2 3 5 3q5 1 7-4q-2 1-5-1q-4-3-7-1z" fill={hair} />}
      {look.face === "beard" && <path d="M44 41q4 3 8 0" fill="none" stroke={skin(look.skin)} strokeWidth="2.200" strokeLinecap="round" />}
    </>
  );
}

function Gear({ look, color, accent, h }: { look: Look; color: string; accent: string; h: (typeof HEAD)[keyof typeof HEAD] }) {
  const l = h.x, r = h.x + h.w;
  switch (look.gear) {
    case "none": return null;
    case "helmet": return <><path d={`M${l - 2} 23q0-20 20-20t20 20z`} fill="#f0b429" /><path d="M44 3h8v20h-8z" fill="#fff" opacity=".35" /><rect x={l - 6} y="21" width={h.w + 12} height="5" rx="2.500" fill="#c98a12" /></>;
    case "visor": return <><rect x={l - 2} y="14" width={h.w + 4} height="6" rx="3" fill="#23302f" /><path d={`M${l - 1} 20h${h.w + 2}v16q0 6-8 6H${l + 7}q-8 0-8-6z`} fill="#9fd4e6" opacity=".55" /><path d={`M${l + 4} 23l9 0l-7 14h-2z`} fill="#fff" opacity=".6" /></>;
    case "loupe": return <><circle cx="55" cy="31" r="7.500" fill="#dff1f5" fillOpacity=".55" stroke="#8a6a1c" strokeWidth="2.600" /><path d="M60.500 36.500l8 9" stroke="#8a6a1c" strokeWidth="3.400" strokeLinecap="round" /></>;
    case "beret": return <><path d={`M${l - 5} 20q-1-15 23-16q22 0 20 13q-1 5-12 4q-18-3-31-1z`} fill={color} /><path d="M50 5l2-4" stroke={color} strokeWidth="3" strokeLinecap="round" /></>;
    case "headset": return <><path d={`M${l - 1} 30V26q0-19 ${h.w / 2 + 1}-19t${h.w / 2 + 1} 19v4`} fill="none" stroke="#23302f" strokeWidth="3.500" /><rect x={l - 5} y="25" width="8" height="13" rx="3.500" fill={accent} /><rect x={r - 3} y="25" width="8" height="13" rx="3.500" fill={accent} /><path d={`M${l - 1} 38q1 7 11 6`} fill="none" stroke="#23302f" strokeWidth="2" /><circle cx={l + 11} cy="44" r="2.200" fill="#23302f" /></>;
    case "cap": return <><path d={`M${l - 1} 21q0-16 ${h.w / 2 + 1}-16t${h.w / 2 + 1} 16z`} fill={color} /><path d={`M${l - 1} 18h${h.w - 2}q14 0 15 6q-20-3-${h.w + 13}-1z`} fill={accent} /></>;
    case "goggles": return <><rect x={l - 1} y="16" width={h.w + 2} height="4" fill="#23302f" /><circle cx="40" cy="18" r="6.500" fill="#bfe3ea" stroke="#23302f" strokeWidth="2.500" /><circle cx="56" cy="18" r="6.500" fill="#bfe3ea" stroke="#23302f" strokeWidth="2.500" /><path d="M37 16l3-2M53 16l3-2" stroke="#fff" strokeWidth="2" strokeLinecap="round" /></>;
    case "pencil": return <><path d={`M${r - 3} 30l9-19l4 2l-9 19z`} fill="#f0b429" /><path d={`M${r + 6} 11l3-6l1 8z`} fill="#23302f" /></>;
    case "glasses": return <g fill="none" stroke="#23302f" strokeWidth="2.200"><circle cx="41" cy="31" r="6" /><circle cx="55" cy="31" r="6" /><path d={`M47 31h2M35 30l-${35 - l}-2M61 30l${r - 61}-2`} /></g>;
  }
}
