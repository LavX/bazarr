import type { ParseResult } from "@/pages/SubtitleEditor/types";
import type { SubtitleParser } from "./index";
import { cueId } from "./uuid";

function parseTimestampToMs(h: string, m: string, s: string): number {
  return (
    parseInt(h, 10) * 3600000 + parseInt(m, 10) * 60000 + parseInt(s, 10) * 1000
  );
}

export const txtParser: SubtitleParser = {
  parse(content, { strict } = {}): ParseResult {
    const text = content.replace(/^\uFEFF/, "").replace(/\r\n/g, "\n");

    if (!text.trim()) {
      return { metadata: { format: "txt" }, cues: [] };
    }

    const lines = text.split("\n").filter((l) => l.trim());
    const cues = [];

    // Try TMPlayer format: HH:MM:SS:text or HH:MM:SS=text
    const tmPlayerPattern = /^(\d+):(\d+):(\d+)[:=](.*)$/;
    const firstMatch = lines[0].match(tmPlayerPattern);

    // The serializer writes timestamp-only rows for empty cues.
    if (firstMatch && (strict || firstMatch[4])) {
      for (const line of lines) {
        const match = line.match(tmPlayerPattern);
        if (!match || (!strict && !match[4])) {
          if (strict) throw new Error("Invalid timed TXT cue");
          continue;
        }

        const [, h, m, s, cueText] = match;
        const startMs = parseTimestampToMs(h, m, s);
        const displayText = cueText.replace(/\|/g, "\n");

        cues.push({
          id: cueId(),
          startMs,
          endMs: startMs + 3000,
          text: displayText,
        });
      }

      // Adjust end times: each cue ends when the next one starts
      for (let i = 0; i < cues.length - 1; i++) {
        cues[i].endMs = cues[i + 1].startMs;
      }
    } else {
      // Try simple numbered format: N HH:MM:SS text
      const numberedHeaderPattern = /^(\d+)\s+(\d+):(\d+):(\d+)(\s+)/;

      for (const line of lines) {
        const match = line.match(numberedHeaderPattern);
        if (!match) {
          if (strict) throw new Error("Invalid timed TXT cue");
          continue;
        }

        const [, , h, m, s, ws] = match;
        let cueText = line.slice(match[0].length);
        // Preserve trailing-space-only edge case of the original regex (\s+(.+)$)
        if (!cueText) {
          if (ws.length > 1) {
            cueText = ws.slice(-1);
          } else {
            if (strict) throw new Error("Invalid timed TXT cue");
            continue;
          }
        } else if (cueText.includes("\r")) {
          if (strict) throw new Error("Invalid timed TXT cue");
          continue;
        }
        const startMs = parseTimestampToMs(h, m, s);

        cues.push({
          id: cueId(),
          startMs,
          endMs: startMs + 3000,
          text: cueText,
        });
      }

      // Adjust end times
      for (let i = 0; i < cues.length - 1; i++) {
        cues[i].endMs = cues[i + 1].startMs;
      }
    }

    return { metadata: { format: "txt" }, cues };
  },
};
