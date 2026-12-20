import { useState, type MouseEvent } from 'react';
import { AlertTriangle, CheckCircle2, FileText, Paperclip } from 'lucide-react';
import DOMPurify from 'dompurify';
import { Marked } from 'marked';
import type { Message, MessageSources, SourcePassage } from '../../types';
import { LogoMark } from '../ui/Logo';
import ToolLine from './ToolLine';

interface MessageBubbleProps {
    message: Message;
    isStreaming?: boolean;
}

const markdownParser = new Marked({
    gfm: true,
    breaks: true,
});

type MessageAttachment = NonNullable<Message['attachments']>[number];

const CITE_TAG = /\[#([0-9a-f]{6})\]/g;

/** Turn [#a3f91c] tags into numbered superscripts. Unknown tags (still streaming, or not verified)
 * become a neutral marker rather than raw text. */
function withCitationMarks(content: string, sources: SourcePassage[]): string {
    const numberById = new Map(sources.map((s) => [s.id, s.n]));
    return content.replace(CITE_TAG, (_tag, id: string) => {
        const n = numberById.get(id);
        return n
            ? `<sup class="cite" data-cite="${n}" title="Source ${n}">${n}</sup>`
            : '<sup class="cite cite-unknown" title="Source">•</sup>';
    });
}

export default function MessageBubble({ message }: MessageBubbleProps) {
    const isAi = message.role === 'assistant';
    const attachments = message.attachments ?? [];
    const toolCalls = message.tool_calls ?? [];

    const checked = message.sources ?? null;
    const cited = checked?.sources ?? [];
    const [openSource, setOpenSource] = useState<number | null>(null);

    // Older messages only have file names collected from tool calls.
    const legacySources = checked ? [] : toolCalls
        .filter((t) => Boolean(t?.citations?.length))
        .map((t) => ({ name: String(t?.name ?? ''), citations: (t.citations ?? []).map(String) }));

    const sanitizedHtml = isAi && message.content
        ? DOMPurify.sanitize(markdownParser.parse(withCitationMarks(message.content, cited)) as string, { USE_PROFILES: { html: true } })
        : '';

    const onContentClick = (event: MouseEvent<HTMLDivElement>) => {
        const mark = (event.target as HTMLElement).closest('sup.cite[data-cite]');
        if (mark) setOpenSource(Number(mark.getAttribute('data-cite')));
    };

    if (!isAi) {
        return (
            <div className="flex justify-end mb-8 rise-in">
                <div className="flex max-w-[85%] flex-col items-end gap-2">
                    {attachments.length > 0 && (
                        <div className="flex flex-wrap justify-end gap-2">
                            {attachments.map((a) => <AttachmentPreview key={a.id} attachment={a} />)}
                        </div>
                    )}
                    {message.content && (
                        <div className="rounded-2xl rounded-br-md border border-primary/15 bg-highlight px-4 py-2.5 text-[15px] leading-relaxed text-foreground whitespace-pre-wrap break-words">
                            {message.content}
                        </div>
                    )}
                </div>
            </div>
        );
    }

    return (
        <div className="flex gap-4 mb-8">
            <LogoMark className="w-7 h-7 shrink-0 mt-0.5" />
            <div className="min-w-0 flex-1 space-y-3">
                {toolCalls.length > 0 && (
                    <div className="space-y-1">
                        {toolCalls.map((tool, idx) => <ToolLine key={`${tool.name}-${idx}`} tool={tool} />)}
                    </div>
                )}

                {attachments.length > 0 && (
                    <div className="flex flex-wrap gap-2">
                        {attachments.map((a) => <AttachmentPreview key={a.id} attachment={a} />)}
                    </div>
                )}

                {message.content && (
                    <div className="md pt-0.5" onClick={onContentClick} dangerouslySetInnerHTML={{ __html: sanitizedHtml }} />
                )}

                {checked && <CitationCheck checked={checked} />}

                {cited.length > 0 && (
                    <div className="space-y-1 border-t border-dashed border-border pt-2.5 text-xs text-muted-foreground">
                        <span className="eyebrow">Sources</span>
                        {cited.map((s) => (
                            <details
                                key={s.id}
                                open={openSource === s.n}
                                onToggle={(e) => {
                                    const isOpen = (e.currentTarget as HTMLDetailsElement).open;
                                    if (isOpen !== (openSource === s.n)) setOpenSource(isOpen ? s.n : null);
                                }}
                                className="group"
                            >
                                <summary className="flex cursor-pointer list-none items-baseline gap-2 hover:text-foreground">
                                    <span className="cite-number">{s.n}</span>
                                    <FileText className="h-3 w-3 shrink-0 self-center" />
                                    <span className="truncate">
                                        {s.filename}
                                        {s.pages && <> · {s.pages}</>}
                                        {s.section && <span className="text-muted-foreground/80"> · {s.section}</span>}
                                    </span>
                                </summary>
                                <blockquote className="mt-1.5 mb-2 ml-6 max-h-64 overflow-auto whitespace-pre-wrap rounded-md border border-border bg-muted/40 px-3 py-2 font-mono text-[11px] leading-relaxed text-foreground/90">
                                    {s.text}
                                </blockquote>
                            </details>
                        ))}
                    </div>
                )}

                {legacySources.length > 0 && (
                    <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 border-t border-dashed border-border pt-2.5 text-xs text-muted-foreground">
                        <span className="eyebrow">Sources</span>
                        {legacySources.flatMap((s) =>
                            (s.citations.length ? s.citations.slice(0, 4) : [s.name]).map((c) => (
                                <span key={`${s.name}-${c}`} className="inline-flex items-center gap-1">
                                    <FileText className="w-3 h-3" /> {c}
                                </span>
                            )),
                        )}
                    </div>
                )}
            </div>
        </div>
    );
}

function CitationCheck({ checked }: { checked: MessageSources }) {
    if (checked.status === 'verified') {
        return (
            <p className="flex items-center gap-1.5 text-xs text-success">
                <CheckCircle2 className="h-3.5 w-3.5" /> Checked against your documents
            </p>
        );
    }
    if (checked.status !== 'unverified') return null;
    return (
        <div className="flex gap-2 rounded-lg border border-warning/30 bg-warning/10 px-3 py-2 text-xs text-warning">
            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <div>
                <p className="font-medium">Couldn't verify this answer against your documents. Double-check it before relying on it.</p>
                {checked.problems.length > 0 && (
                    <ul className="mt-1 list-disc pl-4">
                        {checked.problems.map((p) => <li key={p}>{p}</li>)}
                    </ul>
                )}
            </div>
        </div>
    );
}

function AttachmentPreview({ attachment: a }: { attachment: MessageAttachment }) {
    const url = a.local_url || a.url || '';
    const isImage = (a.content_type || '').toLowerCase().startsWith('image/');

    if (isImage && url) {
        return (
            <figure className="max-w-[280px]">
                <img src={url} alt={a.filename} className="rounded-lg border border-border max-h-[240px] object-contain bg-card" />
                <figcaption className="mt-1 text-xs text-muted-foreground truncate">{a.filename}</figcaption>
            </figure>
        );
    }

    return (
        <div className="flex items-center gap-2.5 rounded-lg border border-border bg-card px-3 py-2 max-w-[300px]">
            <Paperclip className="w-4 h-4 shrink-0 text-muted-foreground" />
            <span className="text-sm text-foreground truncate">{a.filename}</span>
        </div>
    );
}
