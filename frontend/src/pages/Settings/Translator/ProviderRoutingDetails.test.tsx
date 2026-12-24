import { MantineProvider } from "@mantine/core";
import { useForm } from "@mantine/form";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  FormContext,
  type FormValues,
  useFormActions,
} from "@/pages/Settings/utilities/FormValues";
import { SettingsProvider } from "@/pages/Settings/utilities/SettingsProvider";
import { customRender, screen, waitFor } from "@/tests";
import { parseProviderEndpoints, priceLabel } from "./providerEndpoints";
import ProviderRoutingDetails from "./ProviderRoutingDetails";

const ORDER = "settings-translator-openrouter_provider_order";
const ROUTING = "settings-translator-openrouter_provider_routing";
function SwitchMode() {
  const { setValue } = useFormActions();
  return (
    <>
      <button onClick={() => setValue("smartfast", ROUTING)}>
        Use SmartFast
      </button>
      <button onClick={() => setValue("custom", ROUTING)}>Use Custom</button>
    </>
  );
}
function Harness({
  order = [],
  model = "test/routing-free:free:smartfast",
  onValues,
}: {
  order?: string[];
  model?: string;
  onValues: (values: LooseObject) => void;
}) {
  const form = useForm<FormValues>({
    initialValues: { settings: {}, hooks: {} },
  });
  onValues(form.values.settings);
  return (
    <SettingsProvider
      value={
        {
          translator: {
            openrouter_model: model,
            openrouter_provider_routing: "custom",
            openrouter_provider_order: order,
          },
        } as unknown as Settings
      }
    >
      <FormContext.Provider value={form}>
        <MantineProvider env="test">
          <ProviderRoutingDetails />
        </MantineProvider>
        <SwitchMode />
      </FormContext.Provider>
    </SettingsProvider>
  );
}

afterEach(() => vi.unstubAllGlobals());

describe("custom provider settings", () => {
  it("selects a single free endpoint, reorders providers and retains choices when switching modes", async () => {
    const fetcher = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        data: {
          endpoints: [
            {
              tag: "novita",
              provider_name: "Novita",
              status: 0,
              pricing: { prompt: "0", completion: "0" },
            },
          ],
        },
      }),
    });
    vi.stubGlobal("fetch", fetcher);
    let staged: LooseObject = {};
    customRender(
      <Harness
        onValues={(values) => {
          staged = values;
        }}
      />,
    );
    const user = userEvent.setup();
    expect(
      screen.getByText("Choose at least one provider before translating."),
    ).toBeInTheDocument();
    await user.click(
      screen.getByRole("combobox", { name: "Add a provider for this model" }),
    );
    await user.click(
      await screen.findByRole("option", {
        name: /Novita.*Input Free, output Free/,
      }),
    );
    await waitFor(() => expect(staged[ORDER]).toEqual(["novita"]));
    expect(fetcher).toHaveBeenCalledWith(
      "https://openrouter.ai/api/v1/models/test/routing-free%3Afree/endpoints",
      expect.objectContaining({
        credentials: "omit",
        referrerPolicy: "no-referrer",
      }),
    );
    const input = screen.getByRole("combobox", {
      name: "Selected providers (custom slugs)",
    });
    await user.type(input, "deepinfra/turbo{Enter}");
    await user.click(
      screen.getByRole("button", { name: "Move deepinfra/turbo up" }),
    );
    expect(staged[ORDER]).toEqual(["deepinfra/turbo", "novita"]);
    await user.click(screen.getByRole("button", { name: "Use SmartFast" }));
    expect(screen.getByText("SmartFast routing")).toBeInTheDocument();
    expect(
      screen.queryByRole("textbox", {
        name: "Selected providers (custom slugs)",
      }),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Use Custom" }));
    expect(staged[ORDER]).toEqual(["deepinfra/turbo", "novita"]);
  });

  it("preserves saved providers and allows manual entry when metadata fails", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("offline")));
    let staged: LooseObject = {};
    customRender(
      <Harness
        order={["existing"]}
        onValues={(values) => {
          staged = values;
        }}
      />,
    );
    expect(
      await screen.findByText(/Provider metadata is unavailable/),
    ).toBeInTheDocument();
    const user = userEvent.setup();
    await user.type(
      screen.getByRole("combobox", {
        name: "Selected providers (custom slugs)",
      }),
      "new-provider{Enter}",
    );
    expect(staged[ORDER]).toEqual(["existing", "new-provider"]);
    await user.type(
      screen.getByRole("combobox", {
        name: "Selected providers (custom slugs)",
      }),
      "bad//slug{Enter}",
    );
    expect(staged[ORDER]).toEqual(["existing", "new-provider"]);
    // The message names the entry that was rejected: TagsInput has already cleared
    // its own box by the time we see the change, so this is the only way back to it.
    expect(
      screen.getByText(/"bad\/\/slug" is not a valid provider slug/),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Use SmartFast" }));
    expect(staged[ROUTING]).toBe("smartfast");
    expect(staged[ORDER]).toEqual(["existing", "new-provider"]);
  });
});

describe("provider metadata", () => {
  it("retains free prices and rejects missing, invalid and unbounded values", () => {
    const result = parseProviderEndpoints({
      data: {
        endpoints: [
          {
            tag: "free-provider",
            status: 0,
            pricing: { prompt: "0", completion: "0" },
          },
          {
            tag: "missing",
            status: 1,
            pricing: { prompt: "", completion: "Infinity" },
          },
          { tag: "invalid slug", status: 0 },
        ],
      },
    });
    expect(result).toHaveLength(2);
    expect(result[0].inputPrice).toBe(0);
    expect(result[1]).toMatchObject({
      available: false,
      inputPrice: null,
      outputPrice: null,
    });
    expect(priceLabel(null)).toBe("Unknown");
    expect(priceLabel(0)).toBe("Free");
    expect(priceLabel(0.00000025)).toBe("$0.25/M");
    expect(() => parseProviderEndpoints({})).toThrow();
  });
});

describe("provider metadata", () => {
  const endpoint = (extra: LooseObject) => ({
    ok: true,
    json: async () => ({
      data: {
        endpoints: [
          {
            tag: "novita",
            provider_name: "Novita",
            status: 0,
            pricing: { prompt: "0.0000005", completion: "0.000001" },
            ...extra,
          },
        ],
      },
    }),
  });

  it("shows the throughput OpenRouter actually reports, a plain number of tokens per second", async () => {
    // The response carries throughput_last_30m as a scalar next to latency_last_30m.
    // Reading it as an object with a p50 key made the value null for every endpoint,
    // so the speed signal the picker exists to give never appeared.
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(endpoint({ throughput_last_30m: 62.4 })),
    );
    customRender(<Harness onValues={() => {}} />);
    const user = userEvent.setup();

    await user.click(
      screen.getByRole("combobox", { name: "Add a provider for this model" }),
    );

    expect(
      await screen.findByRole("option", { name: /62 tokens\/s/ }),
    ).toBeInTheDocument();
  });

  it("still reads a throughput object, should the response ever carry one", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(endpoint({ throughput_last_30m: { p50: 41 } })),
    );
    customRender(<Harness onValues={() => {}} />);
    const user = userEvent.setup();

    await user.click(
      screen.getByRole("combobox", { name: "Add a provider for this model" }),
    );

    expect(
      await screen.findByRole("option", { name: /41 tokens\/s/ }),
    ).toBeInTheDocument();
  });

  it("never looks up a model id carrying a dot segment", async () => {
    // encodeURIComponent leaves dots alone, so "../../../../v1/auth/keys" would have
    // resolved to a different path on openrouter.ai entirely.
    const fetcher = vi.fn().mockResolvedValue(endpoint({}));
    vi.stubGlobal("fetch", fetcher);

    customRender(
      <Harness model="../../../../v1/auth/keys" onValues={() => {}} />,
    );

    await waitFor(() =>
      expect(
        screen.getByRole("combobox", { name: "Add a provider for this model" }),
      ).toBeDisabled(),
    );
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("clears the search box after a provider is added", async () => {
    // A null value makes the Select controlled, and a controlled Select does not clear
    // its own search text. The leftover term then filtered the next search to nothing.
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(endpoint({})));
    customRender(<Harness onValues={() => {}} />);
    const user = userEvent.setup();
    const search = screen.getByRole("combobox", {
      name: "Add a provider for this model",
    });

    await user.click(search);
    await user.type(search, "nov");
    await user.click(await screen.findByRole("option", { name: /Novita/ }));

    await waitFor(() => expect(search).toHaveValue(""));
  });

  it("says a chosen provider cannot serve the model, rather than that it could not be checked", async () => {
    // The catalog lists the endpoints that serve this model, so a slug missing from a
    // catalog that loaded is proven wrong, not merely unchecked. The request excludes
    // every provider outside the list, so this is the only warning the user gets.
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(endpoint({})));

    customRender(<Harness order={["deepinfra"]} onValues={() => {}} />);

    expect(
      await screen.findByText(/deepinfra \| Does not serve this model/),
    ).toBeInTheDocument();
  });

  it("keeps saying availability is unverified when the lookup failed", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false }));

    customRender(<Harness order={["deepinfra"]} onValues={() => {}} />);

    expect(
      await screen.findByText(/deepinfra \| Price and availability unverified/),
    ).toBeInTheDocument();
  });
});

describe("provider slug granularity", () => {
  const qualified = {
    ok: true,
    json: async () => ({
      data: {
        endpoints: [
          {
            tag: "deepinfra/fp8",
            provider_name: "DeepInfra",
            status: 0,
            pricing: { prompt: "0.0000005", completion: "0.000001" },
          },
        ],
      },
    }),
  };

  it("accepts a bare provider slug for a qualified endpoint tag", async () => {
    // The field description and the guide both tell the user to type "deepinfra".
    // Claiming it does not serve the model pushes them to delete a provider that works.
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(qualified));

    customRender(<Harness order={["deepinfra"]} onValues={() => {}} />);

    expect(
      await screen.findByText(/deepinfra \| Input .*output/),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Does not serve this model/),
    ).not.toBeInTheDocument();
  });

  it("still reports a slug the catalog genuinely does not serve", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(qualified));

    customRender(<Harness order={["novita"]} onValues={() => {}} />);

    expect(
      await screen.findByText(/novita \| Does not serve this model/),
    ).toBeInTheDocument();
  });

  it("clears a stale filter term when the model changes", async () => {
    // A term typed for one model kept filtering the next model's endpoints, which
    // showed "No available endpoints" for a model that has plenty.
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(qualified));
    const { rerender } = customRender(
      <Harness model="author/one" onValues={() => {}} />,
    );
    const user = userEvent.setup();
    const search = screen.getByRole("combobox", {
      name: "Add a provider for this model",
    });
    await user.type(search, "zzz");
    expect(search).toHaveValue("zzz");

    rerender(<Harness model="author/two" onValues={() => {}} />);

    await waitFor(() =>
      expect(
        screen.getByRole("combobox", { name: "Add a provider for this model" }),
      ).toHaveValue(""),
    );
  });
});
