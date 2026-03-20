"""
SFDC Client: Salesforce API Wrapper for Deep Researcher v2 Phase 5

Provides authenticated access to Salesforce with:
- OAuth/session auth support
- Rate limiting and retry logic
- Error handling with clear exceptions
- Both REST API and Bulk API 2.0 support

Based on simple_salesforce library patterns.
Designed to work without actual SFDC connection for testing (mock mode).
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, Union
import time
import logging

from pydantic import BaseModel, Field


logger = logging.getLogger(__name__)


class SFDCError(Exception):
    """Base exception for SFDC operations."""
    pass


class SFDCAuthError(SFDCError):
    """Authentication failed."""
    pass


class SFDCRateLimitError(SFDCError):
    """Rate limit exceeded."""
    def __init__(self, message: str, retry_after: int = 60):
        super().__init__(message)
        self.retry_after = retry_after


class SFDCValidationError(SFDCError):
    """Record validation failed."""
    def __init__(self, message: str, errors: List[Dict[str, Any]] = None):
        super().__init__(message)
        self.errors = errors or []


class SFDCNotFoundError(SFDCError):
    """Record not found."""
    pass


class APIMode(str, Enum):
    """Which Salesforce API to use."""
    REST = "rest"           # Standard REST API for small operations
    BULK_V2 = "bulk_v2"     # Bulk API 2.0 for large batches


class WriteResult(BaseModel):
    """Result of a single record write."""

    record_id: str = Field(description="SFDC record ID")
    success: bool = Field(description="Whether write succeeded")
    created: bool = Field(default=False, description="Whether record was created (vs updated)")

    # Error details if failed
    error_code: Optional[str] = Field(default=None)
    error_message: Optional[str] = Field(default=None)
    error_fields: List[str] = Field(default_factory=list)


class BulkJobStatus(BaseModel):
    """Status of a Bulk API 2.0 job."""

    job_id: str = Field(description="Bulk job ID")
    state: str = Field(description="Job state (Open, UploadComplete, InProgress, JobComplete, Failed, Aborted)")
    object_name: str = Field(description="SFDC object being processed")
    operation: str = Field(description="Operation type (insert, update, upsert, delete)")

    # Progress
    records_processed: int = Field(default=0)
    records_failed: int = Field(default=0)

    # Timing
    created_at: Optional[datetime] = Field(default=None)
    completed_at: Optional[datetime] = Field(default=None)


@dataclass
class SFDCConfig:
    """Configuration for SFDC connection."""

    # Auth - one of these auth methods should be provided
    username: Optional[str] = None
    password: Optional[str] = None
    security_token: Optional[str] = None

    # Or session-based auth
    session_id: Optional[str] = None
    instance_url: Optional[str] = None

    # Or OAuth
    client_id: Optional[str] = None
    client_secret: Optional[str] = None

    # Settings
    sandbox: bool = False
    api_version: str = "60.0"

    # Rate limiting
    max_retries: int = 3
    retry_delay_seconds: int = 5
    rate_limit_buffer: float = 0.8  # Use 80% of rate limit

    # Bulk settings
    bulk_batch_size: int = 10_000  # SFDC max
    bulk_poll_interval: int = 5    # Seconds between status checks


# BAKED: Default configuration
DEFAULT_CONFIG = SFDCConfig()


class SFDCClientBase(ABC):
    """
    Abstract base for SFDC clients.

    Allows mock implementation for testing without actual SFDC connection.
    """

    @abstractmethod
    def query(self, soql: str) -> List[Dict[str, Any]]:
        """Execute SOQL query."""
        pass

    @abstractmethod
    def get_record(self, object_name: str, record_id: str, fields: List[str] = None) -> Dict[str, Any]:
        """Get a single record by ID."""
        pass

    @abstractmethod
    def update_record(self, object_name: str, record_id: str, data: Dict[str, Any]) -> WriteResult:
        """Update a single record."""
        pass

    @abstractmethod
    def update_records_bulk(
        self,
        object_name: str,
        records: List[Dict[str, Any]],
        external_id_field: Optional[str] = None,
    ) -> List[WriteResult]:
        """Update multiple records using Bulk API."""
        pass

    @abstractmethod
    def get_bulk_job_status(self, job_id: str) -> BulkJobStatus:
        """Get status of a bulk job."""
        pass


class MockSFDCClient(SFDCClientBase):
    """
    Mock SFDC client for testing.

    Simulates SFDC behavior without actual connection.
    Tracks all operations for verification in tests.
    """

    def __init__(self, config: SFDCConfig = None):
        self.config = config or DEFAULT_CONFIG

        # Simulated data store
        self._records: Dict[str, Dict[str, Dict[str, Any]]] = {}  # object -> id -> record

        # Operation tracking
        self._queries: List[str] = []
        self._updates: List[Tuple[str, str, Dict[str, Any]]] = []
        self._bulk_jobs: Dict[str, BulkJobStatus] = {}

        # Simulation settings
        self._simulate_failures: Dict[str, str] = {}  # record_id -> error_message
        self._simulate_rate_limit: bool = False

    def seed_record(self, object_name: str, record_id: str, data: Dict[str, Any]) -> None:
        """Seed a record for testing."""
        if object_name not in self._records:
            self._records[object_name] = {}
        self._records[object_name][record_id] = {"Id": record_id, **data}

    def simulate_failure(self, record_id: str, error_message: str) -> None:
        """Configure a record to fail on update."""
        self._simulate_failures[record_id] = error_message

    def query(self, soql: str) -> List[Dict[str, Any]]:
        """Execute mock SOQL query."""
        self._queries.append(soql)

        # Very basic query parsing for testing
        # Real implementation would use simple_salesforce
        results = []

        # Extract object name from "FROM ObjectName"
        if "FROM " in soql.upper():
            parts = soql.upper().split("FROM ")
            if len(parts) > 1:
                object_part = parts[1].split()[0]
                object_name = object_part.strip()

                if object_name in self._records:
                    results = list(self._records[object_name].values())

        return results

    def get_record(self, object_name: str, record_id: str, fields: List[str] = None) -> Dict[str, Any]:
        """Get a single mock record."""
        if object_name not in self._records:
            raise SFDCNotFoundError(f"Object {object_name} not found")

        if record_id not in self._records[object_name]:
            raise SFDCNotFoundError(f"Record {record_id} not found")

        record = self._records[object_name][record_id]

        if fields:
            return {k: v for k, v in record.items() if k in fields or k == "Id"}
        return record

    def update_record(self, object_name: str, record_id: str, data: Dict[str, Any]) -> WriteResult:
        """Update a single mock record."""
        self._updates.append((object_name, record_id, data))

        # Check for simulated failure
        if record_id in self._simulate_failures:
            return WriteResult(
                record_id=record_id,
                success=False,
                error_code="MOCK_ERROR",
                error_message=self._simulate_failures[record_id],
            )

        # Apply update
        if object_name not in self._records:
            self._records[object_name] = {}

        if record_id not in self._records[object_name]:
            self._records[object_name][record_id] = {"Id": record_id}

        self._records[object_name][record_id].update(data)

        return WriteResult(
            record_id=record_id,
            success=True,
            created=False,
        )

    def update_records_bulk(
        self,
        object_name: str,
        records: List[Dict[str, Any]],
        external_id_field: Optional[str] = None,
    ) -> List[WriteResult]:
        """Update multiple mock records."""
        results = []

        for record in records:
            record_id = record.get("Id", record.get(external_id_field, f"mock-{len(results)}"))
            data = {k: v for k, v in record.items() if k != "Id"}

            result = self.update_record(object_name, record_id, data)
            results.append(result)

        # Create bulk job status
        job_id = f"bulk-{datetime.now().timestamp()}"
        self._bulk_jobs[job_id] = BulkJobStatus(
            job_id=job_id,
            state="JobComplete",
            object_name=object_name,
            operation="update",
            records_processed=len(records),
            records_failed=sum(1 for r in results if not r.success),
            created_at=datetime.now(),
            completed_at=datetime.now(),
        )

        return results

    def get_bulk_job_status(self, job_id: str) -> BulkJobStatus:
        """Get mock bulk job status."""
        if job_id not in self._bulk_jobs:
            raise SFDCNotFoundError(f"Bulk job {job_id} not found")
        return self._bulk_jobs[job_id]

    # Test helpers
    def get_all_updates(self) -> List[Tuple[str, str, Dict[str, Any]]]:
        """Get all updates made during test."""
        return self._updates

    def get_record_state(self, object_name: str, record_id: str) -> Optional[Dict[str, Any]]:
        """Get current state of a record."""
        if object_name in self._records and record_id in self._records[object_name]:
            return self._records[object_name][record_id]
        return None

    def reset(self) -> None:
        """Reset all mock state."""
        self._records.clear()
        self._queries.clear()
        self._updates.clear()
        self._bulk_jobs.clear()
        self._simulate_failures.clear()


class SFDCClient(SFDCClientBase):
    """
    Production SFDC client using simple_salesforce.

    Wraps simple_salesforce with:
    - Retry logic for transient failures
    - Rate limit handling
    - Structured error handling
    - Bulk API 2.0 support
    """

    def __init__(self, config: SFDCConfig = None):
        self.config = config or DEFAULT_CONFIG
        self._sf = None
        self._connected = False
        self._last_request_time: Optional[datetime] = None

    def _ensure_connected(self) -> None:
        """Ensure we have an active connection."""
        if self._connected and self._sf is not None:
            return

        try:
            # Import here to allow mock client to work without simple_salesforce
            from simple_salesforce import Salesforce

            if self.config.session_id and self.config.instance_url:
                # Session-based auth
                self._sf = Salesforce(
                    session_id=self.config.session_id,
                    instance_url=self.config.instance_url,
                    version=self.config.api_version,
                )
            elif self.config.username and self.config.password:
                # Username/password auth
                self._sf = Salesforce(
                    username=self.config.username,
                    password=self.config.password,
                    security_token=self.config.security_token or "",
                    sandbox=self.config.sandbox,
                    version=self.config.api_version,
                )
            else:
                raise SFDCAuthError("No valid authentication credentials provided")

            self._connected = True
            logger.info(f"Connected to Salesforce: {self._sf.sf_instance}")

        except ImportError:
            raise SFDCError("simple_salesforce not installed. Run: pip install simple-salesforce")
        except Exception as e:
            raise SFDCAuthError(f"Failed to connect to Salesforce: {str(e)}")

    def _handle_response_error(self, e: Exception) -> None:
        """Convert simple_salesforce exceptions to our exception types."""
        error_str = str(e)

        if "REQUEST_LIMIT_EXCEEDED" in error_str:
            raise SFDCRateLimitError("API request limit exceeded", retry_after=60)
        elif "INVALID_SESSION_ID" in error_str or "Session expired" in error_str:
            self._connected = False
            raise SFDCAuthError("Session expired or invalid")
        elif "NOT_FOUND" in error_str or "INVALID_ID_FIELD" in error_str:
            raise SFDCNotFoundError(error_str)
        elif "VALIDATION" in error_str or "FIELD_CUSTOM_VALIDATION" in error_str:
            raise SFDCValidationError(error_str)
        else:
            raise SFDCError(error_str)

    def _with_retry(self, operation: callable, *args, **kwargs) -> Any:
        """Execute operation with retry logic."""
        last_error = None

        for attempt in range(self.config.max_retries):
            try:
                return operation(*args, **kwargs)
            except SFDCRateLimitError as e:
                last_error = e
                logger.warning(f"Rate limit hit, waiting {e.retry_after}s (attempt {attempt + 1})")
                time.sleep(e.retry_after)
            except SFDCAuthError:
                # Try to reconnect once
                if attempt == 0:
                    self._connected = False
                    self._ensure_connected()
                else:
                    raise
            except SFDCError as e:
                last_error = e
                if attempt < self.config.max_retries - 1:
                    logger.warning(f"SFDC error, retrying: {e} (attempt {attempt + 1})")
                    time.sleep(self.config.retry_delay_seconds)
                else:
                    raise

        raise last_error or SFDCError("Max retries exceeded")

    def query(self, soql: str) -> List[Dict[str, Any]]:
        """Execute SOQL query with retry."""
        self._ensure_connected()

        def _query():
            result = self._sf.query_all(soql)
            return result.get("records", [])

        return self._with_retry(_query)

    def get_record(self, object_name: str, record_id: str, fields: List[str] = None) -> Dict[str, Any]:
        """Get a single record by ID."""
        self._ensure_connected()

        def _get():
            sf_object = getattr(self._sf, object_name)
            return sf_object.get(record_id)

        try:
            return self._with_retry(_get)
        except Exception as e:
            self._handle_response_error(e)

    def update_record(self, object_name: str, record_id: str, data: Dict[str, Any]) -> WriteResult:
        """Update a single record."""
        self._ensure_connected()

        def _update():
            sf_object = getattr(self._sf, object_name)
            sf_object.update(record_id, data)
            return WriteResult(record_id=record_id, success=True)

        try:
            return self._with_retry(_update)
        except SFDCValidationError as e:
            return WriteResult(
                record_id=record_id,
                success=False,
                error_code="VALIDATION_ERROR",
                error_message=str(e),
            )
        except SFDCError as e:
            return WriteResult(
                record_id=record_id,
                success=False,
                error_code="SFDC_ERROR",
                error_message=str(e),
            )

    def update_records_bulk(
        self,
        object_name: str,
        records: List[Dict[str, Any]],
        external_id_field: Optional[str] = None,
    ) -> List[WriteResult]:
        """Update multiple records using Bulk API 2.0."""
        self._ensure_connected()

        def _bulk_update():
            # Use simple_salesforce bulk API
            if external_id_field:
                results = self._sf.bulk.__getattr__(object_name).upsert(
                    records,
                    external_id_field,
                    batch_size=self.config.bulk_batch_size,
                )
            else:
                results = self._sf.bulk.__getattr__(object_name).update(
                    records,
                    batch_size=self.config.bulk_batch_size,
                )

            # Convert to WriteResult format
            write_results = []
            for i, result in enumerate(results):
                record_id = result.get("id", records[i].get("Id", f"unknown-{i}"))
                write_results.append(WriteResult(
                    record_id=record_id,
                    success=result.get("success", False),
                    created=result.get("created", False),
                    error_code=result.get("errors", [{}])[0].get("statusCode") if not result.get("success") else None,
                    error_message=result.get("errors", [{}])[0].get("message") if not result.get("success") else None,
                ))

            return write_results

        return self._with_retry(_bulk_update)

    def get_bulk_job_status(self, job_id: str) -> BulkJobStatus:
        """Get status of a bulk job."""
        self._ensure_connected()

        def _get_status():
            # Query bulk job status
            result = self._sf.restful(f"jobs/ingest/{job_id}")
            return BulkJobStatus(
                job_id=job_id,
                state=result.get("state", "Unknown"),
                object_name=result.get("object", ""),
                operation=result.get("operation", ""),
                records_processed=result.get("numberRecordsProcessed", 0),
                records_failed=result.get("numberRecordsFailed", 0),
            )

        return self._with_retry(_get_status)


def get_client(config: SFDCConfig = None, mock: bool = False) -> SFDCClientBase:
    """
    Factory function to get appropriate SFDC client.

    Args:
        config: SFDC configuration
        mock: If True, return mock client for testing

    Returns:
        SFDCClientBase implementation
    """
    if mock:
        return MockSFDCClient(config)
    return SFDCClient(config)
