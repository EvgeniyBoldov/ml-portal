# Import all models to ensure they are registered with SQLAlchemy
from app.models.base import Base
from app.models.audit_log import AuditLog
from .user import Users
from .tenant import Tenants, UserTenants
from .chat import Chats, ChatMessages
from .chat_attachment import ChatAttachment
from .chat_artifact_reference import ChatArtifactReference
from .rag import RAGDocument, RAGChunk
from .rag_ingest import (
    Source, Chunk, EmbStatus, RAGStatus, DocumentCollectionMembership,
    RAGIngestRun, RAGIngestOutbox, RAGIngestStageRun, RAGIngestStageOutbox,
)
from .template_analysis_status import TemplateAnalysisStatus
from .model_registry import ModelRegistry
from .events import EventOutbox
from .memory import MemoryFinalizeOutbox
from .prompt import Prompt, PromptVersion, PromptStatus
from .tool import Tool
from .tool_instance import ToolInstance, InstanceKind, InstancePlacement
from .tool_release import ToolBackendRelease, ToolRelease, ToolReleaseStatus
from .agent import Agent
from .agent_version import AgentVersion, AgentVersionStatus
from .api_token import ApiToken
from .auth_refresh_session import AuthRefreshSession
from .collection import (
    Collection,
    CollectionSchema,
    CollectionVersion,
    CollectionVersionStatus,
    CollectionType,
    CollectionStatus,
    FieldCategory,
    FieldType,
)
from .credential_set import Credential, AuthType
from .rbac import RbacRule, RbacLevel, ResourceType, RbacEffect
from .platform_settings import PlatformSettings
from .orchestration_settings import OrchestrationSettings
from .system_llm_role import SystemLLMRole, SystemLLMRoleType, RetryBackoffType
from .chat_summary import ChatSummary
from .chat_turn import ChatTurn
from .platform_usage import PlatformUsage, PlatformUsageCoverage
from .chat_memory import ChatMemoryItem
from .chat_context_head import ChatContextHead
from .sandbox import SandboxSession, SandboxOverride, SandboxRun
from .discovered_tool import DiscoveredTool
from .memory import Fact, FactScope, FactSource, DialogueSummary
from .memory import FactObservation, FactStatus, MemoryClaim, MemoryItem, MemoryItemSource, MemoryItemEvaluation, MemoryRelation
from .memory_scope import MemoryScope, MemoryCandidateScope, MemoryClaimScope, DocumentMemoryScope, MemoryScopeGlossaryTerm
from .project import Project
from .knowledge_entity import KnowledgeEntity, KnowledgeEntitySource
from .document_memory_staging import (
    DocumentMemorySnapshot,
    DocumentMemoryExtractionAttempt,
    MemoryExtractionCandidate,
    MemoryCandidateProjectBinding,
    GlossaryTerm,
    MemoryConflictCase,
    MemoryConflictMember,
    MemoryCandidateDecision,
    MemoryScopeProposal,
    MemoryCandidateScopeProposal,
)
from .execution_limit import (
    ActorExecutionLimit,
    ActorExecutionLimitScope,
    RuntimeExecutionLimits,
)
from .periodic_task import PeriodicTask, PeriodicTaskRun
from .runtime_observability import RuntimeExecutionEvent, RuntimeEventSequence
from .runtime_plan import (
    RuntimeNeedBinding, RuntimePause, RuntimePlan, RuntimePlanIteration,
    RuntimePlanTask, RuntimeTaskAttempt, RuntimeToolResult, RuntimeTaskDependency, RuntimeTaskNeed,
    RuntimeTaskResolution,
)
from .durable_runtime import (
    DurableRuntimeCommand, DurableRuntimeEvent, DurableRuntimePause,
    DurableRuntimeRun, DurableRuntimeSegment,
)

__all__ = [
    "Base",
    "AuditLog",
    "Users",
    "Tenants",
    "UserTenants",
    "Chats",
    "ChatMessages",
    "ChatAttachment",
    "ChatArtifactReference",
    "RAGDocument",
    "RAGChunk",
    "Source",
    "Chunk",
    "EmbStatus",
    "RAGStatus",
    "DocumentCollectionMembership",
    "RAGIngestRun",
    "RAGIngestOutbox",
    "RAGIngestStageRun",
    "RAGIngestStageOutbox",
    "TemplateAnalysisStatus",
    "ModelRegistry",
    "EventOutbox",
    "MemoryFinalizeOutbox",
    "Prompt",
    "PromptVersion",
    "PromptStatus",
    "Tool",
    "ToolInstance",
    "ToolBackendRelease",
    "ToolRelease",
    "ToolReleaseStatus",
    "Agent",
    "AgentVersion",
    "AgentVersionStatus",
    "ApiToken",
    "AuthRefreshSession",
    "Collection",
    "CollectionSchema",
    "CollectionVersion",
    "CollectionVersionStatus",
    "CollectionType",
    "CollectionStatus",
    "FieldCategory",
    "FieldType",
    "Credential",
    "AuthType",
    "RbacRule",
    "RbacLevel",
    "ResourceType",
    "RbacEffect",
    "PlatformSettings",
    "OrchestrationSettings",
    "SystemLLMRole",
    "SystemLLMRoleType", 
    "RetryBackoffType",
    "ChatSummary",
    "ChatTurn",
    "ChatMemoryItem",
    "ChatContextHead",
    "SandboxSession",
    "SandboxOverride",
    "SandboxRun",
    "DiscoveredTool",
    "Fact",
    "FactScope",
    "FactSource",
    "DialogueSummary",
    "FactObservation",
    "FactStatus",
    "MemoryItem",
    "MemoryClaim",
    "MemoryItemSource",
    "MemoryItemEvaluation",
    "MemoryRelation",
    "MemoryScope",
    "MemoryCandidateScope",
    "MemoryClaimScope",
    "DocumentMemoryScope",
    "MemoryScopeGlossaryTerm",
    "Project",
    "KnowledgeEntity",
    "KnowledgeEntitySource",
    "DocumentMemorySnapshot",
    "DocumentMemoryExtractionAttempt",
    "MemoryExtractionCandidate",
    "MemoryCandidateProjectBinding",
    "GlossaryTerm",
    "MemoryConflictCase",
    "MemoryConflictMember",
    "MemoryCandidateDecision",
    "MemoryScopeProposal",
    "MemoryCandidateScopeProposal",
    "ActorExecutionLimit",
    "ActorExecutionLimitScope",
    "RuntimeExecutionLimits",
    "PeriodicTask",
    "RunCredential",
    "RuntimeExecutionEvent",
    "RuntimeEventSequence",
    "RuntimePlan",
    "RuntimePlanIteration",
    "RuntimePlanTask",
    "RuntimeTaskDependency",
    "RuntimeTaskNeed",
    "RuntimeNeedBinding",
    "RuntimeTaskResolution",
    "RuntimeTaskAttempt", "RuntimeToolResult",
    "RuntimePause",
]

from .long_memory_document import LongMemoryDocumentOperation
from .runtime_context import ChatArtifactRepresentation, RuntimeRunContext
from .shadow_invocation import ShadowInvocation
from .shadow_execution_guard import ShadowExecutionGuard
from .run_credential import RunCredential

from .external_assignment_identity import ExternalAssignmentIdentity
from .assignment_integration import AssignmentIntegration, AssignmentIntegrationToken
