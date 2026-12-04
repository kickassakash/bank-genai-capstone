import datetime
import io
import os
import sys
import time
import uuid
import zipfile
from pathlib import Path

os.environ.setdefault("JWT_SECRET", "test-secret-test-secret-test-secret-0123456789")
os.environ.setdefault("INTERNAL_SERVICE_TOKEN", "test-internal-token")
os.environ["AZURE_STORAGE_CONNECTION_STRING"] = (
    "DefaultEndpointsProtocol=https;AccountName=fakeacct;AccountKey=c2VjcmV0;EndpointSuffix=core.windows.net")
os.environ["AZURE_STORAGE_CONTAINER"] = "bank-policies"
os.environ["MAX_UPLOAD_MB"] = "1"
os.environ.pop("RABBITMQ_URL", None)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jwt  # noqa: E402
import pytest  # noqa: E402
from azure.core.exceptions import HttpResponseError, ResourceExistsError, ResourceNotFoundError  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import storage  # noqa: E402
from app.publisher import DocumentEvents  # noqa: E402

INTERNAL = {"X-Internal-Token": "test-internal-token"}


# ------------------------------------------------------------------------------ fake Azure SDK
class FakeProps:
    def __init__(self, name, blob):
        self.name = name
        self.size = len(blob["data"])
        self.etag = blob["etag"]
        self.last_modified = blob["last_modified"]
        self.metadata = dict(blob["metadata"])
        self.content_settings = type("CS", (), {"content_type": blob["content_type"]})()


def _not_found(code="BlobNotFound"):
    exc = ResourceNotFoundError(message=f"The specified resource does not exist. ErrorCode:{code}")
    exc.error_code = code
    return exc


class FakeDownloader:
    def __init__(self, name, blob):
        self.properties = FakeProps(name, blob)
        self._data = blob["data"]

    def readall(self):
        return self._data

    def chunks(self):
        for i in range(0, len(self._data), 4):
            yield self._data[i:i + 4]


class FakeBlobClient:
    def __init__(self, container, name):
        self.container, self.name = container, name

    def _blob(self):
        self.container._check()
        if self.name not in self.container.blobs:
            raise _not_found()
        return self.container.blobs[self.name]

    def upload_blob(self, data, overwrite=False, content_settings=None, metadata=None):
        self.container._check()
        if not overwrite and self.name in self.container.blobs:
            raise ResourceExistsError(message="BlobAlreadyExists")
        etag = f'"0x{uuid.uuid4().hex[:15].upper()}"'
        now = datetime.datetime.now(datetime.timezone.utc)
        self.container.blobs[self.name] = {"data": bytes(data), "etag": etag, "last_modified": now,
                                           "metadata": dict(metadata or {}),
                                           "content_type": content_settings.content_type}
        return {"etag": etag, "last_modified": now}

    def get_blob_properties(self):
        return FakeProps(self.name, self._blob())

    def download_blob(self):
        return FakeDownloader(self.name, self._blob())

    def delete_blob(self, delete_snapshots=None):
        self._blob()
        del self.container.blobs[self.name]


class FakeContainerClient:
    def __init__(self, service):
        self.service = service
        self.blobs = service.blobs

    def _check(self):
        if self.service.fail:
            raise HttpResponseError(message="Server failed. AccountKey=c2VjcmV0 sig=abcdef")
        if not self.service.container_exists:
            raise _not_found("ContainerNotFound")

    def create_container(self):
        if self.service.fail:
            raise HttpResponseError(message="unreachable")
        if self.service.container_exists:
            raise ResourceExistsError(message="ContainerAlreadyExists")
        self.service.container_exists = True

    def get_container_properties(self):
        self._check()
        return {}

    def get_blob_client(self, name):
        return FakeBlobClient(self, name)

    def list_blobs(self, include=None):
        self._check()
        return [FakeProps(n, b) for n, b in self.blobs.items()]


class FakeServiceClient:
    def __init__(self):
        self.blobs = {}
        self.container_exists = False
        self.fail = False
        self.containers_requested = []

    def get_container_client(self, name):
        self.containers_requested.append(name)
        return FakeContainerClient(self)

    def close(self):
        pass


class FakePublisher:
    def __init__(self):
        self.events = []
        self.fail = False

    def publish(self, event, routing_key=None):
        if self.fail:
            raise RuntimeError("broker down")
        self.events.append(event)

    def healthy(self):
        return not self.fail

    def close(self):
        pass


# ------------------------------------------------------------------------------ helpers
def make_token(role="ADMIN", username="admin"):
    now = int(time.time())
    claims = {"sub": str(uuid.uuid4()), "username": username, "role": role, "iat": now, "exp": now + 3600,
              "iss": "kestrel-auth", "jti": str(uuid.uuid4())}
    return jwt.encode(claims, os.environ["JWT_SECRET"], algorithm="HS256")


def make_docx_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<w:document/>")
    return buf.getvalue()


PDF_BYTES = b"%PDF-1.4\n1 0 obj << >> endobj\ntrailer << >>\n%%EOF\n"


@pytest.fixture
def fake_service(monkeypatch):
    svc = FakeServiceClient()
    monkeypatch.setattr(storage, "build_service_client", lambda conn, probe=False: svc)
    return svc


@pytest.fixture
def publisher():
    return FakePublisher()


@pytest.fixture
def client(fake_service, publisher):
    from app.main import app
    with TestClient(app) as c:
        # Wait for the background container initializer.
        deadline = time.time() + 5
        while not app.state.store.container_ready and time.time() < deadline:
            time.sleep(0.01)
        app.state.events = DocumentEvents(publisher=publisher)
        yield c


@pytest.fixture
def admin_headers():
    return {"Authorization": f"Bearer {make_token()}"}


@pytest.fixture
def customer_headers():
    return {"Authorization": f"Bearer {make_token(role='CUSTOMER', username='alice')}"}
