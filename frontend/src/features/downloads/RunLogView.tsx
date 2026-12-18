import { memo, useEffect, useRef } from 'react';
import { createTerminalController, type TerminalController } from '../../api/index';
import { useAppRuntime } from '../../app/index';
import {
  MAX_LOG_LINES,
  MAX_TAIL_CHARS,
  lineClass,
  plainLines,
  stripTrailingEscape,
} from './downloadsModel';

export interface RunLogViewProps {
  run: string;
  visible: boolean;
  label: string;
  serviceName: string;
  fallbackText: string;
}

function createLineNode(line: string): Node {
  const cls = lineClass(line);
  if (cls) {
    const span = document.createElement('span');
    span.className = cls;
    span.textContent = `${line}\n`;
    return span;
  }
  return document.createTextNode(`${line}\n`);
}

export const RunLogView = memo(function RunLogView({
  run,
  visible,
  label,
  serviceName,
  fallbackText,
}: RunLogViewProps) {
  const runtime = useAppRuntime();
  const preRef = useRef<HTMLPreElement | null>(null);
  const fallbackRef = useRef({ label, serviceName, fallbackText });

  useEffect(() => {
    fallbackRef.current = { label, serviceName, fallbackText };
  }, [label, serviceName, fallbackText]);

  useEffect(() => {
    const pre = preRef.current;
    if (!visible || !pre) {
      if (pre) {
        pre.textContent = '';
      }
      return undefined;
    }

    let lines: string[] = [];
    let tail = '';
    let isErr = false;
    let tailText = '';
    let tailEl: HTMLSpanElement | null = null;

    const syncTail = () => {
      if (!tailEl || !tailEl.isConnected) {
        return;
      }
      const shown = plainLines(stripTrailingEscape(tail))[0] ?? '';
      const cls = isErr ? 'e' : lineClass(shown);
      if (shown !== tailText || tailEl.className !== cls) {
        tailText = shown;
        tailEl.className = cls;
        tailEl.textContent = shown;
      }
    };

    const mountBuffer = () => {
      tailEl = document.createElement('span');
      tailText = '';
      const frag = document.createDocumentFragment();
      for (const line of lines) {
        frag.append(createLineNode(line));
      }
      frag.append(tailEl);
      pre.replaceChildren(frag);
      syncTail();
    };

    const appendLines = (added: string[]) => {
      if (!added.length) {
        return;
      }
      const keep = (
        added.length > MAX_LOG_LINES ? added.slice(-MAX_LOG_LINES) : added
      ).map((l) => (l.length > MAX_TAIL_CHARS ? l.slice(-MAX_TAIL_CHARS) : l));
      const drop = Math.max(0, lines.length + keep.length - MAX_LOG_LINES);
      if (drop > 0) {
        lines.splice(0, drop);
      }
      lines.push(...keep);
      if (!pre.isConnected || !tailEl) {
        return;
      }
      for (let i = 0; i < drop && pre.firstChild && pre.firstChild !== tailEl; i += 1) {
        pre.firstChild.remove();
      }
      const frag = document.createDocumentFragment();
      for (const line of keep) {
        frag.append(createLineNode(line));
      }
      pre.insertBefore(frag, tailEl);
    };

    const resetBuffer = () => {
      lines = [];
      tail = '';
      isErr = false;
      tailText = '';
      if (pre.isConnected) {
        mountBuffer();
      }
    };

    mountBuffer();

    const controller: TerminalController = createTerminalController({
      session: runtime.session,
    });

    controller.open(run, {
      onChunk(chunk) {
        tail += chunk;
        const cut = tail.lastIndexOf('\n') + 1;
        if (cut > 0) {
          const added = plainLines(tail.slice(0, cut - 1));
          tail = tail.slice(cut);
          appendLines(added);
        }
        const cr = tail.lastIndexOf('\r');
        if (cr > 0) {
          const prev = tail.slice(0, cr);
          if (prev.includes('\r') || prev.length > 256) {
            tail = `${plainLines(prev)[0] ?? ''}\r${tail.slice(cr + 1)}`;
          }
        }
        if (tail.length > MAX_TAIL_CHARS) {
          tail = tail.slice(-MAX_TAIL_CHARS);
        }
        syncTail();
      },
      onClose(info) {
        if (lines.length > 0 || tail.length > 0) {
          return;
        }
        const meta = fallbackRef.current;
        if (info.wasClean) {
          appendLines(['This run log is no longer available.', `▸ ${meta.label} on ${meta.serviceName}`]);
          tail = meta.fallbackText.slice(0, MAX_TAIL_CHARS);
        } else {
          isErr = true;
          tail = 'The log didn’t load. Try again.';
        }
        syncTail();
      },
      onReset() {
        resetBuffer();
      },
    });

    return () => {
      controller.dispose();
      pre.textContent = '';
    };
  }, [run, visible, runtime.session]);

  return (
    <pre
      ref={preRef}
      className="log"
      role="log"
      aria-label={`${label} log`}
      id={`log-${run}`}
      data-own=""
      data-key={`log:${run}`}
      hidden={!visible}
    />
  );
});
