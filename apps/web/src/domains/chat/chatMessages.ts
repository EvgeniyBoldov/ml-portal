import type { ChatMessage } from '@/shared/api/types';
import type {
  ChatAttachmentRef,
  ChatMessageMeta,
  ChatRagSource,
  ChatTimelineMessage,
} from './types';

export function toAttachments(value: unknown): ChatAttachmentRef[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap(item => {
    if (!item || typeof item !== 'object') return [];
    const raw = item as Record<string, unknown>;
    const artifactId =
      typeof raw.artifact_id === 'string' ? raw.artifact_id : '';
    const fileName = typeof raw.file_name === 'string' ? raw.file_name : '';
    if (!artifactId || !fileName) return [];
    const artifact =
      raw.artifact && typeof raw.artifact === 'object'
        ? (raw.artifact as Record<string, unknown>)
        : undefined;
    const origin =
      artifact?.origin && typeof artifact.origin === 'object'
        ? (artifact.origin as Record<string, unknown>)
        : raw.origin && typeof raw.origin === 'object'
          ? (raw.origin as Record<string, unknown>)
          : undefined;
    const sourceType = origin?.source_type;
    const originKind = origin?.kind;
    const sourceLabel =
      originKind === 'rag_document'
        ? 'RAG'
        : sourceType === 'template_file'
          ? 'Templ'
          : originKind === 'agent_generated' || raw.role === 'generated'
            ? 'Gen'
            : undefined;
    return [
      {
        artifactId,
        fileName,
        downloadUrl:
          typeof raw.download_url === 'string' ? raw.download_url : undefined,
        contentType:
          typeof raw.content_type === 'string' ? raw.content_type : undefined,
        sizeBytes:
          typeof raw.size_bytes === 'number' ? raw.size_bytes : undefined,
        sourceLabel,
      },
    ];
  });
}

export function toRagSources(value: unknown): ChatRagSource[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap(item => {
    if (!item || typeof item !== 'object') return [];
    const raw = item as Record<string, unknown>;
    return [
      {
        ...raw,
        excerpt: typeof raw.excerpt === 'string' ? raw.excerpt : undefined,
        text:
          typeof raw.text === 'string'
            ? raw.text
            : typeof raw.excerpt === 'string'
              ? raw.excerpt
              : undefined,
      } as ChatRagSource,
    ];
  });
}

function toMessageMeta(value: unknown): ChatMessageMeta | undefined {
  if (!value || typeof value !== 'object') return undefined;
  const raw = value as Record<string, unknown>;
  const meta: ChatMessageMeta = {
    attachments: toAttachments(raw.attachments),
    ragSources: toRagSources(raw.rag_sources),
    runtimeRunId:
      typeof raw.runtime_run_id === 'string' ? raw.runtime_run_id : undefined,
  };
  return meta.attachments?.length ||
    meta.ragSources?.length ||
    meta.runtimeRunId
    ? meta
    : undefined;
}

export function toRenderableMessage(
  message: ChatMessage
): ChatTimelineMessage | null {
  if (message.role !== 'user' && message.role !== 'assistant') return null;
  const status = message.meta?.runtime_status;
  return {
    id: message.id,
    role: message.role,
    content:
      typeof message.content === 'string'
        ? message.content
        : String(message.content ?? ''),
    createdAt: message.created_at ?? new Date().toISOString(),
    outcome:
      status === 'cancelled' || status === 'failed' || status === 'partial'
        ? status
        : undefined,
    errorCode:
      typeof message.meta?.runtime_error_code === 'string'
        ? message.meta.runtime_error_code
        : undefined,
    meta: toMessageMeta(message.meta),
  };
}
