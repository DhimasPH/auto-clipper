// The one subtitle font list (SP4 spec 5.2). Same file as the backend: backend/fonts/fonts.json.
import registry from "../../backend/fonts/fonts.json";

interface FontFaceEntry { file: string; postscript: string; sha256: string }
interface FontFamilyEntry {
  family: string;
  aliases: string[];
  license: string;
  regular: FontFaceEntry;
  bold: FontFaceEntry | null;
}
interface FontRegistry { default: string; families: FontFamilyEntry[] }

const REGISTRY = registry as FontRegistry;
const FILE_URLS = import.meta.glob("../../backend/fonts/*.ttf", {
  query: "?url",
  import: "default",
  eager: true,
}) as Record<string, string>;

function entry(name?: string): FontFamilyEntry {
  const key = (name ?? "").trim().toLowerCase();
  const found = REGISTRY.families.find(
    (f) => f.family.toLowerCase() === key || f.aliases.some((a) => a.toLowerCase() === key),
  );
  return found ?? REGISTRY.families.find((f) => f.family === REGISTRY.default)!;
}

export function fontFamilies(): string[] {
  return REGISTRY.families.map((f) => f.family);
}

export function resolveFontFamily(name?: string): string {
  return entry(name).family;
}

export function hasBold(name?: string): boolean {
  return entry(name).bold !== null;
}

export function previewFontFamily(name?: string): string {
  return `"AC ${resolveFontFamily(name)}"`;
}

function faceRule(family: string, face: FontFaceEntry, weight: 400 | 700): string {
  const url = FILE_URLS[`../../backend/fonts/${face.file}`];
  return `@font-face{font-family:"AC ${family}";src:url("${url}") format("truetype");font-weight:${weight};font-style:normal;font-display:swap;}`;
}

export function fontFaceCss(): string {
  return REGISTRY.families
    .flatMap((f) => [faceRule(f.family, f.regular, 400), ...(f.bold ? [faceRule(f.family, f.bold, 700)] : [])])
    .join("\n");
}

export function ensureFontFaces(doc: Document = document): void {
  if (doc.getElementById("ac-subtitle-fonts")) return;
  const style = doc.createElement("style");
  style.id = "ac-subtitle-fonts";
  style.textContent = fontFaceCss();
  doc.head.appendChild(style);
}
