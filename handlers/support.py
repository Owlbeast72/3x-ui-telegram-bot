import html
import logging
from datetime import datetime, timezone
import aiohttp
from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import func, select

from config import ADMIN_TELEGRAM_ID
from storage.database import (
    ReceiptSubmission,
    SupportMessage,
    SupportTicket,
    async_session_maker,
    get_or_create_user,
)
from utils.receipt_scanner import OCRExecutionError, OCRUnavailableError, scan_receipt_image

router = Router()
logger = logging.getLogger(__name__)


class SupportStates(StatesGroup):
    waiting_for_ticket_text = State()
    waiting_for_user_reply = State()
    waiting_for_admin_reply = State()
    waiting_for_receipt = State()
    waiting_for_receipt_reject_reason = State()


SUPPORT_STATUSES = {
    "open": "🟢 Открыт",
    "answered": "💬 Есть ответ",
    "closed": "✅ Закрыт",
}

RECEIPT_STATUSES = {
    "pending": "🟡 На проверке",
    "approved": "✅ Подтвержден",
    "rejected": "❌ Отклонен",
}


def admin_only(event: CallbackQuery | Message) -> bool:
    return event.from_user.id == ADMIN_TELEGRAM_ID


def get_support_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📝 Создать обращение", callback_data="support_create")],
            [InlineKeyboardButton(text="🧾 Отправить чек", callback_data="receipt_create")],
            [InlineKeyboardButton(text="📂 Мои обращения", callback_data="support_my_tickets")],
            [InlineKeyboardButton(text="◀️ Назад", callback_data="help_main")],
        ]
    )


def get_ticket_controls(ticket_id: int, is_admin: bool = False, ticket_status: str | None = None) -> InlineKeyboardMarkup:
    buttons = []
    is_closed = ticket_status == "closed"
    if is_admin:
        if not is_closed:
            buttons.append([InlineKeyboardButton(text="💬 Ответить", callback_data=f"support_admin_reply_{ticket_id}")])
            buttons.append([InlineKeyboardButton(text="✅ Закрыть", callback_data=f"support_admin_close_{ticket_id}")])
        buttons.append([InlineKeyboardButton(text="⬅️ В админку", callback_data="admin_menu")])
    else:
        if not is_closed:
            buttons.append([InlineKeyboardButton(text="💬 Дополнить", callback_data=f"support_user_reply_{ticket_id}")])
        buttons.extend([
            [InlineKeyboardButton(text="📂 К списку", callback_data="support_my_tickets")],
            [InlineKeyboardButton(text="📝 Новое обращение", callback_data="support_create")],
            [InlineKeyboardButton(text="◀️ В меню", callback_data="start_menu")],
        ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_receipt_controls(receipt_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"receipt_approve_{receipt_id}")],
            [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"receipt_reject_{receipt_id}")],
            [InlineKeyboardButton(text="⬅️ В админку", callback_data="admin_menu")],
        ]
    )


async def _download_telegram_file(bot: Bot, file_id: str) -> bytes:
    telegram_file = await bot.get_file(file_id)
    url = f"https://api.telegram.org/file/bot{bot.token}/{telegram_file.file_path}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=60)) as response:
            response.raise_for_status()
            return await response.read()


async def _format_ticket_text(ticket: SupportTicket, messages: list[SupportMessage]) -> str:
    lines = [
        f"🆘 <b>Обращение #{ticket.id}</b>",
        f"Статус: <b>{SUPPORT_STATUSES.get(ticket.status, ticket.status)}</b>",
        f"Создано: {ticket.created_at[:16].replace('T', ' ')} UTC",
        "",
        "<b>Переписка:</b>",
    ]
    for entry in messages[-10:]:
        role = "👤 Пользователь" if entry.sender_role == "user" else "👨‍💻 Администратор"
        lines.append(f"\n{role} ({entry.created_at[:16].replace('T', ' ')} UTC):")
        lines.append(html.escape(entry.message_text or "—"))
    return "\n".join(lines)


async def _notify_admin_about_ticket(bot: Bot, ticket_id: int, user: Message, ticket_text: str):
    lines = [
        f"🆘 <b>Новое обращение #{ticket_id}</b>",
        "",
        f"От: {html.escape(user.from_user.full_name)}",
    ]
    if user.from_user.username:
        lines.append(f"Username: @{html.escape(user.from_user.username)}")
    lines.extend([
        f"Telegram ID: <code>{user.from_user.id}</code>",
        "",
        html.escape(ticket_text),
    ])
    await bot.send_message(
        ADMIN_TELEGRAM_ID,
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=get_ticket_controls(ticket_id, is_admin=True, ticket_status="open"),
    )


async def _notify_admin_about_receipt(bot: Bot, receipt: ReceiptSubmission, user: Message):
    media_caption = f"🧾 Новый чек #{receipt.id} от пользователя {html.escape(user.from_user.full_name)}"
    text = (
        f"🧾 <b>Новый чек #{receipt.id}</b>\n"
        f"Пользователь: {html.escape(user.from_user.full_name)}\n"
        f"Telegram ID: <code>{user.from_user.id}</code>\n"
        f"Статус сканера: <b>{receipt.scanner_status}</b>\n"
        f"Сумма: <b>{receipt.amount_text or 'не распознана'}</b>\n"
        f"Дата: <b>{receipt.payment_date_text or 'не распознана'}</b>\n"
        f"Номер: <b>{receipt.receipt_number or 'не распознан'}</b>\n\n"
        f"<b>OCR:</b>\n<code>{html.escape((receipt.scanned_text or 'Пусто')[:2500])}</code>"
    )
    if receipt.image_type == "photo":
        await bot.send_photo(
            ADMIN_TELEGRAM_ID,
            receipt.image_file_id,
            caption=media_caption[:1024],
            parse_mode=ParseMode.HTML,
        )
    else:
        await bot.send_document(
            ADMIN_TELEGRAM_ID,
            receipt.image_file_id,
            caption=media_caption[:1024],
            parse_mode=ParseMode.HTML,
        )
    await bot.send_message(
        ADMIN_TELEGRAM_ID,
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_receipt_controls(receipt.id),
    )


@router.callback_query(F.data == "help_support")
async def help_support(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    support_text = (
        "📬 <b>Поддержка и чеки</b>\n\n"
        "Здесь можно:\n"
        "• создать обращение в поддержку;\n"
        "• отправить чек об оплате на проверку;\n"
        "• посмотреть статус своих обращений.\n\n"
        "💡 В обращении укажите проблему, дату и номер заказа/конфига, если он есть."
    )
    await callback.message.edit_text(support_text, reply_markup=get_support_menu_keyboard(), parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "support_create")
async def support_create(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SupportStates.waiting_for_ticket_text)
    await callback.message.edit_text(
        "📝 <b>Новое обращение</b>\n\nОтправьте одним сообщением описание проблемы.\n"
        "Можно указать номер конфига, дату оплаты и шаги, после которых возникла ошибка.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Отмена", callback_data="help_support")]]),
    )


@router.message(StateFilter(SupportStates.waiting_for_ticket_text))
async def handle_support_ticket(message: Message, state: FSMContext, bot: Bot):
    text = (message.text or message.caption or "").strip()
    if len(text) < 10:
        await message.answer("❌ Опишите проблему подробнее, минимум 10 символов.")
        return

    await get_or_create_user(
        str(message.from_user.id),
        username=message.from_user.username or "",
        first_name=message.from_user.first_name or "Anonymous",
    )

    now = datetime.now(timezone.utc).isoformat()
    async with async_session_maker() as session:
        ticket = SupportTicket(
            user_tg_id=str(message.from_user.id),
            username=message.from_user.username or "",
            status="open",
            created_at=now,
            updated_at=now,
        )
        session.add(ticket)
        await session.flush()

        session.add(
            SupportMessage(
                ticket_id=ticket.id,
                sender_role="user",
                sender_tg_id=str(message.from_user.id),
                message_text=text,
                created_at=now,
            )
        )
        await session.commit()
        ticket_id = ticket.id

    await state.clear()
    await message.answer(
        f"✅ Обращение <b>#{ticket_id}</b> создано. Мы отправили его администратору.",
        parse_mode=ParseMode.HTML,
        reply_markup=get_ticket_controls(ticket_id, is_admin=False, ticket_status="open"),
    )
    await _notify_admin_about_ticket(bot, ticket_id, message, text)


@router.callback_query(F.data == "support_my_tickets")
async def support_my_tickets(callback: CallbackQuery):
    async with async_session_maker() as session:
        result = await session.execute(
            select(SupportTicket)
            .where(SupportTicket.user_tg_id == str(callback.from_user.id))
            .order_by(SupportTicket.id.desc())
            .limit(10)
        )
        tickets = result.scalars().all()

    if not tickets:
        await callback.message.edit_text(
            "📂 У вас пока нет обращений.",
            reply_markup=get_support_menu_keyboard(),
        )
        return

    keyboard = [
        [InlineKeyboardButton(text=f"#{ticket.id} · {SUPPORT_STATUSES.get(ticket.status, ticket.status)}", callback_data=f"support_view_{ticket.id}")]
        for ticket in tickets
    ]
    keyboard.append([InlineKeyboardButton(text="◀️ Назад", callback_data="help_support")])
    await callback.message.edit_text(
        "📂 <b>Ваши обращения</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard),
    )


@router.callback_query(F.data.startswith("support_view_"))
async def support_view(callback: CallbackQuery):
    ticket_id = int(callback.data.rsplit("_", 1)[-1])
    async with async_session_maker() as session:
        ticket = await session.get(SupportTicket, ticket_id)
        if not ticket or (ticket.user_tg_id != str(callback.from_user.id) and callback.from_user.id != ADMIN_TELEGRAM_ID):
            await callback.answer("Обращение не найдено.", show_alert=True)
            return
        result = await session.execute(
            select(SupportMessage).where(SupportMessage.ticket_id == ticket_id).order_by(SupportMessage.id.asc())
        )
        messages = result.scalars().all()

    await callback.message.edit_text(
        await _format_ticket_text(ticket, messages),
        parse_mode=ParseMode.HTML,
        reply_markup=get_ticket_controls(ticket_id, is_admin=callback.from_user.id == ADMIN_TELEGRAM_ID, ticket_status=ticket.status),
    )


@router.callback_query(F.data.startswith("support_admin_reply_"), lambda c: admin_only(c))
async def support_admin_reply(callback: CallbackQuery, state: FSMContext):
    ticket_id = int(callback.data.rsplit("_", 1)[-1])
    await state.set_state(SupportStates.waiting_for_admin_reply)
    await state.update_data(ticket_id=ticket_id)
    await callback.message.edit_text(
        f"💬 <b>Ответ на обращение #{ticket_id}</b>\n\nОтправьте сообщение пользователю.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Отмена", callback_data=f"support_view_{ticket_id}")]]),
    )


@router.message(StateFilter(SupportStates.waiting_for_admin_reply), lambda m: admin_only(m))
async def handle_support_admin_reply(message: Message, state: FSMContext, bot: Bot):
    text = (message.text or message.caption or "").strip()
    if not text:
        await message.answer("❌ Ответ не может быть пустым.")
        return

    data = await state.get_data()
    ticket_id = int(data["ticket_id"])
    now = datetime.now(timezone.utc).isoformat()

    async with async_session_maker() as session:
        ticket = await session.get(SupportTicket, ticket_id)
        if not ticket:
            await message.answer("❌ Обращение не найдено.")
            await state.clear()
            return

        session.add(
            SupportMessage(
                ticket_id=ticket_id,
                sender_role="admin",
                sender_tg_id=str(message.from_user.id),
                message_text=text,
                created_at=now,
            )
        )
        ticket.status = "answered"
        ticket.updated_at = now
        ticket.replied_at = now
        await session.commit()
        user_tg_id = ticket.user_tg_id

    await state.clear()
    await bot.send_message(
        int(user_tg_id),
        (
            f"💬 <b>Ответ по обращению #{ticket_id}</b>\n\n"
            f"{html.escape(text)}"
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=get_ticket_controls(ticket_id, is_admin=False, ticket_status="answered"),
    )
    await message.answer("✅ Ответ отправлен пользователю.")


@router.callback_query(F.data.startswith("support_admin_close_"), lambda c: admin_only(c))
async def support_admin_close(callback: CallbackQuery):
    ticket_id = int(callback.data.rsplit("_", 1)[-1])
    now = datetime.now(timezone.utc).isoformat()
    async with async_session_maker() as session:
        ticket = await session.get(SupportTicket, ticket_id)
        if not ticket:
            await callback.answer("Обращение не найдено.", show_alert=True)
            return
        ticket.status = "closed"
        ticket.updated_at = now
        ticket.closed_at = now
        user_tg_id = ticket.user_tg_id
        await session.commit()

    await callback.answer("Обращение закрыто.")
    await callback.message.edit_reply_markup(reply_markup=get_ticket_controls(ticket_id, is_admin=True, ticket_status="closed"))
    await callback.bot.send_message(
        int(user_tg_id),
        f"✅ Обращение <b>#{ticket_id}</b> закрыто администратором.",
        parse_mode=ParseMode.HTML,
        reply_markup=get_ticket_controls(ticket_id, is_admin=False, ticket_status="closed"),
    )


@router.callback_query(F.data.startswith("support_user_reply_"))
async def support_user_reply_start(callback: CallbackQuery, state: FSMContext):
    ticket_id = int(callback.data.rsplit("_", 1)[-1])
    async with async_session_maker() as session:
        ticket = await session.get(SupportTicket, ticket_id)
        if not ticket or ticket.user_tg_id != str(callback.from_user.id):
            await callback.answer("Обращение не найдено.", show_alert=True)
            return
        if ticket.status == "closed":
            await callback.answer("Обращение уже закрыто.", show_alert=True)
            return

    await state.set_state(SupportStates.waiting_for_user_reply)
    await state.update_data(ticket_id=ticket_id)
    await callback.message.answer(
        f"💬 Отправьте дополнительное сообщение для обращения #{ticket_id}.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Отмена", callback_data=f"support_view_{ticket_id}")]]),
    )


@router.message(StateFilter(SupportStates.waiting_for_user_reply))
async def handle_support_user_reply(message: Message, state: FSMContext, bot: Bot):
    text = (message.text or message.caption or "").strip()
    if len(text) < 3:
        await message.answer("❌ Сообщение слишком короткое.")
        return

    data = await state.get_data()
    ticket_id = int(data["ticket_id"])
    now = datetime.now(timezone.utc).isoformat()

    async with async_session_maker() as session:
        ticket = await session.get(SupportTicket, ticket_id)
        if not ticket or ticket.user_tg_id != str(message.from_user.id):
            await message.answer("❌ Обращение не найдено.")
            await state.clear()
            return
        if ticket.status == "closed":
            await message.answer("❌ Обращение уже закрыто.")
            await state.clear()
            return

        session.add(
            SupportMessage(
                ticket_id=ticket_id,
                sender_role="user",
                sender_tg_id=str(message.from_user.id),
                message_text=text,
                created_at=now,
            )
        )
        ticket.status = "open"
        ticket.updated_at = now
        await session.commit()

    await state.clear()
    await message.answer(
        f"✅ Дополнение к обращению #{ticket_id} отправлено.",
        parse_mode=ParseMode.HTML,
        reply_markup=get_ticket_controls(ticket_id, is_admin=False, ticket_status="open"),
    )
    await _notify_admin_about_ticket(bot, ticket_id, message, text)


@router.callback_query(F.data == "receipt_create")
async def receipt_create(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SupportStates.waiting_for_receipt)
    await callback.message.edit_text(
        "🧾 <b>Проверка чека</b>\n\n"
        "Отправьте фото или изображение чека.\n"
        "Можно добавить подпись: сумма, дата оплаты, последние цифры карты или номер операции.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Отмена", callback_data="help_support")]]),
    )


@router.message(StateFilter(SupportStates.waiting_for_receipt))
async def handle_receipt_upload(message: Message, state: FSMContext, bot: Bot):
    file_id = None
    image_type = None

    if message.photo:
        file_id = message.photo[-1].file_id
        image_type = "photo"
    elif message.document and (message.document.mime_type or "").startswith("image/"):
        file_id = message.document.file_id
        image_type = "document"
    else:
        await message.answer("❌ Подходит только фото или документ-изображение.")
        return

    await get_or_create_user(
        str(message.from_user.id),
        username=message.from_user.username or "",
        first_name=message.from_user.first_name or "Anonymous",
    )

    caption = (message.caption or "").strip() or None
    scan_result = {
        "scanned_text": caption,
        "scanner_status": "upload_only",
        "amount_text": None,
        "payment_date_text": None,
        "receipt_number": None,
    }

    try:
        image_bytes = await _download_telegram_file(bot, file_id)
        scan_result = scan_receipt_image(image_bytes, caption)
    except OCRUnavailableError as exc:
        logger.warning("OCR недоступен: %s", exc)
        scan_result["scanner_status"] = "ocr_unavailable"
    except OCRExecutionError as exc:
        logger.warning("OCR завершился с ошибкой: %s", exc)
        scan_result["scanner_status"] = "scan_failed"
    except Exception as exc:
        logger.exception("Не удалось обработать чек: %s", exc)
        scan_result["scanner_status"] = "scan_failed"

    now = datetime.now(timezone.utc).isoformat()
    async with async_session_maker() as session:
        receipt = ReceiptSubmission(
            user_tg_id=str(message.from_user.id),
            username=message.from_user.username or "",
            status="pending",
            image_file_id=file_id,
            image_type=image_type,
            original_caption=caption,
            scanned_text=scan_result.get("scanned_text"),
            amount_text=scan_result.get("amount_text"),
            payment_date_text=scan_result.get("payment_date_text"),
            receipt_number=scan_result.get("receipt_number"),
            scanner_status=scan_result.get("scanner_status", "pending"),
            created_at=now,
        )
        session.add(receipt)
        await session.commit()
        await session.refresh(receipt)

    await state.clear()
    await message.answer(
        (
            f"✅ Чек <b>#{receipt.id}</b> отправлен на проверку.\n"
            f"Статус OCR: <b>{receipt.scanner_status}</b>\n"
            f"Сумма: <b>{receipt.amount_text or 'не распознана'}</b>\n"
            f"Дата: <b>{receipt.payment_date_text or 'не распознана'}</b>"
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=get_support_menu_keyboard(),
    )
    await _notify_admin_about_receipt(bot, receipt, message)


@router.callback_query(F.data.startswith("receipt_approve_"), lambda c: admin_only(c))
async def receipt_approve(callback: CallbackQuery):
    receipt_id = int(callback.data.rsplit("_", 1)[-1])
    now = datetime.now(timezone.utc).isoformat()
    async with async_session_maker() as session:
        receipt = await session.get(ReceiptSubmission, receipt_id)
        if not receipt:
            await callback.answer("Чек не найден.", show_alert=True)
            return
        receipt.status = "approved"
        receipt.admin_comment = "Чек подтвержден администратором."
        receipt.reviewed_at = now
        await session.commit()
        user_tg_id = receipt.user_tg_id

    await callback.answer("Чек подтвержден.")
    await callback.bot.send_message(
        int(user_tg_id),
        f"✅ Чек <b>#{receipt_id}</b> подтвержден администратором.",
        parse_mode=ParseMode.HTML,
        reply_markup=get_support_menu_keyboard(),
    )


@router.callback_query(F.data.startswith("receipt_reject_"), lambda c: admin_only(c))
async def receipt_reject_start(callback: CallbackQuery, state: FSMContext):
    receipt_id = int(callback.data.rsplit("_", 1)[-1])
    await state.set_state(SupportStates.waiting_for_receipt_reject_reason)
    await state.update_data(receipt_id=receipt_id)
    await callback.message.answer(
        f"❌ Укажите причину отклонения чека #{receipt_id} одним сообщением.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Отмена", callback_data="admin_menu")]]),
    )


@router.message(StateFilter(SupportStates.waiting_for_receipt_reject_reason), lambda m: admin_only(m))
async def receipt_reject_finish(message: Message, state: FSMContext, bot: Bot):
    reason = (message.text or message.caption or "").strip()
    if len(reason) < 3:
        await message.answer("❌ Укажите понятную причину отклонения.")
        return

    data = await state.get_data()
    receipt_id = int(data["receipt_id"])
    now = datetime.now(timezone.utc).isoformat()

    async with async_session_maker() as session:
        receipt = await session.get(ReceiptSubmission, receipt_id)
        if not receipt:
            await message.answer("❌ Чек не найден.")
            await state.clear()
            return
        receipt.status = "rejected"
        receipt.admin_comment = reason
        receipt.reviewed_at = now
        await session.commit()
        user_tg_id = receipt.user_tg_id

    await state.clear()
    await bot.send_message(
        int(user_tg_id),
        f"❌ Чек <b>#{receipt_id}</b> отклонен. Причина: {html.escape(reason)}",
        parse_mode=ParseMode.HTML,
        reply_markup=get_support_menu_keyboard(),
    )
    await message.answer("✅ Пользователю отправлена причина отклонения.")


@router.callback_query(F.data == "admin_support_dashboard", lambda c: admin_only(c))
async def admin_support_dashboard(callback: CallbackQuery):
    async with async_session_maker() as session:
        open_tickets = await session.scalar(select(func.count()).select_from(SupportTicket).where(SupportTicket.status != "closed"))
        pending_receipts = await session.scalar(select(func.count()).select_from(ReceiptSubmission).where(ReceiptSubmission.status == "pending"))
        latest_tickets_result = await session.execute(
            select(SupportTicket).order_by(SupportTicket.id.desc()).limit(5)
        )
        latest_receipts_result = await session.execute(
            select(ReceiptSubmission).where(ReceiptSubmission.status == "pending").order_by(ReceiptSubmission.id.desc()).limit(5)
        )
        latest_tickets = latest_tickets_result.scalars().all()
        latest_receipts = latest_receipts_result.scalars().all()

    keyboard = []
    for ticket in latest_tickets:
        keyboard.append([InlineKeyboardButton(text=f"🆘 #{ticket.id} · {SUPPORT_STATUSES.get(ticket.status, ticket.status)}", callback_data=f"support_view_{ticket.id}")])
    for receipt in latest_receipts:
        keyboard.append([InlineKeyboardButton(text=f"🧾 #{receipt.id} · {RECEIPT_STATUSES.get(receipt.status, receipt.status)}", callback_data=f"admin_receipt_view_{receipt.id}")])
    keyboard.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_menu")])

    await callback.message.edit_text(
        (
            "<b>🛎️ Поддержка и чеки</b>\n\n"
            f"Открытых обращений: <b>{open_tickets or 0}</b>\n"
            f"Чеков на проверке: <b>{pending_receipts or 0}</b>\n\n"
            "Ниже — последние обращения и чеки."
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard),
    )


@router.callback_query(F.data.startswith("admin_receipt_view_"), lambda c: admin_only(c))
async def admin_receipt_view(callback: CallbackQuery):
    receipt_id = int(callback.data.rsplit("_", 1)[-1])
    async with async_session_maker() as session:
        receipt = await session.get(ReceiptSubmission, receipt_id)
        if not receipt:
            await callback.answer("Чек не найден.", show_alert=True)
            return

    text = (
        f"🧾 <b>Чек #{receipt.id}</b>\n"
        f"Статус: <b>{RECEIPT_STATUSES.get(receipt.status, receipt.status)}</b>\n"
        f"Пользователь: <code>{receipt.user_tg_id}</code>\n"
        f"OCR: <b>{receipt.scanner_status}</b>\n"
        f"Сумма: <b>{receipt.amount_text or 'не распознана'}</b>\n"
        f"Дата: <b>{receipt.payment_date_text or 'не распознана'}</b>\n"
        f"Номер: <b>{receipt.receipt_number or 'не распознан'}</b>\n\n"
        f"<b>Текст OCR:</b>\n<code>{html.escape((receipt.scanned_text or 'Пусто')[:2500])}</code>"
    )
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_receipt_controls(receipt.id),
    )
