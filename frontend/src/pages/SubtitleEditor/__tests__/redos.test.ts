import { describe, expect, it } from "vitest";
import client from "@/apis/raw/client";
import requestUtils from "@/apis/raw/utils";
import { normalizeBaseUrl } from "@/pages/Settings/Connections/meta";
import { ProviderList } from "@/pages/Settings/Providers/list";
import {
  computeCueWarnings,
  DEFAULT_QC_PRESET,
} from "@/pages/SubtitleEditor/document";
import {
  assParser,
  assTextToDisplay,
} from "@/pages/SubtitleEditor/parsers/ass";
import { txtParser } from "@/pages/SubtitleEditor/parsers/txt";
import { countHI, fixRemoveHI } from "@/pages/SubtitleEditor/QCPanel";
import { stripTags } from "@/pages/SubtitleEditor/stripTags";
import type { Cue } from "@/pages/SubtitleEditor/types";
import { splitLinks } from "@/pages/System/Announcements/announcementText";
import { basename } from "@/utilities/files";
import { buildComparableSubtitleVariantKey } from "@/utilities/subtitles";

function assertFast<T>(fn: () => T, label: string): T {
  const start = performance.now();
  const result = fn();
  const elapsed = performance.now() - start;
  expect(elapsed, `${label} took ${elapsed.toFixed(2)}ms`).toBeLessThan(50);
  return result;
}

describe("Linear-time regex/string rewrites on 50k+ pathological inputs", () => {
  it("handles basename trailing slashes in linear time", () => {
    const evil = "a" + "/".repeat(50000);
    expect(assertFast(() => basename(evil), "basename")).toBe("a");
    expect(basename("/path/to/file.srt///")).toBe("file.srt");
  });

  it("handles splitLinks trailing punctuation in linear time", () => {
    const evil = "https://example.invalid/" + ".".repeat(50000) + "a";
    const segments = assertFast(() => splitLinks(evil), "splitLinks");
    expect(segments[0]?.link).toBe(evil);
    expect(splitLinks("See https://example.invalid/test.")).toEqual([
      { text: "See " },
      {
        link: "https://example.invalid/test",
        text: "https://example.invalid/test",
      },
      { text: "." },
    ]);

    const evilParens20k = ")".repeat(20000);
    const evilUrl20k = "https://example.invalid/" + evilParens20k;
    expect(
      assertFast(() => splitLinks(evilUrl20k), "splitLinks 20k )"),
    ).toEqual([
      {
        link: "https://example.invalid/",
        text: "https://example.invalid/",
      },
      { text: evilParens20k },
    ]);

    const evilParens100k = ")".repeat(100000);
    const evilUrl100k = "https://example.invalid/" + evilParens100k;
    expect(
      assertFast(() => splitLinks(evilUrl100k), "splitLinks 100k )"),
    ).toEqual([
      {
        link: "https://example.invalid/",
        text: "https://example.invalid/",
      },
      { text: evilParens100k },
    ]);
  });

  it("handles normalizeBaseUrl slashes in linear time", () => {
    const evil = "/".repeat(25000) + "bazarr" + "/".repeat(25000);
    expect(assertFast(() => normalizeBaseUrl(evil), "normalizeBaseUrl")).toBe(
      "/bazarr",
    );
    expect(normalizeBaseUrl("///")).toBe("");
  });

  it("handles requestUtils trailing slashes in linear time", async () => {
    const evil = "host:8989" + "/".repeat(50000);
    const originalGet = client.axios.get;
    const seen: string[] = [];
    client.axios.get = (async (
      _url: string,
      config?: { params?: { url?: string } },
    ) => {
      seen.push(config?.params?.url ?? "");
      return { data: { status: true, version: "1.0" } };
    }) as typeof client.axios.get;
    try {
      await assertFast(
        () => requestUtils.urlTest("sonarr", "http", evil, "key"),
        "urlTest",
      );
      await assertFast(
        () => requestUtils.providerUrlTest("whisperai", "http", evil),
        "providerUrlTest",
      );
      expect(seen).toEqual(["http://host:8989", "http://host:8989"]);
    } finally {
      client.axios.get = originalGet;
    }
  });

  it("handles stripTags and computeCueWarnings on 50k unclosed tags in linear time", () => {
    const evilTags = "<".repeat(50000) + "{\\".repeat(25000);
    expect(assertFast(() => stripTags(evilTags), "stripTags")).toBe(evilTags);
    expect(stripTags("<<script>alert(1)</script><i>ok</i>")).toBe("alert(1)ok");
    expect(stripTags("<sc<script>ript>ok")).toBe("ript>ok");

    const cue: Cue = {
      id: "1",
      startMs: 0,
      endMs: 1000,
      text: evilTags,
    };
    assertFast(
      () => computeCueWarnings(cue, null, null, DEFAULT_QC_PRESET),
      "computeCueWarnings",
    );
  });

  it("handles QCPanel HI stripping and counting on 50k pathological inputs in linear time", () => {
    const evilBrackets = "[".repeat(50000);
    const evilParens = "(".repeat(50000);
    const evilNewlines = "\n".repeat(50000);
    expect(assertFast(() => fixRemoveHI(evilBrackets), "fixRemoveHI[")).toBe(
      evilBrackets,
    );
    expect(assertFast(() => fixRemoveHI(evilParens), "fixRemoveHI(")).toBe(
      evilParens,
    );
    expect(assertFast(() => fixRemoveHI(evilNewlines), "fixRemoveHI\\n")).toBe(
      "",
    );

    const evilMultilineBrackets = "[a\n".repeat(33000) + "]";
    const evilMultilineParens = "(a\n".repeat(33000) + ")";
    const evilRepeatedPairs = "[a]".repeat(33000);
    const evilSingleLineUnclosed = "[".repeat(50000) + "\n]";
    expect(
      assertFast(
        () => fixRemoveHI(evilMultilineBrackets),
        "fixRemoveHI multiline [",
      ),
    ).toBe(evilMultilineBrackets);
    expect(
      assertFast(
        () => fixRemoveHI(evilMultilineParens),
        "fixRemoveHI multiline (",
      ),
    ).toBe(evilMultilineParens);
    expect(
      assertFast(() => fixRemoveHI(evilRepeatedPairs), "fixRemoveHI [a]*33k"),
    ).toBe("");
    expect(
      assertFast(
        () => fixRemoveHI(evilSingleLineUnclosed),
        "fixRemoveHI [*50k\\n]",
      ),
    ).toBe(evilSingleLineUnclosed);
    expect(fixRemoveHI("[cough] - Hello\n(sigh)\n♪ la ♪")).toBe("Hello");

    const cues: Cue[] = [
      { id: "1", startMs: 0, endMs: 1000, text: evilBrackets },
      { id: "2", startMs: 1000, endMs: 2000, text: "[music]" },
    ];
    expect(assertFast(() => countHI(cues), "countHI")).toBe(1);
  });

  it("handles ASS override stripping and Title parsing on 50k pathological inputs in linear time", () => {
    const evilBraces = "{".repeat(50000);
    expect(
      assertFast(() => assTextToDisplay(evilBraces), "assTextToDisplay"),
    ).toBe(evilBraces);
    expect(assTextToDisplay("{\\i1}Hello{\\i0}\\NWorld")).toBe("Hello\nWorld");

    const evilScriptInfo =
      "[Script Info]\nTitle:" +
      "\n".repeat(50000) +
      "[Events]\nFormat: Start, End, Text\nDialogue: 0:00:00.00,0:00:01.00,Hi";
    const parsed = assertFast(
      () => assParser.parse(evilScriptInfo),
      "assParser.parse",
    );
    expect(parsed.metadata.title).toBeUndefined();
  });

  it("handles TXT numbered cue parsing on 50k whitespace in linear time", () => {
    const evilLine = "1 00:00:01" + " ".repeat(50000) + "hello";
    const parsed = assertFast(
      () => txtParser.parse(evilLine),
      "txtParser.parse",
    );
    expect(parsed.cues).toHaveLength(1);
    expect(parsed.cues[0]?.text).toBe("hello");
  });

  it("handles OpenSubtitles.com email-in-username check on 50k input in linear time", () => {
    const osProvider = ProviderList.find((p) => p.key === "opensubtitlescom");
    const usernameInput = osProvider?.inputs?.find((i) => i.key === "username");
    const rule = usernameInput?.validation?.rule;
    expect(rule).toBeDefined();

    const evil = "a" + "@".repeat(50000) + " ";
    expect(assertFast(() => rule!(evil), "opensubtitlescom rule")).toBeNull();
    expect(rule!("user@example.com")).toBe(
      "Invalid Username. Do not use your e-mail.",
    );
    expect(rule!("plainuser")).toBeNull();
    expect(rule!(undefined as unknown as string)).toBeNull();
    expect(rule!("")).toBeNull();
  });

  it("sorts comparable subtitle variant keys deterministically with explicit comparator", () => {
    const subtitle = {
      code2: "en",
      name: "English",
      path: "/subs/movie.en.hi.forced.srt",
      forced: true,
      hi: true,
    } as unknown as Subtitle;
    expect(buildComparableSubtitleVariantKey(subtitle)).toBe("en:forced:hi");
  });
});
