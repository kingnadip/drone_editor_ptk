export type Theme = "light" | "dark";
export function currentTheme(): Theme;
export function applyTheme(t: Theme): void;
export function setTheme(t: Theme): void;
export function initTheme(opts?: { floating?: boolean; defaultTheme?: Theme }): void;
export function toggleTheme(): void;
export function onThemeChange(cb: (t: Theme) => void): () => void;
export const palettes: [string,string][];
export function currentPalette(): string;
export function applyPalette(value?: string): void;
export function setPalette(value: string): void;

export const appearanceOptions: Record<"density"|"motion",[string,string][]>;
export function currentAppearance(key: "density"|"motion"): string;
export function applyAppearance(key: "density"|"motion", value?: string): void;
export function setAppearance(key: "density"|"motion", value: string): void;
