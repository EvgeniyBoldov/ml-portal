"""Unit tests for health check adapters."""
from __future__ import annotations

from uuid import uuid4

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.model_registry import Model
from app.models.tool_instance import ToolInstance
from app.services.health.base import HealthStatus
from app.services.mcp_jsonrpc_client import MCPInitialization
from app.services.health.adapters import (
    MCPHealthAdapter,
    EmbeddingHealthAdapter,
    RerankHealthAdapter,
    LLMHealthAdapter,
)


class TestMCPHealthAdapter:
    """Test cases for MCP health adapter."""
    
    @pytest.fixture
    def adapter(self):
        return MCPHealthAdapter()
    
    @pytest.fixture
    def mcp_instance(self):
        instance = MagicMock(spec=ToolInstance)
        instance.id = "test-id"
        instance.slug = "test-mcp"
        instance.url = "http://localhost:8080"
        return instance
    
    @pytest.mark.asyncio
    async def test_probe_success(self, adapter, mcp_instance):
        """Test successful MCP probe."""
        with patch('app.services.health.adapters.mcp_initialize') as mock_init:
            mock_init.return_value = MCPInitialization("sess-abc123", "2024-11-05")

            result = await adapter.probe(mcp_instance)

            assert result.status == HealthStatus.HEALTHY
            assert result.latency_ms is not None
            assert result.details["mcp_session_id_prefix"] == "sess-abc"
            mock_init.assert_called_once_with(
                provider_url=mcp_instance.url,
                timeout_s=10,
                auth_headers=None,
            )
    
    @pytest.mark.asyncio
    async def test_probe_no_url(self, adapter, mcp_instance):
        """Test MCP probe with no URL."""
        mcp_instance.url = None
        
        result = await adapter.probe(mcp_instance)
        
        assert result.status == HealthStatus.UNHEALTHY
        assert "no URL configured" in result.error
    
    @pytest.mark.asyncio
    async def test_probe_stateless_success(self, adapter, mcp_instance):
        """A successful stateless initialization is healthy."""
        with patch('app.services.health.adapters.mcp_initialize') as mock_init:
            mock_init.return_value = MCPInitialization(None, "2025-03-26")

            result = await adapter.probe(mcp_instance)

            assert result.status == HealthStatus.HEALTHY
            assert result.details == {}
    
    @pytest.mark.asyncio
    async def test_probe_exception(self, adapter, mcp_instance):
        """Test MCP probe with exception."""
        with patch('app.services.health.adapters.mcp_initialize') as mock_init:
            mock_init.side_effect = Exception("Connection failed")
            
            result = await adapter.probe(mcp_instance)
            
            assert result.status == HealthStatus.UNHEALTHY
            assert "Connection failed" in result.error

    @pytest.fixture
    def direct_mcp_instance(self):
        instance = MagicMock(spec=ToolInstance)
        instance.id = uuid4()
        instance.slug = "dcplaner-mcp"
        instance.url = "http://dcplaner:8005/api/v1/mcp"
        instance.mcp_connection_mode = "direct"
        return instance

    @pytest.mark.asyncio
    async def test_probe_direct_mode_attaches_transport_auth(self, direct_mcp_instance):
        """Direct-mode providers send the static credential as Authorization."""
        from app.services.credential_service import DecryptedCredentials

        adapter = MCPHealthAdapter(session=MagicMock())
        with patch('app.services.health.adapters.CredentialService') as mock_cs, \
             patch('app.services.health.adapters.mcp_initialize') as mock_init:
            mock_cs.return_value.resolve_credentials = AsyncMock(
                return_value=DecryptedCredentials(
                    auth_type="bearer",
                    payload={"access_token": "static-bearer"},
                    credential_id=uuid4(),
                    owner_type="platform",
                )
            )
            mock_init.return_value = MCPInitialization("sess-1", "2024-11-05")

            result = await adapter.probe(direct_mcp_instance)

            assert result.status == HealthStatus.HEALTHY
            mock_init.assert_called_once_with(
                provider_url=direct_mcp_instance.url,
                timeout_s=10,
                auth_headers={"Authorization": "Bearer static-bearer"},
            )

    @pytest.mark.asyncio
    async def test_probe_direct_mode_without_session_sends_no_auth(self, direct_mcp_instance):
        """Without a session the adapter cannot resolve credentials → no auth header."""
        adapter = MCPHealthAdapter()  # no session
        with patch('app.services.health.adapters.mcp_initialize') as mock_init:
            mock_init.return_value = MCPInitialization("sess-1", "2024-11-05")

            result = await adapter.probe(direct_mcp_instance)

            assert result.status == HealthStatus.HEALTHY
            mock_init.assert_called_once_with(
                provider_url=direct_mcp_instance.url,
                timeout_s=10,
                auth_headers=None,
            )

    @pytest.mark.asyncio
    async def test_probe_adapter_mode_sends_no_auth(self, mcp_instance):
        """Adapter-mode providers never attach transport auth headers."""
        mcp_instance.mcp_connection_mode = "adapter"
        adapter = MCPHealthAdapter(session=MagicMock())
        with patch('app.services.health.adapters.mcp_initialize') as mock_init:
            mock_init.return_value = MCPInitialization("sess-1", "2024-11-05")

            result = await adapter.probe(mcp_instance)

            assert result.status == HealthStatus.HEALTHY
            mock_init.assert_called_once_with(
                provider_url=mcp_instance.url,
                timeout_s=10,
                auth_headers=None,
            )


class TestEmbeddingHealthAdapter:
    """Test cases for embedding health adapter."""
    
    @pytest.fixture
    def adapter(self):
        return EmbeddingHealthAdapter()
    
    @pytest.fixture
    def embedding_model(self):
        model = MagicMock(spec=Model)
        model.id = "test-id"
        model.alias = "test-embedding"
        model.endpoint = "http://localhost:8081"
        return model
    
    @pytest.mark.asyncio
    async def test_probe_success(self, adapter, embedding_model):
        """Test successful embedding probe."""
        with patch('app.services.health.adapters.EmbeddingServiceFactory.get_service') as mock_factory:
            mock_service = AsyncMock()
            mock_service.embed_text.return_value = [0.1, 0.2, 0.3, 0.4]
            mock_factory.return_value = mock_service
            
            result = await adapter.probe(embedding_model)
            
            assert result.status == HealthStatus.HEALTHY
            assert result.latency_ms is not None
            assert result.details["embedding_dim"] == 4
            assert result.details["model"] == "test-embedding"
            mock_service.embed_text.assert_called_once_with("health check")
    
    @pytest.mark.asyncio
    async def test_probe_empty_response(self, adapter, embedding_model):
        """Test embedding probe with empty response."""
        with patch('app.services.health.adapters.EmbeddingServiceFactory.get_service') as mock_factory:
            mock_service = AsyncMock()
            mock_service.embed_text.return_value = []
            mock_factory.return_value = mock_service
            
            result = await adapter.probe(embedding_model)
            
            assert result.status == HealthStatus.UNHEALTHY
            assert "Empty embedding response" in result.error
    
    @pytest.mark.asyncio
    async def test_probe_exception(self, adapter, embedding_model):
        """Test embedding probe with exception."""
        with patch('app.services.health.adapters.EmbeddingServiceFactory.get_service') as mock_factory:
            mock_factory.side_effect = Exception("Service unavailable")
            
            result = await adapter.probe(embedding_model)
            
            assert result.status == HealthStatus.UNHEALTHY
            assert "Service unavailable" in result.error


class TestRerankHealthAdapter:
    """Test cases for rerank health adapter."""
    
    @pytest.fixture
    def adapter(self):
        return RerankHealthAdapter()
    
    @pytest.fixture
    def rerank_model(self):
        model = MagicMock(spec=Model)
        model.id = "test-id"
        model.alias = "test-rerank"
        model.endpoint = "http://localhost:8082"
        return model
    
    @pytest.mark.asyncio
    async def test_probe_success(self, adapter, rerank_model):
        """Test successful rerank probe."""
        with patch('httpx.AsyncClient') as mock_client:
            mock_response = MagicMock()
            mock_response.status_code = 200
            
            mock_client.return_value.__aenter__.return_value.get.return_value = mock_response
            
            result = await adapter.probe(rerank_model)
            
            assert result.status == HealthStatus.HEALTHY
            assert result.latency_ms is not None
            assert result.details["model"] == "test-rerank"
            assert result.details["endpoint"] == "http://localhost:8082"
    
    @pytest.mark.asyncio
    async def test_probe_no_endpoint(self, adapter, rerank_model):
        """Test rerank probe with no endpoint."""
        rerank_model.endpoint = None
        
        result = await adapter.probe(rerank_model)
        
        assert result.status == HealthStatus.UNHEALTHY
        assert "no endpoint configured" in result.error
    
    @pytest.mark.asyncio
    async def test_probe_http_error(self, adapter, rerank_model):
        """Test rerank probe with HTTP error."""
        with patch('httpx.AsyncClient') as mock_client:
            mock_response = MagicMock()
            mock_response.status_code = 500
            
            mock_client.return_value.__aenter__.return_value.get.return_value = mock_response
            
            result = await adapter.probe(rerank_model)
            
            assert result.status == HealthStatus.UNHEALTHY
            assert "status 500" in result.error
    
    @pytest.mark.asyncio
    async def test_probe_connection_error(self, adapter, rerank_model):
        """Test rerank probe with connection error."""
        with patch('httpx.AsyncClient') as mock_client:
            mock_client.return_value.__aenter__.return_value.get.side_effect = Exception("Connection refused")
            
            result = await adapter.probe(rerank_model)
            
            assert result.status == HealthStatus.UNHEALTHY
            assert "Connection refused" in result.error


class TestLLMHealthAdapter:
    """Test cases for LLM health adapter."""
    
    @pytest.fixture
    def adapter(self):
        client = AsyncMock()
        client.chat = AsyncMock(return_value={"model": "provider/test"})
        return LLMHealthAdapter(client)
    
    @pytest.fixture
    def llm_model(self):
        model = MagicMock(spec=Model)
        model.id = "test-id"
        model.alias = "test-llm"
        return model
    
    @pytest.mark.asyncio
    async def test_probe_success(self, adapter, llm_model):
        """Test successful LLM probe."""
        result = await adapter.probe(llm_model)

        assert result.status == HealthStatus.HEALTHY
        assert result.latency_ms is not None
        assert result.details["model"] == "test-llm"
        assert result.details["provider_model"] == "provider/test"
    
    @pytest.mark.asyncio
    async def test_probe_provider_error(self, adapter, llm_model):
        """Test normalized provider failure."""
        from app.adapters.interfaces.llm import LLMErrorCode, LLMProviderError
        adapter._llm_client.chat.side_effect = LLMProviderError(
            code=LLMErrorCode.UPSTREAM, safe_message="LLM provider is unavailable", retryable=True, status_code=503,
        )

        result = await adapter.probe(llm_model)

        assert result.status == HealthStatus.UNHEALTHY
        assert result.details["error_code"] == "llm_upstream_error"
