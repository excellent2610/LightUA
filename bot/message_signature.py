from __future__ import annotations

from typing import Any

from aiogram import Bot
from aiogram.client.default import Default
from aiogram.methods import (
    EditMessageCaption,
    EditMessageText,
    SendAnimation,
    SendAudio,
    SendDocument,
    SendMediaGroup,
    SendMessage,
    SendPhoto,
    SendVideo,
    SendVoice,
)
from aiogram.types import MessageEntity


SIGNATURE_MARKER = "Графік твоєї черги:"
SIGNATURE_HANDLE = "@Alerts_Light_bot"
SIGNATURE_URL = "https://t.me/Alerts_Light_bot"
MAX_MESSAGE_LENGTH = 4096
MAX_CAPTION_LENGTH = 1024

_SIGNATURE_ENDINGS = (
    f"{SIGNATURE_MARKER} {SIGNATURE_HANDLE}",
    f"<b>{SIGNATURE_MARKER}</b> <a href=\"{SIGNATURE_URL}\">{SIGNATURE_HANDLE}</a>",
    f"*{SIGNATURE_MARKER}* [{SIGNATURE_HANDLE}]({SIGNATURE_URL})",
    f"*{SIGNATURE_MARKER}* "
    f"[{SIGNATURE_HANDLE.replace('_', r'\_')}]({SIGNATURE_URL})",
)


def _parse_mode_name(parse_mode: Any) -> str:
    value = getattr(parse_mode, "value", parse_mode)
    return str(value).upper() if value is not None else ""


def has_signature(text: str | None) -> bool:
    if not text:
        return False
    return any(text.rstrip().endswith(ending) for ending in _SIGNATURE_ENDINGS)


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def append_signature(
    text: str,
    *,
    parse_mode: Any = None,
    entities: list[Any] | None = None,
    max_length: int = MAX_MESSAGE_LENGTH,
) -> tuple[str, list[Any] | None]:
    if has_signature(text):
        return text, entities

    mode = _parse_mode_name(parse_mode)
    separator = "\n\n"

    if mode == "HTML":
        signature = (
            f"<b>{SIGNATURE_MARKER}</b> "
            f'<a href="{SIGNATURE_URL}">{SIGNATURE_HANDLE}</a>'
        )
        signed_text = text + separator + signature
        signature_entities = entities
    elif mode == "MARKDOWNV2":
        signature = (
            f"*{SIGNATURE_MARKER}* "
            f"[{SIGNATURE_HANDLE.replace('_', r'\_')}]({SIGNATURE_URL})"
        )
        signed_text = text + separator + signature
        signature_entities = entities
    elif mode == "MARKDOWN":
        signature = (
            f"*{SIGNATURE_MARKER}* "
            f"[{SIGNATURE_HANDLE}]({SIGNATURE_URL})"
        )
        signed_text = text + separator + signature
        signature_entities = entities
    else:
        signed_text = text + separator + f"{SIGNATURE_MARKER} {SIGNATURE_HANDLE}"
        signature_entities = list(entities or [])
        offset = _utf16_length(text) + 2
        signature_entities.append(
            MessageEntity(
                type="bold",
                offset=offset,
                length=_utf16_length(SIGNATURE_MARKER),
            )
        )
        signature_entities.append(
            MessageEntity(
                type="text_link",
                offset=offset + _utf16_length(SIGNATURE_MARKER) + 1,
                length=_utf16_length(SIGNATURE_HANDLE),
                url=SIGNATURE_URL,
            )
        )
    if _utf16_length(signed_text) > max_length:
        raise ValueError(
            f"Telegram message exceeds the {max_length}-character limit after adding the signature"
        )
    return signed_text, signature_entities


class SignedBot(Bot):
    """Bot subclass that adds the shared signature to Telegram text output."""

    def _signed_text_method(
        self,
        method: Any,
        *,
        text_field: str,
        entities_field: str,
        max_length: int,
    ) -> Any:
        text = getattr(method, text_field, None)
        if isinstance(text, str):
            parse_mode = getattr(method, "parse_mode", self.default.parse_mode)
            if isinstance(parse_mode, Default):
                parse_mode = self.default.parse_mode
            entities = getattr(method, entities_field, None)
            signed_text, signed_entities = append_signature(
                text,
                parse_mode=parse_mode,
                entities=entities,
                max_length=max_length,
            )
            updates = {text_field: signed_text}
            if signed_entities is not entities:
                updates[entities_field] = signed_entities
            return method.model_copy(update=updates)
        return method

    def _signed_media_group(self, method: SendMediaGroup) -> SendMediaGroup:
        copied_media = []
        changed = False
        for item in method.media:
            caption = getattr(item, "caption", None)
            if not isinstance(caption, str):
                copied_media.append(item)
                continue

            parse_mode = getattr(item, "parse_mode", self.default.parse_mode)
            if isinstance(parse_mode, Default):
                parse_mode = self.default.parse_mode
            entities = getattr(item, "caption_entities", None)
            signed_caption, signed_entities = append_signature(
                caption,
                parse_mode=parse_mode,
                entities=entities,
                max_length=MAX_CAPTION_LENGTH,
            )
            if signed_caption == caption and signed_entities is entities:
                copied_media.append(item)
                continue

            updates = {"caption": signed_caption}
            if signed_entities is not entities:
                updates["caption_entities"] = signed_entities
            copied_media.append(item.model_copy(update=updates))
            changed = True

        if changed:
            return method.model_copy(update={"media": copied_media})
        return method

    async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
        if isinstance(method, SendMessage):
            method = self._signed_text_method(
                method,
                text_field="text",
                entities_field="entities",
                max_length=MAX_MESSAGE_LENGTH,
            )
        elif isinstance(
            method,
            (SendPhoto, SendDocument, SendVideo, SendAudio, SendVoice, SendAnimation),
        ):
            method = self._signed_text_method(
                method,
                text_field="caption",
                entities_field="caption_entities",
                max_length=MAX_CAPTION_LENGTH,
            )
        elif isinstance(method, EditMessageText):
            method = self._signed_text_method(
                method,
                text_field="text",
                entities_field="entities",
                max_length=MAX_MESSAGE_LENGTH,
            )
        elif isinstance(method, EditMessageCaption):
            method = self._signed_text_method(
                method,
                text_field="caption",
                entities_field="caption_entities",
                max_length=MAX_CAPTION_LENGTH,
            )
        elif isinstance(method, SendMediaGroup):
            method = self._signed_media_group(method)
        return await super().__call__(method, request_timeout=request_timeout)
