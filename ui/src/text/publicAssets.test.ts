import { describe, expect, it } from "vitest";
import icon from "../../public/icon.svg?raw";
import browserE2e from "../../e2e/browser.mjs?raw";

describe("app favicon", () => {
  it("is the robot icon only", () => {
    expect(icon).toContain('xmlns="http://www.w3.org/2000/svg"');
    expect(icon).not.toContain("#2f7a55");
    expect(icon).not.toContain("f3d3b3");
    expect(icon).not.toContain('cy="5"');
    expect(icon).toContain("rect");
    expect(icon).toContain("glass");
  });
});

describe("browser e2e helpers", () => {
  it("sets Spanish so the Spanish copy assertions keep working", () => {
    expect(browserE2e).toContain('localStorage.setItem("lang", "es")');
  });
});
