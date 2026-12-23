"""Backward-compatible CMDB client alias backed by the unified ServiceUpClient."""
from .serviceup import ServiceUpClient


class CMDBClient(ServiceUpClient):
    """Unified ServiceUp client exposing CMDB and OTRS GenericInterface operations."""
