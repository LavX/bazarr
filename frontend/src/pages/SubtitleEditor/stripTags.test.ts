import { describe, expect, it } from "vitest";
import { stripTags } from "./stripTags";

describe("stripTags", () => {
  it("strips HTML tags, ASS override blocks and nested tags", () => {
    expect(stripTags("<i>Hello</i> {\\an8}World")).toBe("Hello World");
    expect(stripTags("{<i>\\an8}Safe")).toBe("Safe");
    expect(stripTags("<<script>alert(1)>Safe")).toBe("alert(1)>Safe");
    expect(stripTags("Unclosed <tag and {\\i1}styled")).toBe(
      "Unclosed <tag and styled",
    );
    expect(stripTags("Unclosed {\\an8 and <b>bold</b>")).toBe(
      "Unclosed {\\an8 and bold",
    );
  });

  it("stays linear when many HTML tags appear without ASS blocks", () => {
    const input = `${"<i>".repeat(100_000)}done`;
    const start = performance.now();
    expect(stripTags(input)).toBe("done");
    expect(performance.now() - start).toBeLessThan(500);
  });
});
