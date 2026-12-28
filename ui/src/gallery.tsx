import "@fontsource-variable/archivo/wdth.css";
import "@fontsource-variable/chivo-mono/wght.css";
import "./styles/tokens.css";
import { createRoot } from "react-dom/client";
import type { AgentDoc } from "./api/types.gen";
import { useText } from "./text";
import { RoleIcon, ROLE_ICON } from "./ui/RoleIcon";

const roles = Object.keys(ROLE_ICON) as AgentDoc["role"][];
const Theme = ({ t }: { t: string }) => {
  const { roleName } = useText();
  return (
    <div style={{ background: t === "dark" ? "#0f2224" : "#dfe7e3", color: t === "dark" ? "#e6efeb" : "#14292b", padding: 24, fontFamily: "var(--sans)" }}>
      <div style={{ display: "flex", gap: 18, flexWrap: "wrap" }}>{roles.map((role) => (
        <div key={role} style={{ textAlign: "center" }}>
          <RoleIcon role={role} size={72} />
          <div style={{ marginTop: 6, fontWeight: 650, fontStretch: "112%" }}>{roleName(role)}</div>
        </div>
      ))}</div>
      <div style={{ display: "flex", gap: 12, marginTop: 18, alignItems: "center" }}>{roles.map((role) => <RoleIcon key={role} role={role} size={36} />)}{roles.map((role) => <RoleIcon key={role} role={role} size={24} />)}</div>
      <div style={{ display: "flex", gap: 12, marginTop: 18, alignItems: "center" }}>{roles.map((role) => <RoleIcon key={role} role={role} size={48} pose="working" />)}{roles.map((role) => <RoleIcon key={role} role={role} size={48} pose="calling" />)}</div>
    </div>
  );
};
createRoot(document.getElementById("root")!).render(<><Theme t="light" /><Theme t="dark" /></>);
