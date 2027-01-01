import {
  CSSProperties,
  Fragment,
  FunctionComponent,
  JSX,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Link } from "react-router";
import {
  Anchor,
  Badge,
  Button,
  Drawer,
  Group,
  MultiSelect,
  NumberInput,
  PasswordInput,
  Stack,
  Text as MantineText,
  TextInput,
  UnstyledButton,
} from "@mantine/core";
import { useForm } from "@mantine/form";
import {
  closestCenter,
  DndContext,
  DragEndEvent,
  KeyboardSensor,
  Modifier,
  PointerSensor,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import {
  arrayMove,
  rectSortingStrategy,
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import {
  faArrowLeft,
  faCircleInfo,
  faLanguage,
  faMagnifyingGlass,
  faPlus,
} from "@fortawesome/free-solid-svg-icons";
import { FontAwesomeIcon } from "@fortawesome/react-fontawesome";
import { capitalize } from "lodash";
import {
  Check,
  Chips,
  Password,
  ProviderTestButton,
  Selector as GlobalSelector,
  Text,
} from "@/pages/Settings/components";
import {
  FormContext,
  FormValues,
  runHooks,
  useFormActions,
  useFormValues,
  useStagedValues,
} from "@/pages/Settings/utilities/FormValues";
import {
  useBaseInput,
  useSettingValue,
} from "@/pages/Settings/utilities/hooks";
import {
  SettingsProvider,
  useSettings,
} from "@/pages/Settings/utilities/SettingsProvider";
import { BuildKey } from "@/utilities";
import { ASSERT } from "@/utilities/console";
import { getAvatarPaletteIndex } from "./avatar-palette";
import { CredentialPoolSection } from "./CredentialPoolSection";
import { ProviderInfo, ProviderList } from "./list";
import {
  ALL_LANGUAGE_OPTIONS,
  AUTH_FILTERS,
  AUTH_LABEL,
  AuthKind,
  getLanguageName,
  getShippedMeta,
} from "./meta";
import styles from "@/components/hub/hub.module.scss";

type SettingsKey =
  | "settings-general-enabled_providers"
  | "settings-general-enabled_integrations";

interface ProviderViewProps {
  addLabel?: string;
  emptyHint?: string | null;
  excludedKeys?: readonly string[];
  availableOptions: Readonly<ProviderInfo[]>;
  settingsKey: SettingsKey;
}

const parseProviderPriorities = (
  value: unknown,
): Record<string, number> | null => {
  if (!value) {
    return null;
  }

  if (typeof value === "string") {
    try {
      const parsed = JSON.parse(value);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed as Record<string, number>;
      }
    } catch {
      return null;
    }
  }

  if (typeof value === "object" && !Array.isArray(value)) {
    return value as Record<string, number>;
  }

  return null;
};

const parseProviderLanguageExclusions = (
  value: unknown,
): Record<string, string[]> | null => {
  if (!value) {
    return null;
  }

  if (typeof value === "string") {
    try {
      const parsed = JSON.parse(value);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parseProviderLanguageExclusions(parsed);
      }
    } catch {
      return null;
    }
  }

  if (typeof value === "object" && !Array.isArray(value)) {
    const out: Record<string, string[]> = {};
    for (const [provider, languages] of Object.entries(value)) {
      if (!Array.isArray(languages)) {
        continue;
      }
      const valid = languages.filter(
        (language): language is string => typeof language === "string",
      );
      if (valid.length > 0) {
        out[provider] = valid;
      }
    }
    return out;
  }

  return null;
};

const resolveProviderPriorities = (
  staged: LooseObject | undefined,
  settings: Settings | null,
): Record<string, number> => {
  const fromStaged = parseProviderPriorities(
    staged?.["settings-general-provider_priorities"],
  );
  if (fromStaged) {
    return { ...fromStaged };
  }

  const fromSettings = parseProviderPriorities(
    settings?.general?.provider_priorities,
  );
  if (fromSettings) {
    return { ...fromSettings };
  }

  return {};
};

const parseProviderScoreModifiers = (
  value: unknown,
): Record<string, number> | null => {
  if (!value) {
    return null;
  }

  if (typeof value === "string") {
    try {
      const parsed: unknown = JSON.parse(value);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parseProviderScoreModifiers(parsed);
      }
    } catch {
      return null;
    }
    return null;
  }

  if (typeof value === "object" && !Array.isArray(value)) {
    const out: Record<string, number> = {};
    for (const [provider, modifier] of Object.entries(value)) {
      // The value arrives as JSON from a hand-edited config as easily as from
      // this form. An entry that is not a number is dropped rather than
      // carried through to the scorer.
      if (typeof modifier === "number" && Number.isFinite(modifier)) {
        out[provider] = modifier;
      }
    }
    return out;
  }

  return null;
};

/**
 * Read the per-provider score modifiers, preferring this settings session's
 * staged value over what is saved.
 */
export const resolveProviderScoreModifiers = (
  staged: LooseObject | undefined,
  settings: Settings | null,
): Record<string, number> => {
  const fromStaged = parseProviderScoreModifiers(
    staged?.["settings-general-provider_score_modifiers"],
  );
  if (fromStaged) {
    return { ...fromStaged };
  }

  const fromSettings = parseProviderScoreModifiers(
    settings?.general?.provider_score_modifiers,
  );
  if (fromSettings) {
    return { ...fromSettings };
  }

  return {};
};

/**
 * Put one provider's modifier into the map that gets saved.
 *
 * Zero and an emptied field both mean "no modifier", and are stored as the
 * absence of an entry rather than as a zero, so the saved settings only ever
 * carry the providers the user has actually adjusted. Values are clamped to
 * the percentage scale the minimum-score setting uses.
 */
export const foldScoreModifier = (
  modifiers: Record<string, number>,
  provider: string,
  value: unknown,
): Record<string, number> => {
  const next = { ...modifiers };

  if (value === "" || value === null || value === undefined) {
    delete next[provider];
    return next;
  }

  if (typeof value !== "number" || !Number.isFinite(value)) {
    return next;
  }

  if (value === 0) {
    delete next[provider];
    return next;
  }

  next[provider] = Math.max(-100, Math.min(100, Math.round(value)));
  return next;
};

const resolveProviderLanguageExclusions = (
  staged: LooseObject | undefined,
  settings: Settings | null,
): Record<string, string[]> => {
  const fromStaged = parseProviderLanguageExclusions(
    staged?.["settings-general-provider_languages"],
  );
  if (fromStaged) {
    return { ...fromStaged };
  }

  const fromSettings = parseProviderLanguageExclusions(
    settings?.general?.provider_languages,
  );
  if (fromSettings) {
    return { ...fromSettings };
  }

  return {};
};

interface SortableProviderTileProps {
  provider: ProviderInfo;
  disabled: boolean;
  priority: number;
  rank: number;
  onSelect: () => void;
}

function rankAccentClass(rank: number): string | undefined {
  if (rank === 1) return styles.providerTileRankGold;
  if (rank === 2) return styles.providerTileRankSilver;
  if (rank === 3) return styles.providerTileRankBronze;
  return undefined;
}

function avatarClass(providerKey: string): string {
  const index = getAvatarPaletteIndex(providerKey);
  const className = (styles as Record<string, string | undefined>)[
    `providerTileAvatar${index}`
  ];
  return className ?? styles.providerTileAvatar0;
}

function authChipClass(auth: AuthKind): string | undefined {
  switch (auth) {
    case "none":
      return styles.providerTileChipAuthNone;
    case "account":
      return styles.providerTileChipAuthAccount;
    case "apikey":
      return styles.providerTileChipAuthApikey;
    case "cookies":
      return styles.providerTileChipAuthCookies;
  }
}

const restrictHorizontalToContainer: Modifier = ({
  transform,
  draggingNodeRect,
  containerNodeRect,
}) => {
  if (!draggingNodeRect || !containerNodeRect) {
    return transform;
  }
  const minX = containerNodeRect.left - draggingNodeRect.left;
  const maxX = containerNodeRect.right - draggingNodeRect.right;
  return {
    ...transform,
    x: Math.min(Math.max(transform.x, minX), maxX),
  };
};

const SortableProviderTile: FunctionComponent<SortableProviderTileProps> = ({
  provider,
  disabled,
  priority,
  rank,
  onSelect,
}) => {
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id: provider.key });

  const displayName = provider.name ?? capitalize(provider.key);
  const shipped = getShippedMeta(provider.key, provider.inputs);
  // Plugin providers carry their language list on the ProviderInfo (from the
  // manifest); shipped providers fall back to provider-languages.json.
  const languages = provider.languages ?? shipped.languages;
  const meta = { ...shipped, languages };
  const showAllLangs = meta.languages.length <= LANGUAGE_CHIP_THRESHOLD;
  const langTooltip = meta.languages
    .map((code) => getLanguageName(code))
    .join(", ");

  const tileStyle = {
    transform: CSS.Translate.toString(transform),
    transition,
    position: isDragging ? "relative" : undefined,
    zIndex: isDragging ? 10 : undefined,
    opacity: isDragging ? 0.85 : undefined,
    boxShadow: isDragging ? "var(--bz-shadow-float)" : undefined,
  } as CSSProperties;

  const handleKeyDown = (event: React.KeyboardEvent) => {
    if (event.target === event.currentTarget && event.key === "Enter") {
      // Space is reserved for @dnd-kit's KeyboardSensor (lift/drop). Enter opens
      // the configuration drawer.
      event.preventDefault();
      onSelect();
      return;
    }
    listeners?.onKeyDown?.(event);
  };

  const initial = displayName.trim().charAt(0).toUpperCase() || "?";
  const rankClassName = rankAccentClass(rank);

  return (
    <div
      ref={setNodeRef}
      className={styles.providerTile}
      style={tileStyle}
      {...attributes}
      {...listeners}
      role="button"
      tabIndex={0}
      aria-label={`${displayName} (priority ${priority})`}
      onClick={onSelect}
      onKeyDown={handleKeyDown}
    >
      <span
        aria-hidden="true"
        className={
          rankClassName
            ? `${styles.providerTileRank} ${rankClassName}`
            : styles.providerTileRank
        }
      >
        {rank}
      </span>
      <div className={styles.providerTileHeader}>
        <span
          aria-hidden="true"
          className={`${styles.providerTileAvatar} ${avatarClass(provider.key)}`}
        >
          {initial}
        </span>
        <span className={styles.providerTileNameRow}>
          <span className={styles.providerTileName} title={displayName}>
            {displayName}
          </span>
          {provider.source === "plugin" && (
            <Badge size="xs" variant="light">
              Plugin
            </Badge>
          )}
          {disabled && (
            <Badge size="xs" variant="light" color="gray">
              Disabled
            </Badge>
          )}
        </span>
      </div>
      {provider.description && (
        <span className={styles.providerTileDesc} title={provider.description}>
          {provider.description}
        </span>
      )}
      <div className={styles.providerTileMeta}>
        <Badge
          size="xs"
          variant="outline"
          color="gray"
          className={authChipClass(meta.auth)}
        >
          {AUTH_LABEL[meta.auth]}
        </Badge>
        {meta.testable && (
          <Badge size="xs" variant="outline" color="gray">
            Testable
          </Badge>
        )}
        {meta.languages.length > 0 &&
          showAllLangs &&
          meta.languages.map((code) => (
            <Badge key={code} size="xs" variant="outline" color="gray">
              {getLanguageName(code)}
            </Badge>
          ))}
        {meta.languages.length > LANGUAGE_CHIP_THRESHOLD && (
          <Badge size="xs" variant="outline" color="gray" title={langTooltip}>
            {meta.languages.length} languages
          </Badge>
        )}
      </div>
    </div>
  );
};

export const ProviderView: FunctionComponent<ProviderViewProps> = ({
  addLabel,
  emptyHint,
  excludedKeys,
  availableOptions,
  settingsKey,
}) => {
  const settings = useSettings();
  const staged = useStagedValues();
  const providers = useSettingValue<string[]>(settingsKey);
  const disabledProviders = useSettingValue<string[]>(
    "settings-general-disabled_providers",
  );
  const priorities = useMemo(
    () => resolveProviderPriorities(staged, settings),
    [staged, settings],
  );

  const { update } = useFormActions();

  const [drawerPayload, setDrawerPayload] = useState<{
    payload: ProviderInfo | null;
  } | null>(null);

  const select = useCallback(
    (v?: ProviderInfo) => {
      if (settings) {
        setDrawerPayload({ payload: v ?? null });
      }
    },
    [settings],
  );

  const closeDrawer = useCallback(() => setDrawerPayload(null), []);

  const sortedItems = useMemo(() => {
    const listedProviders =
      settingsKey === "settings-general-enabled_providers"
        ? [...new Set([...(providers ?? []), ...(disabledProviders ?? [])])]
        : (providers ?? []);

    // Never drop an enabled key just because its option isn't loaded yet
    // (e.g. plugin providers whose hub query hasn't returned on a fresh page
    // load after a restart). Render a minimal placeholder so the tile stays
    // visible and the saved enabled-providers list never silently shrinks.
    const decorated = listedProviders
      .filter((key) => !excludedKeys?.includes(key))
      .map((key) => {
        const item = availableOptions.find((opt) => opt.key === key);
        return item ?? ({ key } satisfies ProviderInfo);
      })
      .map((v) => ({ v, priority: priorities[v.key] ?? 100 }));

    decorated.sort((a, b) => {
      if (a.priority !== b.priority) return a.priority - b.priority;
      const an = a.v.name ?? capitalize(a.v.key);
      const bn = b.v.name ?? capitalize(b.v.key);
      return an.localeCompare(bn);
    });

    return decorated;
  }, [
    providers,
    disabledProviders,
    settingsKey,
    availableOptions,
    priorities,
    excludedKeys,
  ]);

  const itemIds = useMemo(
    () => sortedItems.map((item) => item.v.key),
    [sortedItems],
  );

  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 4 } }),
    useSensor(KeyboardSensor, {
      coordinateGetter: sortableKeyboardCoordinates,
    }),
  );

  const handleDragEnd = useCallback(
    (event: DragEndEvent) => {
      const { active, over } = event;
      if (!over || active.id === over.id) return;

      const oldIndex = itemIds.indexOf(active.id as string);
      const newIndex = itemIds.indexOf(over.id as string);
      if (oldIndex === -1 || newIndex === -1) return;

      const newOrder = arrayMove(itemIds, oldIndex, newIndex);
      const newPriorities = { ...priorities };
      newOrder.forEach((key, idx) => {
        newPriorities[key] = (idx + 1) * 10;
      });

      update({
        "settings-general-provider_priorities": JSON.stringify(newPriorities),
      });
    },
    [itemIds, priorities, update],
  );

  const providerLabel = useCallback(
    (id: string | number) => {
      const found = sortedItems.find(({ v }) => v.key === String(id));
      return found ? (found.v.name ?? capitalize(found.v.key)) : String(id);
    },
    [sortedItems],
  );

  const dndAnnouncements = useMemo(
    () => ({
      onDragStart({ active }: { active: { id: string | number } }) {
        const idx = itemIds.indexOf(String(active.id));
        return `Picked up ${providerLabel(active.id)} at position ${idx + 1} of ${itemIds.length}.`;
      },
      onDragOver({
        active,
        over,
      }: {
        active: { id: string | number };
        over: { id: string | number } | null;
      }) {
        if (!over) return "";
        const idx = itemIds.indexOf(String(over.id));
        return `${providerLabel(active.id)} is over position ${idx + 1} of ${itemIds.length}.`;
      },
      onDragEnd({
        active,
        over,
      }: {
        active: { id: string | number };
        over: { id: string | number } | null;
      }) {
        if (!over) {
          return `${providerLabel(active.id)} was dropped.`;
        }
        const idx = itemIds.indexOf(String(over.id));
        return `Dropped ${providerLabel(active.id)} at position ${idx + 1} of ${itemIds.length}.`;
      },
      onDragCancel({ active }: { active: { id: string | number } }) {
        return `Cancelled moving ${providerLabel(active.id)}.`;
      },
    }),
    [itemIds, providerLabel],
  );

  return (
    <>
      <DndContext
        sensors={sensors}
        collisionDetection={closestCenter}
        modifiers={[restrictHorizontalToContainer]}
        autoScroll={{ threshold: { x: 0, y: 0.2 } }}
        accessibility={{ announcements: dndAnnouncements }}
        onDragEnd={handleDragEnd}
      >
        <SortableContext items={itemIds} strategy={rectSortingStrategy}>
          <div className={styles.providerTileGridContainer}>
            <div className={styles.providerTileGrid}>
              {sortedItems.map(({ v, priority }, idx) => (
                <SortableProviderTile
                  key={v.key}
                  provider={v}
                  disabled={
                    settingsKey === "settings-general-enabled_providers" &&
                    !providers?.includes(v.key)
                  }
                  priority={priority}
                  rank={idx + 1}
                  onSelect={() => select(v)}
                />
              ))}
              <UnstyledButton
                className={styles.providerAddTile}
                onClick={() => select()}
                aria-label={addLabel ?? "Add provider"}
              >
                <span className={styles.providerAddTileIcon} aria-hidden="true">
                  <FontAwesomeIcon icon={faPlus} />
                </span>
                <span>{addLabel ?? "Add search provider"}</span>
              </UnstyledButton>
              {providers !== undefined &&
                sortedItems.length === 0 &&
                emptyHint !== null && (
                  <p className={styles.providerEmptyHint}>
                    {emptyHint ??
                      "Add your first search provider to start downloading subtitles."}
                  </p>
                )}
            </div>
          </div>
        </SortableContext>
      </DndContext>
      <Drawer
        opened={drawerPayload !== null && settings !== null}
        onClose={closeDrawer}
        position="right"
        size="min(720px, 92vw)"
        padding="md"
        title={
          <MantineText size="lg" fw={600}>
            Provider settings
          </MantineText>
        }
        classNames={{
          content: styles.providerDrawerContent,
          body: styles.providerDrawerBody,
        }}
      >
        {drawerPayload && settings && (
          <ProviderTool
            payload={drawerPayload.payload}
            enabledProviders={providers ?? []}
            disabledProviders={disabledProviders ?? []}
            staged={staged}
            settings={settings}
            onChange={update}
            availableOptions={availableOptions}
            settingsKey={settingsKey}
            onClose={closeDrawer}
          />
        )}
      </Drawer>
    </>
  );
};

interface ProviderToolProps {
  payload: ProviderInfo | null;
  enabledProviders: readonly string[];
  disabledProviders: readonly string[];
  staged: LooseObject;
  settings: Settings;
  onChange: (v: LooseObject) => void;
  availableOptions: Readonly<ProviderInfo[]>;
  settingsKey: Readonly<SettingsKey>;
  onClose: () => void;
}

const LANGUAGE_CHIP_THRESHOLD = 3;

interface ProviderPickerProps {
  options: ProviderInfo[];
  onPick: (provider: ProviderInfo) => void;
}

const ProviderPicker: FunctionComponent<ProviderPickerProps> = ({
  options,
  onPick,
}) => {
  const [search, setSearch] = useState("");
  const [authFilter, setAuthFilter] = useState<AuthKind | "all">("all");
  const [langFilter, setLangFilter] = useState<string[]>([]);

  const decorated = useMemo(
    () =>
      options.map((v) => ({
        v,
        ...getShippedMeta(v.key, v.inputs),
      })),
    [options],
  );

  const counts = useMemo(() => {
    const acc: Record<string, number> = { all: decorated.length };
    for (const item of decorated) {
      acc[item.auth] = (acc[item.auth] ?? 0) + 1;
    }
    return acc;
  }, [decorated]);

  const availableLanguageCodes = useMemo(() => {
    const set = new Set<string>();
    for (const item of decorated) {
      for (const code of item.languages) set.add(code);
    }
    return set;
  }, [decorated]);

  const languageSelectData = useMemo(
    () =>
      ALL_LANGUAGE_OPTIONS.filter((o) =>
        availableLanguageCodes.has(o.code),
      ).map((o) => ({ value: o.code, label: o.name })),
    [availableLanguageCodes],
  );

  const filtered = useMemo(() => {
    let result = decorated;
    if (authFilter !== "all") {
      result = result.filter((item) => item.auth === authFilter);
    }
    if (langFilter.length > 0) {
      result = result.filter((item) =>
        langFilter.some((code) => item.languages.includes(code)),
      );
    }
    const q = search.trim().toLowerCase();
    if (q) {
      result = result.filter(({ v }) => {
        const name = (v.name ?? v.key).toLowerCase();
        const desc = (v.description ?? "").toLowerCase();
        return name.includes(q) || desc.includes(q);
      });
    }
    return result;
  }, [decorated, authFilter, langFilter, search]);

  return (
    <Stack gap="xs" className={styles.providerPickerStack}>
      <div className={styles.providerPickerFilters}>
        {AUTH_FILTERS.map(({ value, label }) => {
          const count = counts[value] ?? 0;
          const isActive = authFilter === value;
          const isDisabled = value !== "all" && count === 0;
          return (
            <button
              key={value}
              type="button"
              className={
                isActive
                  ? `${styles.providerPickerFilter} ${styles.providerPickerFilterActive}`
                  : styles.providerPickerFilter
              }
              disabled={isDisabled}
              onClick={() => setAuthFilter(value)}
            >
              {label}
              <span className={styles.providerPickerFilterCount}>{count}</span>
            </button>
          );
        })}
      </div>
      <MultiSelect
        data={languageSelectData}
        value={langFilter}
        onChange={setLangFilter}
        placeholder={langFilter.length === 0 ? "Filter by language" : undefined}
        searchable
        clearable
        nothingFoundMessage="No matching language"
        maxDropdownHeight={240}
        comboboxProps={{ withinPortal: true }}
        leftSection={<FontAwesomeIcon icon={faLanguage} />}
      />
      <TextInput
        data-autofocus
        placeholder="Search providers"
        value={search}
        onChange={(e) => setSearch(e.currentTarget.value)}
        leftSection={<FontAwesomeIcon icon={faMagnifyingGlass} />}
      />
      <div className={styles.providerPickerList}>
        {filtered.length === 0 ? (
          <MantineText size="xs" c="dimmed" ta="center" py="md">
            No providers match the current filter.
          </MantineText>
        ) : (
          filtered.map(({ v, auth, testable, languages }) => {
            const showAllLangs = languages.length <= LANGUAGE_CHIP_THRESHOLD;
            const langTooltip = languages
              .map((code) => getLanguageName(code))
              .join(", ");
            return (
              <UnstyledButton
                key={v.key}
                className={styles.providerPickerRow}
                onClick={() => onPick(v)}
              >
                <div className={styles.providerPickerHead}>
                  <span className={styles.providerPickerName}>
                    {v.name ?? capitalize(v.key)}
                  </span>
                  <Badge size="xs" variant="light">
                    {v.source === "plugin" ? "Plugin" : "Shipped"}
                  </Badge>
                </div>
                {v.description && (
                  <div className={styles.providerPickerDesc}>
                    {v.description}
                  </div>
                )}
                <div className={styles.providerPickerChips}>
                  <Badge size="xs" variant="outline" color="gray">
                    {AUTH_LABEL[auth]}
                  </Badge>
                  {testable && (
                    <Badge size="xs" variant="outline" color="gray">
                      Testable
                    </Badge>
                  )}
                  {languages.length > 0 &&
                    showAllLangs &&
                    languages.map((code) => (
                      <Badge
                        key={code}
                        size="xs"
                        variant="outline"
                        color="gray"
                      >
                        {getLanguageName(code)}
                      </Badge>
                    ))}
                  {languages.length > LANGUAGE_CHIP_THRESHOLD && (
                    <Badge
                      size="xs"
                      variant="outline"
                      color="gray"
                      title={langTooltip}
                    >
                      {languages.length} languages
                    </Badge>
                  )}
                </div>
                {v.message && (
                  <div className={styles.providerPickerNote}>
                    <FontAwesomeIcon
                      icon={faCircleInfo}
                      className={styles.providerPickerNoteIcon}
                    />
                    <span>{v.message}</span>
                  </div>
                )}
              </UnstyledButton>
            );
          })
        )}
      </div>
    </Stack>
  );
};

const validation = ProviderList.map((provider) => {
  return provider.inputs
    ?.map((input) => {
      if (input.validation === undefined) {
        return null;
      }

      return {
        [`settings-${provider.key}-${input.key}`]: input.validation?.rule,
      };
    })
    .filter((input) => input && Object.keys(input).length > 0)
    .reduce((acc, curr) => {
      return { ...acc, ...curr };
    }, {});
})
  .filter((provider) => provider && Object.keys(provider).length > 0)
  .reduce((acc, item) => {
    return { ...acc, ...item };
  }, {});

// What the settings API says about one plugin secret without ever saying the
// value: whether one is stored, and for a long one how it ends.
interface SecretFieldDescriptor {
  configured?: boolean;
  last_four?: string;
  decrypt_failed?: boolean;
}

// The write-only credential input of a plugin provider's card. The value
// never comes back from the API (it reads empty), so the descriptor carries
// the state instead, and every action is explicit so saving a form never
// wipes or keeps a key by accident:
// - untouched: the stored secret stays (the save's absent-means-unchanged
//   rule makes an empty, untouched box mean "keep"), with "Configured, ends
//   in 1a2b" beside it;
// - Replace: the box stays read-only until Replace is pressed, and a typed
//   value stages the replacement ("Replaces the stored key when you save");
//   Cancel discards it and returns to Configured; emptying the input by
//   typing unstages the replacement again;
// - Clear: only the Clear button stages the removal ("Will be cleared when
//   you save"), and Undo takes any staged change back out.
// A field with no descriptor of its own is a shipped provider's password:
// it renders exactly the plain password input it always had. The decision
// is made per field, never by the section's descriptor map, because a
// plugin that shares the built-in's section leaves its own descriptor map
// behind and must not change the built-in password's behavior.
const ProviderSecretInput: FunctionComponent<{
  label: string;
  section: string;
  fieldKey: string;
  description?: string;
}> = ({ label, section, fieldKey, description }) => {
  const settingKey = `settings-${section}-${fieldKey}`;
  const descriptors = useSettingValue<LooseObject>(
    `settings-${section}-__secret_fields`,
  );
  const staged = useStagedValues();
  const form = useFormValues();
  const { value, update } = useBaseInput({ settingKey });
  const [replacing, setReplacing] = useState(false);

  const stagedValue = settingKey in staged ? staged[settingKey] : undefined;
  const clearStaged =
    stagedValue !== undefined && (stagedValue === "" || stagedValue === null);
  const replaceStaged =
    typeof stagedValue === "string" && stagedValue.length > 0;
  const descriptor =
    (descriptors?.[fieldKey.toLowerCase()] as
      | SecretFieldDescriptor
      | undefined) ?? undefined;
  const configured = descriptor?.configured === true;
  const decryptFailed = descriptor?.decrypt_failed === true;
  // A stored credential is replaced through an explicit action: the box is
  // read-only until Replace is pressed. A field with nothing stored is
  // edited directly.
  const locked = configured || decryptFailed;

  const unstage = () => {
    form.setValues((values) => {
      const settings = { ...values.settings };
      delete settings[settingKey];
      const hooks = { ...values.hooks };
      delete hooks[settingKey];
      return { ...values, settings, hooks };
    });
  };

  const cancelReplace = () => {
    setReplacing(false);
    unstage();
  };

  if (descriptor === undefined) {
    // No descriptor for this field: a shipped provider's password field,
    // rendered exactly as before this input existed.
    return <Password label={label} settingKey={settingKey}></Password>;
  }

  // What the field says about the stored value, in the order it matters:
  // a staged change first (the action the reader is in the middle of), then
  // the stored state, then the decrypt failure when nothing is staged. The
  // failure notice must not hide the staged text: a replacement typed for a
  // failed credential shows that it replaces the stored key.
  const helper: string[] = [];
  if (description) {
    helper.push(description);
  }
  if (clearStaged) {
    helper.push("Will be cleared when you save.");
  } else if (replaceStaged) {
    helper.push("Replaces the stored key when you save.");
  } else if (configured) {
    helper.push(
      descriptor?.last_four
        ? `Configured, ends in ${descriptor.last_four}`
        : "Configured",
    );
  }
  if (decryptFailed && !clearStaged && !replaceStaged) {
    helper.push(
      "The saved value could not be decrypted. Re-enter it and save.",
    );
  }

  return (
    <Stack gap={4}>
      <PasswordInput
        label={label}
        description={helper.length > 0 ? helper.join(" ") : undefined}
        placeholder={
          configured && !clearStaged ? "Enter a replacement" : undefined
        }
        disabled={locked && !replacing}
        value={(value as string) ?? ""}
        onChange={(event) => {
          const next = event.currentTarget.value;
          if (next.trim() === "") {
            // An empty or spaces-only input is editing, not clearing: only
            // the Clear button stages the removal. A credential made only
            // of spaces is never what a reader meant to save, and staging
            // it would store the spaces as the key.
            unstage();
          } else {
            update(next);
          }
        }}
      ></PasswordInput>
      {locked && !replacing && !clearStaged && !replaceStaged && (
        <Button
          size="compact-xs"
          variant="subtle"
          onClick={() => setReplacing(true)}
        >
          Replace
        </Button>
      )}
      {(replacing || replaceStaged) && !clearStaged && (
        <Button size="compact-xs" variant="subtle" onClick={cancelReplace}>
          Cancel
        </Button>
      )}
      {locked && clearStaged && (
        <Button size="compact-xs" variant="subtle" onClick={unstage}>
          Undo
        </Button>
      )}
      {configured && !clearStaged && !replaceStaged && (
        <Button
          size="compact-xs"
          variant="subtle"
          onClick={() => {
            update("");
          }}
        >
          Clear
        </Button>
      )}
    </Stack>
  );
};

const ProviderTool: FunctionComponent<ProviderToolProps> = ({
  payload,
  enabledProviders,
  disabledProviders,
  staged,
  settings,
  onChange,
  availableOptions,
  settingsKey,
  onClose,
}) => {
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;

  const [info, setInfo] = useState<Nullable<ProviderInfo>>(payload);
  const seededPriorities = resolveProviderPriorities(staged, settings);
  const seededProviderLanguageExclusions = resolveProviderLanguageExclusions(
    staged,
    settings,
  );
  const seededScoreModifiers = resolveProviderScoreModifiers(staged, settings);

  const form = useForm<FormValues>({
    initialValues: {
      settings: {
        ...staged,
        // Only seed the per-provider helper keys when a concrete provider is
        // selected. When the drawer opens via "+ Add provider" info is null, so
        // seeding here would create a literal "...-undefined" key that leaks
        // into the saved settings (provider_priorities gains an "undefined"
        // entry on the backend).
        ...(info?.key
          ? {
              [`settings-general-provider_priorities-${info.key}`]:
                seededPriorities[info.key] ?? 100,
              [`settings-general-provider_languages-${info.key}`]:
                seededProviderLanguageExclusions[info.key] ?? [],
              [`settings-general-provider_score_modifiers-${info.key}`]:
                seededScoreModifiers[info.key] ?? 0,
            }
          : {}),
      },
      hooks: {},
    },
    validate: {
      settings: validation!,
    },
  });

  useEffect(() => {
    if (info?.key) {
      const priorityKey = `settings-general-provider_priorities-${info.key}`;
      const priorityValue =
        resolveProviderPriorities(staged, settings)[info.key] ?? 100;
      form.setFieldValue(`settings.${priorityKey}`, priorityValue);

      const languagesKey = `settings-general-provider_languages-${info.key}`;
      const languageValue =
        resolveProviderLanguageExclusions(staged, settings)[info.key] ?? [];
      form.setFieldValue(`settings.${languagesKey}`, languageValue);

      const modifierKey = `settings-general-provider_score_modifiers-${info.key}`;
      const modifierValue =
        resolveProviderScoreModifiers(staged, settings)[info.key] ?? 0;
      form.setFieldValue(`settings.${modifierKey}`, modifierValue);
    }
  }, [info?.key]); // eslint-disable-line react-hooks/exhaustive-deps

  const deletePayload = useCallback(() => {
    if (payload) {
      const changes: LooseObject = {
        [settingsKey]: enabledProviders.filter((id) => id !== payload.key),
      };

      const priorities = resolveProviderPriorities(staged, settings);
      const nextPriorities = { ...priorities };
      delete nextPriorities[payload.key];
      changes["settings-general-provider_priorities"] =
        JSON.stringify(nextPriorities);

      if (settingsKey === "settings-general-enabled_providers") {
        changes["settings-general-disabled_providers"] =
          disabledProviders.filter((id) => id !== payload.key);
        const providerLanguageExclusions = resolveProviderLanguageExclusions(
          staged,
          settings,
        );
        const nextProviderLanguageExclusions = {
          ...providerLanguageExclusions,
        };
        delete nextProviderLanguageExclusions[payload.key];
        changes["settings-general-provider_languages"] = JSON.stringify(
          nextProviderLanguageExclusions,
        );

        const scoreModifiers = resolveProviderScoreModifiers(staged, settings);
        changes["settings-general-provider_score_modifiers"] = JSON.stringify(
          foldScoreModifier(scoreModifiers, payload.key, 0),
        );
      }

      onChangeRef.current(changes);
      onClose();
    }
  }, [
    payload,
    enabledProviders,
    disabledProviders,
    onClose,
    settingsKey,
    staged,
    settings,
  ]);

  const togglePayload = useCallback(() => {
    if (!payload || settingsKey !== "settings-general-enabled_providers") {
      return;
    }
    const isEnabled = enabledProviders.includes(payload.key);
    const changes: LooseObject = {
      "settings-general-enabled_providers": isEnabled
        ? enabledProviders.filter((id) => id !== payload.key)
        : [...enabledProviders, payload.key],
      "settings-general-disabled_providers": isEnabled
        ? [...disabledProviders.filter((id) => id !== payload.key), payload.key]
        : disabledProviders.filter((id) => id !== payload.key),
    };
    onChangeRef.current(changes);
    onClose();
  }, [payload, settingsKey, enabledProviders, disabledProviders, onClose]);

  const submit = useCallback(
    (values: FormValues) => {
      const result = form.validate();

      if (result.hasErrors) {
        return;
      }

      if (info && enabledProviders) {
        const changes = { ...values.settings };
        const hooks = values.hooks;

        const isNewProvider =
          payload === null && !enabledProviders.includes(info.key);
        if (isNewProvider) {
          changes[settingsKey] = [...enabledProviders, info.key];
          if (settingsKey === "settings-general-enabled_providers") {
            changes["settings-general-disabled_providers"] =
              disabledProviders.filter((id) => id !== info.key);
          }
        }

        const priorities = resolveProviderPriorities(values.settings, settings);
        if (isNewProvider && priorities[info.key] === undefined) {
          const maxPriority = Object.values(priorities).reduce(
            (max, v) => (typeof v === "number" && v > max ? v : max),
            0,
          );
          priorities[info.key] = maxPriority + 10;
        } else if (priorities[info.key] === undefined) {
          priorities[info.key] = 100;
        }
        changes["settings-general-provider_priorities"] =
          JSON.stringify(priorities);

        if (settingsKey === "settings-general-enabled_providers") {
          const languageKey = `settings-general-provider_languages-${info.key}`;
          const providerLanguageExclusions = resolveProviderLanguageExclusions(
            values.settings,
            settings,
          );
          const excludedLanguages = values.settings[languageKey];

          if (
            Array.isArray(excludedLanguages) &&
            excludedLanguages.length > 0
          ) {
            providerLanguageExclusions[info.key] = excludedLanguages;
          } else {
            delete providerLanguageExclusions[info.key];
          }

          changes["settings-general-provider_languages"] = JSON.stringify(
            providerLanguageExclusions,
          );

          const modifierKey = `settings-general-provider_score_modifiers-${info.key}`;
          const scoreModifiers = resolveProviderScoreModifiers(
            values.settings,
            settings,
          );
          changes["settings-general-provider_score_modifiers"] = JSON.stringify(
            foldScoreModifier(
              scoreModifiers,
              info.key,
              values.settings[modifierKey],
            ),
          );
        }

        // The per-provider priority/language helper keys are UI-local: their
        // values have already been folded into the consolidated
        // provider_priorities / provider_languages JSON above. Strip every
        // remaining helper key (the selected provider's, any abandoned
        // provider's from a prior "Change", and the "...-undefined" placeholder
        // from "+ Add provider") so they never get POSTed and persisted. The
        // backend splits "settings-general-provider_priorities-<x>" into 4
        // segments and would otherwise write an "<x>" entry into the dict.
        for (const changeKey of Object.keys(changes)) {
          if (
            changeKey.startsWith("settings-general-provider_priorities-") ||
            changeKey.startsWith("settings-general-provider_languages-") ||
            changeKey.startsWith("settings-general-provider_score_modifiers-")
          ) {
            delete changes[changeKey];
          }
        }

        // Apply submit hooks
        runHooks(hooks, changes);

        onChangeRef.current(changes);
        onClose();
      }
    },
    [
      info,
      payload,
      enabledProviders,
      disabledProviders,
      onClose,
      settingsKey,
      form,
      settings,
    ],
  );

  const canSave = info !== null;

  const onSelect = useCallback((item: Nullable<ProviderInfo>) => {
    if (item) {
      setInfo(item);
    } else {
      setInfo({
        key: "",
        description: "Unknown Provider",
      });
    }
  }, []);

  const pickerOptions = useMemo(
    () =>
      availableOptions.filter(
        (v) =>
          enabledProviders?.find((p) => p === v.key && p !== info?.key) ===
          undefined,
      ),
    [info?.key, enabledProviders, availableOptions],
  );

  const inputs = useMemo(() => {
    if (info === null || info.inputs === undefined) {
      return null;
    }

    const itemKey = info.key;

    const elements: JSX.Element[] = [];

    info.inputs?.forEach((value) => {
      const key = value.key;
      const label = value.name ?? capitalize(value.key);
      const options = value.options ?? [];

      // Check if this field should be conditionally rendered
      if (value.condition) {
        const conditionKey = `settings-${itemKey}-${value.condition.key}`;
        const conditionValue = form.values.settings[conditionKey];

        // Skip rendering if condition is not met
        if (conditionValue !== value.condition.value) {
          return;
        }
      }

      const error = form.errors[`settings.settings-${itemKey}-${key}`] ? (
        <MantineText c="red" component="span" size="xs">
          {form.errors[`settings.settings-${itemKey}-${key}`]}
        </MantineText>
      ) : null;

      switch (value.type) {
        case "text":
          elements.push(
            <Fragment key={BuildKey(itemKey, key)}>
              <Text
                label={label}
                settingKey={`settings-${itemKey}-${key}`}
              ></Text>
              {error}
            </Fragment>,
          );
          return;
        case "password":
          elements.push(
            <Fragment key={BuildKey(itemKey, key)}>
              <ProviderSecretInput
                label={label}
                section={itemKey}
                fieldKey={key}
                description={value.description}
              ></ProviderSecretInput>
              {error}
            </Fragment>,
          );
          return;
        case "switch": {
          const globalBlocksMt =
            settings?.general?.block_provider_machine_translated !== false;
          const isMtToggle = key === "include_machine_translated";
          elements.push(
            <Fragment key={BuildKey(itemKey, key)}>
              <Check
                inline
                label={label}
                settingKey={`settings-${itemKey}-${key}`}
              ></Check>
              {isMtToggle && globalBlocksMt && (
                <MantineText size="xs" c="dimmed">
                  Automatic searches are currently overridden by the global
                  Subtitle Hub setting (Block machine-translated subtitles from
                  providers). Machine-translated results still appear in manual
                  search with an MT label.
                </MantineText>
              )}
              {error}
            </Fragment>,
          );
          return;
        }
        case "select":
          elements.push(
            <Fragment key={BuildKey(itemKey, key)}>
              <GlobalSelector
                label={label}
                settingKey={`settings-${itemKey}-${key}`}
                options={options}
              ></GlobalSelector>
              {error}
            </Fragment>,
          );
          return;
        case "testbutton":
          elements.push(
            <ProviderTestButton category={key}></ProviderTestButton>,
          );
          return;
        case "chips":
          elements.push(
            <Fragment key={BuildKey(itemKey, key)}>
              <Chips
                label={label}
                settingKey={`settings-${itemKey}-${key}`}
              ></Chips>
              {error}
            </Fragment>,
          );
          return;
        default:
          ASSERT(false, "Implement your new input here");
      }
    });

    return <Stack gap="xs">{elements}</Stack>;
  }, [info, form, form.values.settings]); // eslint-disable-line react-hooks/exhaustive-deps

  const providerLanguageKey = info?.key
    ? `settings-general-provider_languages-${info.key}`
    : null;

  const providerLanguageOptions = useMemo(() => {
    if (!info || settingsKey !== "settings-general-enabled_providers") {
      return [];
    }

    const shipped = getShippedMeta(info.key, info.inputs);
    const languages = info.languages ?? shipped.languages;
    const available = new Set(languages);
    const options =
      languages.length > 0
        ? ALL_LANGUAGE_OPTIONS.filter((option) => available.has(option.code))
        : ALL_LANGUAGE_OPTIONS;

    return options.map((option) => ({
      value: option.code,
      label: option.name,
    }));
  }, [info, settingsKey]);

  const displayName =
    info?.name ?? (info?.key ? capitalize(info.key) : undefined);

  const isPickerMode = payload === null && info === null;

  return (
    <SettingsProvider value={settings}>
      <FormContext.Provider value={form}>
        <div className={styles.providerDrawerLayout}>
          <div
            className={
              isPickerMode
                ? `${styles.providerDrawerScroll} ${styles.providerDrawerScrollPicker}`
                : styles.providerDrawerScroll
            }
          >
            <Stack gap="lg" className={styles.providerDrawerSections}>
              {payload === null ? (
                info === null ? (
                  <Stack
                    gap="xs"
                    className={styles.providerDrawerPickerSection}
                  >
                    <MantineText size="sm" fw={600}>
                      Choose a provider
                    </MantineText>
                    <MantineText size="xs" c="dimmed">
                      Pick a shipped provider or an active installed plugin.
                      Installed plugins are enabled for searches only after you
                      add them here and save settings.
                    </MantineText>
                    <ProviderPicker options={pickerOptions} onPick={onSelect} />
                  </Stack>
                ) : (
                  <Stack gap={4}>
                    <Group gap="xs" justify="space-between" align="center">
                      <Group gap="xs" align="center">
                        <MantineText size="sm" fw={600}>
                          {displayName ?? info.key}
                        </MantineText>
                        {info.source === "plugin" && (
                          <Badge size="xs" variant="light">
                            Plugin
                          </Badge>
                        )}
                      </Group>
                      <Button
                        variant="subtle"
                        size="xs"
                        leftSection={<FontAwesomeIcon icon={faArrowLeft} />}
                        onClick={() => setInfo(null)}
                      >
                        Change
                      </Button>
                    </Group>
                    {info.description && (
                      <MantineText size="xs" c="dimmed">
                        {info.description}
                      </MantineText>
                    )}
                  </Stack>
                )
              ) : (
                displayName && (
                  <Stack gap={4}>
                    <Group gap="xs" align="center">
                      <MantineText size="sm" fw={600}>
                        {displayName}
                      </MantineText>
                      {info?.source === "plugin" && (
                        <Badge size="xs" variant="light">
                          Plugin
                        </Badge>
                      )}
                    </Group>
                    {info?.description && (
                      <MantineText size="xs" c="dimmed">
                        {info.description}
                      </MantineText>
                    )}
                  </Stack>
                )
              )}

              {info?.inputs && info.inputs.length > 0 && (
                <Stack gap="xs">
                  <MantineText size="sm" fw={600}>
                    Credentials &amp; settings
                  </MantineText>
                  {inputs}
                </Stack>
              )}

              {info && settingsKey === "settings-general-enabled_providers" && (
                <CredentialPoolSection
                  providerId={info.key}
                  inputs={info.inputs}
                />
              )}

              {info &&
                providerLanguageKey &&
                settingsKey === "settings-general-enabled_providers" && (
                  <Stack gap="xs">
                    <MultiSelect
                      label="Excluded languages"
                      data={providerLanguageOptions}
                      value={
                        (form.values.settings[
                          providerLanguageKey
                        ] as string[]) ?? []
                      }
                      onChange={(value) =>
                        form.setFieldValue(
                          `settings.${providerLanguageKey}`,
                          value,
                        )
                      }
                      placeholder="No languages excluded"
                      searchable
                      clearable
                      hidePickedOptions
                      nothingFoundMessage="No matching language"
                      maxDropdownHeight={240}
                      comboboxProps={{ withinPortal: true }}
                      leftSection={<FontAwesomeIcon icon={faLanguage} />}
                    />
                    <NumberInput
                      label="Score modifier"
                      description="Percentage added to this provider's scores before the minimum-score check. Use a negative value to demote a provider, or a positive one to let a provider that structurally cannot score well through a high threshold."
                      value={
                        (form.values.settings[
                          `settings-general-provider_score_modifiers-${info.key}`
                        ] as number) ?? 0
                      }
                      onChange={(value) =>
                        form.setFieldValue(
                          `settings.settings-general-provider_score_modifiers-${info.key}`,
                          value,
                        )
                      }
                      min={-100}
                      max={100}
                      step={5}
                      clampBehavior="strict"
                      allowDecimal={false}
                      suffix="%"
                    />
                  </Stack>
                )}

              {info?.message && (
                <Stack gap="xs">
                  <MantineText size="sm" fw={600}>
                    Notes
                  </MantineText>
                  <MantineText size="xs" c="dimmed">
                    {info.message}
                  </MantineText>
                </Stack>
              )}
              {payload &&
                settingsKey === "settings-general-enabled_providers" && (
                  <Stack gap={6}>
                    <Anchor
                      component={Link}
                      to={`/subtitles?provider=${encodeURIComponent(payload.key)}`}
                      size="xs"
                      onClick={onClose}
                    >
                      Manage existing {displayName || payload.key} subtitles
                    </Anchor>
                    <MantineText size="xs" c="dimmed">
                      Disable keeps this provider's settings and tuning. Remove
                      deletes it from this list and deletes its tuning.
                    </MantineText>
                  </Stack>
                )}
            </Stack>
          </div>

          <Group
            className={styles.providerDrawerActions}
            justify="space-between"
          >
            {payload ? (
              <Group gap="xs">
                {settingsKey === "settings-general-enabled_providers" && (
                  <Button variant="light" onClick={togglePayload}>
                    {enabledProviders.includes(payload.key)
                      ? "Disable"
                      : "Enable"}
                  </Button>
                )}
                <Button color="red" variant="subtle" onClick={deletePayload}>
                  Remove
                </Button>
              </Group>
            ) : (
              <span />
            )}
            <Group gap="xs">
              <Button variant="default" onClick={onClose}>
                Cancel
              </Button>
              <Button
                disabled={!canSave}
                onClick={() => {
                  submit(form.values);
                }}
              >
                Save
              </Button>
            </Group>
          </Group>
        </div>
      </FormContext.Provider>
    </SettingsProvider>
  );
};
