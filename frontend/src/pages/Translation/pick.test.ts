import { describe, expect, it } from "vitest";
import type { TranslationState } from "@/types/translation";
import { connection, engine, lingarr, second } from "./fixtures";
import {
  ENGINES_GROUP,
  harnessOfConnection,
  MANAGED_HARNESS_URL,
  pickableChoices,
  stripTrailingSlashes,
} from "./model";

const state = (
  ...instances: TranslationState["instances"]
): TranslationState => ({
  enabled: true,
  engine: null,
  fallback_engine: null,
  instances,
});

describe("pickableChoices", () => {
  it("lists a back end that is on, usable and has its key, under its engine", () => {
    expect(
      pickableChoices(state(engine({ connections: [connection(1)] }))),
    ).toEqual([
      {
        key: "connection:1",
        connectionId: 1,
        label: "OpenAI compatible, model-1",
        engine: "AI Subtitle Translator",
      },
    ]);
  });

  it.each([
    ["is off", { enabled: false }],
    ["is not usable", { usable: false }],
    ["waits for its key", { awaiting_secrets: true }],
  ])("leaves out a back end that %s", (_name, patch) => {
    expect(
      pickableChoices(state(engine({ connections: [connection(1, patch)] }))),
    ).toEqual([]);
  });

  it("leaves out every back end of an engine that is off, waits for its keys or has no running plugin", () => {
    const connections = [connection(1)];
    expect(
      pickableChoices(state(engine({ enabled: false, connections }))),
    ).toEqual([]);
    expect(
      pickableChoices(state(engine({ awaiting_secrets: true, connections }))),
    ).toEqual([]);
    expect(
      pickableChoices(
        state(
          engine({
            plugin: { name: "AI", version: "2.2.0", active: false },
            connections,
          }),
        ),
      ),
    ).toEqual([]);
  });

  it("lists back ends under their engine, the official engine first", () => {
    const other = engine({
      id: 3,
      plugin_id: "other",
      name: "Other Engine",
      official: false,
      connections: [connection(7, { instance_id: 3 })],
    });
    const picks = pickableChoices(
      state(other, engine({ connections: [connection(1)] })),
    );
    expect(picks.map((item) => [item.engine, item.connectionId])).toEqual([
      ["AI Subtitle Translator", 1],
      ["Other Engine", 7],
    ]);
  });

  it("offers an engine with no back ends as a whole, after the back ends", () => {
    expect(
      pickableChoices(state(second, engine({ connections: [connection(1)] }))),
    ).toEqual([
      expect.objectContaining({ key: "connection:1", connectionId: 1 }),
      {
        key: "engine:2",
        engineId: 2,
        label: "Google Translate",
        engine: ENGINES_GROUP,
      },
    ]);
  });

  it("does not offer an engine as a whole while it cannot take a job or when it has back ends", () => {
    // Off, or its plugin does not run.
    expect(
      pickableChoices(state(engine({ ...second, enabled: false }))),
    ).toEqual([]);
    expect(
      pickableChoices(
        state({
          ...second,
          plugin: { name: "Google Translate", version: "1.0.0", active: false },
        }),
      ),
    ).toEqual([]);
    // Not set up.
    expect(pickableChoices(state({ ...second, configured: false }))).toEqual(
      [],
    );
    // An engine that has back ends is picked through them.
    expect(
      pickableChoices(
        state(engine({ connections: [connection(1, { enabled: false })] })),
      ),
    ).toEqual([]);
    // A configured Lingarr plugin engine with no back ends is pickable like any other plugin engine.
    expect(pickableChoices(state(lingarr()))).toEqual([
      {
        key: "engine:5",
        engineId: 5,
        label: "Lingarr",
        engine: ENGINES_GROUP,
      },
    ]);
  });
});

describe("stripTrailingSlashes", () => {
  it("strips trailing slashes in linear time without regex backtracking", () => {
    const pathological = "/".repeat(50000) + "x";
    const start = performance.now();
    expect(stripTrailingSlashes(pathological)).toBe(pathological);
    expect(performance.now() - start).toBeLessThan(50);

    expect(stripTrailingSlashes(`${MANAGED_HARNESS_URL}///`)).toBe(
      MANAGED_HARNESS_URL,
    );
    expect(stripTrailingSlashes("///")).toBe("");
    expect(stripTrailingSlashes("")).toBe("");
  });

  it("detects managed harness connections regardless of trailing slashes", () => {
    expect(
      harnessOfConnection(
        connection(1, {
          backend_type: "openai_compatible",
          model: "claude/sonnet",
          values: { base_url: `${MANAGED_HARNESS_URL}///` },
        }),
      ),
    ).toBe("claude");
  });
});
