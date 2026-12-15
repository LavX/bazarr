import { FunctionComponent, useCallback, useEffect, useState } from "react";
import { Button } from "@mantine/core";
import api from "@/apis/raw";
import { useSettingValue } from "@/pages/Settings/utilities/hooks";

export const ProviderTestButton: FunctionComponent<{
  category: string;
}> = ({ category }) => {
  const testConnection = "Test Connection";
  const [title, setTitle] = useState(testConnection);
  const [color, setVar] = useState("primary");

  const testUrl = useSettingValue<string>(`settings-${category}-endpoint`);

  const click = useCallback(() => {
    if (testUrl !== null) {
      // Preserve the configured scheme and any reverse-proxy base path. The
      // backend tester supports https and base paths like /whisper, so forcing
      // http and dropping the path produced false-negative "test failed"
      // results for https endpoints or hosts behind a sub-path proxy.
      const parsed = new URL(testUrl);
      const protocol = parsed.protocol.replace(/:$/, "") || "http";
      const hostWithPath = `${parsed.host}${parsed.pathname}`;

      api.utils
        .providerUrlTest(category, protocol, hostWithPath)
        .then((result) => {
          if (result.status) {
            setTitle(`${result.version}`);
            setVar("success");
          } else {
            setVar("danger");
            if (result.code === 404) {
              setTitle(
                "Connected but no version found (possibly whisper-asr?)",
              );
            } else {
              setTitle(result.error);
            }
          }
        })
        .catch((error: unknown) => {
          setTitle(error instanceof Error ? error.message : "Test failed");
          setVar("danger");
        });
    }
  }, [testUrl, category]);

  useEffect(() => {
    setTitle(testConnection);
  }, [testUrl]);

  return (
    <Button onClick={click} variant={color} title={title}>
      {title}
    </Button>
  );
};

export * from "./Card";
export * from "./Layout";
export { default as Layout } from "./Layout";
export { default as LayoutModal } from "./LayoutModal";
export * from "./Message";
export * from "./Section";
export * from "./collapse";
export { default as CollapseBox } from "./collapse";
export * from "./forms";
export * from "./pathMapper";
