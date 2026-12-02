import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import "../../i18n";
import registry from "../../../backend/fonts/fonts.json";
import { DEFAULT_SUBTITLE_CONFIG, SUBTITLE_PRESETS, type SubtitleConfig } from "../../types/subtitle";
import { SubtitleConfigControls } from "./SubtitleConfigControls";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("SubtitleConfigControls fonts (SP4 spec 5.2)", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    document.getElementById("ac-subtitle-fonts")?.remove();
  });

  function render(config: SubtitleConfig, onChange = vi.fn()) {
    act(() => root.render(<SubtitleConfigControls config={config} onChange={onChange} />));
    const toggle = container.querySelector<HTMLButtonElement>("button[aria-expanded]")!;
    act(() => toggle.click());
    return onChange;
  }

  function fontGroup(): HTMLElement {
    const label = [...container.querySelectorAll("p")].find((p) => p.id.endsWith("-font"))!;
    return container.querySelector<HTMLElement>(`[aria-labelledby="${label.id}"]`)!;
  }

  it("offers only the registry fonts", () => {
    render(DEFAULT_SUBTITLE_CONFIG);
    const names = [...fontGroup().querySelectorAll("button")].map((b) => b.textContent);
    expect(names).toEqual(registry.families.map((f) => f.family));
  });

  it("shows an old Arial choice as Arimo, previewed with the app font", () => {
    render({ ...DEFAULT_SUBTITLE_CONFIG, font_family: "Arial" });
    const selected = [...fontGroup().querySelectorAll("button")].find((b) => b.getAttribute("aria-pressed") === "true");
    expect(selected?.textContent).toBe("Arimo");
    expect(container.innerHTML).toContain("AC Arimo");
    expect(document.getElementById("ac-subtitle-fonts")).not.toBeNull();
  });

  it("hides the weight choice for a one-weight font and says why", () => {
    render({ ...DEFAULT_SUBTITLE_CONFIG, font_family: "Impact", font_weight: "bold" });
    const weightLabel = [...container.querySelectorAll("p")].find((p) => p.id.endsWith("-weight"));
    expect(weightLabel).toBeUndefined();
    expect(container.textContent).toContain("Huruf ini hanya punya satu ketebalan.");
  });

  it("the Podcast preset zooms the highlighted word (animation_pop on)", () => {
    expect(SUBTITLE_PRESETS.podcast.config.style).toBe("karaoke");
    expect(SUBTITLE_PRESETS.podcast.config.animation_pop).toBe(true);
  });
});
