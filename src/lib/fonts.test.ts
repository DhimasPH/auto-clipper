import { afterEach, describe, expect, it } from "vitest";
import registry from "../../backend/fonts/fonts.json";
import {
  ensureFontFaces, fontFaceCss, fontFamilies, hasBold, previewFontFamily, resolveFontFamily,
} from "./fonts";

describe("subtitle font registry (SP4 spec 5.2)", () => {
  afterEach(() => document.getElementById("ac-subtitle-fonts")?.remove());

  it("offers exactly the registry families, in registry order", () => {
    expect(fontFamilies()).toEqual(registry.families.map((f) => f.family));
  });

  it("maps old names and unknown names like the backend does", () => {
    expect(resolveFontFamily("Arial")).toBe("Arimo");
    expect(resolveFontFamily("Impact")).toBe("Anton");
    expect(resolveFontFamily("Courier New")).toBe("Cousine");
    expect(resolveFontFamily(" montserrat ")).toBe("Montserrat");
    expect(resolveFontFamily("Trebuchet MS")).toBe("Arimo");
    expect(resolveFontFamily(undefined)).toBe("Arimo");
  });

  it("knows which families have a bold face", () => {
    expect(hasBold("Montserrat")).toBe(true);
    expect(hasBold("Impact")).toBe(false);
  });

  it("declares a font face with a bundled file for every registry face", () => {
    const css = fontFaceCss();
    for (const fam of registry.families) {
      expect(css).toContain(`font-family:"AC ${fam.family}";`);
      const boldRule = new RegExp(`font-family:"AC ${fam.family}";src:url\\("[^"]+"\\) format\\("truetype"\\);font-weight:700`);
      expect(boldRule.test(css)).toBe(fam.bold !== null);
    }
    expect(css).not.toContain("undefined");
  });

  it("uses the app font name in the preview", () => {
    expect(previewFontFamily("Arial")).toBe('"AC Arimo"');
  });

  it("adds the font faces to the page once", () => {
    ensureFontFaces();
    ensureFontFaces();
    expect(document.querySelectorAll("#ac-subtitle-fonts")).toHaveLength(1);
  });

  it("keeps the font list in one place", () => {
    const sources = import.meta.glob("../**/*.{ts,tsx}", { query: "?raw", import: "default", eager: true }) as Record<string, string>;
    const offenders = Object.entries(sources)
      .filter(([path]) => !path.endsWith("lib/fonts.ts") && !path.endsWith(".test.ts") && !path.endsWith(".test.tsx"))
      .filter(([, text]) => /["'](Arial|Impact|Courier New)["']/.test(text))
      .map(([path]) => path);
    expect(offenders).toEqual([]);
  });
});
