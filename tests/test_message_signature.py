import unittest
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.types import InputMediaPhoto, Message, MessageEntity

from bot.message_signature import (
    MAX_CAPTION_LENGTH,
    MAX_MESSAGE_LENGTH,
    SIGNATURE_HANDLE,
    SIGNATURE_MARKER,
    SIGNATURE_URL,
    SignedBot,
    append_signature,
)


class MessageSignatureTests(unittest.TestCase):
    def test_plain_message_gets_signature_at_end_with_utf16_entities(self):
        source_entities = [MessageEntity(type="bold", offset=0, length=2)]
        text, entities = append_signature("🙂Тест", entities=source_entities)

        self.assertEqual(
            text,
            f"🙂Тест\n\n{SIGNATURE_MARKER} {SIGNATURE_HANDLE}",
        )
        self.assertEqual(source_entities, [MessageEntity(type="bold", offset=0, length=2)])
        self.assertEqual(entities[0], source_entities[0])
        self.assertEqual((entities[1].type, entities[1].offset, entities[1].length), ("bold", 8, 19))
        self.assertEqual(
            (
                entities[2].type,
                entities[2].offset,
                entities[2].length,
                entities[2].url,
            ),
            ("text_link", 28, 17, SIGNATURE_URL),
        )

    def test_signature_is_not_added_twice_when_already_at_end(self):
        original = f"Основний текст\n\n{SIGNATURE_MARKER} {SIGNATURE_HANDLE}"

        text, entities = append_signature(original)

        self.assertEqual(text, original)
        self.assertIsNone(entities)

    def test_signature_in_message_body_does_not_prevent_appending_footer(self):
        text, _ = append_signature(
            f"Зв'яжись із {SIGNATURE_HANDLE} — {SIGNATURE_MARKER}"
        )

        self.assertTrue(text.endswith(f"\n\n{SIGNATURE_MARKER} {SIGNATURE_HANDLE}"))

    def test_html_formatting_preserves_existing_markup(self):
        text, entities = append_signature(
            "<b>Основний текст</b>",
            parse_mode=ParseMode.HTML,
        )

        self.assertEqual(
            text,
            "<b>Основний текст</b>\n\n"
            f'<b>{SIGNATURE_MARKER}</b> '
            f'<a href="{SIGNATURE_URL}">{SIGNATURE_HANDLE}</a>',
        )
        self.assertIsNone(entities)

    def test_markdown_formatting_preserves_format(self):
        text, entities = append_signature(
            "*Основний текст*",
            parse_mode=ParseMode.MARKDOWN,
        )

        self.assertEqual(
            text,
            "*Основний текст*\n\n"
            f"*{SIGNATURE_MARKER}* [{SIGNATURE_HANDLE}]({SIGNATURE_URL})",
        )
        self.assertIsNone(entities)

    def test_markdown_v2_output_has_only_required_username_escapes(self):
        text, entities = append_signature(
            "*Основний текст*",
            parse_mode=ParseMode.MARKDOWN_V2,
        )

        self.assertEqual(
            text,
            "*Основний текст*\n\n"
            f"*{SIGNATURE_MARKER}* "
            f"[@Alerts\\_Light\\_bot]({SIGNATURE_URL})",
        )
        self.assertNotIn(r"\@", text)
        self.assertNotIn(r"\\_", text)
        self.assertIsNone(entities)

    def test_message_and_caption_limits_reject_without_truncating(self):
        message_suffix = f"\n\n{SIGNATURE_MARKER} {SIGNATURE_HANDLE}"
        message = "x" * (MAX_MESSAGE_LENGTH - len(message_suffix))
        signed_message, _ = append_signature(message)
        self.assertEqual(len(signed_message), MAX_MESSAGE_LENGTH)

        with self.assertRaisesRegex(ValueError, "4096-character limit"):
            append_signature(message + "x")

        caption = "x" * (MAX_CAPTION_LENGTH - len(message_suffix))
        signed_caption, _ = append_signature(
            caption,
            max_length=MAX_CAPTION_LENGTH,
        )
        self.assertEqual(len(signed_caption), MAX_CAPTION_LENGTH)

        with self.assertRaisesRegex(ValueError, "1024-character limit"):
            append_signature(
                caption + "x",
                max_length=MAX_CAPTION_LENGTH,
            )

    def test_utf16_length_is_used_for_telegram_boundary(self):
        message_suffix = f"\n\n{SIGNATURE_MARKER} {SIGNATURE_HANDLE}"
        exact_message = (
            "🙂" * ((MAX_MESSAGE_LENGTH - len(message_suffix)) // 2)
            + "x"
        )
        exact_text, _ = append_signature(exact_message)
        self.assertEqual(
            len(exact_text.encode("utf-16-le")) // 2,
            MAX_MESSAGE_LENGTH,
        )

        message = exact_message + "🙂"
        with self.assertRaisesRegex(ValueError, "4096-character limit"):
            append_signature(message)


class SignedBotCallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = SignedBot(token="123456:TEST")

    async def asyncTearDown(self):
        await self.bot.session.close()

    async def test_send_message_signs_positional_text(self):
        with patch.object(Bot, "__call__", new=AsyncMock()) as api_call:
            await self.bot.send_message(42, "Тест")

        sent = api_call.await_args.args[0]
        self.assertTrue(sent.text.endswith(f"\n\n{SIGNATURE_MARKER} {SIGNATURE_HANDLE}"))
        self.assertEqual([entity.type for entity in sent.entities], ["bold", "text_link"])

    async def test_message_answer_is_signed_through_bot_call(self):
        message = Message.model_validate(
            {
                "message_id": 1,
                "date": "2026-12-01T12:00:00+00:00",
                "chat": {"id": 42, "type": "private"},
            }
        ).as_(self.bot)

        with patch.object(Bot, "__call__", new=AsyncMock()) as api_call:
            await message.answer("Відповідь через Message.answer")

        sent = api_call.await_args.args[0]
        self.assertEqual(type(sent).__name__, "SendMessage")
        self.assertTrue(sent.text.endswith(f"\n\n{SIGNATURE_MARKER} {SIGNATURE_HANDLE}"))

    async def test_edit_message_text_signs_positional_and_keyword_text(self):
        with patch.object(Bot, "__call__", new=AsyncMock()) as api_call:
            await self.bot.edit_message_text("Позиційний текст", chat_id=42, message_id=1)
            await self.bot.edit_message_text(
                text="Текст keyword",
                chat_id=42,
                message_id=2,
            )

        sent_texts = [call.args[0].text for call in api_call.await_args_list]
        self.assertTrue(sent_texts[0].startswith("Позиційний текст\n\n"))
        self.assertTrue(sent_texts[1].startswith("Текст keyword\n\n"))

    async def test_each_caption_send_method_adds_signature(self):
        media_fields = {
            "send_photo": "photo",
            "send_document": "document",
            "send_video": "video",
            "send_audio": "audio",
            "send_voice": "voice",
            "send_animation": "animation",
        }
        for method_name, media_field in media_fields.items():
            with self.subTest(method=method_name):
                with patch.object(Bot, "__call__", new=AsyncMock()) as api_call:
                    await getattr(self.bot, method_name)(
                        chat_id=42,
                        **{media_field: "file-id"},
                        caption="Опис медіа",
                    )

                caption = api_call.await_args.args[0].caption
                self.assertTrue(caption.endswith(f"{SIGNATURE_MARKER} {SIGNATURE_HANDLE}"))
                self.assertEqual(
                    [entity.type for entity in api_call.await_args.args[0].caption_entities],
                    ["bold", "text_link"],
                )

    async def test_send_photo_accepts_positional_caption_and_rejects_over_limit(self):
        with patch.object(Bot, "__call__", new=AsyncMock()) as api_call:
            await self.bot.send_photo(42, "file-id", None, None, None, "Підпис")

            caption_suffix = f"\n\n{SIGNATURE_MARKER} {SIGNATURE_HANDLE}"
            too_long_caption = "x" * (MAX_CAPTION_LENGTH - len(caption_suffix) + 1)
            with self.assertRaisesRegex(ValueError, "1024-character limit"):
                await self.bot.send_photo(
                    chat_id=42,
                    photo="file-id",
                    caption=too_long_caption,
                )

        api_call.assert_awaited_once()
        self.assertTrue(api_call.await_args.args[0].caption.startswith("Підпис\n\n"))

    async def test_media_group_copies_media_and_adds_caption_once(self):
        original_media = InputMediaPhoto(media="photo-id", caption="Графік")
        existing_signature = (
            f"Уже підписано\n\n{SIGNATURE_MARKER} {SIGNATURE_HANDLE}"
        )
        signed_media = InputMediaPhoto(media="other-id", caption=existing_signature)

        with patch.object(Bot, "__call__", new=AsyncMock()) as api_call:
            await self.bot.send_media_group(
                42,
                [original_media, signed_media],
            )

        sent_media = api_call.await_args.args[0].media
        self.assertIsNot(sent_media[0], original_media)
        self.assertIs(sent_media[1], signed_media)
        self.assertEqual(original_media.caption, "Графік")
        self.assertEqual(signed_media.caption, existing_signature)
        self.assertTrue(sent_media[0].caption.endswith(f"{SIGNATURE_MARKER} {SIGNATURE_HANDLE}"))
        self.assertEqual(sent_media[1].caption, existing_signature)

    async def test_edit_message_caption_accepts_positional_caption(self):
        with patch.object(Bot, "__call__", new=AsyncMock()) as api_call:
            await self.bot.edit_message_caption(None, 42, 1, None, "Позиційний caption")

        method = api_call.await_args.args[0]
        caption = method.caption
        self.assertTrue(caption.startswith("Позиційний caption\n\n"))
        self.assertEqual(
            [entity.type for entity in method.caption_entities],
            ["bold", "text_link"],
        )

    async def test_callback_acknowledgement_is_not_signed(self):
        with patch.object(Bot, "__call__", new=AsyncMock()) as api_call:
            await self.bot.answer_callback_query("callback-id", text="Збережено")

        method = api_call.await_args.args[0]
        self.assertEqual(type(method).__name__, "AnswerCallbackQuery")
        self.assertEqual(method.text, "Збережено")


if __name__ == "__main__":
    unittest.main()
