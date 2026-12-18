import { useId, useRef, useState, type ReactNode } from 'react';
import { HttpError } from '../../api/index';
import { useAppRuntime } from '../../app/index';
import { Field, Icon, PasswordSheet, Sheet, say, when } from '../../ui/index';
import type { DownloaderSettingsPayload } from './DownloaderScreen';

type Setting = string | number | boolean | null | Settings | Setting[];
interface Settings {
  [name: string]: Setting;
}

interface Snapshot {
  fields: Settings;
  base: string;
  versions: { id: string; at: string }[];
}

type Prompt = { action: 'open' } | { action: 'version'; id: string } | { action: 'save' };

const initialValues: Record<string, Setting> = {
  Text: '',
  Number: 0,
  Switch: false,
  Group: {},
  List: [],
  Unset: null,
};

const fieldTypes: Record<string, Record<string, string[]>> = {
  downloader: {
    Group: [
      'audio', 'cdm', 'codec_names', 'credentials', 'directories', 'dl', 'filename_replacements',
      'filenames', 'firefox_cookies', 'headers', 'language_tags', 'muxing', 'network', 'nfo',
      'notifications', 'output_template', 'proxy_providers', 'remote_services', 'serve', 'services',
      'subtitle', 'video',
    ],
    List: ['key_vaults', 'metadata_providers', 'post_scripts', 'remote_cdm', 'tag_rules'],
    Number: ['debug_requests_body_limit', 'title_cache_max_retention', 'title_cache_time', 'update_check_interval', 'vault_timeout'],
    Switch: [
      'continue_downloads', 'debug', 'debug_keys', 'debug_requests', 'decrypt_segments', 'disable_metadata',
      'hdr10plus_probe', 'merge_segments', 'redact_paths', 'services_repo_force', 'set_terminal_bg',
      'tag_group_name', 'tag_imdb_tmdb', 'title_cache_enabled', 'unicode_filenames', 'update_checks',
      'verify_keys_before_download', 'wide_output',
    ],
    Text: [
      'anilist_title_language', 'chapter_fallback_name', 'decrypt_labs_api_key', 'decryption', 'dual_multi_mode',
      'existing_file_policy', 'generate_dv_mode', 'ipinfo_api_key', 'omdb_api_key', 'simkl_client_id', 'tag',
      'theme', 'tmdb_api_key', 'tvdb_api_key', 'tvdb_order', 'tvdb_pin',
    ],
  },
  serve: {
    Group: ['dashboard', 'server_accounts', 'tiers', 'users'],
    Switch: ['remote_only', 'allow_job_credentials', 'cdm_overrides'],
    Number: [
      'compression_level', 'history_limit', 'job_retention_hours', 'max_concurrent_downloads', 'max_sessions',
      'services_refresh_interval', 'services_staged_max_age', 'session_ttl',
    ],
    Text: ['api_secret', 'global_speed_limit'],
    List: ['services', 'devices', 'playready_devices', 'cors_origins', 'trusted_proxies'],
  },
  directories: {
    Text: ['downloads', 'temp', 'cache', 'cookies', 'logs', 'exports', 'wvds', 'prds', 'plugins', 'dcsl', 'commands', 'vaults', 'fonts'],
    List: ['services'],
  },
  filenames: { Text: ['log', 'debug_log', 'config', 'root_config', 'chapters', 'subtitle'] },
  output_template: { Text: ['movies', 'series', 'songs', 'sports', 'albums'], Group: ['folder'] },
  decryption: { Text: ['default'], Number: ['concurrency'] },
};

function title(name: string) {
  return name
    .split('_')
    .map((word) => {
      if (['api', 'id', 'url', 'cdm'].includes(word)) return word.toUpperCase();
      return word.charAt(0).toUpperCase() + word.slice(1);
    })
    .join(' ');
}

interface FieldProps {
  name: string;
  path: string[];
  label: string;
  value: string | number | boolean | null;
  onChange: (next: Setting) => void;
}

function SettingField({ name, path, label, value, onChange }: FieldProps) {
  const id = useId();
  if (path[0] === 'decryption' && name.toLowerCase() !== 'concurrency') {
    const selected = value === 'mp4decrypt' ? value : 'shaka';
    return (
      <div className="fcell">
        <label htmlFor={id}>{label}</label>
        <select
          id={id}
          className="field"
          value={selected}
          onChange={(e) => {
            onChange(e.target.value === 'services' ? { default: selected } : e.target.value);
          }}
        >
          <option value="shaka">Shaka Packager</option>
          <option value="mp4decrypt">mp4decrypt</option>
          {path.length === 1 ? <option value="services">Per Service</option> : null}
        </select>
      </div>
    );
  }
  if (typeof value === 'boolean') {
    return (
      <label className="cell">
        <span>{label}</span>
        <input
          className="switch"
          type="checkbox"
          role="switch"
          checked={value}
          onChange={(e) => {
            onChange(e.target.checked);
          }}
        />
      </label>
    );
  }
  if (typeof value === 'number') {
    return (
      <Field
        name={name}
        label={label}
        type="number"
        step="any"
        required
        value={Number.isNaN(value) ? '' : String(value)}
        onChange={(e) => {
          onChange(e.target.value === '' ? NaN : Number(e.target.value));
        }}
      />
    );
  }
  if (value === null) {
    return (
      <div className="fcell">
        <label htmlFor={id}>{label}</label>
        <select
          id={id}
          className="field"
          value="Unset"
          onChange={(e) => {
            onChange(initialValues[e.target.value] ?? null);
          }}
        >
          {Object.keys(initialValues).map((kind) => (
            <option key={kind}>{kind}</option>
          ))}
        </select>
      </div>
    );
  }
  const secret = path.some((part) => /secret|password|token|credentials|(^|_)key$|pin$|headers/i.test(part));
  return (
    <Field
      name={name}
      label={label}
      value={value}
      spellCheck={false}
      type={secret ? 'password' : value.includes('\n') ? 'textarea' : 'text'}
      autoComplete="off"
      onChange={(e) => {
        onChange(e.target.value);
      }}
    />
  );
}

interface GroupProps {
  path: string[];
  label: string;
  values: Settings | Setting[];
  onChange: (next: Settings | Setting[]) => void;
  onRemoveItem: (path: string[]) => void;
  remove?: ReactNode;
}

function SettingGroup({ path, label, values, onChange, onRemoveItem, remove }: GroupProps) {
  const [adding, setAdding] = useState(false);
  const typeId = useId();
  const [kind, setKind] = useState('Text');
  const suggestions = Object.entries(fieldTypes[path.join('.') || 'downloader'] ?? {});
  const list = Array.isArray(values);
  const users = path.join('.') === 'serve.users';
  const addLabel = list ? 'Add Item' : 'Add Setting';

  const update = (name: string, next: Setting | undefined) => {
    if (Array.isArray(values)) {
      const copy = values.slice();
      if (next === undefined) {
        onRemoveItem([...path, name]);
        copy.splice(Number(name), 1);
      } else copy[Number(name)] = next;
      onChange(copy);
    } else {
      onChange(
        next === undefined
          ? Object.fromEntries(Object.entries(values).filter(([key]) => key !== name))
          : { ...values, [name]: next },
      );
    }
  };

  return (
    <div className="setting-group" role="group" aria-label={label}>
      <div className="setting-row">
        <strong>{label}</strong>
        <button
          type="button"
          className="btn sm"
          aria-label={`${list ? 'Add item' : 'Add setting'} to ${label}`}
          onClick={() => {
            setKind(users ? 'Group' : 'Text');
            setAdding(true);
          }}
        >
          {path.length ? <Icon name="plus" /> : addLabel}
        </button>
        {remove}
      </div>
      {Object.entries(values).map(([name, value], index) => {
        const childPath = [...path, name];
        const childLabel = users
          ? `User ${String(index + 1)}`
          : list
            ? `${label} item ${String(index + 1)}`
            : title(name);
        const change = (next: Setting) => {
          update(name, next);
        };
        const removeButton = (
          <button
            className="btn sm"
            type="button"
            aria-label={`Remove ${childLabel}`}
            onClick={() => {
              update(name, undefined);
            }}
          >
            <Icon name="trash" />
          </button>
        );
        if (value !== null && typeof value === 'object') {
          return (
            <SettingGroup
              key={name}
              path={childPath}
              label={childLabel}
              values={value}
              onChange={change}
              onRemoveItem={onRemoveItem}
              remove={removeButton}
            />
          );
        }
        return (
          <div className="setting-row" key={name}>
            <SettingField name={name} path={childPath} label={childLabel} value={value} onChange={change} />
            {removeButton}
          </div>
        );
      })}
      <Sheet
        open={adding}
        title={addLabel}
        action="Add"
        onClose={() => {
          setAdding(false);
        }}
        onSubmit={(form) => {
          const data = new FormData(form);
          const entered = data.get('name');
          const name = Array.isArray(values)
            ? String(values.length)
            : typeof entered === 'string' && entered.trim();
          if (!name) throw new Error('Enter a setting name.');
          if (Object.hasOwn(values, name)) throw new Error('That setting already exists.');
          if (path[0] === 'decryption') {
            update(name, name.toLowerCase() === 'concurrency' ? 1 : 'shaka');
          } else if (!path.length && name === 'decryption') {
            update(name, kind === 'Group' ? { default: 'shaka' } : 'shaka');
          } else {
            update(name, initialValues[kind]);
          }
        }}
      >
        <div className="group">
          {!list ? (
            <>
              <Field
                name="name"
                label={users ? 'API Key' : 'Name'}
                type={users ? 'password' : 'text'}
                autoComplete="off"
                spellCheck={false}
                inputProps={{ list: `${typeId}-names` }}
                onChange={(e) => {
                  const match = suggestions.find(([, names]) => names.includes(e.target.value));
                  if (match) setKind(match[0]);
                }}
              />
              <datalist id={`${typeId}-names`}>
                {suggestions
                  .flatMap(([, names]) => names)
                  .filter((key) => !Object.hasOwn(values, key))
                  .sort()
                  .map((key) => (
                    <option key={key} value={key}>
                      {title(key)}
                    </option>
                  ))}
              </datalist>
            </>
          ) : null}
          {path[0] !== 'decryption' ? (
            <div className="fcell">
              <label htmlFor={typeId}>Type</label>
              <select
                id={typeId}
                className="field"
                value={kind}
                onChange={(e) => {
                  setKind(e.target.value);
                }}
              >
                {Object.keys(initialValues).map((item) => (
                  <option key={item}>{item}</option>
                ))}
              </select>
            </div>
          ) : null}
        </div>
      </Sheet>
    </div>
  );
}

interface AdvancedSettingsProps {
  onClose: () => void;
  onSaved: (result: DownloaderSettingsPayload) => void;
}

export function AdvancedSettings({ onClose, onSaved }: AdvancedSettingsProps) {
  const runtime = useAppRuntime();
  const section = useRef<HTMLElement>(null);
  const opened = useRef(false);
  const removedItems = useRef<string[][]>([]);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [version, setVersion] = useState<string>();
  const [prompt, setPrompt] = useState<Prompt | null>({ action: 'open' });
  const [error, setError] = useState('');

  const confirm = async (password: string) => {
    try {
      if (prompt?.action === 'save' && snapshot) {
        const result = await runtime.http.request<DownloaderSettingsPayload>(
          '/api/downloader/config-file/apply',
          {
            method: 'POST',
            body: { password, base: snapshot.base, fields: snapshot.fields, id: version, removed: removedItems.current },
          },
        );
        if (!section.current) return;
        onSaved(result);
        say('Downloader settings saved');
      } else {
        const id = prompt?.action === 'version' ? prompt.id : undefined;
        const next = await runtime.http.request<Snapshot>('/api/downloader/config-file/fields', {
          method: 'POST',
          body: { password, id },
        });
        removedItems.current = [];
        setSnapshot(id && snapshot ? { ...next, base: snapshot.base } : next);
        setVersion(id);
        setError('');
      }
    } catch (caught) {
      if (caught instanceof HttpError && caught.status === 403) throw caught;
      setError(caught instanceof Error ? caught.message : String(caught));
    }
    opened.current = true;
  };

  return (
    <section ref={section} aria-labelledby="advanced-settings">
      <div className="sec">
        <h2 id="advanced-settings">Advanced Settings</h2>
        <button className="btn sm" type="button" onClick={onClose}>
          Close
        </button>
      </div>
      {error ? (
        <div role="alert" className="fnote bad">
          {error}
          <button
            type="button"
            className="btn sm"
            onClick={() => {
              setPrompt({ action: 'open' });
            }}
          >
            Reload Settings
          </button>
        </div>
      ) : null}
      {snapshot ? (
        <>
          {version ? (
            <p className="fnote" role="status">
              Save to restore this version.
            </p>
          ) : null}
          <form
            className="group"
            onSubmit={(e) => {
              if (e.target !== e.currentTarget) return;
              e.preventDefault();
              setPrompt({ action: 'save' });
            }}
          >
            <SettingGroup
              path={[]}
              label="Downloader"
              values={snapshot.fields}
              onRemoveItem={(path) => {
                removedItems.current.push(path);
              }}
              onChange={(fields) => {
                if (!Array.isArray(fields)) setSnapshot({ ...snapshot, fields });
              }}
            />
            <div className="setting-actions">
              <button type="submit" className="btn primary sm">
                Save Settings
              </button>
            </div>
          </form>
          {snapshot.versions.length ? (
            <>
              <div className="sec">
                <h2>Previous Versions</h2>
              </div>
              <div className="group">
                {snapshot.versions.map(({ id, at }) => (
                  <button
                    key={id}
                    className="cell go"
                    type="button"
                    aria-label={`Open version ${when(at)}`}
                    onClick={() => {
                      setPrompt({ action: 'version', id });
                    }}
                  >
                    <span>{when(at)}</span>
                    <Icon name="chev" className="chev" />
                  </button>
                ))}
              </div>
            </>
          ) : null}
        </>
      ) : null}
      <PasswordSheet
        open={prompt !== null}
        title={
          prompt?.action === 'save'
            ? 'Save Settings'
            : prompt?.action === 'version'
              ? 'Open This Version'
              : 'Advanced Settings'
        }
        action={prompt?.action === 'save' ? 'Save' : 'Open'}
        onConfirm={confirm}
        onClose={() => {
          if (!opened.current) onClose();
          setPrompt(null);
        }}
      />
    </section>
  );
}
