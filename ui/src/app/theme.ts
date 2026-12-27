type Theme = "light" | "dark";
const wanted = (): Theme => {
  const saved = localStorage.getItem("theme");
  return saved === "light" || saved === "dark" ? saved : matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
};
export const applyTheme = (theme: Theme = wanted()) => { document.documentElement.dataset.theme = theme; };
export function toggleTheme() {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  localStorage.setItem("theme", next);
  applyTheme(next);
}
