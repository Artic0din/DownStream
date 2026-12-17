/// <reference types="vite/client" />

declare module 'app' {
  export function start(): Promise<void>;
  export function img(src: string | null | undefined, alt?: string, attrs?: string): string;
  export function activation(msg: string): {
    text: string;
    url: string | undefined;
    code: string | undefined;
  };
  export function empty(
    icon: string,
    title: string,
    text?: string,
    action?: string,
    bad?: boolean,
  ): string;
  export function failed(label: string, title: string, message: string): string;
}

declare module '*downstream/web/static/js/series.js' {
  export function zoned(utcMs: number, timeZone: string): Date;
}
