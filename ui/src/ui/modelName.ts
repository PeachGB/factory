const FAMILIES = new Map([["opus", "Opus"], ["sonnet", "Sonnet"], ["haiku", "Haiku"], ["fable", "Fable"]]);

/** The provider is the first segment; a model name may contain more slashes. */
export function splitModel(ref: string): { provider: string; model: string } {
  const cut = ref.indexOf("/");
  return cut < 0 ? { provider: ref, model: "" } : { provider: ref.slice(0, cut), model: ref.slice(cut + 1) };
}

/** A short, human name for a model reference, without its provider when it has one. */
export function modelName(ref: string): string {
  const last = ref.lastIndexOf("/");
  const short = last < 0 ? ref : ref.slice(last + 1);
  const family = FAMILIES.get(short);
  if (family) return family;
  const dated = short.replace(/-\d{8}$/, "");
  const claude = /^claude-(opus|sonnet|haiku|fable)-(\d+)(?:-(\d+))?$/.exec(dated);
  if (claude) return `${FAMILIES.get(claude[1]!)} ${claude[2]}${claude[3] ? `.${claude[3]}` : ""}`;
  return short;
}
