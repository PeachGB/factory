import "@fontsource-variable/archivo/wdth.css";
import "@fontsource-variable/chivo-mono/wght.css";
import "./styles/tokens.css";
import { createRoot } from "react-dom/client";
import { Figure } from "./crew/Figure";
import { GEAR, lookFor, type Look } from "./crew/look";

const crew: [string, Look][] = [
  ["Líder", { head: "round", hair: "short", gear: "headset", shirt: "sash", face: "smile", skin: 1, hairColor: 0, colorA: 9, colorB: 6 }],
  ["Arquitecta", { head: "long", hair: "bun", gear: "pencil", shirt: "halves", face: "calm", skin: 0, hairColor: 5, colorA: 4, colorB: 9 }],
  ["Constructor", { head: "square", hair: "short", gear: "helmet", shirt: "stripes", face: "moustache", skin: 2, hairColor: 1, colorA: 5, colorB: 9 }],
  ["QA", { head: "round", hair: "curly", gear: "goggles", shirt: "band", face: "smile", skin: 3, hairColor: 0, colorA: 3, colorB: 2 }],
  ["Seguridad", { head: "square", hair: "none", gear: "visor", shirt: "plain", face: "stern", skin: 4, hairColor: 0, colorA: 11, colorB: 1 }],
  ["Reviewer", { head: "long", hair: "parted", gear: "loupe", shirt: "hoops", face: "stern", skin: 1, hairColor: 4, colorA: 7, colorB: 9 }],
  ["Producto", { head: "round", hair: "long", gear: "glasses", shirt: "plain", face: "smile", skin: 2, hairColor: 2, colorA: 1, colorB: 9 }],
  ["Diseño", { head: "long", hair: "long", gear: "beret", shirt: "stripes", face: "calm", skin: 0, hairColor: 3, colorA: 0, colorB: 9 }],
  ["Release", { head: "round", hair: "curly", gear: "cap", shirt: "band", face: "beard", skin: 1, hairColor: 1, colorA: 6, colorB: 2 }],
];
const Theme = ({ t }: { t: string }) => {
  return (
    <div style={{ background: t === "dark" ? "#0f2224" : "#dfe7e3", color: t === "dark" ? "#e6efeb" : "#14292b", padding: 24, fontFamily: "var(--sans)" }}>
      <div style={{ display: "flex", gap: 18 }}>{crew.map(([n, l]) => <div key={n} style={{ textAlign: "center" }}><Figure look={l} size={120} bust={false} rod /><div style={{ fontWeight: 650, fontStretch: "112%" }}>{n}</div></div>)}</div>
      <div style={{ display: "flex", gap: 14, marginTop: 16 }}>{crew.map(([n, l]) => <Figure key={n} look={l} size={48} />)}{crew.map(([n, l]) => <Figure key={n} look={l} size={28} />)}</div>
      <div style={{ display: "flex", gap: 14, marginTop: 16 }}>{Array.from({ length: 16 }, (_, i) => <Figure key={i} look={lookFor("agente " + i)} size={64} />)}</div>
      <div style={{ display: "flex", gap: 14, marginTop: 16 }}>{GEAR.map((g) => <Figure key={g} look={{ ...crew[0]![1], gear: g, hair: "curly" }} size={64} />)}</div>
    </div>
  );
};
createRoot(document.getElementById("root")!).render(<><Theme t="light" /><Theme t="dark" /></>);
