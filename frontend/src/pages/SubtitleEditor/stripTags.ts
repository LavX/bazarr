// Strip HTML-like tags and ASS override blocks from subtitle text.
// Loops until no more matches so nested or malformed tags like "<<script>"
// cannot survive a single pass. The result is only used for length counts
// and display, never written back into the DOM.
function stripTagsOnce(text: string): string {
  const len = text.length;
  let out = "";
  let pos = 0;
  while (pos < len) {
    const lt = text.indexOf("<", pos);
    let brace = text.indexOf("{\\", pos);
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
        // Continue only for any {\...} tags after this '<'.
        while (pos < len) {
          brace = text.indexOf("{\\", pos);
          if (brace === -1) {
            out += text.slice(pos);
            pos = len;
            break;
          }
          out += text.slice(pos, brace);
          const closeBrace = text.indexOf("}", brace + 2);
          if (closeBrace === -1) {
            out += text.slice(brace);
            pos = len;
            break;
          }
          pos = closeBrace + 1;
        }
        break;
      }
      pos = close + 1;
    } else {
      const closeBrace = text.indexOf("}", next + 2);
      if (closeBrace === -1) {
        // No '}' remains anywhere ahead; no {\...} tag can match from here on.
        out += text.slice(next, next + 2);
        pos = next + 2;
        while (pos < len) {
          const nextLt = text.indexOf("<", pos);
          if (nextLt === -1) {
            out += text.slice(pos);
            pos = len;
            break;
          }
          out += text.slice(pos, nextLt);
          const closeLt = text.indexOf(">", nextLt + 1);
          if (closeLt === -1) {
            out += text.slice(nextLt);
            pos = len;
            break;
          }
          pos = closeLt + 1;
        }
        break;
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
