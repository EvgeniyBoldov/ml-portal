"""Health check adapters for different system components."""
from __future__ import annotations

import time
import inspect

from app.models.model_registry import Model
from app.models.tool_instance import ToolInstance
from app.services.credential_service import CredentialService
from app.services.health.base import HealthCheckAdapter, HealthProbeResult, HealthStatus
from app.services.mcp_direct_auth import is_direct_mcp_provider, transport_auth_headers
from app.services.mcp_jsonrpc_client import mcp_initialize
from app.adapters.interfaces.embeddings import EmbeddingInterface
from app.adapters.embeddings import EmbeddingServiceFactory
from app.adapters.interfaces.llm import LLMClient
from app.adapters.interfaces.llm import LLMProviderError
from app.core.logging import get_logger

logger = get_logger(__name__)


class MCPHealthAdapter(HealthCheckAdapter):
    """Health check adapter for MCP connectors."""

    def __init__(self, session=None):
        self._session = session

    async def _direct_auth_headers(self, target: ToolInstance) -> dict:
        """Transport auth headers for a direct-mode MCP provider.

        Health probes are platform-level operations outside any chat run, so
        only the static provider credential applies here; per-run header
        credentials are chat-scoped and attached by the runtime executor.
        """
        if not is_direct_mcp_provider(target) or self._session is None:
            return {}

        cred_service = CredentialService(self._session)
        creds = await cred_service.resolve_credentials(
            instance_id=target.id, strategy="PLATFORM_FIRST",
        )
        if creds is None:
            logger.warning(
                "mcp_direct_provider_credential_missing provider=%s provider_instance_id=%s",
                target.slug, target.id,
            )
            return {}
        return transport_auth_headers(creds.auth_type, creds.payload)

    async def probe(self, target: ToolInstance) -> HealthProbeResult:
        """Probe MCP connector using initialize call."""
        if not target.url:
            return HealthProbeResult(
                status=HealthStatus.UNHEALTHY,
                error="MCP connector has no URL configured"
            )
        
        start_time = time.time()
        
        try:
            # Use MCP initialize to check connectivity. Direct-mode providers
            # require transport auth (Authorization) on initialize as well.
            auth_headers = await self._direct_auth_headers(target)
            session_id = await mcp_initialize(
                provider_url=target.url,
                timeout_s=10,
                auth_headers=auth_headers or None,
            )
            
            latency_ms = int((time.time() - start_time) * 1000)
            
            if session_id:
                return HealthProbeResult(
                    status=HealthStatus.HEALTHY,
                    latency_ms=latency_ms,
                    details={
                        "mcp_session_id_prefix": str(session_id)[:8],
                    }
                )
            else:
                return HealthProbeResult(
                    status=HealthStatus.UNHEALTHY,
                    latency_ms=latency_ms,
                    error="Invalid response from MCP server"
                )
                
        except Exception as e:
            latency_ms = int((time.time() - start_time) * 1000)
            logger.warning(f"MCP health check failed for {target.slug}: {e}")
            return HealthProbeResult(
                status=HealthStatus.UNHEALTHY,
                latency_ms=latency_ms,
                error=str(e)
            )


class EmbeddingHealthAdapter(HealthCheckAdapter):
    """Health check adapter for embedding models."""
    
    def __init__(self):
        self._test_text = "health check"
    
    async def probe(self, target: Model) -> HealthProbeResult:
        """Probe embedding model with minimal request."""
        start_time = time.time()
        
        try:
            # Use existing embedding service factory
            service: EmbeddingInterface = EmbeddingServiceFactory.get_service(target.alias)
            
            # Minimal embedding request
            result = service.embed_text(self._test_text)
            if inspect.isawaitable(result):
                result = await result
            
            latency_ms = int((time.time() - start_time) * 1000)
            
            if result and len(result) > 0:
                return HealthProbeResult(
                    status=HealthStatus.HEALTHY,
                    latency_ms=latency_ms,
                    details={
                        "embedding_dim": len(result),
                        "model": target.alias
                    }
                )
            else:
                return HealthProbeResult(
                    status=HealthStatus.UNHEALTHY,
                    latency_ms=latency_ms,
                    error="Empty embedding response"
                )
                
        except Exception as e:
            latency_ms = int((time.time() - start_time) * 1000)
            logger.warning(f"Embedding health check failed for {target.alias}: {e}")
            return HealthProbeResult(
                status=HealthStatus.UNHEALTHY,
                latency_ms=latency_ms,
                error=str(e)
            )


class RerankHealthAdapter(HealthCheckAdapter):
    """Health check adapter for rerank models."""
    
    def __init__(self):
        self._test_query = "test query"
        self._test_documents = ["test document 1", "test document 2"]
    
    async def probe(self, target: Model) -> HealthProbeResult:
        """Probe rerank model with minimal request."""
        start_time = time.time()
        
        try:
            # For now, use a simple HTTP health check to the rerank endpoint
            # Full rerank functionality requires session and complex setup
            import httpx
            
            if not target.endpoint:
                return HealthProbeResult(
                    status=HealthStatus.UNHEALTHY,
                    error="Rerank model has no endpoint configured"
                )
            
            # Simple health check - try to reach the endpoint
            health_url = f"{target.endpoint.rstrip('/')}/health"
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(health_url)
                
            latency_ms = int((time.time() - start_time) * 1000)
            
            if response.status_code == 200:
                return HealthProbeResult(
                    status=HealthStatus.HEALTHY,
                    latency_ms=latency_ms,
                    details={
                        "model": target.alias,
                        "endpoint": target.endpoint
                    }
                )
            else:
                return HealthProbeResult(
                    status=HealthStatus.UNHEALTHY,
                    latency_ms=latency_ms,
                    error=f"Health check failed with status {response.status_code}"
                )
                
        except Exception as e:
            latency_ms = int((time.time() - start_time) * 1000)
            logger.warning(f"Rerank health check failed for {target.alias}: {e}")
            return HealthProbeResult(
                status=HealthStatus.UNHEALTHY,
                latency_ms=latency_ms,
                error=str(e)
            )


class LLMHealthAdapter(HealthCheckAdapter):
    """Health check adapter for LLM models."""
    
    def __init__(self, llm_client: LLMClient | None = None):
        self._test_messages = [{"role": "user", "content": "hi"}]
        self._llm_client = llm_client
    
    async def probe(self, target: Model) -> HealthProbeResult:
        """Probe LLM model with a short health-check prompt."""
        start_time = time.time()
        
        try:
            if self._llm_client is None:
                from app.core.di import get_llm_client
                self._llm_client = get_llm_client()
            response = await self._llm_client.chat(
                self._test_messages,
                model=str(target.alias),
                params={},
            )
            latency_ms = int((time.time() - start_time) * 1000)
            if response:
                return HealthProbeResult(
                    status=HealthStatus.HEALTHY,
                    latency_ms=latency_ms,
                    details={
                        "model": target.alias,
                        "provider_model": response.get("model"),
                    }
                )
            return HealthProbeResult(status=HealthStatus.UNHEALTHY, latency_ms=latency_ms, error="Empty LLM response")
        except LLMProviderError as exc:
            return HealthProbeResult(
                status=HealthStatus.UNHEALTHY,
                latency_ms=int((time.time() - start_time) * 1000),
                error=exc.safe_message,
                details={"error_code": exc.code.value, "status_code": exc.status_code},
            )
        except Exception as e:
            latency_ms = int((time.time() - start_time) * 1000)
            logger.warning(f"LLM health check failed for {target.alias}: {e}")
            return HealthProbeResult(
                status=HealthStatus.UNHEALTHY,
                latency_ms=latency_ms,
                error=str(e)
            )
