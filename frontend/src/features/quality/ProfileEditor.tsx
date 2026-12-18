import { Link } from '@tanstack/react-router';
import { useEffect, useRef, useState, type SyntheticEvent } from 'react';
import { codecId, codecName, codecRuleName } from '../../ui/codecs';
import { isManaged } from '../series/seriesHelpers';
import { HttpError } from '../../api/index';
import { useAppRuntime } from '../../app/index';
import {
  Banner,
  Icon,
  ProfileReportSection,
  useConfirm,
  type ProfileReport,
} from '../../ui/index';
import {
  CODECS,
  RANGES,
  renamedUnits,
  type DownloadProfileConfig,
  type QualityConfig,
  type QualityLadder,
  type QualityStep,
  type ScoringRule,
  type SeriesItem,
  type TemplatesPayload,
} from './types';

const RULE_FIELDS: ReadonlyArray<readonly [string, string]> = [
  ['height', 'Resolution'],
  ['codec', 'Video codec'],
  ['range', 'Dynamic range'],
  ['above_kbps', 'Above kbps'],
  ['below_kbps', 'Below kbps'],
  ['audio_codec', 'Audio codec'],
  ['min_channels', 'Minimum channels'],
  ['channels', 'Channels'],
  ['atmos', 'Atmos'],
  ['language', 'Audio language'],
  ['original', 'Original audio'],
  ['subtitles', 'Subtitle language'],
  ['service', 'Service'],
];

const PROFILE_SWITCHES: ReadonlyArray<
  readonly ['dv_fallback' | 'upgrades' | 'audio_upgrades' | 'service_upgrades', string]
> = [
  ['dv_fallback', 'Require HDR fallback for Dolby Vision'],
  ['upgrades', 'Suggest upgrades'],
  ['audio_upgrades', 'Audio-only improvements'],
  ['service_upgrades', 'Service-only improvements'],
];

const PROFILE_NUMERICS: ReadonlyArray<
  readonly ['min_score' | 'min_gain' | 'target_tier' | 'target_score', string]
> = [
  ['min_score', 'Minimum score'],
  ['min_gain', 'Minimum gain'],
  ['target_tier', 'Target tier'],
  ['target_score', 'Target score'],
];

const DIMENSIONS: ReadonlyArray<
  readonly ['tier' | 'min' | 'max' | 'min_kbps' | 'max_kbps', string]
> = [
  ['tier', 'Tier'],
  ['min', 'Lowest height'],
  ['max', 'Highest height'],
  ['min_kbps', 'Minimum kbps'],
  ['max_kbps', 'Maximum kbps'],
];

const NON_HYBRID_RANGES = RANGES.filter(([k]) => k !== 'HYBRID');

function parseRuleValue({ field, value: raw, original }: EditableRule): string | number | boolean {
  if (field === 'codec' || field === 'audio_codec') {
    if (original?.field === field && codecName(String(original.value)) === raw) {
      return original.value;
    }
    return codecId(raw);
  }
  if (field === 'atmos' || field === 'original') {
    return raw === 'true' ? true : raw === 'false' ? false : raw.trim();
  }
  if (['height', 'above_kbps', 'below_kbps', 'min_channels', 'channels'].includes(field)) {
    return Number(raw);
  }
  return raw.trim();
}

function formatEpisodeCode(ep: { seasonNumber: number; episodeNumber: number }): string {
  return `S${String(ep.seasonNumber).padStart(2, '0')}E${String(ep.episodeNumber).padStart(2, '0')}`;
}

interface EditableStep {
  codec: string;
  range: string;
  tier: string;
  min: string;
  max: string;
  min_kbps: string;
  max_kbps: string;
}

interface EditableRule {
  original?: ScoringRule;
  id: string;
  name: string;
  field: string;
  value: string;
  points: string;
  reject: boolean;
  height: string;
  codec: string;
}

interface EditableProfileState {
  name: string;
  order: string;
  require_audio: string;
  require_subs: string;
  dv_fallback: boolean;
  upgrades: boolean;
  audio_upgrades: boolean;
  service_upgrades: boolean;
  min_score: string;
  min_gain: string;
  target_tier: string;
  target_score: string;
  selectedRuleIds: string[];
  steps: EditableStep[];
  rules: EditableRule[];
}

function buildInitialState(
  config: QualityConfig,
  index: number,
  presetName: string | undefined,
  templates: TemplatesPayload,
): EditableProfileState {
  const existing = index >= 0 ? config.quality_ladders[index] : undefined;
  const source = structuredClone(
    existing ??
      templates.quality_ladders.find((l) => l.name === presetName) ??
      templates.quality_ladders[0] ?? { name: '', steps: [{ tier: 1 }] },
  );

  const rulesList: ScoringRule[] = structuredClone(config.scoring_rules ?? []);
  if (!existing) {
    for (const rule of templates.scoring_rules) {
      if (!rulesList.some((r) => r.id === rule.id)) {
        rulesList.push(structuredClone(rule));
      }
    }
  }

  let profile: DownloadProfileConfig;
  if (source.profile) {
    profile = source.profile;
  } else {
    profile = { order: 'quality', rules: [], upgrades: true, min_gain: 1 };
    source.steps.forEach((step, idx) => {
      step.tier = idx + 1;
    });
  }

  return {
    name: source.name,
    order: profile.order || 'quality',
    require_audio: (profile.require_audio ?? []).join(', '),
    require_subs: (profile.require_subs ?? []).join(', '),
    dv_fallback: Boolean(profile.dv_fallback),
    upgrades: Boolean(profile.upgrades),
    audio_upgrades: Boolean(profile.audio_upgrades),
    service_upgrades: Boolean(profile.service_upgrades),
    min_score: profile.min_score == null ? '' : String(profile.min_score),
    min_gain: profile.min_gain == null ? '' : String(profile.min_gain),
    target_tier: profile.target_tier == null ? '' : String(profile.target_tier),
    target_score: profile.target_score == null ? '' : String(profile.target_score),
    selectedRuleIds: [...profile.rules],
    steps: source.steps.map((st) => ({
      codec: st.codec ?? '',
      range: st.range ?? '',
      tier: st.tier == null ? '' : String(st.tier),
      min: st.min == null ? '' : String(st.min),
      max: st.max == null ? '' : String(st.max),
      min_kbps: st.min_kbps == null ? '' : String(st.min_kbps),
      max_kbps: st.max_kbps == null ? '' : String(st.max_kbps),
    })),
    rules: rulesList.map((r) => ({
      original: r,
      id: r.id,
      name: codecRuleName(r.name),
      field: r.field,
      value:
        r.field === 'codec' || r.field === 'audio_codec' ? codecName(String(r.value)) : String(r.value),
      points: r.points == null ? '' : String(r.points),
      reject: Boolean(r.reject),
      height: r.height == null ? '' : String(r.height),
      codec: r.codec ?? '',
    })),
  };
}

function serializeState(state: EditableProfileState): {
  ladder: QualityLadder;
  rules: ScoringRule[];
} {
  const profile: DownloadProfileConfig = {
    order: state.order,
    rules: [...state.selectedRuleIds],
    require_audio: state.require_audio.split(/[,\s]+/).filter(Boolean),
    require_subs: state.require_subs.split(/[,\s]+/).filter(Boolean),
    dv_fallback: state.dv_fallback,
    upgrades: state.upgrades,
    audio_upgrades: state.audio_upgrades,
    service_upgrades: state.service_upgrades,
  };
  for (const [key] of PROFILE_NUMERICS) {
    const raw = state[key].trim();
    if (raw) {
      profile[key] = Number(raw);
    }
  }

  const steps: QualityStep[] = state.steps
    .map((st) => ({
      codec: st.codec.trim(),
      range: st.range.trim(),
      tier: Number(st.tier.trim()),
      min: Number(st.min.trim()),
      max: Number(st.max.trim()),
      min_kbps: Number(st.min_kbps.trim()),
      max_kbps: Number(st.max_kbps.trim()),
    }))
    .sort((a, b) => a.tier - b.tier);

  const rules: ScoringRule[] = state.rules.map((r) => {
    const codec = r.codec.trim();
    const height = Number(r.height.trim());
    return {
      id: r.id,
      name: r.original && r.name === codecRuleName(r.original.name) ? r.original.name : r.name.trim(),
      field: r.field,
      value: parseRuleValue(r),
      ...(codec ? { codec } : {}),
      ...(height ? { height } : {}),
      ...(r.reject ? { reject: true } : { points: Number(r.points.trim()) }),
    };
  });

  return {
    ladder: {
      name: state.name.trim(),
      steps,
      profile,
    },
    rules,
  };
}

export interface ProfileEditorProps {
  config: QualityConfig;
  index: number;
  initialPreset?: string | undefined;
  templates: TemplatesPayload;
  seriesList: readonly SeriesItem[];
  sonarrsOf: Record<string, Array<{ id: number; name: string }>>;
  svc: (tag: string) => string;
  backTo: string;
  backLabel: string;
  listPath: string;
  onSaveUnits: (
    units: Record<string, unknown>,
    extra: Record<string, unknown>,
    nextPath: string,
    announcement: string,
  ) => Promise<void>;
}

interface EpisodeOption {
  id: number;
  seasonNumber: number;
  episodeNumber: number;
}

interface MovieOption {
  tmdbId: number;
  title: string;
}

export function ProfileEditor({
  config,
  index,
  initialPreset,
  templates,
  seriesList,
  sonarrsOf,
  svc,
  backTo,
  backLabel,
  listPath,
  onSaveUnits,
}: ProfileEditorProps) {
  const runtime = useAppRuntime();
  const confirm = useConfirm();
  const existing = index >= 0 ? config.quality_ladders[index] : undefined;

  const [preset, setPreset] = useState(
    initialPreset ?? templates.quality_ladders[0]?.name ?? '',
  );
  const [state, setState] = useState<EditableProfileState>(() =>
    buildInitialState(config, index, initialPreset, templates),
  );
  const [movies, setMovies] = useState<MovieOption[]>([]);
  const [selectedTitle, setSelectedTitle] = useState('');
  const [episodes, setEpisodes] = useState<EpisodeOption[]>([]);
  const [selectedEpisode, setSelectedEpisode] = useState('');
  const [testing, setTesting] = useState(false);
  const [testReports, setTestReports] = useState<ProfileReport[] | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [refusal, setRefusal] = useState<{ message: string; isConflict: boolean } | null>(null);
  const [savingAction, setSavingAction] = useState<'save' | 'duplicate' | 'delete' | null>(null);

  const mountedRef = useRef(true);
  const revisionRef = useRef(0);
  const titleSeqRef = useRef(0);
  const refusedRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Load Radarr movies for the Test title dropdown if Radarr is configured
  useEffect(() => {
    if (!config.settings.radarr_url) {
      return;
    }
    void runtime.http
      .request<{ movies?: MovieOption[] }>('/api/movies')
      .then((res) => {
        if (mountedRef.current) {
          setMovies(res.movies ?? []);
        }
      })
      .catch((caught: unknown) => {
        if (mountedRef.current) {
          const err = caught instanceof Error ? caught : new Error(String(caught));
          setRefusal({
            message: err.message,
            isConflict: caught instanceof HttpError && caught.status === 409,
          });
        }
      });
  }, [config.settings.radarr_url, runtime]);

  const managedSeries = seriesList.filter((s) => isManaged(config.series[String(s.tvdbId)]));

  const markEdited = () => {
    revisionRef.current += 1;
    setTestReports(null);
    setTestError(null);
  };

  const handlePresetChange = (nextPreset: string) => {
    setPreset(nextPreset);
    setState(buildInitialState(config, -1, nextPreset, templates));
    markEdited();
  };

  const homeOf = (series: SeriesItem): { id: number; sonarr: string } => {
    if (series.id != null) {
      return { id: series.id, sonarr: '' };
    }
    const entries = sonarrsOf[String(series.tvdbId)] ?? [];
    const first = entries[0];
    return { id: first?.id ?? 0, sonarr: first?.name ?? '' };
  };

  const handleTitleChange = async (value: string) => {
    const seq = ++titleSeqRef.current;
    setSelectedTitle(value);
    setEpisodes([]);
    setSelectedEpisode('');
    markEdited();
    if (!value.startsWith('s')) {
      return;
    }
    const series = managedSeries.find((s) => `s${String(s.tvdbId)}` === value);
    if (!series) {
      return;
    }
    try {
      const { id, sonarr } = homeOf(series);
      const params = new URLSearchParams();
      if (sonarr) {
        params.set('sonarr', sonarr);
      }
      const epMap = config.series[String(series.tvdbId)]?.episode_map;
      if (epMap && Object.keys(epMap).length > 0) {
        params.set('tvdb', String(series.tvdbId));
      }
      const qs = params.toString();
      const loaded = await runtime.http.request<EpisodeOption[]>(
        `/api/series/${String(id)}/episodes${qs ? `?${qs}` : ''}`,
      );
      if (!mountedRef.current || seq !== titleSeqRef.current) {
        return;
      }
      setEpisodes(loaded);
      setSelectedEpisode(loaded[0] ? String(loaded[0].id) : '');
    } catch (caught: unknown) {
      if (!mountedRef.current || seq !== titleSeqRef.current) {
        return;
      }
      const err = caught instanceof Error ? caught : new Error(String(caught));
      setRefusal({
        message: err.message,
        isConflict: caught instanceof HttpError && caught.status === 409,
      });
    }
  };

  const canTest =
    selectedTitle.startsWith('m') || (selectedTitle.startsWith('s') && Boolean(selectedEpisode));

  const handleTest = async () => {
    if (testing || !canTest) {
      return;
    }
    const at = revisionRef.current;
    setTesting(true);
    setTestError(null);
    try {
      const { ladder, rules } = serializeState(state);
      let targetBody: Record<string, unknown>;
      if (selectedTitle.startsWith('s')) {
        const series = managedSeries.find((s) => `s${String(s.tvdbId)}` === selectedTitle);
        if (!series) {
          setTesting(false);
          return;
        }
        targetBody = {
          episodeIds: [Number(selectedEpisode)],
          sonarr: homeOf(series).sonarr,
        };
      } else {
        targetBody = {
          tmdb: Number(selectedTitle.slice(1)),
        };
      }
      const reports = await runtime.http.request<ProfileReport[]>('/api/profiles/preview', {
        method: 'POST',
        body: { ...targetBody, ladder, scoring_rules: rules },
      });
      if (!mountedRef.current || revisionRef.current !== at) {
        return;
      }
      setTestReports(reports);
    } catch (caught: unknown) {
      if (!mountedRef.current || revisionRef.current !== at) {
        return;
      }
      setTestReports(null);
      setTestError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      if (mountedRef.current) {
        setTesting(false);
      }
    }
  };

  const executeSubmit = async (duplicate = false, remove = false) => {
    if (savingAction !== null) {
      return;
    }
    const { ladder, rules } = serializeState(state);
    const lists = [...config.quality_ladders];
    if (remove) {
      lists.splice(index, 1);
    } else if (duplicate || !existing) {
      lists.push({
        ...ladder,
        name: duplicate ? `${ladder.name} Copy` : ladder.name,
      });
    } else {
      lists[index] = ladder;
    }

    const isRename = Boolean(existing && !duplicate && (remove || ladder.name !== existing.name));
    const toName = remove ? '' : ladder.name;
    const units: Record<string, unknown> = {
      quality_ladders: lists,
      scoring_rules: rules,
      ...(isRename && existing ? renamedUnits(config, existing.name, toName) : {}),
    };
    const extra: Record<string, unknown> =
      isRename && existing ? { rename_ladder: [existing.name, toName] } : {};
    const nextPath = duplicate ? `${listPath}/${String(lists.length - 1)}` : listPath;

    setSavingAction(remove ? 'delete' : duplicate ? 'duplicate' : 'save');
    setRefusal(null);
    try {
      await onSaveUnits(units, extra, nextPath, remove ? 'Deleted' : 'Saved');
    } catch (caught: unknown) {
      if (!mountedRef.current) {
        return;
      }
      const err = caught instanceof Error ? caught : new Error(String(caught));
      setRefusal({
        message: err.message,
        isConflict: caught instanceof HttpError && caught.status === 409,
      });
      queueMicrotask(() => {
        refusedRef.current?.querySelector<HTMLElement>('.callout')?.focus();
      });
    } finally {
      if (mountedRef.current) {
        setSavingAction(null);
      }
    }
  };

  const handleFormSubmit = (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    void executeSubmit(false, false);
  };

  const handleDelete = async () => {
    if (!existing) {
      return;
    }
    const ok = await confirm({
      title: `Delete ${existing.name}?`,
      action: 'Delete',
    });
    if (ok && mountedRef.current) {
      void executeSubmit(false, true);
    }
  };

  const addFormat = () => {
    const lastTier = state.steps.at(-1)?.tier ?? '1';
    setState((prev) => ({
      ...prev,
      steps: [
        ...prev.steps,
        { codec: '', range: '', tier: lastTier, min: '', max: '', min_kbps: '', max_kbps: '' },
      ],
    }));
    markEdited();
  };

  const removeFormat = (idx: number) => {
    setState((prev) => ({
      ...prev,
      steps: prev.steps.filter((_, j) => j !== idx),
    }));
    markEdited();
  };

  const addRule = () => {
    const buf = new Uint32Array(4);
    crypto.getRandomValues(buf);
    const id = Array.from(buf).join('-');
    setState((prev) => ({
      ...prev,
      rules: [
        {
          id,
          name: 'New rule',
          field: 'service',
          value: 'NF',
          points: '0',
          reject: false,
          height: '',
          codec: '',
        },
        ...prev.rules,
      ],
      selectedRuleIds: [...prev.selectedRuleIds, id],
    }));
    markEdited();
  };

  const updateStepField = (idx: number, key: keyof EditableStep, value: string) => {
    setState((prev) => ({
      ...prev,
      steps: prev.steps.map((st, j) => (j === idx ? { ...st, [key]: value } : st)),
    }));
    markEdited();
  };

  const updateRuleField = <K extends keyof EditableRule>(
    idx: number,
    key: K,
    value: EditableRule[K],
  ) => {
    setState((prev) => ({
      ...prev,
      rules: prev.rules.map((r, j) => (j === idx ? { ...r, [key]: value } : r)),
    }));
    markEdited();
  };

  const toggleRuleUsed = (ruleId: string, checked: boolean) => {
    setState((prev) => ({
      ...prev,
      selectedRuleIds: checked
        ? [...new Set([...prev.selectedRuleIds, ruleId])]
        : prev.selectedRuleIds.filter((id) => id !== ruleId),
    }));
    markEdited();
  };

  const headingTitle = existing ? state.name || existing.name : 'New Download Profile';

  return (
    <>
      <div className="navrow">
        <Link className="back" to={backTo}>
          <Icon name="back" />
          {backLabel}
        </Link>
      </div>
      <div className="titlebar pg sub">
        <h1 className="large" id="view-h" tabIndex={-1}>
          {headingTitle}
        </h1>
        <div className="tb-acts">
          {existing ? (
            <button
              className="btn sm"
              type="button"
              data-act="duplicate"
              aria-busy={savingAction === 'duplicate' ? 'true' : undefined}
              aria-label={savingAction === 'duplicate' ? 'Saving' : undefined}
              onClick={() => {
                void executeSubmit(true, false);
              }}
            >
              {savingAction === 'duplicate' ? <span className="spin" /> : 'Duplicate'}
            </button>
          ) : null}
          <button
            className="btn primary"
            type="submit"
            form="f-profile"
            aria-busy={savingAction === 'save' ? 'true' : undefined}
            aria-label={savingAction === 'save' ? 'Saving' : undefined}
          >
            {savingAction === 'save' ? <span className="spin" /> : existing ? 'Save' : 'Create'}
          </button>
        </div>
      </div>

      <div data-refused="" ref={refusedRef}>
        {refusal ? (
          <Banner
            tone="bad"
            icon="x"
            title="Not Saved"
            text={refusal.message}
            action={
              refusal.isConflict ? (
                <button
                  type="button"
                  className="btn sm"
                  data-reload=""
                  onClick={() => {
                    window.location.reload();
                  }}
                >
                  Reload
                </button>
              ) : undefined
            }
          />
        ) : null}
      </div>

      <form id="f-profile" noValidate onSubmit={handleFormSubmit}>
        <div className="two">
          <div>
            <div className="group">
              {!existing ? (
                <label className="cell">
                  Start from
                  <select
                    className="field inline"
                    name="preset"
                    value={preset}
                    onChange={(e) => {
                      handlePresetChange(e.target.value);
                    }}
                  >
                    {templates.quality_ladders.map((g) => (
                      <option key={g.name} value={g.name}>
                        {g.name}
                      </option>
                    ))}
                  </select>
                </label>
              ) : null}
              <label className="cell">
                Name
                <input
                  className="field inline"
                  name="name"
                  type="text"
                  value={state.name}
                  aria-label="Name"
                  onChange={(e) => {
                    setState((prev) => ({ ...prev, name: e.target.value }));
                    markEdited();
                  }}
                />
              </label>
              <label className="cell">
                Prefer
                <select
                  className="field inline"
                  name="order"
                  value={state.order}
                  onChange={(e) => {
                    setState((prev) => ({ ...prev, order: e.target.value }));
                    markEdited();
                  }}
                >
                  <option value="quality">Quality tier first</option>
                  <option value="score">Highest score</option>
                </select>
              </label>
              <label className="cell">
                Required audio
                <input
                  className="field inline"
                  name="require_audio"
                  type="text"
                  value={state.require_audio}
                  aria-label="Required audio"
                  onChange={(e) => {
                    setState((prev) => ({ ...prev, require_audio: e.target.value }));
                    markEdited();
                  }}
                />
              </label>
              <label className="cell">
                Required subtitles
                <input
                  className="field inline"
                  name="require_subs"
                  type="text"
                  value={state.require_subs}
                  aria-label="Required subtitles"
                  onChange={(e) => {
                    setState((prev) => ({ ...prev, require_subs: e.target.value }));
                    markEdited();
                  }}
                />
              </label>
              {PROFILE_SWITCHES.map(([key, label]) => (
                <label className="cell tog" key={key}>
                  {label}
                  <input
                    type="checkbox"
                    name={key}
                    className="switch"
                    checked={state[key]}
                    onChange={(e) => {
                      setState((prev) => ({ ...prev, [key]: e.target.checked }));
                      markEdited();
                    }}
                  />
                </label>
              ))}
              {PROFILE_NUMERICS.map(([key, label]) => (
                <label className="cell" key={key}>
                  {label}
                  <input
                    className="field inline"
                    name={key}
                    type="number"
                    value={state[key]}
                    aria-label={label}
                    onChange={(e) => {
                      setState((prev) => ({ ...prev, [key]: e.target.value }));
                      markEdited();
                    }}
                  />
                </label>
              ))}
            </div>

            <div className="sec">
              <h2>Test profile</h2>
              <button
                className="btn sm"
                type="button"
                data-act="test"
                disabled={!canTest}
                aria-busy={testing ? 'true' : undefined}
                aria-label={testing ? 'Testing' : undefined}
                onClick={() => {
                  void handleTest();
                }}
              >
                {testing ? <span className="spin" /> : 'Test Profile'}
              </button>
            </div>
            <div className="group">
              <label className="cell">
                Test title
                <select
                  className="field inline"
                  name="title"
                  value={selectedTitle}
                  onChange={(e) => {
                    void handleTitleChange(e.target.value);
                  }}
                >
                  <option value="">Choose a title</option>
                  {managedSeries.map((s) => (
                    <option key={`s${String(s.tvdbId)}`} value={`s${String(s.tvdbId)}`}>
                      {s.title}
                    </option>
                  ))}
                  {movies.map((m) => (
                    <option key={`m${String(m.tmdbId)}`} value={`m${String(m.tmdbId)}`}>
                      {m.title}
                    </option>
                  ))}
                </select>
              </label>
              <div data-target="">
                {selectedTitle.startsWith('s') && episodes.length > 0 ? (
                  <label className="cell">
                    Test episode
                    <select
                      className="field inline"
                      name="episode"
                      value={selectedEpisode}
                      onChange={(e) => {
                        setSelectedEpisode(e.target.value);
                        markEdited();
                      }}
                    >
                      {episodes.map((ep) => (
                        <option key={ep.id} value={String(ep.id)}>
                          {formatEpisodeCode(ep)}
                        </option>
                      ))}
                    </select>
                  </label>
                ) : null}
              </div>
            </div>
            <div data-results="" aria-live="polite">
              {testError ? (
                testError
              ) : testReports !== null ? (
                testReports.length > 0 ? (
                  testReports.map((report) => (
                    <ProfileReportSection
                      key={String(report.id)}
                      report={report}
                      resolveServiceName={svc}
                    />
                  ))
                ) : (
                  'Title unavailable'
                )
              ) : null}
            </div>

            <div className="sec">
              <h2>Video tiers</h2>
              <button className="btn sm" type="button" data-act="add" onClick={addFormat}>
                Add Format
              </button>
            </div>
            <ol className="lsteps" data-formats="">
              {state.steps.map((st, idx) => (
                <li className="step" data-format={String(idx)} key={idx}>
                  <div className="step-h">
                    <h3 className="step-t">Format {idx + 1}</h3>
                    {state.steps.length > 1 ? (
                      <button
                        className="btn sm"
                        type="button"
                        data-act="remove"
                        onClick={() => {
                          removeFormat(idx);
                        }}
                      >
                        Remove
                      </button>
                    ) : null}
                  </div>
                  <div className="step-f">
                    <label className="cell">
                      Codec
                      <select
                        className="field inline"
                        name="codec"
                        value={st.codec}
                        onChange={(e) => {
                          updateStepField(idx, 'codec', e.target.value);
                        }}
                      >
                        {CODECS.map(([val, label]) => (
                          <option key={val} value={val}>
                            {label}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="cell">
                      Range
                      <select
                        className="field inline"
                        name="range"
                        value={st.range}
                        onChange={(e) => {
                          updateStepField(idx, 'range', e.target.value);
                        }}
                      >
                        {NON_HYBRID_RANGES.map(([val, label]) => (
                          <option key={val} value={val}>
                            {label}
                          </option>
                        ))}
                      </select>
                    </label>
                    {DIMENSIONS.map(([key, label]) => (
                      <label className="cell" key={key}>
                        {label}
                        <input
                          className="field inline"
                          name={key}
                          type="number"
                          value={st[key]}
                          aria-label={`${label} for format ${String(idx + 1)}`}
                          onChange={(e) => {
                            updateStepField(idx, key, e.target.value);
                          }}
                        />
                      </label>
                    ))}
                  </div>
                </li>
              ))}
            </ol>

            {existing ? (
              <div className="group del">
                <button
                  className="btn sm"
                  type="button"
                  data-act="delete"
                  aria-busy={savingAction === 'delete' ? 'true' : undefined}
                  aria-label={savingAction === 'delete' ? 'Saving' : undefined}
                  onClick={() => {
                    void handleDelete();
                  }}
                >
                  {savingAction === 'delete' ? <span className="spin" /> : 'Delete Profile'}
                </button>
              </div>
            ) : null}
          </div>

          <div>
            <div className="sec">
              <h2>Shared rules</h2>
              <button className="btn sm" type="button" data-act="new" onClick={addRule}>
                Add Rule
              </button>
            </div>
            <ol className="lsteps" data-rules="">
              {state.rules.map((rule, idx) => (
                <li className="step" data-rule={String(idx)} key={rule.id}>
                  <div className="step-h">
                    <label className="cell tog">
                      {rule.name}
                      <input
                        type="checkbox"
                        name="used"
                        className="switch"
                        checked={state.selectedRuleIds.includes(rule.id)}
                        onChange={(e) => {
                          toggleRuleUsed(rule.id, e.target.checked);
                        }}
                      />
                    </label>
                    <label className="cell">
                      Points
                      <input
                        className="field inline"
                        name="points"
                        type="number"
                        value={rule.points}
                        aria-label={`${rule.name} points`}
                        onChange={(e) => {
                          updateRuleField(idx, 'points', e.target.value);
                        }}
                      />
                    </label>
                  </div>
                  <details>
                    <summary>Shared rule settings</summary>
                    <div className="step-f">
                      <label className="cell">
                        Rule name
                        <input
                          className="field inline"
                          name="name"
                          type="text"
                          value={rule.name}
                          aria-label="Rule name"
                          onChange={(e) => {
                            updateRuleField(idx, 'name', e.target.value);
                          }}
                        />
                      </label>
                      <label className="cell">
                        Condition
                        <select
                          className="field inline"
                          name="field"
                          value={rule.field}
                          onChange={(e) => {
                            updateRuleField(idx, 'field', e.target.value);
                          }}
                        >
                          {RULE_FIELDS.map(([val, label]) => (
                            <option key={val} value={val}>
                              {label}
                            </option>
                          ))}
                        </select>
                      </label>
                      <label className="cell">
                        Value
                        <input
                          className="field inline"
                          name="value"
                          type="text"
                          value={rule.value}
                          aria-label="Value"
                          onChange={(e) => {
                            updateRuleField(idx, 'value', e.target.value);
                          }}
                        />
                      </label>
                      <label className="cell tog">
                        Reject instead of scoring
                        <input
                          type="checkbox"
                          name="reject"
                          className="switch"
                          checked={rule.reject}
                          onChange={(e) => {
                            updateRuleField(idx, 'reject', e.target.checked);
                          }}
                        />
                      </label>
                      <label className="cell">
                        Only at height
                        <input
                          className="field inline"
                          name="height"
                          type="number"
                          value={rule.height}
                          aria-label="Only at height"
                          onChange={(e) => {
                            updateRuleField(idx, 'height', e.target.value);
                          }}
                        />
                      </label>
                      <label className="cell">
                        Only for codec
                        <select
                          className="field inline"
                          name="codec"
                          value={rule.codec}
                          onChange={(e) => {
                            updateRuleField(idx, 'codec', e.target.value);
                          }}
                        >
                          {CODECS.map(([val, label]) => (
                            <option key={val} value={val}>
                              {label}
                            </option>
                          ))}
                        </select>
                      </label>
                    </div>
                  </details>
                </li>
              ))}
            </ol>
          </div>
        </div>
      </form>
    </>
  );
}
