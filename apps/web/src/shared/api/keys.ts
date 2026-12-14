/**
 * Query key factory for TanStack Query
 * Centralized query keys prevent hardcoding and ensure consistency
 *
 * Usage:
 * - useQuery({ queryKey: qk.collections.appList({ active_only: true }) })
 * - queryClient.invalidateQueries({ queryKey: qk.collections.all() })
 */

export const qk = {
  sandbox: {
    resultMetadata: (sessionId: string, runId: string, resultId: string) =>
      ['sandbox', 'result', sessionId, runId, resultId, 'metadata'] as const,
    resultPage: (
      sessionId: string,
      runId: string,
      resultId: string,
      offset: number,
      revision: number
    ) =>
      [
        'sandbox',
        'result',
        sessionId,
        runId,
        resultId,
        'page',
        offset,
        revision,
      ] as const,
    sessions: {
      all: () => ['sandbox', 'sessions'] as const,
      list: (params?: { status?: string }) =>
        ['sandbox', 'sessions', 'list', params] as const,
      detail: (id: string) => ['sandbox', 'sessions', id] as const,
    },
    branches: {
      list: (sessionId: string) => ['sandbox', 'branches', sessionId] as const,
    },
    branchOverrides: {
      list: (sessionId: string, branchId: string) =>
        ['sandbox', 'branch-overrides', sessionId, branchId] as const,
    },
    branchMemory: (sessionId: string, branchId: string) =>
      ['sandbox', 'branch-memory', sessionId, branchId] as const,
    runs: {
      list: (sessionId: string, branchId?: string) =>
        ['sandbox', 'runs', sessionId, branchId ?? 'all'] as const,
      detail: (sessionId: string, runId: string) =>
        ['sandbox', 'runs', sessionId, runId] as const,
    },
    catalog: {
      detail: (sessionId: string) => ['sandbox', 'catalog', sessionId] as const,
    },
  },
  admin: {
    all: () => ['admin'] as const,
    externalRequest: (id: string) =>
      ['admin', 'external-requests', id] as const,
    externalRequests: (limit: number, offset: number) =>
      ['admin', 'external-requests', limit, offset] as const,
    dashboard: (days: 1 | 7 | 30) => ['admin', 'dashboard', days] as const,
    glossary: {
      all: () => ['admin', 'glossary'] as const,
      detail: (id: string) => ['admin', 'glossary', id] as const,
    },
    memory: {
      all: () => ['admin', 'memory'] as const,
      candidate: (id: string) => ['admin', 'memory', 'candidate', id] as const,
      item: (id: string) => ['admin', 'memory', 'item', id] as const,
      scopes: () => ['admin', 'memory', 'scopes'] as const,
      longMemoryDocuments: (params?: {
        query?: string;
        scope_key?: string;
        status?: string;
        limit?: number;
        offset?: number;
      }) => ['admin', 'memory', 'long-memory', 'documents', params] as const,
      longMemoryDocument: (id: string) =>
        ['admin', 'memory', 'long-memory', 'documents', id] as const,
      longMemoryDocumentTriples: (id: string, offset: number) =>
        [
          'admin',
          'memory',
          'long-memory',
          'documents',
          id,
          'triples',
          offset,
        ] as const,
      termCatalog: () => ['admin', 'memory', 'term-catalog'] as const,
      review: () => ['admin', 'memory', 'staging-review'] as const,
      candidateEvidence: (id: string) =>
        ['admin', 'memory', 'candidate-evidence', id] as const,
      scopeProposals: () => ['admin', 'memory', 'scope-proposals'] as const,
    },
    users: {
      all: () => ['admin', 'users'] as const,
      list: (params?: { page?: number; q?: string; limit?: number }) =>
        ['admin', 'users', 'list', params] as const,
      detail: (id: string) => ['admin', 'users', id] as const,
      facts: (id: string) => ['admin', 'users', id, 'facts'] as const,
    },
    tenants: {
      all: () => ['admin', 'tenants'] as const,
      list: (params?: {
        page?: number;
        size?: number;
        search?: string;
        include_deprecated?: boolean;
        is_active?: boolean;
      }) => ['admin', 'tenants', 'list', params] as const,
      detail: (id: string) => ['admin', 'tenants', id] as const,
      facts: (id: string) => ['admin', 'tenants', id, 'facts'] as const,
    },
    models: {
      all: () => ['admin', 'models'] as const,
      list: (params?: {
        page?: number;
        size?: number;
        type?: string;
        enabled_only?: boolean;
        status?: string;
        search?: string;
      }) => ['admin', 'models', 'list', params] as const,
      detail: (id: string) => ['admin', 'models', id] as const,
      embeddingUsage: (id: string) =>
        ['admin', 'models', id, 'embedding-usage'] as const,
      longMemoryEncoderRebuild: () =>
        ['admin', 'models', 'long-memory-encoder-rebuild'] as const,
    },
    orchestration: {
      all: () => ['admin', 'orchestration'] as const,
      settings: () => ['admin', 'orchestration', 'settings'] as const,
    },
    systemLlmRoles: {
      all: () => ['admin', 'system-llm-roles'] as const,
      active: (
        role:
          | 'planner'
          | 'turn_preflight'
          | 'memory'
          | 'synthesizer'
          | 'fact_extractor'
          | 'fact_compactor'
          | 'document_memory_extractor'
          | 'chat_context_compactor'
      ) => ['admin', 'system-llm-roles', 'active', role] as const,
    },
    audit: (params?: {
      page?: number;
      page_size?: number;
      user_id?: string;
      action?: string;
      status?: string;
      from_date?: string;
      to_date?: string;
    }) => ['admin', 'audit', params] as const,
  },
  agents: {
    all: () => ['agents'] as const,
    list: (params?: { q?: string; limit?: number }) =>
      ['agents', 'list', params] as const,
    detail: (slug: string) => ['agents', 'detail', slug] as const,
    versions: (slug: string) => ['agents', 'versions', slug] as const,
    version: (slug: string, version: number) =>
      ['agents', 'version', slug, version] as const,
  },
  discoveredTools: {
    all: () => ['discovered-tools'] as const,
    list: (params?: {
      source?: string;
      domain?: string;
      is_active?: boolean;
    }) => ['discovered-tools', 'list', params] as const,
    detail: (id: string) => ['discovered-tools', 'detail', id] as const,
  },
  prompts: {
    all: () => ['prompts'] as const,
    list: (params?: { type?: string; q?: string }) =>
      ['prompts', 'list', params] as const,
    detail: (slug: string) => ['prompts', 'detail', slug] as const,
    versions: (slug: string) => ['prompts', 'versions', slug] as const,
    version: (slug: string, version: number) =>
      ['prompts', 'version', slug, version] as const,
    agents: (slug: string) => ['prompts', 'agents', slug] as const,
  },
  tools: {
    all: () => ['tools'] as const,
    list: (params?: { q?: string }) => ['tools', 'list', params] as const,
    detail: (id: string) => ['tools', 'detail', id] as const,
  },
  toolInstances: {
    all: () => ['connectors'] as const,
    list: (params?: {
      is_active?: boolean;
      instance_kind?: string;
      connector_type?: string;
      connector_subtype?: string;
      placement?: string;
      limit?: number;
      skip?: number;
    }) => ['connectors', 'list', params] as const,
    detail: (id: string) => ['connectors', 'detail', id] as const,
  },
  assignmentIntegrations: {
    subjects: ['assignment-integrations', 'subjects'] as const,
    tokens: ['assignment-integrations', 'tokens'] as const,
  },
  credentials: {
    all: () => ['credentials'] as const,
    list: (params?: Record<string, unknown>) =>
      ['credentials', 'list', params] as const,
    detail: (id: string) => ['credentials', 'detail', id] as const,
  },
  profile: {
    all: () => ['profile'] as const,
    detail: () => ['profile', 'me'] as const,
    tokens: () => ['profile', 'tokens'] as const,
    facts: () => ['profile', 'facts'] as const,
    credentials: (level: 'user' | 'tenant') =>
      ['profile', 'credentials', level] as const,
    credentialInstances: () => ['profile', 'credential-instances'] as const,
    tenantManagement: (tenantId: string) =>
      ['profile', 'tenant-management', tenantId] as const,
  },
  rbac: {
    all: () => ['rbac'] as const,
    accessRegister: () => ['rbac', 'access-register'] as const,
    enrichedDetail: (id: string) => ['rbac', 'enriched-detail', id] as const,
    explanation: (params: object) => ['rbac', 'explanation', params] as const,
    enrichedRules: (params?: Record<string, unknown>) =>
      ['rbac', 'enriched-rules', params] as const,
  },
  platform: {
    all: () => ['platform'] as const,
    settings: () => ['platform', 'settings'] as const,
  },
  periodicTasks: {
    all: () => ['periodic-tasks'] as const,
    detail: (slug: string) => ['periodic-tasks', 'detail', slug] as const,
    run: (slug: string, id: string) =>
      ['periodic-tasks', 'run', slug, id] as const,
    list: (params?: { category?: string; is_enabled?: boolean }) =>
      ['periodic-tasks', 'list', params] as const,
  },
  chats: {
    all: () => ['chats'] as const,
    statuses: (userId: string) => ['chats', 'statuses', userId] as const,
    list: (q?: string) => ['chats', 'list', q] as const,
    detail: (id: string) => ['chats', 'detail', id] as const,
    messages: (chatId: string) => ['chats', 'messages', chatId] as const,
    context: (chatId: string) => ['chats', 'context', chatId] as const,
  },
  plans: {
    all: () => ['plans'] as const,
    detail: (id: string) => ['plans', 'detail', id] as const,
    chatPlans: (chatId: string, status?: string) =>
      ['plans', 'chat', chatId, status ?? 'all'] as const,
    runPlans: (runId: string, status?: string) =>
      ['plans', 'run', runId, status ?? 'all'] as const,
  },
  memory: {
    scopeCatalog: () => ['memory', 'scope-catalog'] as const,
  },
  collections: {
    all: () => ['collections'] as const,
    appList: (params?: { active_only?: boolean; tenant_id?: string }) =>
      ['collections', 'app-list', params] as const,
    workspaces: () => ['collections', 'workspaces'] as const,
    adminList: (params?: {
      page?: number;
      size?: number;
      tenant_id?: string;
      is_active?: boolean;
      include_deprecated?: boolean;
      search?: string;
    }) => ['collections', 'admin-list', params] as const,
    presets: () => ['collections', 'type-presets'] as const,
    detail: (slug: string, tenantId?: string) =>
      ['collections', 'detail', slug, tenantId ?? 'default'] as const,
    versions: (id: string) => ['collections', 'versions', id] as const,
    version: (id: string, version: number) =>
      ['collections', 'version', id, version] as const,
    data: (
      slug: string,
      params?: {
        limit?: number;
        offset?: number;
        search?: string;
        tenant_id?: string;
      }
    ) => ['collections', 'data', slug, params] as const,
    documentsRoot: (id: string) => ['collections', 'documents', id] as const,
    documents: (
      id: string,
      params?: {
        page?: number;
        size?: number;
        status?: string;
        query?: string;
        tenant_id?: string;
      }
    ) => ['collections', 'documents', id, params] as const,
    templates: (
      id: string,
      params?: {
        page?: number;
        size?: number;
        query?: string;
        tenant_id?: string;
      }
    ) => ['collections', 'templates', id, params] as const,
    templatesRoot: (id: string) => ['collections', 'templates', id] as const,
    documentStatus: (id: string, tenantId?: string) =>
      ['collections', 'doc-status', id, tenantId ?? 'default'] as const,
    documentGraph: (collectionId: string, documentId: string) =>
      ['collections', 'document-graph', collectionId, documentId] as const,
    documentUploadPolicy: () =>
      ['collections', 'document-upload-policy'] as const,
    templateStatus: (collectionId: string, rowId: string, tenantId?: string) =>
      [
        'collections',
        'template-status',
        collectionId,
        rowId,
        tenantId ?? 'default',
      ] as const,
    glossaryAll: () => ['collections', 'glossary', 'overview'] as const,
    glossaryOverview: (params?: Record<string, unknown>) =>
      ['collections', 'glossary', 'overview', params] as const,
  },
  auth: {
    me: () => ['auth', 'me'] as const,
  },
};
