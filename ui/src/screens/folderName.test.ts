import { describe, expect, it } from "vitest";
import { folderName } from "./folderName";

describe("folderName", () => {
  it.each([
    ["Mi App", "mi-app"],
    ["Canción número 1", "cancion-numero-1"],
    ["Ñandú", "nandu"],
    ["  web   landing  ", "web-landing"],
    ["a/b\\c", "a-b-c"],
    ["../../etc", "etc"],
    [".hidden", "hidden"],
    [".git", "git"],
    ["my_app.v2", "my_app.v2"],
    ["Проект один", "проект-один"],
    ["データ", "データ"],
    ["हिन्दी", "हिन्दी"],
    ["", ""],
    ["   ", ""],
    ["...", ""],
    ["🚀 !!!", ""],
  ])("turns %j into %j", (name, folder) => expect(folderName(name)).toBe(folder));

  it("stays short enough to be a file name", () => {
    expect(new TextEncoder().encode(folderName("𠀋".repeat(300))).length).toBeLessThanOrEqual(255);
  });
});
