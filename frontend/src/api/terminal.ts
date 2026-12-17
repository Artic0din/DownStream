import type { DocumentVisibilityLike } from './live';
import type { SessionController } from './session';

export interface TerminalCloseInfo {
  readonly wasClean: boolean;
  readonly code: number;
  readonly reason: string;
}

export interface TerminalSocketLike {
  binaryType: BinaryType;
  onmessage: ((event: MessageEvent<ArrayBuffer | string>) => void) | null;
  onclose: ((event: CloseEvent) => void) | null;
  onerror: ((event: Event) => void) | null;
  close(code?: number, reason?: string): void;
}

export interface TerminalCallbacks {
  onChunk(text: string): void;
  onClose?(info: TerminalCloseInfo): void;
  onReset?(): void;
}

export interface TerminalControllerOptions {
  session?: SessionController;
  createWebSocket?: (url: string) => TerminalSocketLike;
  getDocument?: () => DocumentVisibilityLike | null;
  getLocation?: () => Pick<Location, 'protocol' | 'host'>;
}

export interface TerminalController {
  open(run: string, callbacks: TerminalCallbacks): void;
  close(): void;
  getRun(): string;
  isOpen(): boolean;
  dispose(): void;
}

export function buildTerminalWebSocketUrl(
  run: string,
  locationLike?: Pick<Location, 'protocol' | 'host'>,
): string {
  const loc = locationLike ?? globalThis.location;
  const scheme = loc.protocol === 'https:' ? 'wss' : 'ws';
  return `${scheme}://${loc.host}/api/terminal?run=${encodeURIComponent(run)}`;
}

function defaultCreateWebSocket(url: string): TerminalSocketLike {
  return new WebSocket(url);
}

function defaultGetDocument(): DocumentVisibilityLike | null {
  return typeof document === 'undefined' ? null : document;
}

export function createTerminalController(
  options: TerminalControllerOptions = {},
): TerminalController {
  const { session } = options;
  const createWebSocket = options.createWebSocket ?? defaultCreateWebSocket;
  const getDocument = options.getDocument ?? defaultGetDocument;
  const getLocation = options.getLocation ?? (() => globalThis.location);

  let activeRun = '';
  let pausedRun = '';
  let activeCallbacks: TerminalCallbacks | null = null;
  let socket: TerminalSocketLike | null = null;
  let detachAbort: (() => void) | null = null;
  let lastSessionGen = session?.getGeneration() ?? -1;
  let disposed = false;

  const unsubscribeSession = session?.subscribe((snap) => {
    if (disposed) {
      return;
    }
    if (snap.generation !== lastSessionGen || snap.status !== 'app') {
      lastSessionGen = snap.generation;
      close();
    }
  });

  function isHidden(): boolean {
    return Boolean(getDocument()?.hidden);
  }

  function isSessionReady(): boolean {
    if (session === undefined) {
      return true;
    }
    return session.getSnapshot().status === 'app' && !session.getSignal().aborted;
  }

  function detachSessionAbort(): void {
    if (detachAbort !== null) {
      detachAbort();
      detachAbort = null;
    }
  }

  function closeSocketOnly(): void {
    detachSessionAbort();
    if (socket !== null) {
      const closing = socket;
      socket = null;
      closing.onmessage = null;
      closing.onclose = null;
      closing.onerror = null;
      closing.close();
    }
  }

  function connect(run: string, callbacks: TerminalCallbacks): void {
    closeSocketOnly();
    if (disposed || !isSessionReady()) {
      return;
    }
    activeRun = run;
    pausedRun = '';
    activeCallbacks = callbacks;

    const url = buildTerminalWebSocketUrl(run, getLocation());
    const ws = createWebSocket(url);
    const decoder = new TextDecoder();
    socket = ws;
    ws.binaryType = 'arraybuffer';

    if (session !== undefined) {
      const signal = session.getSignal();
      const onAbort = () => {
        close();
      };
      signal.addEventListener('abort', onAbort, { once: true });
      detachAbort = () => {
        signal.removeEventListener('abort', onAbort);
      };
    }

    ws.onmessage = (event: MessageEvent<ArrayBuffer | string>) => {
      if (socket !== ws || disposed) {
        return;
      }
      const chunk =
        typeof event.data === 'string'
          ? event.data
          : decoder.decode(event.data, { stream: true });
      if (chunk) {
        callbacks.onChunk(chunk);
      }
    };

    ws.onclose = (event: CloseEvent) => {
      if (socket !== ws || disposed) {
        return;
      }
      socket = null;
      detachSessionAbort();
      if (event.wasClean) {
        const flushed = decoder.decode();
        if (flushed) {
          callbacks.onChunk(flushed);
        }
      }
      callbacks.onClose?.({
        wasClean: event.wasClean,
        code: event.code,
        reason: event.reason,
      });
    };
  }

  function open(run: string, callbacks: TerminalCallbacks): void {
    if (disposed || !run) {
      return;
    }
    if (isHidden()) {
      closeSocketOnly();
      activeRun = '';
      pausedRun = run;
      activeCallbacks = callbacks;
      return;
    }
    connect(run, callbacks);
  }

  function close(): void {
    closeSocketOnly();
    activeRun = '';
    pausedRun = '';
    activeCallbacks = null;
  }

  const onVisibilityChange = () => {
    if (disposed) {
      return;
    }
    if (isHidden()) {
      const currentRun = activeRun || pausedRun;
      const callbacks = activeCallbacks;
      closeSocketOnly();
      activeRun = '';
      pausedRun = currentRun;
      if (currentRun) {
        callbacks?.onReset?.();
      }
      return;
    }
    if (pausedRun && activeCallbacks !== null && isSessionReady()) {
      const runToResume = pausedRun;
      const callbacks = activeCallbacks;
      connect(runToResume, callbacks);
    }
  };

  const doc = getDocument();
  doc?.addEventListener('visibilitychange', onVisibilityChange);

  return {
    open,
    close,
    getRun(): string {
      return activeRun;
    },
    isOpen(): boolean {
      return socket !== null;
    },
    dispose(): void {
      if (disposed) {
        return;
      }
      disposed = true;
      doc?.removeEventListener('visibilitychange', onVisibilityChange);
      unsubscribeSession?.();
      close();
    },
  };
}
