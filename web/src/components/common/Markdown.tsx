import { isValidElement, memo, type ReactNode } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { CopyButton } from "@/components/common/CopyButton";
import { cn } from "@/lib/utils";
import { setCiteHot } from "@/lib/citeHot";
import { splitMarkdownBlocks } from "@/lib/markdownBlocks";

// Inline citation chips: `linkifyCitationMarkers` rewrites answer markers into
// `[n](#cite-<messageId>-<item_id>)`; here we render that sentinel href as a
// numbered chip (`.cite-chip`) that scrolls to (and briefly flashes) the
// matching source card, and lights it while hovered — keeping the reader in the
// conversation instead of navigating away.
const CITE_PREFIX = "#cite-";

/** Scroll a Source card into view and replay its highlight animation. */
function flashCitation(anchorId: string): void {
  const el = document.getElementById(anchorId);
  if (!el) return;
  el.scrollIntoView({ behavior: "smooth", block: "center" });
  el.classList.remove("cite-flash");
  void el.offsetWidth; // force reflow so the animation restarts on repeat clicks
  el.classList.add("cite-flash");
}

/** Flatten a markdown node's children into plain text (for the copy button). */
function nodeText(node: ReactNode): string {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(nodeText).join("");
  if (isValidElement(node)) {
    return nodeText((node.props as { children?: ReactNode }).children);
  }
  return "";
}

/** A fenced code block with a language label and a hover copy button. */
function CodeBlock({ children }: { children?: ReactNode }) {
  const codeEl = isValidElement(children) ? children : null;
  const className =
    (codeEl?.props as { className?: string } | undefined)?.className ?? "";
  const lang = /language-(\w+)/.exec(className)?.[1] ?? "";
  const code = nodeText(children).replace(/\n$/, "");

  return (
    <div className="group/code relative my-4 overflow-hidden rounded-[10px] border border-border bg-surface">
      <div className="flex items-center justify-between border-b border-border bg-surface-2/50 px-3 py-1.5">
        <span className="font-mono text-[11px] uppercase tracking-wide text-fg-subtle">
          {lang || "code"}
        </span>
        <CopyButton
          text={code}
          size="icon-sm"
          className="-my-1 size-7 opacity-0 transition-opacity group-hover/code:opacity-100"
        />
      </div>
      <pre className="overflow-x-auto p-4">{children}</pre>
    </div>
  );
}

const components: Components = {
  a({ href, children, title }) {
    if (href?.startsWith(CITE_PREFIX)) {
      return (
        <a
          href={href}
          onClick={(e) => {
            e.preventDefault();
            flashCitation(href.slice(1));
          }}
          onMouseEnter={() => setCiteHot(href.slice(1), true)}
          onMouseLeave={() => setCiteHot(href.slice(1), false)}
          className="cite-chip"
        >
          {children}
        </a>
      );
    }
    return (
      <a href={href} title={title} target="_blank" rel="noreferrer">
        {children}
      </a>
    );
  },
  // Fenced blocks render through `pre`; inline `code` keeps the default styling.
  pre({ children }) {
    return <CodeBlock>{children}</CodeBlock>;
  },
};

const remarkPlugins = [remarkGfm];

/** One separately parsed piece. Adds no element of its own. */
const Block = memo(function Block({ text }: { text: string }) {
  return (
    <ReactMarkdown remarkPlugins={remarkPlugins} components={components}>
      {text}
    </ReactMarkdown>
  );
});

/**
 * Markdown renderer with prose styling tuned to the design tokens.
 * Reading column is capped to ~70ch by the caller (Reader); we just style runs.
 * Memoized: parsing is the expensive part, and a streaming answer re-renders
 * its finished text and reasoning blocks along with the one still growing.
 * `streaming`: the text is still growing, so parse it block by block and only
 * redo the last one.
 */
export const Markdown = memo(function Markdown({
  children,
  className,
  streaming = false,
}: {
  children: string;
  className?: string;
  streaming?: boolean;
}) {
  return (
    <div
      className={cn(
        "max-w-none text-[16px] leading-[26px] text-fg/90",
        "[&_h1]:mt-8 [&_h1]:mb-3 [&_h1]:font-display [&_h1]:text-[22px] [&_h1]:font-semibold [&_h1]:text-fg",
        "[&_h2]:mt-7 [&_h2]:mb-2 [&_h2]:font-display [&_h2]:text-[18px] [&_h2]:font-semibold [&_h2]:text-fg",
        "[&_h3]:mt-6 [&_h3]:mb-2 [&_h3]:font-display [&_h3]:text-[16px] [&_h3]:font-semibold [&_h3]:text-fg",
        // h4–h6: below h3 in weight, not just bold text — answers use `####` for
        // sub-sections (one per pick, per option…).
        "[&_h4]:mt-5 [&_h4]:mb-1.5 [&_h4]:text-[15px] [&_h4]:font-semibold [&_h4]:text-fg",
        "[&_h5]:mt-4 [&_h5]:mb-1 [&_h5]:text-[14px] [&_h5]:font-semibold [&_h5]:text-fg-muted",
        "[&_h6]:mt-4 [&_h6]:mb-1 [&_h6]:text-[13px] [&_h6]:font-semibold [&_h6]:uppercase [&_h6]:tracking-wide [&_h6]:text-fg-muted",
        "[&_p]:my-3 [&_ul]:my-3 [&_ol]:my-3 [&_li]:my-1",
        "[&_ul]:list-disc [&_ul]:pl-5 [&_ol]:list-decimal [&_ol]:pl-5",
        // Nested lists: a different bullet per level and tight spacing, so the
        // hierarchy reads at a glance (and a sub-list hugs its parent item).
        "[&_ul_ul]:list-[circle] [&_ul_ul_ul]:list-[square] [&_li>ul]:my-1 [&_li>ol]:my-1",
        "[&_strong]:font-semibold [&_strong]:text-fg",
        "[&_a]:text-ui-link [&_a]:underline [&_a]:underline-offset-2 hover:[&_a]:text-fg",
        "[&_blockquote]:border-l-2 [&_blockquote]:border-ui-tint-border [&_blockquote]:pl-4 [&_blockquote]:text-fg-muted [&_blockquote]:italic",
        "[&_code]:rounded [&_code]:bg-surface-2 [&_code]:px-1.5 [&_code]:py-0.5 [&_code]:font-mono [&_code]:text-[13px]",
        // Fenced blocks own their chrome (see `CodeBlock`); only the inner `pre`
        // needs horizontal scroll + a transparent `code` child.
        "[&_pre_code]:bg-transparent [&_pre_code]:p-0 [&_pre_code]:text-[13px]",
        "[&_hr]:my-6 [&_hr]:border-border",
        "[&_table]:my-4 [&_table]:w-full [&_th]:border-b [&_th]:border-border [&_th]:px-2 [&_th]:py-1 [&_th]:text-left [&_td]:border-b [&_td]:border-border [&_td]:px-2 [&_td]:py-1",
        className,
      )}
    >
      {(streaming ? splitMarkdownBlocks(children) : [children]).map((text, i) => (
        <Block key={i} text={text} />
      ))}
    </div>
  );
});
