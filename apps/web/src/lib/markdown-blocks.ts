/**
 * An answer cut into the parts that render on their own, so that while it streams only the last
 * one is parsed again. The cuts change nothing on screen: where that is not certain (a list or a
 * fence that goes on, a definition another part refers to, raw HTML over blank lines), the text
 * stays whole.
 */

// What one part may refer to in another (link and footnote definitions), and the HTML blocks a
// blank line does not end.
const HELD_TOGETHER = /^[\s>*+-]*(?:\d+[.)]\s*)?(?:\[(?:\\.|[^\]\\])+\]:|<(?:!|\?|pre\b|script\b|style\b|textarea\b))/im;
const FENCE = /^(\s*(?:(?:[-*+]|\d{1,9}[.)])\s+)?)(`{3,}(?=[^`]*$)|~{3,})(.*)$/;
// A blank line does not end a list, and an indented line belongs to what is above it.
const CONTINUES = /^(?:\s|(?:[-*+]|\d{1,9}[.)])(?:\s|$))/;
const LIST_ITEM = /^\s*(?:[-*+]|\d{1,9}[.)])(?:\s|$)/;

export function splitMarkdownBlocks(content: string): string[] {
  if (HELD_TOGETHER.test(content)) return [content];
  const lines = content.split("\n");
  const blocks: string[] = [];
  let start = 0;
  let blank = false;
  let listed = false; // whether the block so far holds a list, whose items indent their fences
  let fence: { marker: string; indent: number } | null = null;

  for (let at = 0; at < lines.length; at++) {
    const line = lines[at].trimEnd().replace(/^\t+/, (tabs) => "    ".repeat(tabs.length));
    const empty = line.trim() === "";
    if (fence) {
      const close = line.trim();
      const indent = line.length - line.trimStart().length;
      // Indented four or more past where its fence may stand, a marker is code, not the end.
      const closes =
        close.startsWith(fence.marker) && close === close[0].repeat(close.length) && (indent <= 3 || indent <= fence.indent);
      // Less indented than its fence: the list item may have closed it, so no further cut.
      if (!empty && indent < fence.indent && (listed || !closes)) break;
      if (closes) fence = null;
      blank = false;
      continue;
    }
    if (blank && !empty && !CONTINUES.test(line)) {
      blocks.push(lines.slice(start, at).join("\n"));
      start = at;
      listed = false;
    }
    blank = empty;
    listed ||= LIST_ITEM.test(line);
    const opening = FENCE.exec(line);
    // Outside a list, a marker indented by four or more is indented code.
    if (opening && (listed || opening[1].length < 4)) fence = { marker: opening[2], indent: opening[1].length };
  }
  blocks.push(lines.slice(start).join("\n"));
  return blocks;
}
