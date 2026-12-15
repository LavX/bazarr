/* eslint-disable camelcase -- transport names. */
import { describe, expect, it } from "vitest";
import "@/tests";
import { permissionMark, sandboxNote } from "./model";

describe("PluginHub sandbox model helpers", () => {
  const enforcedSandbox = {
    workers_sandboxed: true,
    filesystem: "enforced",
    network: "enforced",
  };
  const unsandboxed = {
    workers_sandboxed: false,
    filesystem: "none",
    network: "none",
    label: "Not sandboxed on this host",
  };

  it("marks enforced permissions for Python workers and declared for OCI and archive runtimes", () => {
    expect(permissionMark("network", enforcedSandbox, "python")).toBe(
      "enforced",
    );
    expect(permissionMark("media_read", enforcedSandbox, null)).toBe(
      "enforced",
    );
    expect(permissionMark("network", enforcedSandbox, "oci")).toBe("declared");
    expect(permissionMark("data_dir", enforcedSandbox, "archive")).toBe(
      "declared",
    );
  });

  it("shows the worker sandbox note only for unsandboxed Python plugins, never OCI or archive", () => {
    expect(sandboxNote(["network"], unsandboxed, "python")).toBe(
      "Not sandboxed on this host",
    );
    expect(sandboxNote(["network"], unsandboxed, null)).toBe(
      "Not sandboxed on this host",
    );
    expect(sandboxNote(["network"], unsandboxed, "oci")).toBeNull();
    expect(sandboxNote(["network"], unsandboxed, "archive")).toBeNull();
    expect(sandboxNote(["network"], enforcedSandbox, "python")).toBeNull();
  });
});
