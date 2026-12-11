// @vitest-environment jsdom
import {
  blockingViolations,
  formatViolations,
  WCAG_22_AA_TAGS,
} from "@e2e/lib/a11y";
import { describe, expect, it } from "vitest";

describe("e2e accessibility helper", () => {
  it("targets WCAG 2.2 AA tags", () => {
    expect(WCAG_22_AA_TAGS).toContain("wcag22aa");
    expect(WCAG_22_AA_TAGS).toContain("wcag2aa");
  });

  it("filters to critical and serious violations only", () => {
    const violations = [
      {
        id: "color-contrast",
        impact: "serious",
        description: "Insufficient contrast",
        helpUrl: "https://dequeuniversity.com/rules/axe/4.10/color-contrast",
        nodes: [{ target: ["#submit"] }],
      },
      {
        id: "image-alt",
        impact: "critical",
        description: "Images must have alternate text",
        helpUrl: "https://dequeuniversity.com/rules/axe/4.10/image-alt",
        nodes: [{ target: ["img.poster"] }],
      },
      {
        id: "region",
        impact: "moderate",
        description: "Content should be in landmarks",
        helpUrl: "https://dequeuniversity.com/rules/axe/4.10/region",
        nodes: [{ target: ["div"] }],
      },
      {
        id: "empty-heading",
        impact: "minor",
        description: "Headings should not be empty",
        helpUrl: "https://dequeuniversity.com/rules/axe/4.10/empty-heading",
        nodes: [{ target: ["h2"] }],
      },
    ];

    const blocking = blockingViolations(violations);
    expect(blocking.map((v) => v.id)).toEqual(["color-contrast", "image-alt"]);

    const formatted = formatViolations(blocking, "Discover page");
    expect(formatted).toContain("Accessibility violations on Discover page:");
    expect(formatted).toContain("[serious] color-contrast");
    expect(formatted).toContain("[critical] image-alt");
    expect(formatted).toContain('["#submit"]');
  });

  it("detects real WCAG violations on broken markup via axe-core", async () => {
    document.documentElement.lang = "en";
    document.head.innerHTML = "<title>Broken</title>";
    document.body.innerHTML =
      '<main><img src="poster.jpg"><button type="button"></button></main>';
    const axe = await import("axe-core");
    const results = await axe.default.run(document.documentElement, {
      runOnly: {
        type: "tag",
        values: [...WCAG_22_AA_TAGS],
      },
      rules: {
        // jsdom lacks layout/canvas rendering for color-contrast
        "color-contrast": { enabled: false },
      },
    });
    const blocking = blockingViolations(results.violations);
    const ids = blocking.map((v) => v.id);
    expect(ids).toContain("image-alt");
    expect(ids).toContain("button-name");
  });
});
