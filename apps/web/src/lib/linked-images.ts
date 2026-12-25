/** The parts of an HTML syntax tree (hast) read here. */
interface HtmlNode {
  type: string;
  tagName?: string;
  children?: HtmlNode[];
}

const isElement = (node: HtmlNode, tagName: string) => node.type === "element" && node.tagName === tagName;

export function holdsImage(node: HtmlNode): boolean {
  return isElement(node, "img") || (node.children ?? []).some(holdsImage);
}

/** `nodes` with `link` around each image and around each run of nodes without one. */
function linkEach(nodes: HtmlNode[], link: HtmlNode): HtmlNode[] {
  const linked: HtmlNode[] = [];
  let run: HtmlNode[] | null = null;
  for (const node of nodes) {
    if (!holdsImage(node)) {
      if (run) run.push(node);
      else linked.push({ ...link, children: (run = [node]) });
      continue;
    }
    run = null;
    linked.push(
      isElement(node, "img")
        ? { ...link, children: [node] }
        : { ...node, children: linkEach(node.children ?? [], link) },
    );
  }
  return linked;
}

function separate(node: HtmlNode): HtmlNode[] {
  if (isElement(node, "a") && holdsImage(node)) return linkEach(node.children ?? [], node);
  if (node.children) node.children = node.children.flatMap(separate);
  return [node];
}

/**
 * Rehype plugin: a link with images and text in it becomes several, so that every image has a link
 * of its own. An image that waits for a click can then stand beside its link instead of in it.
 */
export function separateLinkedImages() {
  return (tree: HtmlNode) => void separate(tree);
}
