/** A folder name suggested for a project name. Empty when the name has nothing usable. */
export function folderName(name: string): string {
  return Array.from(
    name
      .normalize("NFD")
      .replace(/(\p{Script=Latin})\p{M}+/gu, "$1")   // accents; other scripts need their marks
      .normalize("NFC")
      .toLowerCase()
      .replace(/[^\p{L}\p{M}\p{N}._-]+/gu, "-"),
  )
    .slice(0, 60)   // at most 240 bytes: a file name holds 255
    .join("")
    .replace(/^[.-]+|[.-]+$/g, "");
}
