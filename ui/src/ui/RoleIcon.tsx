import { useId } from "react";
import type { AgentDoc } from "../api/types.gen";
import { ICON_PATHS, IconName } from "./Icon";

export type AgentRole = AgentDoc["role"];

export const ROLE_ICON: Record<AgentRole, IconName> = {
  lead: "lead",
  product: "product",
  architect: "architect",
  design: "design",
  build: "build",
  qa: "qa",
  security: "security",
  release: "release",
  review: "review",
  chat: "chat",
  intake: "intake",
  splitter: "pipe",
};

/** One colour family per role, with a light and a dark step for the shell gradient. */
const ROLE_PAINT: Record<AgentRole, { light: string; dark: string; accent: string }> = {
  lead: { light: "#818cf8", dark: "#4338ca", accent: "#c7d2fe" },
  product: { light: "#67e8f9", dark: "#0e7490", accent: "#a5f3fc" },
  architect: { light: "#c4b5fd", dark: "#6d28d9", accent: "#ede9fe" },
  design: { light: "#f9a8d4", dark: "#be185d", accent: "#fce7f3" },
  build: { light: "#fcd34d", dark: "#b45309", accent: "#fef3c7" },
  qa: { light: "#6ee7b7", dark: "#047857", accent: "#d1fae5" },
  security: { light: "#94a3b8", dark: "#334155", accent: "#cbd5e1" },
  release: { light: "#fca5a5", dark: "#b91c1c", accent: "#fee2e2" },
  review: { light: "#5eead4", dark: "#0f766e", accent: "#ccfbf1" },
  chat: { light: "#93c5fd", dark: "#1d4ed8", accent: "#dbeafe" },
  intake: { light: "#d8b4fe", dark: "#7e22ce", accent: "#f3e8ff" },
  splitter: { light: "#bef264", dark: "#4d7c0f", accent: "#ecfccb" },
};

export type IconPose = "idle" | "working" | "calling" | "off";

/** Original illustrated robot head: consistent serious design, depth, a colour per role and a small role glyph badge. */
export function RoleIcon({ role, size = 40, pose = "idle" }: { role: AgentRole; size?: number; pose?: IconPose }) {
  const rawId = useId();
  const id = rawId.replace(/[^a-zA-Z0-9_-]/g, "");
  const glyph = ROLE_ICON[role];
  const paint = ROLE_PAINT[role];
  return (
    <span className={`role-icon role-icon-${pose}`} style={{ width: size, height: size }}>
      <svg className="robot-head" viewBox="0 0 48 48" width={size} height={size} aria-hidden>
        <defs>
          <linearGradient id={`${id}-shell`} x1="0" y1="0" x2="0.6" y2="1">
            <stop offset="0" stopColor={paint.light} />
            <stop offset="1" stopColor={paint.dark} />
          </linearGradient>
          <linearGradient id={`${id}-ear`} x1="0" y1="0" x2="1" y2="1">
            <stop offset="0" stopColor={paint.accent} />
            <stop offset="1" stopColor={paint.dark} />
          </linearGradient>
          <linearGradient id={`${id}-glass`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="#1b2636" />
            <stop offset="1" stopColor="#0b111b" />
          </linearGradient>
        </defs>
        <path d="M24 12V7" fill="none" stroke="var(--ink)" strokeWidth="2.2" strokeLinecap="round" />
        <circle cx="24" cy="5" r="4.2" fill={paint.accent} opacity=".28" />
        <rect x="21.2" y="2.4" width="5.6" height="5.2" rx="1.7" fill={paint.accent} stroke="var(--ink)" strokeWidth="1.2" />
        <path d="M15 11.5l-3-3M33 11.5l3-3" fill="none" stroke="var(--ink)" strokeWidth="1.7" strokeLinecap="round" opacity=".55" />
        <rect x="3.2" y="18" width="4.6" height="11" rx="2" fill={`url(#${id}-ear)`} stroke="var(--ink)" strokeWidth="1.3" />
        <rect x="40.2" y="18" width="4.6" height="11" rx="2" fill={`url(#${id}-ear)`} stroke="var(--ink)" strokeWidth="1.3" />
        <rect x="6.8" y="10.8" width="34.4" height="28.4" rx="8.2" fill={`url(#${id}-shell)`} stroke="var(--ink)" strokeWidth="1.9" />
        <path d="M12.5 13.7h20.8" fill="none" stroke="#fff" strokeOpacity=".33" strokeWidth="1.7" strokeLinecap="round" />
        <path d="M9.6 32.5c1.7 3.3 4.8 5.2 8.9 5.2h11c4.1 0 7.2-1.9 8.9-5.2z" fill="#000" opacity=".14" />
        <circle cx="12" cy="15.8" r="1.1" fill="#fff" opacity=".55" />
        <circle cx="35.8" cy="15.8" r="1.1" fill="#fff" opacity=".55" />
        <rect x="11.6" y="17.2" width="24.8" height="10.8" rx="4.8" fill={`url(#${id}-glass)`} stroke="var(--ink)" strokeWidth="1.5" />
        <path d="M15.6 19.4c4-1.2 10.3-1.2 15.4-.2" fill="none" stroke="#fff" strokeOpacity=".24" strokeWidth="1.5" strokeLinecap="round" />
        <rect className="robot-eye" x="17.2" y="21.2" width="4.6" height="2.5" rx="1.2" fill={paint.accent} />
        <rect className="robot-eye" x="26.2" y="21.2" width="4.6" height="2.5" rx="1.2" fill={paint.accent} />
        <path d="M16 31h4M22 31h4M28 31h4" fill="none" stroke="var(--ink)" strokeWidth="1.4" strokeLinecap="round" opacity=".38" />
        <g transform="translate(31.5 29.5)">
          <rect x="0" y="0" width="15.5" height="15.5" rx="5" fill="var(--sheet)" stroke={paint.dark} strokeWidth="1.8" />
          <rect x="1.4" y="1.4" width="12.7" height="12.7" rx="3.8" fill={paint.accent} opacity=".22" />
          <path d={ICON_PATHS[glyph]} fill="none" stroke="var(--ink)" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" transform="translate(3 3) scale(.6)" />
        </g>
      </svg>
    </span>
  );
}
