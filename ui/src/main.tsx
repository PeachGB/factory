import "@fontsource-variable/archivo/wdth.css";
import "@fontsource-variable/chivo-mono/wght.css";
import "./styles/tokens.css";
import "./styles/base.css";
import "./styles/ui.css";
import "./styles/app.css";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { chooseTransport, startEvents } from "./api/client";
import { App } from "./app/App";
import { applyTheme } from "./app/theme";
import { applyLang } from "./text";

applyTheme();
applyLang();
void chooseTransport().then(() => {
  startEvents();
  createRoot(document.getElementById("root")!).render(<StrictMode><App /></StrictMode>);
});
