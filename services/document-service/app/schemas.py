from pydantic import BaseModel, Field


class DocumentOut(BaseModel):
    name: str = Field(examples=["savings-account-terms.pdf"])
    blob_path: str = Field(examples=["bank-policies/savings-account-terms.pdf"])
    size: int
    content_type: str | None = None
    etag: str | None = Field(default=None, description="Blob ETag without surrounding quotes")
    sha256: str | None = None
    uploaded_by: str | None = None
    uploaded_at: str | None = None


class DocumentDetail(DocumentOut):
    last_modified: str | None = None
    original_name: str | None = None


class DocumentList(BaseModel):
    container: str
    count: int
    items: list[DocumentOut]


class InternalDocumentList(BaseModel):
    container: str
    count: int
    items: list[DocumentDetail]
