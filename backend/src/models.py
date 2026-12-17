import base64
from enum import StrEnum
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints, model_validator

CHAT_ID_PATTERN = r"^[a-zA-Z0-9_-]{1,128}$"
NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class CaptchaText(BaseModel):
    text: str


class OptionSelect(BaseModel):
    option_to_choose: str | None


class SSEventType(StrEnum):
    TEXT_CHUNK = "text_chunk"
    COMPLETE = "complete"
    SUMMARY_LOG = "summary_log"
    MANUAL_INPUT_REQUEST = "manual_input_request"


class SSEvent(BaseModel):
    type: SSEventType
    content: str | None
    metadata: dict[str, str] | str | None = None


class ManualInput(BaseModel):
    captcha_text: NonEmptyText | None = None
    district: NonEmptyText | None = None
    ps: NonEmptyText | None = None


class Attachment(BaseModel):
    id: UUID
    name: str = Field(min_length=1, max_length=255)
    media_type: str = Field(max_length=100, pattern=r"^[a-z0-9.+-]+/[a-z0-9.+-]+$")
    data: str = Field(max_length=14_000_000)

    def model_parts(self) -> list[dict]:
        label = {"type": "input_text", "text": f"User attachment: {self.name}"}
        if self.media_type == "application/octet-stream" or not self.data:
            label["text"] += " (download only, contents unavailable)"
            return [label]
        url = f"data:{self.media_type};base64,{self.data}"
        if self.media_type in {"image/png", "image/jpeg", "image/webp"}:
            return [label, {"type": "input_image", "image_url": url}]
        return [{"type": "input_file", "filename": self.name, "file_data": url}]


class ChatRequest(BaseModel):
    chat_id: Annotated[str, StringConstraints(pattern=CHAT_ID_PATTERN)]
    question: NonEmptyText
    attachments: list[Attachment] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def check_uploads(self):
        size = 0
        for file in self.attachments:
            size += len(base64.b64decode(file.data, validate=True))
            if size > 10 * 1024 * 1024:
                raise ValueError("Attachments exceed 10 MiB")
        return self
