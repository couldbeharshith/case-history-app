import asyncio
from collections.abc import Callable, Generator, Iterable
from contextlib import closing

from fastapi.responses import StreamingResponse

from src.conversations import Conversation, ConversationStore, Message
from src.errors import FIRAttachmentError, OperationError
from src.llm import stream_followup, stream_summary, upload_fir_file
from src.models import Attachment
from src.operations import Operation, Operations
from src.scraper import scrape_case_data_interactive
from src.titles import generate_case_title


class Cases:
    def __init__(self, store: ConversationStore, operations: Operations) -> None:
        self.store = store
        self.operations = operations

    def start_summary(
        self, chat_id: str, cnr_num: str, extract_fir: bool
    ) -> StreamingResponse:
        operation = self.operations.reserve(chat_id)
        return self.operations.start(
            operation, lambda: self._generate_summary(operation, cnr_num, extract_fir)
        )

    async def start_followup(
        self, chat_id: str, question: str, attachments: list[Attachment]
    ) -> StreamingResponse:
        operation = self.operations.reserve(chat_id)
        try:
            conversation = await asyncio.to_thread(self.store.read, chat_id)
            if conversation is None:
                raise OperationError(
                    "No summary found for this chat. Generate the summary first."
                )
        except BaseException:
            self.operations.release(operation)
            raise
        return self.operations.start(
            operation,
            lambda: self._generate_followup(operation, conversation, question, attachments),
        )

    def _generate_summary(
        self, operation: Operation, cnr_num: str, extract_fir: bool
    ) -> dict[str, str] | None:
        records = scrape_case_data_interactive(
            cnr_num,
            operation.publish,
            operation.request_input,
            extract_fir=extract_fir,
        )
        operation.ensure_connected()
        fir_url = records["fir_file_url"]
        file_id = upload_fir_file(fir_url) if fir_url else None
        if fir_url and file_id is None:
            operation.progress("FIR not available — generating summary without it")

        operation.progress("Generating case summary")
        summary, file_id = self._generate_text(
            operation,
            lambda attachment: stream_summary(
                records["overview_img_b64"], records["history"], attachment
            ),
            file_id,
        )
        operation.ensure_connected()
        title = generate_case_title(summary, cnr_num)
        operation.ensure_connected()
        self.store.write(
            operation.chat_id,
            Conversation(
                cnr_num=cnr_num,
                extract_fir=extract_fir,
                fir_file_url=fir_url,
                fir_file_id=file_id,
                summary=summary,
                title=title,
                overview_img_b64=records["overview_img_b64"],
            ),
        )
        return {"title": title} if title else None

    def _generate_followup(
        self,
        operation: Operation,
        conversation: Conversation,
        question: str,
        attachments: list[Attachment],
    ) -> None:
        saved_file_id = conversation.fir_file_id
        fir_url = conversation.fir_file_url
        file_id = saved_file_id or (upload_fir_file(fir_url) if fir_url else None)
        user = Message(role="user", content=question, attachments=attachments)
        messages = [*conversation.messages, user]
        answer, file_id = self._generate_text(
            operation,
            lambda attachment: stream_followup(
                conversation.summary,
                [message.model_input() for message in messages],
                conversation.overview_img_b64 or "",
                attachment,
            ),
            file_id,
            refresh_url=fir_url if saved_file_id else None,
        )
        operation.ensure_connected()
        conversation.fir_file_id = file_id
        conversation.messages = [*messages, Message(role="assistant", content=answer)]
        self.store.write(operation.chat_id, conversation)

    def _generate_text(
        self,
        operation: Operation,
        stream: Callable[[str | None], Generator[str]],
        file_id: str | None,
        *,
        refresh_url: str | None = None,
    ) -> tuple[str, str | None]:
        while True:
            operation.ensure_connected()
            try:
                with closing(stream(file_id)) as chunks:
                    return self._stream_text(operation, chunks), file_id
            except FIRAttachmentError:
                if file_id is None:
                    raise
                operation.ensure_connected()
                file_id = upload_fir_file(refresh_url) if refresh_url else None
                refresh_url = None
                if file_id is None:
                    operation.progress(
                        "FIR attachment unavailable. Continuing with the court record."
                    )

    @staticmethod
    def _stream_text(operation: Operation, chunks: Iterable[str]) -> str:
        parts: list[str] = []
        for chunk in chunks:
            operation.text(chunk)
            parts.append(chunk)
        result = "".join(parts)
        if not result.strip():
            raise OperationError("CaseFlow received an empty response. Try again.")
        return result
