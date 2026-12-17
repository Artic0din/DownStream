import { useRouter } from '@tanstack/react-router';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Icon } from '../ui/index';
import { useAppState, useSync } from './AppRuntimeContext';
import { useNavigation, type CommandAction } from './NavigationContext';

function openDialog(dialog: HTMLDialogElement): void {
  if (dialog.open) {
    return;
  }
  if (typeof dialog.showModal === 'function') {
    dialog.showModal();
  } else {
    dialog.setAttribute('open', '');
  }
}

function closeDialog(dialog: HTMLDialogElement): void {
  if (!dialog.open) {
    return;
  }
  if (typeof dialog.close === 'function') {
    dialog.close();
  } else {
    dialog.removeAttribute('open');
  }
}

function CommandPaletteDialog() {
  const router = useRouter();
  const { hasRadarr } = useAppState();
  const { triggerSync } = useSync();
  const {
    closeCommandPalette,
    openBell,
    openGlobalSearch,
    getCommandItems,
    commandProviderVersion,
  } = useNavigation();

  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const [filter, setFilter] = useState('');
  const [activeIndex, setActiveIndex] = useState(0);

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return;
    }
    openDialog(dialog);
    inputRef.current?.focus({ preventScroll: true });

    const onCancel = (event: Event) => {
      event.preventDefault();
      closeCommandPalette();
    };
    dialog.addEventListener('cancel', onCancel);
    return () => {
      dialog.removeEventListener('cancel', onCancel);
      closeDialog(dialog);
    };
  }, [closeCommandPalette]);

  const allCommands = useMemo<CommandAction[]>(() => {
    const navigateTo = (to: string) => {
      closeCommandPalette({ restoreFocus: false });
      void router.navigate({ to, viewTransition: true });
    };

    const contextCommands = getCommandItems();
    const globalCommands: CommandAction[] = [
      {
        id: 'nav:home',
        label: 'Home',
        group: 'Go to',
        icon: 'home',
        keywords: ['dashboard', 'overview'],
        run: () => {
          navigateTo('/');
        },
      },
      {
        id: 'nav:series',
        label: 'TV Shows',
        group: 'Go to',
        icon: 'series',
        keywords: ['library', 'series'],
        run: () => {
          navigateTo('/series');
        },
      },
      ...(hasRadarr
        ? [
            {
              id: 'nav:movies',
              label: 'Movies',
              group: 'Go to',
              icon: 'play' as const,
              keywords: ['library', 'radarr', 'films'],
              run: () => {
                navigateTo('/movies');
              },
            },
          ]
        : []),
      {
        id: 'nav:schedule',
        label: 'Schedule',
        group: 'Go to',
        icon: 'cal',
        keywords: ['calendar', 'upcoming'],
        run: () => {
          navigateTo('/schedule');
        },
      },
      {
        id: 'nav:downloads',
        label: 'Downloads',
        group: 'Go to',
        icon: 'down',
        keywords: ['queue', 'activity', 'runs'],
        run: () => {
          navigateTo('/downloads');
        },
      },
      {
        id: 'nav:settings',
        label: 'Settings',
        group: 'Go to',
        icon: 'gear',
        keywords: ['preferences', 'config'],
        run: () => {
          navigateTo('/settings');
        },
      },
      {
        id: 'act:notifications',
        label: 'Notifications',
        group: 'Actions',
        icon: 'bell',
        keywords: ['inbox', 'requests', 'alerts'],
        run: () => {
          closeCommandPalette({ restoreFocus: false });
          openBell();
        },
      },
      {
        id: 'act:search',
        label: 'Search everything',
        group: 'Actions',
        icon: 'search',
        keywords: ['find', 'global search'],
        run: () => {
          closeCommandPalette({ restoreFocus: false });
          openGlobalSearch();
        },
      },
      {
        id: 'act:sync',
        label: 'Sync library',
        group: 'Actions',
        icon: 'sync',
        keywords: ['refresh', 'sonarr', 'radarr'],
        run: () => {
          closeCommandPalette();
          void triggerSync();
        },
      },
    ];
    return [...contextCommands, ...globalCommands];
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    commandProviderVersion,
    getCommandItems,
    hasRadarr,
    router,
    closeCommandPalette,
    openBell,
    openGlobalSearch,
    triggerSync,
  ]);

  const filtered = useMemo(() => {
    const q = filter.trim().toLowerCase();
    if (!q) {
      return allCommands;
    }
    const tokens = q.split(/\s+/).filter(Boolean);
    return allCommands.filter((cmd) => {
      const hay = `${cmd.label} ${cmd.group ?? ''} ${cmd.hint ?? ''} ${(cmd.keywords ?? []).join(' ')}`.toLowerCase();
      return tokens.every((tok) => hay.includes(tok));
    });
  }, [allCommands, filter]);

  const clampedIndex =
    filtered.length === 0 ? 0 : Math.min(activeIndex, filtered.length - 1);

  const runSelected = (cmd: CommandAction | undefined) => {
    if (!cmd) {
      return;
    }
    cmd.run();
  };

  return (
    <dialog
      ref={dialogRef}
      className="cmd-palette"
      aria-label="Command palette"
      onClick={(event) => {
        if (event.target === dialogRef.current) {
          closeCommandPalette();
        }
      }}
    >
      <div className="cmd-head">
        <Icon name="search" />
        <input
          ref={inputRef}
          type="text"
          className="cmd-input"
          placeholder="Type a command…"
          value={filter}
          aria-autocomplete="list"
          aria-controls="cmd-list"
          onChange={(event) => {
            setFilter(event.target.value);
            setActiveIndex(0);
          }}
          onKeyDown={(event) => {
            if (event.key === 'ArrowDown') {
              event.preventDefault();
              if (filtered.length > 0) {
                setActiveIndex((idx) => (idx + 1) % filtered.length);
              }
            } else if (event.key === 'ArrowUp') {
              event.preventDefault();
              if (filtered.length > 0) {
                setActiveIndex((idx) => (idx - 1 + filtered.length) % filtered.length);
              }
            } else if (event.key === 'Enter') {
              event.preventDefault();
              runSelected(filtered[clampedIndex]);
            }
          }}
        />
      </div>

      <div id="cmd-list" className="cmd-list" role="listbox">
        {filtered.length === 0 ? (
          <div className="cmd-empty quiet">No matching commands</div>
        ) : (
          filtered.map((cmd, idx) => (
            <button
              key={cmd.id}
              type="button"
              role="option"
              aria-selected={idx === clampedIndex}
              className={`cmd-item${idx === clampedIndex ? ' active' : ''}`}
              onMouseEnter={() => {
                setActiveIndex(idx);
              }}
              onClick={() => {
                runSelected(cmd);
              }}
            >
              {cmd.icon ? <Icon name={cmd.icon} /> : null}
              <span className="cmd-label ell">{cmd.label}</span>
              {cmd.hint || cmd.group ? (
                <span className="cmd-hint">{cmd.hint ?? cmd.group}</span>
              ) : null}
            </button>
          ))
        )}
      </div>
    </dialog>
  );
}

export function CommandPalette() {
  const { overlay, openCommandPalette, closeCommandPalette } = useNavigation();
  const isOpen = overlay.kind === 'command-palette';

  // Global Cmd+K / Ctrl+K shortcut (ignored during IME composition or when another dialog is open).
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing || event.altKey) {
        return;
      }
      if (!(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== 'k') {
        return;
      }
      if (isOpen) {
        event.preventDefault();
        closeCommandPalette();
        return;
      }
      if (document.querySelector('dialog[open]')) {
        return;
      }
      event.preventDefault();
      openCommandPalette();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => {
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [isOpen, openCommandPalette, closeCommandPalette]);

  if (!isOpen) {
    return null;
  }

  return <CommandPaletteDialog />;
}
