/**
 * Split markdown into top-level pieces that render the same apart as together,
 * so a growing answer only re-parses its last piece.
 *
 * A piece starts at an unindented line after a blank one, outside code fences.
 * List items never start one: they may continue the list above (loose lists,
 * numbering). Reference links and footnotes defined in another piece don't
 * resolve, hence streaming only — the finished text is parsed whole.
 */
export function splitMarkdownBlocks(src: string): string[] {
  const blocks: string[] = [];
  let current: string[] = [];
  let fence = "";
  let afterBlank = false;
  for (const line of src.split("\n")) {
    if (!fence && afterBlank && /^\S/.test(line) && !/^([-*+]|\d+[.)])(\s|$)/.test(line)) {
      blocks.push(current.join("\n"));
      current = [];
    }
    const marker = /^\s*(`{3,}|~{3,})/.exec(line)?.[1];
    if (marker && !fence) fence = marker;
    else if (marker && marker[0] === fence[0] && marker.length >= fence.length) fence = "";
    current.push(line);
    afterBlank = !line.trim();
  }
  blocks.push(current.join("\n"));
  return blocks;
}
