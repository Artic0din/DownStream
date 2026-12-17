import type { RefObject } from 'react';
import { Icon } from '../../ui/index';
import type { ActiveFilterChip, LibraryViewMode } from './libraryState';

export interface LibraryToolbarProps {
  readonly filterPlaceholder: string;
  readonly filterAriaLabel: string;
  readonly query: string;
  readonly onQueryChange: (next: string) => void;
  readonly searchInputRef?: RefObject<HTMLInputElement | null>;
  readonly activeFilterCount: number;
  readonly onOpenSortFilter: () => void;
  readonly view: LibraryViewMode;
  readonly onViewChange: (next: LibraryViewMode) => void;
  readonly selecting: boolean;
  readonly selectedCount: number;
  readonly onToggleSelecting: () => void;
  readonly onClearSelection: () => void;
  readonly onOpenBatchReview: () => void;
  readonly chips: readonly ActiveFilterChip[];
  readonly onRemoveChip: (field: ActiveFilterChip['field']) => void;
  readonly onResetFilters: () => void;
  readonly totalCount: number;
  readonly topVisibleIndex: number;
  readonly showBackToTop: boolean;
  readonly onBackToTop: () => void;
}

export function LibraryToolbar({
  filterPlaceholder,
  filterAriaLabel,
  query,
  onQueryChange,
  searchInputRef,
  activeFilterCount,
  onOpenSortFilter,
  view,
  onViewChange,
  selecting,
  selectedCount,
  onToggleSelecting,
  onClearSelection,
  onOpenBatchReview,
  chips,
  onRemoveChip,
  onResetFilters,
  totalCount,
  topVisibleIndex,
  showBackToTop,
  onBackToTop,
}: LibraryToolbarProps) {
  const displayIndex = totalCount > 0 ? Math.min(totalCount, topVisibleIndex + 1) : 0;

  return (
    <>
      <div className="lib-toolbar">
        <label className="lib-search">
          <Icon name="search" />
          <input
            ref={searchInputRef}
            type="search"
            aria-label={filterAriaLabel}
            placeholder={filterPlaceholder}
            autoComplete="off"
            spellCheck={false}
            value={query}
            onChange={(event) => {
              onQueryChange(event.target.value);
            }}
          />
          {query ? (
            <button
              type="button"
              className="lib-search-clear"
              aria-label="Clear filter"
              onClick={() => {
                onQueryChange('');
                searchInputRef?.current?.focus();
              }}
            >
              <Icon name="x" />
            </button>
          ) : null}
        </label>

        <button
          type="button"
          className="lib-pill-btn lib-filter-btn"
          onClick={onOpenSortFilter}
        >
          <Icon name="sliders" />
          <span>
            {activeFilterCount > 0
              ? `Sort & filter (${String(activeFilterCount)})`
              : 'Sort & filter'}
          </span>
        </button>

        <div className="lib-view-seg" role="group" aria-label="View mode">
          <button
            type="button"
            className={view === 'list' ? 'lib-view-btn active' : 'lib-view-btn'}
            aria-label="List view"
            title="List view"
            aria-pressed={view === 'list'}
            onClick={() => {
              onViewChange('list');
            }}
          >
            <Icon name="list" />
          </button>
          <button
            type="button"
            className={view === 'grid' ? 'lib-view-btn active' : 'lib-view-btn'}
            aria-label="Grid view"
            title="Grid view"
            aria-pressed={view === 'grid'}
            onClick={() => {
              onViewChange('grid');
            }}
          >
            <Icon name="grid" />
          </button>
        </div>

        {selectedCount > 0 ? (
          <div className="lib-select-bar" role="region" aria-label="Selection actions">
            <b className="lib-select-count num">{`${String(selectedCount)} selected`}</b>
            <button type="button" className="lib-pill-btn" onClick={onClearSelection}>
              Clear
            </button>
            <button
              type="button"
              className="lib-pill-btn primary"
              onClick={onOpenBatchReview}
            >
              Review downloads
            </button>
          </div>
        ) : (
          <button
            type="button"
            className={selecting ? 'lib-pill-btn active' : 'lib-pill-btn'}
            aria-pressed={selecting}
            onClick={onToggleSelecting}
          >
            {selecting ? 'Cancel' : 'Select'}
          </button>
        )}
      </div>

      {chips.length > 0 ? (
        <div className="lib-chips" role="group" aria-label="Active filters">
          {chips.map((chip) => (
            <button
              key={chip.field}
              type="button"
              className="lib-chip"
              onClick={() => {
                onRemoveChip(chip.field);
              }}
            >
              <span>{`${chip.label} ×`}</span>
            </button>
          ))}
          <button type="button" className="lib-chip lib-chip-reset" onClick={onResetFilters}>
            Reset
          </button>
        </div>
      ) : null}

      {totalCount > 0 ? (
        <div className="lib-posbar">
          <small className="lib-pos-text num">
            {`Title ${String(displayIndex)} of ${String(totalCount)}`}
          </small>
          <button
            type="button"
            className="lib-top-btn"
            hidden={!showBackToTop}
            onClick={onBackToTop}
          >
            Back to top
          </button>
        </div>
      ) : null}
    </>
  );
}
