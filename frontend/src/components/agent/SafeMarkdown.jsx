import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { ExternalLink } from '../icons';

/*
 * Markdown the agent wrote, which may quote a target's pages. Ported from the
 * SaaS conversation kit (components/conversation/Markdown.tsx):
 *  - raw HTML is never rendered: react-markdown turns it into text;
 *  - an image would load from the reader's browser, a beacon on someone
 *    else's server: it becomes a link;
 *  - links open in a new tab, without referrer, and unsafe URLs
 *    (javascript:…) are dropped by react-markdown's urlTransform.
 */
const LINK = 'text-primary-700 dark:text-primary-400 underline underline-offset-2 decoration-primary-300 dark:decoration-primary-700 break-words';

const components = {
  img: ({ src, alt }) => (typeof src === 'string' && src ? (
    <a href={src} target="_blank" rel="noopener noreferrer nofollow" className={`${LINK} inline-flex items-center gap-0.5`} title={src}>
      {alt ? `Image: ${alt}` : 'Image'}
      <ExternalLink className="w-3 h-3" aria-hidden />
    </a>
  ) : (
    <span>{alt || ''}</span>
  )),
  a: ({ href, children }) => (
    <a href={href} target="_blank" rel="noopener noreferrer nofollow" className={LINK}>{children}</a>
  ),
  p: ({ children }) => <p className="my-1.5">{children}</p>,
  ul: ({ children }) => <ul className="my-1.5 list-disc pl-5 space-y-0.5">{children}</ul>,
  ol: ({ children }) => <ol className="my-1.5 list-decimal pl-5 space-y-0.5">{children}</ol>,
  li: ({ children }) => <li className="pl-0.5">{children}</li>,
  h1: ({ children }) => <h3 className="mt-3 mb-1 text-sm font-semibold text-neutral-900 dark:text-neutral-100">{children}</h3>,
  h2: ({ children }) => <h3 className="mt-3 mb-1 text-sm font-semibold text-neutral-900 dark:text-neutral-100">{children}</h3>,
  h3: ({ children }) => <h4 className="mt-2 mb-1 text-sm font-medium text-neutral-900 dark:text-neutral-100">{children}</h4>,
  h4: ({ children }) => <h4 className="mt-2 mb-1 text-sm font-medium text-neutral-900 dark:text-neutral-100">{children}</h4>,
  strong: ({ children }) => <strong className="font-semibold text-neutral-900 dark:text-neutral-100">{children}</strong>,
  blockquote: ({ children }) => (
    <blockquote className="my-1.5 border-l-2 border-neutral-300 dark:border-neutral-600 pl-3 text-neutral-500 dark:text-neutral-400">{children}</blockquote>
  ),
  hr: () => <hr className="my-3 border-neutral-200 dark:border-neutral-700" />,
  pre: ({ children }) => (
    <pre className="my-1.5 overflow-x-auto rounded-md border border-neutral-200 dark:border-neutral-700 bg-neutral-50 dark:bg-neutral-950 px-3 py-2 font-mono text-xs leading-relaxed whitespace-pre-wrap break-words text-neutral-800 dark:text-neutral-200">
      {children}
    </pre>
  ),
  code: ({ children, className }) => {
    const text = String(children ?? '');
    const block = (className || '').includes('language-') || text.includes('\n');
    return block ? (
      <code className="font-mono">{children}</code>
    ) : (
      <code className="rounded bg-neutral-100 dark:bg-neutral-800 px-1 py-0.5 font-mono text-[0.8125rem] text-neutral-800 dark:text-neutral-200">{children}</code>
    );
  },
  table: ({ children }) => (
    <div className="my-2 overflow-x-auto">
      <table className="w-full border-collapse text-xs">{children}</table>
    </div>
  ),
  th: ({ children }) => <th className="border-b border-neutral-200 dark:border-neutral-700 px-2 py-1 text-left font-medium text-neutral-500 dark:text-neutral-400">{children}</th>,
  td: ({ children }) => <td className="border-b border-neutral-100 dark:border-neutral-800 px-2 py-1 align-top">{children}</td>,
};

const SafeMarkdown = ({ children, className = '' }) => (
  <div className={`text-sm leading-relaxed break-words text-neutral-800 dark:text-neutral-200 [&>*:first-child]:mt-0 [&>*:last-child]:mb-0 ${className}`}>
    <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>
      {String(children ?? '')}
    </ReactMarkdown>
  </div>
);

export default SafeMarkdown;
