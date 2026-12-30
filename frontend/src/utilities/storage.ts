import { useUiSettings } from "@/apis/hooks";

export const uiPageSizeKey = "settings-general-page_size";

export function usePageSize() {
  const settings = useUiSettings();

  return settings.data?.general?.page_size ?? 50;
}
