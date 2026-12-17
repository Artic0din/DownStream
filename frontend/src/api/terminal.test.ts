import { describe, expect, it, vi } from 'vitest';
import type { DocumentVisibilityLike } from './live';
import { createSessionController } from './session';
import {
  buildTerminalWebSocketUrl,
  createTerminalController,
  type TerminalSocketLike,
} from './terminal';

class FakeTerminalSocket implements TerminalSocketLike {
  readonly url: string;
  binaryType: BinaryType = 'blob';
  onmessage: ((event: MessageEvent<ArrayBuffer | string>) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  closed = false;

  constructor(url: string) {
    this.url = url;
  }

  close(): void {
    this.closed = true;
  }

  pushBytes(bytes: Uint8Array): void {
    const buffer = new ArrayBuffer(bytes.byteLength);
    new Uint8Array(buffer).set(bytes);
    this.onmessage?.(new MessageEvent<ArrayBuffer>('message', { data: buffer }));
  }

  serverClose(wasClean: boolean, code = 1000, reason = ''): void {
    this.closed = true;
    this.onclose?.(new CloseEvent('close', { wasClean, code, reason }));
  }
}

class FakeVisibilityDocument implements DocumentVisibilityLike {
  hidden = false;
  private readonly listeners = new Set<() => void>();

  addEventListener(_type: 'visibilitychange', listener: () => void): void {
    this.listeners.add(listener);
  }

  removeEventListener(_type: 'visibilitychange', listener: () => void): void {
    this.listeners.delete(listener);
  }

  setHidden(next: boolean): void {
    this.hidden = next;
    for (const listener of [...this.listeners]) {
      listener();
    }
  }
}

describe('terminal WebSocket lifecycle controller', () => {
  it('builds ws/wss URLs with encoded run ids', () => {
    expect(
      buildTerminalWebSocketUrl('run#1?a=b', { protocol: 'http:', host: '127.0.0.1:8788' }),
    ).toBe('ws://127.0.0.1:8788/api/terminal?run=run%231%3Fa%3Db');
    expect(buildTerminalWebSocketUrl('run-2', { protocol: 'https:', host: 'ds.example' })).toBe(
      'wss://ds.example/api/terminal?run=run-2',
    );
  });

  it('streams binary arraybuffer frames through TextDecoder({ stream: true }) and handles server close', () => {
    const sockets: FakeTerminalSocket[] = [];
    const doc = new FakeVisibilityDocument();
    const session = createSessionController();
    session.enterApp();

    const terminal = createTerminalController({
      session,
      createWebSocket: (url) => {
        const ws = new FakeTerminalSocket(url);
        sockets.push(ws);
        return ws;
      },
      getDocument: () => doc,
      getLocation: () => ({ protocol: 'http:', host: 'localhost:8788' }),
    });

    const chunks: string[] = [];
    const closes: Array<{ wasClean: boolean; code: number; reason: string }> = [];
    terminal.open('run-1', {
      onChunk: (text) => chunks.push(text),
      onClose: (info) => closes.push(info),
    });

    expect(sockets).toHaveLength(1);
    expect(sockets[0]?.binaryType).toBe('arraybuffer');
    expect(terminal.getRun()).toBe('run-1');
    expect(terminal.isOpen()).toBe(true);

    // Split a multi-byte UTF-8 arrow character ('▸' = 0xE2 0x96 0xB8) across two binary frames
    const encoded = new TextEncoder().encode('▸ ok\n');
    sockets[0]?.pushBytes(encoded.slice(0, 2));
    sockets[0]?.pushBytes(encoded.slice(2));
    expect(chunks.join('')).toBe('▸ ok\n');

    sockets[0]?.serverClose(true, 1000, 'done');
    expect(closes).toEqual([{ wasClean: true, code: 1000, reason: 'done' }]);
    expect(terminal.isOpen()).toBe(false);
    // Run remains tracked so draw() does not reopen a finished run's log
    expect(terminal.getRun()).toBe('run-1');

    terminal.dispose();
  });

  it('closes on hidden tab with onReset and reopens on visible tab', () => {
    const sockets: FakeTerminalSocket[] = [];
    const doc = new FakeVisibilityDocument();
    const session = createSessionController();
    session.enterApp();

    const terminal = createTerminalController({
      session,
      createWebSocket: (url) => {
        const ws = new FakeTerminalSocket(url);
        sockets.push(ws);
        return ws;
      },
      getDocument: () => doc,
      getLocation: () => ({ protocol: 'http:', host: 'localhost:8788' }),
    });

    const onChunk = vi.fn();
    const onReset = vi.fn();
    terminal.open('run-vis', { onChunk, onReset });
    expect(sockets).toHaveLength(1);

    doc.setHidden(true);
    expect(sockets[0]?.closed).toBe(true);
    expect(onReset).toHaveBeenCalledTimes(1);
    expect(terminal.isOpen()).toBe(false);

    // Stale message on closed socket is ignored
    sockets[0]?.pushBytes(new TextEncoder().encode('stale'));
    expect(onChunk).not.toHaveBeenCalled();

    doc.setHidden(false);
    expect(sockets).toHaveLength(2);
    expect(sockets[1]?.url).toContain('run=run-vis');
    sockets[1]?.pushBytes(new TextEncoder().encode('fresh'));
    expect(onChunk).toHaveBeenCalledWith('fresh');

    terminal.dispose();
  });

  it('closes cleanly and suppresses stale callbacks on session abort or sign-out', () => {
    const sockets: FakeTerminalSocket[] = [];
    const doc = new FakeVisibilityDocument();
    const session = createSessionController();
    session.enterApp();

    const terminal = createTerminalController({
      session,
      createWebSocket: (url) => {
        const ws = new FakeTerminalSocket(url);
        sockets.push(ws);
        return ws;
      },
      getDocument: () => doc,
      getLocation: () => ({ protocol: 'http:', host: 'localhost:8788' }),
    });

    const onChunk = vi.fn();
    const onClose = vi.fn();
    terminal.open('run-auth', { onChunk, onClose });
    expect(sockets).toHaveLength(1);

    // Session expiry aborts the terminal immediately
    session.expire();
    expect(sockets[0]?.closed).toBe(true);
    expect(terminal.isOpen()).toBe(false);
    expect(terminal.getRun()).toBe('');

    sockets[0]?.pushBytes(new TextEncoder().encode('after-logout'));
    sockets[0]?.serverClose(false, 1006, '');
    expect(onChunk).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();

    terminal.dispose();
  });
});
