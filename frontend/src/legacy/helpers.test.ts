import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import { activation, empty, failed, img } from 'app';
import { zoned } from '../../../downstream/web/static/js/series.js';
import { buildThirdPartyLicensesText, createDevProxy } from '../../vite.config';

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url));
const FRONTEND_DIR = path.resolve(THIS_DIR, '../..');

describe('legacy pure helpers', () => {
  it('img restricts src to http, https, or root-relative paths', () => {
    const jsScheme = ['javascript', 'alert(1)'].join(':');
    expect(img(jsScheme)).toBe('');
    expect(img('data:image/svg+xml,<svg onload=alert(1)>')).toBe('');
    expect(img('//evil.test/x.png')).toBe('');
    expect(img('/\\evil.test/x.png')).toBe('');
    expect(img('https://art.test/p.jpg', 'Poster')).toBe(
      '<img src="https://art.test/p.jpg" alt="Poster">',
    );
    expect(img('http://art.test/p.jpg')).toBe('<img src="http://art.test/p.jpg" alt="">');
    expect(img('/icon-32.png')).toBe('<img src="/icon-32.png" alt="">');
  });

  it('activation separates message text from safe http(s) URL and code', () => {
    expect(
      activation(
        'Approve this device\nOpen: https://example.test/activate\nCode: ABCD-1234',
      ),
    ).toEqual({
      text: 'Approve this device',
      url: 'https://example.test/activate',
      code: 'ABCD-1234',
    });
    expect(activation('Link a device\nUse code ABCD-1234')).toEqual({
      text: 'Link a device\nUse code ABCD-1234',
      url: undefined,
      code: undefined,
    });
    expect(activation('Approve\nOpen: javascript:alert(1)\nCode: 1234')).toEqual({
      text: 'Approve\nOpen: javascript:alert(1)',
      url: undefined,
      code: '1234',
    });
  });

  it('failed escapes HTML in the section label', () => {
    const html = failed('Tom & <b>Jerry</b>', 'Can’t Load', 'No answer');
    const doc = new DOMParser().parseFromString(html, 'text/html');
    expect(doc.querySelector('h1')?.textContent).toBe('Tom & <b>Jerry</b>');
    expect(doc.querySelectorAll('b')).toHaveLength(0);
  });

  it('empty omits paragraph when text is empty', () => {
    const html = `${empty('search', 'No Results', '')}${empty('series', 'None', 'Some words')}`;
    const doc = new DOMParser().parseFromString(html, 'text/html');
    expect(doc.querySelectorAll('.empty')).toHaveLength(2);
    expect([...doc.querySelectorAll('.empty p')].map((p) => p.textContent)).toEqual([
      'Some words',
    ]);
  });

  it('zoned resolves DST fold=0 and half-hour offsets like Python ZoneInfo', () => {
    const cases: Array<[number, number, number, number, number, string, string]> = [
      [2026, 10, 25, 2, 30, 'Europe/Paris', '2026-10-25T00:30:00Z'], // repeated (CEST +02:00, fold=0)
      [2026, 3, 8, 2, 30, 'America/New_York', '2026-03-08T07:30:00Z'], // skipped (EST -05:00)
      [2026, 4, 5, 2, 30, 'Australia/Melbourne', '2026-04-04T15:30:00Z'], // repeated (AEDT +11:00, fold=0)
      [2026, 10, 4, 2, 30, 'Australia/Melbourne', '2026-10-03T16:30:00Z'], // skipped (AEST +10:00)
      [2026, 10, 4, 2, 15, 'Australia/Lord_Howe', '2026-10-03T15:45:00Z'], // half-hour DST (+10:30)
      [2026, 7, 14, 6, 0, 'Europe/Paris', '2026-07-14T04:00:00Z'],
    ];
    for (const [y, mo, d, h, mi, tz, expectedIso] of cases) {
      expect(zoned(Date.UTC(y, mo - 1, d, h, mi), tz).getTime()).toBe(Date.parse(expectedIso));
    }
  });
});

describe('vite build helpers', () => {
  it('collects MIT license notice text for bundled node_modules packages', () => {
    const reactEntry = path.join(FRONTEND_DIR, 'node_modules/react/index.js');
    const notice = buildThirdPartyLicensesText([reactEntry]);
    expect(notice).toContain('react ');
    expect(notice).toContain('(MIT)');
    expect(notice).toContain('MIT License');
  });

  it('configures dev proxy with changeOrigin: false and WebSocket support for /api', () => {
    const proxy = createDevProxy('http://127.0.0.1:8788');
    expect(proxy['/api']).toEqual({
      target: 'http://127.0.0.1:8788',
      changeOrigin: false,
      ws: true,
    });
    expect(proxy['/wordmark.svg']).toEqual({
      target: 'http://127.0.0.1:8788',
      changeOrigin: false,
    });
  });
});
