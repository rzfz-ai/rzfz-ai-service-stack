// --- minimal, XSS-safe markdown for model cards (README preview, #295) --------
// No markdown dependency (keeps the bundle lean + audit surface small). Code
// fences are extracted first, ALL content is HTML-escaped, then a small subset
// (headings, bold, inline code, links, lists, tables, quotes, callouts) is
// re-applied — so nothing in the source README can inject markup. URLs reach an
// attribute only when they are http(s) and free of quotes, spaces and angle
// brackets, so a crafted model card cannot break out of the href.
//
// #3629: model cards are written for the Hugging Face page, and read there:
//   * images — the console still loads NONE (#347: the site CSP is
//     `img-src 'self' data:` on purpose — a remote image is a tracking beacon
//     inside the SSO-gated console and hangs on an air-gapped box). An image is
//     a LINK to the picture instead ("<alt> — open on Hugging Face"), and a
//     card-relative path is resolved against the repo, as the HF page does;
//   * `> [!NOTE]` / `[!TIP]` / `[!IMPORTANT]` / `[!WARNING]` / `[!CAUTION]` are
//     callouts, and consecutive `>` lines are ONE quote, not one per line;
//   * an HTML `<table>` becomes a table, `<a href><img></a>` keeps its link.

const HF = "https://huggingface.co";
const REPO_RE = /^[A-Za-z0-9._-]+\/[A-Za-z0-9._-]+$/;
const ABS_URL_RE = /^https?:\/\/[^\s"'<>()\\]+$/;
const REL_PATH_RE = /^(?:\.\/)?[A-Za-z0-9._~%+\-/]+$/;

export interface MarkdownOptions {
  /** the Hugging Face repo the card belongs to — resolves card-relative URLs */
  repoId?: string;
}

const hasDotSegment = (p: string) => p.split(/[/?#]/).some((seg) => seg === ".." || seg === ".");

/**
 * The absolute http(s) URL for a card URL, or null when it cannot be trusted
 * into an attribute. Card-relative paths resolve against the repo (`resolve/`
 * for a file such as an image, `blob/` for a page link), site-relative paths
 * (`/datasets/…`) against huggingface.co. Anything else — `javascript:`,
 * `data:`, a protocol-relative `//host`, a `..` segment, also percent-encoded
 * (`%2e%2e`), which the browser would normalise away — is refused.
 */
export function resolveCardUrl(url: string, kind: "file" | "page", repoId?: string): string | null {
  const u = (url || "").trim().replace(/&amp;/g, "&");
  if (ABS_URL_RE.test(u)) return u;
  let decoded: string;
  try { decoded = decodeURIComponent(u); } catch { return null; }
  if (/[\u0000-\u001f\u007f]/.test(decoded)) return null;
  if (u.startsWith("//") || decoded.startsWith("//") || decoded.includes("\\")) return null;
  const path = u.replace(/^\.\//, "");
  if (hasDotSegment(decoded.replace(/^\.\//, "")) || hasDotSegment(path)) return null;
  if (u.startsWith("/") && REL_PATH_RE.test(u.slice(1))) return HF + u;
  if (repoId && REPO_RE.test(repoId) && !hasDotSegment(repoId) && REL_PATH_RE.test(u)) {
    return `${HF}/${repoId}/${kind === "file" ? "resolve" : "blob"}/main/${path}`;
  }
  return null;
}

const esc = (t: string) => t.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
// attribute value: esc() plus quotes — belt and braces on top of the URL charset
const attr = (t: string) => esc(t).replace(/"/g, "&quot;").replace(/'/g, "&#39;");

const CALLOUTS: Record<string, string> = {
  note: "Note", tip: "Tip", important: "Important", warning: "Warning", caution: "Caution",
};

// Review of the first cut: a lazy `<open>[\s\S]*?<close>` rescans to the end of
// the card from every unclosed opener — 250 KB of `<table>` took seconds. Every
// pattern below is linear: tag bodies are `[^<>]*` (they stop at the next
// bracket), bracketed text and URLs exclude the brackets that open the next
// attempt and are length-bounded, and open/close pairs are found by ONE forward
// scan (`blocks`), which gives up at the first opener without a closer.

/** Each `open … close` block of `s`, in one forward scan. */
function scanBlocks(s: string, open: RegExp, close: RegExp,
  each: (m: RegExpExecArray, inner: string) => string): string {
  const o = new RegExp(open.source, "gi");
  const c = new RegExp(close.source, "gi");
  let out = "", pos = 0;
  for (;;) {
    o.lastIndex = pos;
    const m = o.exec(s);
    if (!m) break;
    c.lastIndex = m.index + m[0].length;
    const e = c.exec(s);
    if (!e) break;   // no closer anywhere after it: none for a later opener either
    out += s.slice(pos, m.index) + each(m, s.slice(m.index + m[0].length, e.index));
    pos = e.index + e[0].length;
  }
  return out + s.slice(pos);
}

function innerBlocks(s: string, open: RegExp, close: RegExp): string[] {
  const found: string[] = [];
  scanBlocks(s, open, close, (_m, inner) => { found.push(inner); return ""; });
  return found;
}

/** HTML attribute value from a raw tag (quoted or bare), or "". */
function tagAttr(tag: string, name: string): string {
  const m = tag.match(new RegExp(`\\b${name}\\s*=\\s*(?:"([^"]*)"|'([^']*)'|([^\\s>]+))`, "i"));
  return m ? (m[1] ?? m[2] ?? m[3] ?? "") : "";
}

/** One-line text for an inline HTML fragment (a table cell, link text). */
function flatten(s: string): string {
  return s.replace(/<br\s*\/?>/gi, " ").replace(/\s+/g, " ").trim();
}

/** HTML -> markdown the renderer understands, before any other tag is stripped. */
function htmlToMarkdown(src: string): string {
  let s = scanBlocks(src, /<!--/, /-->/, () => "");
  s = scanBlocks(s, /<script\b[^<>]*>/, /<\/script\s*>/, () => "");
  s = scanBlocks(s, /<style\b[^<>]*>/, /<\/style\s*>/, () => "");
  // <table> → a GFM pipe table (header = first row)
  s = scanBlocks(s, /<table\b[^<>]*>/, /<\/table\s*>/, (_m, body) => {
    const rows = innerBlocks(body, /<tr\b[^<>]*>/, /<\/tr\s*>/)
      .map((tr) => innerBlocks(tr, /<t[hd]\b[^<>]*>/, /<\/t[hd]\s*>/).map((c) => flatten(c).replace(/\|/g, "\\|")))
      .filter((r) => r.length);
    if (!rows.length) return "\n";
    // each row keeps its own cells: padding every row to the widest one made
    // k header cells x k rows out of a card of a few KB (third review); the
    // column cap and its note are applied where the table is rendered
    const line = (r: string[]) => `| ${r.join(" | ")} |`;
    return ["", line(rows[0]), line(rows[0].map(() => "---")), ...rows.slice(1).map(line), ""].join("\n");
  });
  // <img> → ![alt](src)
  s = s.replace(/<img\b[^<>]*>/gi, (tag) => {
    const src = tagAttr(tag, "src");
    if (!src) return "";
    const alt = tagAttr(tag, "alt").replace(/[[\]()\n]/g, " ").trim();
    return `![${alt}](${src.replace(/[()\s[\]]/g, "")})`;
  });
  // <a href>text</a> → [text](href); an anchor without text disappears
  s = scanBlocks(s, /<a\b[^<>]*>/, /<\/a\s*>/, (m, inner) => {
    const href = tagAttr(m[0], "href").replace(/[()\s[\]]/g, "");
    const text = flatten(inner.replace(/<[^<>]*>/g, ""));
    if (!text) return "";
    return href ? `[${text}](${href})` : text;
  });
  // a <br> inside a quote line stays inside the quote
  s = s.split("\n").map((l) => (/^\s*>/.test(l) ? l.replace(/<br\s*\/?>/gi, "\n> ") : l)).join("\n");
  return s.replace(/<br\s*\/?>/gi, "\n").replace(/<[^<>]*>/g, "");
}

/** A GFM table separator row (`|:---|--:|`), checked without a regex that can backtrack. */
function isTableSep(s: string): boolean {
  let t = s.trim();
  if (!t.includes("-")) return false;
  if (t.startsWith("|")) t = t.slice(1);
  if (t.endsWith("|")) t = t.slice(0, -1);
  return t.split("|").every((c) => /^:?-+:?$/.test(c.trim()));
}

/** columns a rendered table shows; the rest are named in a note under it */
const MAX_COLS = 64;
const CODE_SPAN = /`([^`\n]{1,2000})`/g;
// bracketed text and URLs: no bracket that would open the next attempt, bounded
const TXT = "([^\\[\\]\\n]{0,500})";
const URL = "([^\\s()\\[\\]\"'<>\\u0000-\\u001f\\u007f]{1,2048})";
// built once, not per call (a 250 KB card calls inline() for every line)
const LINKED_IMG_RE = new RegExp(`\\[!\\[${TXT}\\]\\(${URL}\\)\\]\\(${URL}\\)`, "g");
const IMG_RE = new RegExp(`!\\[${TXT}\\]\\(${URL}\\)`, "g");
const LINK_RE = new RegExp(`\\[${TXT}\\]\\(${URL}\\)`, "g");

// Control characters never reach the renderer's own markers: stripped from the
// card (tab and line breaks kept) and from everything a decode produces. A
// decoded `%01` once became the token marker and was expanded as a token.
const RAW_CTRL = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g;
const ANY_CTRL = /[\u0000-\u001f\u007f]/g;
export const stripControl = (s: string) => s.replace(ANY_CTRL, "");

function newNonce(): string {
  const c = (globalThis as { crypto?: { getRandomValues?: (a: Uint32Array) => Uint32Array } }).crypto;
  if (c?.getRandomValues) return Array.from(c.getRandomValues(new Uint32Array(2)), (n) => n.toString(36)).join("");
  return Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2);
}

/**
 * The parked fragments of one inline render. A token is the marker, this
 * table's nonce and an index; only a token this table issued expands, each at
 * most once, in ONE pass. A fragment that contains earlier tokens (code inside
 * link text) has them expanded when it is parked, so nothing ever needs a
 * second pass — and nothing in the card can name a token: it does not know the
 * nonce, and the marker is stripped from it anyway.
 */
export class TokenTable {
  readonly nonce = newNonce();
  private readonly made: string[] = [];
  private readonly used = new Set<number>();
  private readonly re = new RegExp(`\\u0001${this.nonce}:(\\d+)\\u0001`, "g");

  tokenFor(i: number): string { return `\u0001${this.nonce}:${i}\u0001`; }

  park(html: string): string {
    this.made.push(this.expand(html));
    return this.tokenFor(this.made.length - 1);
  }

  /** true when `text` holds a parked anchor (anchors must not nest) */
  holdsAnchor(text: string): boolean {
    for (const m of text.matchAll(this.re)) {
      if ((this.made[Number(m[1])] ?? "").startsWith("<a")) return true;
    }
    return false;
  }

  /** one pass: each issued token becomes its fragment once; a repeat becomes "";
   *  a token this table has not issued stays literal text, never expanded */
  expand(text: string): string {
    return text.replace(this.re, (m, i) => {
      const n = Number(i);
      if (n >= this.made.length) return m;
      if (this.used.has(n)) return "";
      this.used.add(n);
      return this.made[n];
    });
  }
}

export function renderMarkdown(md: string, opts: MarkdownOptions = {}): string {
  const repoId = opts.repoId;
  // CUI-10 (#1038): pull fenced code blocks out FIRST — before any tag
  // stripping — and put a placeholder line in their place. Model cards routinely
  // fence HTML/XML/JSX, chat templates (<|im_start|>, <tool_call>) and engine
  // invocations with <…> placeholders; running the tag-strippers over the whole
  // document gutted all of it. The fence bodies are restored verbatim (and still
  // esc()'d) when the placeholder is rendered: fenced content never reaches the
  // inline() markup pass.
  const FENCE_MARK = "\u0000";
  const fences: string[] = [];
  const base = (md || "").replace(/\r\n/g, "\n").replace(RAW_CTRL, "")
    .replace(/^---\n[\s\S]*?\n---\n/, "");
  const held: string[] = [];
  let fenceBuf: string[] | null = null;
  const closeFence = () => {
    fences.push((fenceBuf as string[]).join("\n"));
    held.push(`${FENCE_MARK}${fences.length - 1}${FENCE_MARK}`);
    fenceBuf = null;
  };
  for (const raw of base.split("\n")) {
    const isFence = /^\s*```/.test(raw);
    if (fenceBuf !== null) {
      if (isFence) closeFence(); else fenceBuf.push(raw);
      continue;
    }
    if (isFence) { fenceBuf = []; continue; }
    held.push(raw);
  }
  if (fenceBuf !== null) closeFence();   // unterminated fence: render what we have
  // inline code spans are shielded from the HTML pass the same way (`<|im_start|>`
  // in prose kept its text only by luck); they come back as code spans below
  const spans: string[] = [];
  const shielded = held.join("\n").replace(CODE_SPAN, (m) => { spans.push(m); return `\u0002${spans.length - 1}\u0002`; });
  const src = htmlToMarkdown(shielded).replace(/\u0002(\d+)\u0002/g, (_m, i) => spans[Number(i)] ?? "");

  // inline pass. Generated markup is parked behind tokens the moment it is
  // made, so a later pattern can never match inside it (no nested anchors, no
  // attribute rewritten twice); the tokens are restored at the end, in one pass.
  // one table (one nonce) per render; every inline() expands its own tokens
  const tokens = new TokenTable();
  const inline = (t: string) => {
    const park = (html: string) => tokens.park(html);
    const link = (href: string, text: string, cls?: string) =>
      park(`<a${cls ? ` class="${cls}"` : ""} href="${attr(href)}" target="_blank" rel="noopener noreferrer">${text}</a>`);
    // an image without alt text is named by its file ("Discord button.png" →
    // "Discord button"), the way a reader would identify it
    const nameOf = (img: string) => {
      const file = (img.replace(/&amp;/g, "&").split(/[?#]/)[0].split("/").pop() || "").replace(/\.[A-Za-z0-9]+$/, "");
      let name = file;
      try { name = decodeURIComponent(file); } catch { /* keep the raw name */ }
      return esc(stripControl(name).replace(/[_-]+/g, " ").replace(/[<>&]/g, "").trim()).slice(0, 200) || "image";
    };
    const imageText = (alt: string, img: string, url: string | null, page = false) => {
      const what = alt.trim() || nameOf(img);
      if (!url) return park(`<span class="md-imgstub">${what}</span>`);
      const where = page ? "open link" : url.startsWith(HF + "/") ? "open on Hugging Face" : "open image";
      return link(url, `${what} — ${where}`, "md-imgstub");
    };
    const html = esc(t)
      // code first: what a code span shows is never markup
      .replace(CODE_SPAN, (_m, code) => park(`<code>${code}</code>`))
      // a linked image (badge): one link, to where the badge points
      .replace(LINKED_IMG_RE, (_m, alt, img, href) => {
        const page = resolveCardUrl(href, "page", repoId);
        return page ? imageText(alt, img, page, true) : imageText(alt, img, resolveCardUrl(img, "file", repoId));
      })
      .replace(IMG_RE, (_m, alt, img) => imageText(alt, img, resolveCardUrl(img, "file", repoId)))
      .replace(LINK_RE, (_m, text, href) => {
        // link text that already holds a link (an image link) keeps only that:
        // anchors do not nest
        if (!text || tokens.holdsAnchor(text)) return text;
        const to = resolveCardUrl(href, "page", repoId);
        return to ? link(to, text) : text;
      })
      .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
      .replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    return tokens.expand(html);
  };

  const out: string[] = [];
  let para: string[] = [], list: string[] = [];
  const FENCE_REF = /^\u0000(\d+)\u0000$/;
  const flushP = () => { if (para.length) { out.push(`<p>${para.map(inline).join(" ")}</p>`); para = []; } };
  const flushL = () => { if (list.length) { out.push(`<ul>${list.map((li) => `<li>${inline(li)}</li>`).join("")}</ul>`); list = []; } };
  const cells = (s: string) => {
    let t = s.trim();
    if (t.startsWith("|")) t = t.slice(1);
    if (t.endsWith("|") && !t.endsWith("\\|")) t = t.slice(0, -1);
    return t.split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));
  };
  const lines = src.split("\n");
  for (let i = 0; i < lines.length; i++) {
    const raw = lines[i];
    const line = raw.trimEnd();
    let m: RegExpMatchArray | null;
    // a fence placeholder stands alone on its line — restore the block verbatim
    if ((m = raw.match(FENCE_REF))) {
      flushP(); flushL();
      out.push(`<pre class="md-code">${esc(fences[Number(m[1])] ?? "")}</pre>`);
      continue;
    }
    if (!line.trim()) { flushP(); flushL(); continue; }
    // GFM table: current line has a pipe AND the next line is a --- separator.
    if (line.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) {
      flushP(); flushL();
      // at most MAX_COLS columns, and a row is never padded beyond its own
      // cells: the output stays proportional to the card (third review)
      const allHead = cells(line);
      let hidden = Math.max(0, allHead.length - MAX_COLS);
      const head = allHead.slice(0, MAX_COLS);
      const body: string[][] = [];
      i += 2; // consume header + separator
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
        const r = cells(lines[i]);
        hidden = Math.max(hidden, r.length - MAX_COLS);
        body.push(r.slice(0, MAX_COLS));
        i++;
      }
      i--; // the for-loop will ++ back
      const th = head.map((c) => `<th>${inline(c)}</th>`).join("");
      const rows = body.map((r) => `<tr>${r.map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`).join("");
      out.push(`<div class="md-table-wrap"><table class="md-table"><thead><tr>${th}</tr></thead><tbody>${rows}</tbody></table></div>`);
      if (hidden > 0) out.push(`<div class="md-table-note">${hidden} more columns not shown</div>`);
      continue;
    }
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(line.trim())) { flushP(); flushL(); out.push("<hr/>"); continue; }
    if ((m = line.match(/^(#{1,6})\s+(.*)$/))) {
      flushP(); flushL();
      const lvl = Math.min(m[1].length + 1, 6);
      out.push(`<h${lvl}>${inline(m[2])}</h${lvl}>`); continue;
    }
    if ((m = line.match(/^\s*(?:[-*+]|\d+\.)\s+(.*)$/))) { flushP(); list.push(m[1]); continue; }
    if (/^\s*>/.test(line)) {
      // one quote for consecutive `>` lines; a `> [!NOTE]` head makes it a callout
      flushP(); flushL();
      const q: string[] = [];
      while (i < lines.length && /^\s*>/.test(lines[i])) { q.push(lines[i].replace(/^\s*>\s?/, "").trimEnd()); i++; }
      i--;
      const head = q.length ? q[0].match(/^\[!(note|tip|important|warning|caution)\]\s*(.*)$/i) : null;
      if (head) q[0] = head[2];
      const paras: string[] = [];
      let cur: string[] = [];
      for (const l of q) {
        if (!l.trim()) { if (cur.length) { paras.push(cur.join(" ")); cur = []; } }
        else cur.push(l);
      }
      if (cur.length) paras.push(cur.join(" "));
      const inner = paras.map((p) => `<p>${inline(p)}</p>`).join("");
      if (head) {
        const kind = head[1].toLowerCase();
        out.push(`<div class="md-callout md-callout-${kind}"><div class="md-callout-title">${CALLOUTS[kind]}</div>${inner}</div>`);
      } else {
        out.push(`<blockquote>${inner}</blockquote>`);
      }
      continue;
    }
    para.push(line);
  }
  flushP(); flushL();
  return out.join("\n");
}
