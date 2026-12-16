export const start: (configJson: string) => string;
export const stop: () => string;
export const status: () => string;
export const recentLog: (cacheDir: string, lines: number) => string;
export const diagnose: (host: string, port: number) => string;
