from __future__ import annotations

from collections.abc import Generator
from itertools import chain
from tempfile import TemporaryFile
from time import monotonic

import requests
from openai import APIError, OpenAIError

from src.config import (
    CAPTCHA_PROMPT_FILE,
    OPENAI_MODEL,
    OPTIONS_PROMPT_FILE,
    SUMMARY_PROMPT_FILE,
    get_logger,
    get_openai_client,
    load_prompt,
)
from src.errors import FIRAttachmentError
from src.models import CaptchaText, OptionSelect

logger = get_logger(__name__)

MAX_FIR_BYTES = 50_000_000


def solve_captcha(b64_image: str) -> str:
    """Send a base-64 captcha image to the LLM and return the decoded text"""
    response = get_openai_client().responses.parse(
        model=OPENAI_MODEL,
        input=[
            {"role": "system", "content": load_prompt(CAPTCHA_PROMPT_FILE)},
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": "what text is in this distorted image?",
                    },
                    {
                        "type": "input_image",
                        "image_url": f"data:image/png;base64,{b64_image}",
                        "detail": "high",
                    },
                ],
            },
        ],
        reasoning={"effort": "low"},
        text_format=CaptchaText,
    )
    text = response.output_parsed.text
    logger.debug("Captcha OCR result: %s", text)
    return text


def ask_llm_options(options: str, ps: str, prompt: str) -> str | None:
    """Ask the LLM to pick one option from a comma-separated list. Used for dropdown menu of FIR page"""
    response = get_openai_client().responses.parse(
        model=OPENAI_MODEL,
        input=[
            {"role": "system", "content": load_prompt(OPTIONS_PROMPT_FILE)},
            {
                "role": "user",
                "content": f"Options: `{options}`\nMy police station: {ps}\n{prompt}",
            },
        ],
        reasoning={"effort": "medium"},
        text_format=OptionSelect,
    )
    choice = response.output_parsed.option_to_choose
    logger.debug("LLM option choice: %s", choice)
    return choice


def build_summary_text(history: list[dict[str, str]]) -> str:
    """Convert case history rows into the prompt text fed to the summary LLM"""
    parts: list[str] = [
        (
            'Each entry of the case history is separated by "---". '
            "Entries may be out of chronological order. "
            "Row numbers are 1-indexed in the Case History table in the overview image.\n"
        )
    ]
    for entry in history:
        parts.append(
            f"---\n"
            f"{entry['judge']}\n"
            f"Business On Date: {entry['business_on_date']}\n"
            f"Next Hearing Date: {entry['hearing_date']}\n"
            f"Purpose Of Hearing: {entry['purpose']}\n"
            f"Content: {entry['content']}\n"
            f"Row_num: {entry['row_num']}"
        )
    parts.append("\n===END===")
    return "\n".join(parts)


def upload_fir_file(fir_url: str | None) -> str | None:
    if not fir_url:
        return None

    deadline = monotonic() + 30
    try:
        with (
            requests.get(
                fir_url, stream=True, timeout=(5, 10), headers={"User-Agent": "Mozilla/5.0"}
            ) as response,
            TemporaryFile() as file,
        ):
            response.raise_for_status()
            if int(response.headers.get("Content-Length", 0)) >= MAX_FIR_BYTES:
                raise ValueError("FIR file too large")
            chunks = response.iter_content(64 * 1024)
            header = next(chunks, b"")
            if b"%PDF-" not in header[:1024]:
                raise ValueError("FIR response is not a PDF")
            size = 0
            for chunk in chain((header,), chunks):
                if monotonic() >= deadline:
                    raise TimeoutError("FIR download took too long")
                size += len(chunk)
                if size >= MAX_FIR_BYTES:
                    raise ValueError("FIR file too large")
                file.write(chunk)

            file.seek(0)
            client = get_openai_client().with_options(timeout=30, max_retries=0)
            uploaded = client.files.create(
                file=("fir.pdf", file, "application/pdf"),
                purpose="user_data",
            )
        return uploaded.id
    except (requests.RequestException, OpenAIError, OSError, ValueError) as exc:
        logger.warning("FIR attachment unavailable: %s", exc)
        return None


def _stream_text(messages: list[dict], file_id: str | None) -> Generator[str]:
    sent_text = False
    try:
        with get_openai_client().responses.create(
            model=OPENAI_MODEL,
            input=messages,
            reasoning={"effort": "low"},
            stream=True,
        ) as stream:
            for event in stream:
                if event.type == "response.output_text.delta":
                    if event.delta:
                        sent_text = True
                        yield event.delta
                elif event.type == "response.completed":
                    return
                elif event.type in {"error", "response.failed", "response.incomplete"}:
                    error = event if event.type == "error" else event.response.error
                    if file_id and not sent_text and error and file_id in error.message:
                        raise FIRAttachmentError
                    raise RuntimeError("The provider did not complete its response")
    except APIError as exc:
        if file_id and not sent_text and (
            (exc.param or "").endswith("file_id")
            or exc.code in {"file_not_found", "invalid_file"}
            or file_id in exc.message
        ):
            raise FIRAttachmentError from exc
        raise

    raise RuntimeError("The provider closed the stream before completing its response")


def _case_attachments(overview_img_b64: str, file_id: str | None) -> list[dict]:
    parts = []
    if overview_img_b64:
        parts.append(
            {
                "type": "input_image",
                "image_url": f"data:image/png;base64,{overview_img_b64}",
                "detail": "high",
            }
        )
    if file_id:
        parts.append({"type": "input_file", "file_id": file_id})
    return parts


def stream_summary(
    overview_img_b64: str,
    history: list[dict],
    file_id: str | None,
) -> Generator[str]:
    yield from _stream_text(
        [
            {"role": "system", "content": load_prompt(SUMMARY_PROMPT_FILE)},
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": build_summary_text(history)},
                    *_case_attachments(overview_img_b64, file_id),
                ],
            },
        ],
        file_id,
    )


def stream_followup(
    summary: str,
    follow_up_messages: list[dict],
    overview_img_b64: str,
    file_id: str | None,
) -> Generator[str]:
    attachments = _case_attachments(overview_img_b64, file_id)
    yield from _stream_text(
        [
            {"role": "system", "content": load_prompt(SUMMARY_PROMPT_FILE)},
            *([{"role": "user", "content": attachments}] if attachments else []),
            {"role": "assistant", "content": summary},
            *follow_up_messages,
        ],
        file_id,
    )
