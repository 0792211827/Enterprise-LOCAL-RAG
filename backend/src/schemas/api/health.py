from typing import Dict, Optional

from pydantic import BaseModel, Field, SerializeAsAny


class ServiceStatus(BaseModel):
    """Individual service status."""

    status: str = Field(..., description="Service status", example="healthy")
    message: Optional[str] = Field(None, description="Status message", example="Connected successfully")


class EmbeddingIndexStatus(ServiceStatus):
    """The chunk index's vectors against the configured embedding model (``mismatch``: re-embed the index)."""

    configured: str = Field(..., description="EMBEDDING__MODEL and dimension", example="BAAI/bge-m3 (1024)")
    indexed: Optional[str] = Field(None, description="The model and dimension the index was built with")


class HealthResponse(BaseModel):
    """Health check response model."""

    status: str = Field(..., description="Overall health status", example="ok")
    version: str = Field(..., description="Application version", example="0.1.0")
    environment: str = Field(..., description="Deployment environment", example="development")
    service_name: str = Field(..., description="Service identifier", example="rag-api")
    services: Optional[Dict[str, SerializeAsAny[ServiceStatus]]] = Field(None, description="Individual service statuses")

    class Config:
        """Pydantic configuration."""

        json_schema_extra = {
            "example": {
                "status": "ok",
                "version": "0.1.0",
                "environment": "development",
                "service_name": "rag-api",
                "services": {
                    "database": {"status": "healthy", "message": "Connected successfully"},
                    "pdf_parser": {"status": "healthy", "message": "Docling parser ready"},
                },
            }
        }
