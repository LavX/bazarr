// Strip HTML-like tags and ASS override blocks from subtitle text.
// Loops until no more matches so nested or malformed tags like "<<script>"
// cannot survive a single pass. The result is only used for length counts
// and display, never written back into the DOM.
function stripTagsOnce(text: string): string {
  const len = text.length;
  let out = "";
  let pos = 0;
  let lt = text.indexOf("<", 0);
  let brace = text.indexOf("{\\", 0);
  while (pos < len) {
    if (lt !== -1 && lt < pos) {
      lt = text.indexOf("<", pos);
    }
    if (brace !== -1 && brace < pos) {
      brace = text.indexOf("{\\", pos);
    }
    if (lt === -1 && brace === -1) {
      out += text.slice(pos);
      break;
    }
    const next = lt !== -1 && (brace === -1 || lt < brace) ? lt : brace;
    if (next > pos) {
      out += text.slice(pos, next);
    }
    if (next === lt) {
      const close = text.indexOf(">", next + 1);
      if (close === -1) {
        // No '>' remains anywhere ahead; no <...> tag can match from here on.
        out += text.slice(next, next + 1);
        pos = next + 1;
        lt = -1;
        continue;
      }
      pos = close + 1;
    } else {
      const closeBrace = text.indexOf("}", next + 2);
      if (closeBrace === -1) {
        // No '}' remains anywhere ahead; no {\...} tag can match from here on.
        out += text.slice(next, next + 2);
        pos = next + 2;
        brace = -1;
        continue;
      }
      pos = closeBrace + 1;
    }
  }
  return out;
}

export function stripTags(text: string): string {
  let prev = "";
  let current = text;
  while (prev !== current) {
    prev = current;
    current = stripTagsOnce(current);
  }
  return current;
}
