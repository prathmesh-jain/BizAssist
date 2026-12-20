from datetime import datetime
from typing import Optional, Literal
from pydantic import BaseModel, Field


class MessageCreate(BaseModel):
    content: str
    role: Literal["user", "assistant"] = "user"


class AttachmentPublic(BaseModel):
    id: str
    filename: str
    content_type: str
    size: int
    url: str


class MessageInDB(BaseModel):
    id: Optional[str] = None
    chat_id: str
    user_id: str
    role: Literal["user", "assistant", "system", "tool"]
    content: str
    tool_calls: Optional[list[dict]] = None   # tracks which tools were used
    attachments: Optional[list[AttachmentPublic]] = None
    interrupt: Optional[dict] = None          # metadata for pending interrupts
    created_at: datetime = Field(default_factory=datetime.utcnow)


class MessagePublic(BaseModel):
    id: str
    role: str
    content: str
    tool_calls: Optional[list[dict]] = None
    attachments: Optional[list[AttachmentPublic]] = None
    interrupt: Optional[dict] = None
    sources: Optional[dict] = None  # cited document passages and the citation check
    created_at: datetime
