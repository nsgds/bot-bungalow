/* In-place DOM patching for the live markdown tail (M2 nested-fence fix,
 * the streaming interaction contract).
 *
 * `html` is ALWAYS renderMarkdown() output — sanitized upstream. This module
 * adds no sanitization of its own and must not be handed raw model text: it
 * parses whatever it is given as HTML.
 *
 * Positional identity, no keys, no heuristics: old and new child lists are
 * walked by index — a text node updates its data, an element with the same
 * tag has its attributes synced and recurses, anything else is replaced.
 * That is what an append-only markdown stream needs: a <pre> or <table>
 * nested in a list item or blockquote keeps its DOM node from chunk to chunk
 * (so an in-progress scrollbar drag, wheel or touch momentum survives, where
 * {@html}'s node swap killed it), while a re-typed block (a paragraph
 * growing into a setext heading) is rebuilt. Positional matching does churn
 * nodes when a block is inserted BEFORE existing ones; that costs a redraw
 * of the shifted nodes, and the result is still the DOM a fresh parse of
 * `html` produces (morph.test.ts asserts this after every case). Scope of
 * that equality: element and text nodes, attributes in any namespace, and
 * the contents of a <template> (patched through `.content` — the sanitizer
 * allows the element, and its children are not childNodes); any other node
 * type is swapped whole rather than patched. */

export function morph(container: Element, html: string): void {
  const template = container.ownerDocument.createElement("template");
  template.innerHTML = html;
  morphChildren(container, template.content);
}

function morphChildren(oldParent: Node, newParent: Node): void {
  /* Snapshots: patching moves nodes out of the template fragment and swaps
   * nodes in the container, so both live lists shift underneath the walk. */
  const oldNodes = Array.from(oldParent.childNodes);
  const newNodes = Array.from(newParent.childNodes);
  const shared = Math.min(oldNodes.length, newNodes.length);
  for (let i = 0; i < shared; i++) morphNode(oldNodes[i], newNodes[i]);
  for (let i = oldNodes.length - 1; i >= shared; i--) oldParent.removeChild(oldNodes[i]);
  for (let i = shared; i < newNodes.length; i++) oldParent.appendChild(newNodes[i]);
}

function morphNode(oldNode: ChildNode, newNode: ChildNode): void {
  if (oldNode.nodeType !== newNode.nodeType) {
    oldNode.replaceWith(newNode);
    return;
  }
  if (oldNode.nodeType === Node.ELEMENT_NODE) {
    const oldEl = oldNode as Element;
    const newEl = newNode as Element;
    if (oldEl.tagName !== newEl.tagName || oldEl.namespaceURI !== newEl.namespaceURI) {
      oldEl.replaceWith(newEl);
      return;
    }
    syncAttributes(oldEl, newEl);
    /* A <template>'s children live in its .content fragment, not its
     * childNodes — walking the element alone would leave stale contents. */
    if (isTemplate(oldEl) && isTemplate(newEl)) {
      morphChildren(oldEl.content, newEl.content);
    } else {
      morphChildren(oldEl, newEl);
    }
    return;
  }
  if (oldNode.nodeType === Node.TEXT_NODE) {
    const oldText = oldNode as Text;
    const newText = newNode as Text;
    if (oldText.data !== newText.data) oldText.data = newText.data;
    return;
  }
  /* Any other node type (renderMarkdown's profile emits none today): swap. */
  oldNode.replaceWith(newNode);
}

function isTemplate(el: Element): el is HTMLTemplateElement {
  return el.tagName === "TEMPLATE" && "content" in el;
}

/* Set what changed, remove what is gone. Null-namespace attributes (every
 * attribute the HTML parser puts on a non-foreign element, colon-named ones
 * like `xml:space` or `a:b` included) go through the plain calls:
 * setAttributeNS(null, "xml:space", …) throws NamespaceError for a
 * prefixed name with no namespace, which aborted the live-tail patch. The
 * NS variants stay for namespaced attributes (SVG's xlink:href passes the
 * sanitizer), where the plain calls would create a second, null-namespace
 * attribute instead of updating the namespaced one. */
function syncAttributes(oldEl: Element, newEl: Element): void {
  for (const attr of Array.from(newEl.attributes)) {
    if (attr.namespaceURI === null) {
      if (oldEl.getAttribute(attr.name) !== attr.value) {
        oldEl.setAttribute(attr.name, attr.value);
      }
    } else if (oldEl.getAttributeNS(attr.namespaceURI, attr.localName) !== attr.value) {
      oldEl.setAttributeNS(attr.namespaceURI, attr.name, attr.value);
    }
  }
  for (const attr of Array.from(oldEl.attributes)) {
    if (attr.namespaceURI === null) {
      if (!newEl.hasAttribute(attr.name)) oldEl.removeAttribute(attr.name);
    } else if (!newEl.hasAttributeNS(attr.namespaceURI, attr.localName)) {
      oldEl.removeAttributeNS(attr.namespaceURI, attr.localName);
    }
  }
}
