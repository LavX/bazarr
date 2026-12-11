import AxeBuilder from "@axe-core/playwright";
import type { Page } from "@playwright/test";

export const WCAG_22_AA_TAGS = [
  "wcag2a",
  "wcag2aa",
  "wcag21a",
  "wcag21aa",
  "wcag22aa",
] as const;

const BLOCKING_IMPACTS = new Set(["critical", "serious"]);

export interface AxeNodeSummary {
  target: unknown;
  failureSummary?: string;
}

export interface AxeViolationSummary {
  id: string;
  impact?: string | null;
  description: string;
  helpUrl: string;
  nodes: AxeNodeSummary[];
}

export interface ExpectAccessibleOptions {
  /** Human-readable screen/state label included in failure messages. */
  label?: string;
  /** CSS selectors to scope the scan to. */
  include?: string[];
  /** CSS selectors explicitly excluded from the scan (document why at call site). */
  exclude?: string[];
  /** Rule IDs explicitly disabled (document why at call site). */
  disableRules?: string[];
}

export function blockingViolations(
  violations: readonly AxeViolationSummary[],
): AxeViolationSummary[] {
  return violations.filter(
    (violation) =>
      typeof violation.impact === "string" &&
      BLOCKING_IMPACTS.has(violation.impact),
  );
}

export function formatViolations(
  violations: readonly AxeViolationSummary[],
  label?: string,
): string {
  const header = label
    ? `Accessibility violations on ${label}:`
    : "Accessibility violations:";
  const lines = violations.map((violation) => {
    const targets = violation.nodes
      .slice(0, 5)
      .map((node) => JSON.stringify(node.target))
      .join(", ");
    return `- [${violation.impact ?? "unknown"}] ${violation.id}: ${violation.description} (${violation.helpUrl})${targets ? ` -> ${targets}` : ""}`;
  });
  return [header, ...lines].join("\n");
}

export async function expectAccessible(
  page: Page,
  options: ExpectAccessibleOptions = {},
): Promise<void> {
  let builder = new AxeBuilder({ page }).withTags([...WCAG_22_AA_TAGS]);
  for (const selector of options.include ?? []) {
    builder = builder.include(selector);
  }
  for (const selector of options.exclude ?? []) {
    builder = builder.exclude(selector);
  }
  if (options.disableRules && options.disableRules.length > 0) {
    builder = builder.disableRules(options.disableRules);
  }

  const results = await builder.analyze();
  const blocking = blockingViolations(results.violations);
  if (blocking.length > 0) {
    throw new Error(formatViolations(blocking, options.label));
  }
}
