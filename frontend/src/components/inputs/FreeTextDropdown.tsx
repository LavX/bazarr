import {
  CSSProperties,
  FocusEventHandler,
  FunctionComponent,
  useEffect,
  useMemo,
  useState,
} from "react";
import {
  CheckIcon,
  Combobox,
  Group,
  Loader,
  ScrollArea,
  TextInput,
  useCombobox,
} from "@mantine/core";
import { useId } from "@mantine/hooks";

interface FreeTextDropdownOption {
  value: string;
  label?: string;
}

interface FreeTextDropdownProps {
  id?: string;
  style?: CSSProperties;
  label?: string;
  description?: string;
  placeholder?: string;
  required?: boolean;
  disabled?: boolean;
  loading?: boolean;
  options: readonly FreeTextDropdownOption[];
  value: string;
  onChange: (value: string) => void;
  onBlur?: FocusEventHandler<HTMLInputElement>;
  emptyMessage?: string;
  customValueMessage?: string;
  limit?: number;
}

/**
 * Editable combobox dropdown that looks and behaves like Mantine Select
 * (with dropdown chevron and full option list on open) while allowing
 * arbitrary free-text values.
 */
export const FreeTextDropdown: FunctionComponent<FreeTextDropdownProps> = ({
  id,
  style,
  label,
  description,
  placeholder,
  required,
  disabled = false,
  loading = false,
  options,
  value,
  onChange,
  onBlur,
  emptyMessage = "No options available",
  customValueMessage = "No matching suggestions. Your custom value will be used.",
  limit,
}) => {
  const inputId = useId(id);
  const [filtering, setFiltering] = useState(false);

  const combobox = useCombobox({
    onDropdownOpen: () => {
      combobox.updateSelectedOptionIndex("active", { scrollIntoView: true });
    },
    onDropdownClose: () => {
      setFiltering(false);
      combobox.resetSelectedOption();
    },
  });

  const { dropdownOpened, closeDropdown } = combobox;
  useEffect(() => {
    if (disabled && dropdownOpened) {
      closeDropdown();
    }
  }, [closeDropdown, disabled, dropdownOpened]);

  const uniqueOptions = useMemo(() => {
    const seen = new Set<string>();
    const result: FreeTextDropdownOption[] = [];
    for (const option of options) {
      if (seen.has(option.value)) {
        continue;
      }
      seen.add(option.value);
      result.push(option);
    }
    return result;
  }, [options]);

  const visibleOptions = useMemo(() => {
    const query = filtering ? value.trim().toLowerCase() : "";
    const matched = query
      ? uniqueOptions.filter((option) => {
          const val = option.value.toLowerCase();
          const text = (option.label ?? "").toLowerCase();
          return val.includes(query) || text.includes(query);
        })
      : uniqueOptions;
    return typeof limit === "number" && limit > 0
      ? matched.slice(0, limit)
      : matched;
  }, [filtering, limit, uniqueOptions, value]);

  return (
    <Combobox
      store={combobox}
      readOnly={disabled}
      onOptionSubmit={(selectedValue) => {
        setFiltering(false);
        if (selectedValue !== value) {
          onChange(selectedValue);
        }
        combobox.closeDropdown();
      }}
    >
      <Combobox.Target withExpandedAttribute>
        <TextInput
          id={inputId}
          style={style}
          label={label}
          description={description}
          placeholder={placeholder}
          required={required}
          disabled={disabled}
          value={value}
          rightSection={
            loading ? (
              <Loader size={14} aria-label="Loading options" />
            ) : (
              <Combobox.Chevron
                aria-hidden="true"
                data-testid="free-text-dropdown-chevron"
              />
            )
          }
          rightSectionPointerEvents="none"
          onChange={(event) => {
            setFiltering(true);
            onChange(event.currentTarget.value);
            combobox.openDropdown();
            combobox.resetSelectedOption();
          }}
          onFocus={() => {
            if (!disabled) {
              combobox.openDropdown();
            }
          }}
          onClick={() => {
            if (!disabled) {
              combobox.openDropdown();
            }
          }}
          onBlur={(event) => {
            combobox.closeDropdown();
            setFiltering(false);
            onBlur?.(event);
          }}
        />
      </Combobox.Target>

      <Combobox.Dropdown hidden={disabled}>
        <Combobox.Options labelledBy={label ? `${inputId}-label` : undefined}>
          <ScrollArea.Autosize mah={260} type="scroll">
            {visibleOptions.length > 0 ? (
              visibleOptions.map((option) => {
                const active = option.value === value;
                return (
                  <Combobox.Option
                    key={option.value}
                    value={option.value}
                    active={active}
                    aria-selected={active}
                  >
                    <Group gap="xs" wrap="nowrap">
                      {active && <CheckIcon size={12} />}
                      <span>{option.label || option.value}</span>
                    </Group>
                  </Combobox.Option>
                );
              })
            ) : (
              <Combobox.Empty>
                {uniqueOptions.length === 0 ? emptyMessage : customValueMessage}
              </Combobox.Empty>
            )}
          </ScrollArea.Autosize>
        </Combobox.Options>
      </Combobox.Dropdown>
    </Combobox>
  );
};
