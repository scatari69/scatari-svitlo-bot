import asyncio
import logging
import os
import re
import ipaddress
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, LabeledPrice, Message, RefundedPayment, ReplyKeyboardMarkup, SuccessfulPayment
from cryptography.fernet import InvalidToken
from types import SimpleNamespace
from uuid import uuid4

from . import db, diagnostics, dtek_address, ha_worker, health, notifications, ping, power_alerts, reports, report_scheduler, schedule_alerts, snmp, source_manager, zabbix_webhook, zabbix_worker
from .monitoring import power_intervals
from .statistics import Interval, calculate
from .schedules import SOURCE_NAMES, URLS, ScheduleCache, region_for, schedule_for, schedule_url
from .zabbix import ZabbixClient, ZabbixError
from .network import SafeResolver, no_redirect_trace, normalize_origin, validate_origin

router = Router()
ADMIN_ID = 174100936
TEST_POWER_EVENTS = {
    'power_off': ('ON', 'OFF'), 'power_on': ('OFF', 'ON'),
    'power_unknown': ('ON', 'UNKNOWN'), 'link_on': ('UNKNOWN', 'ON'), 'link_off': ('UNKNOWN', 'OFF'),
}
menu = ReplyKeyboardMarkup(keyboard=[
    [KeyboardButton(text="💡 Стан світла"), KeyboardButton(text="📅 Графік відключень")],
    [KeyboardButton(text="📊 Статистика"), KeyboardButton(text="🔔 Сповіщення")],
    [KeyboardButton(text="🏠 Мої об’єкти")],
], resize_keyboard=True)


class AccessControl(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = event.from_user
        if not user:
            return
        if event.chat.type != ChatType.PRIVATE:
            command = (event.text or "").split(maxsplit=1)
            if user.id == ADMIN_ID and command and command[0].split('@')[0] == '/chatid':
                return await handler(event, data)
            return
        if ((isinstance(event.text, str) and event.text.split(maxsplit=1)[:1] == ['/paysupport'])
                or isinstance(getattr(event, 'successful_payment', None), SuccessfulPayment)
                or isinstance(getattr(event, 'refunded_payment', None), RefundedPayment)):
            return await handler(event, data)
        if user.id != ADMIN_ID and not await db.remember_user(data['pool'], user.id, user.username):
            command = event.text.split(maxsplit=1)[0].split('@', 1)[0] if isinstance(event.text, str) and event.text.split() else ''
            if command == '/start':
                await subscription_welcome(event, data['pool'])
            else:
                await event.answer(f"Для початку натисніть /start. Ваш Telegram ID: {user.id}.")
            return
        return await handler(event, data)


router.message.middleware(AccessControl())


class CallbackAccess(BaseMiddleware):
    async def __call__(self, handler, event, data):
        if not event.message or event.message.chat.type != ChatType.PRIVATE:
            await event.answer()
            return
        if event.from_user.id != ADMIN_ID:
            if event.data in ('ui:welcome', 'ui:subscription', 'ui:subscribe', 'ui:unsub'):
                await db.remember_user(data['pool'], event.from_user.id, event.from_user.username)
            elif not await db.approved(data['pool'], event.from_user.id):
                await event.answer("Доступ не схвалено.", show_alert=True)
                return
        return await handler(event, data)


router.callback_query.middleware(CallbackAccess())


class Form(StatesGroup):
    location_name = State()
    location_rename = State()
    dtek_address = State()
    recipient_id = State()
    zabbix_token = State()
    zabbix_on = State()
    zabbix_off = State()
    zabbix_search = State()
    zabbix_host_search = State()
    zabbix_url = State()
    ha_url = State()
    ha_token = State()
    ha_search = State()
    ha_on = State()
    ha_off = State()
    snmp_host = State()
    snmp_community = State()
    snmp_user = State()
    snmp_auth = State()
    snmp_privacy = State()
    ping_host = State()
    statistics_date = State()
    object_limit = State()
    add_user = State()


def buttons(items):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, callback_data=value)] for label, value in items])


async def recipient_name(bot, chat_id):
    try:
        chat = await bot.get_chat(chat_id)
        return (chat.title or chat.full_name or str(chat_id))[:80]
    except TelegramAPIError:
        return str(chat_id)


def command_message(callback, text):
    return SimpleNamespace(text=text, from_user=callback.from_user, answer=callback.message.answer)


async def subscription_welcome(message, pool):
    status = await db.subscription_status(pool, message.from_user.id)
    active = status and status['expires_at'] and status['expires_at'] > datetime.now(timezone.utc)
    offer = ('⭐ Регулярна підтримка активна.' if active else '⭐ За бажанням можна підтримати бота: 69 Stars кожні 30 днів з автоматичним продовженням. Його можна скасувати.')
    await message.answer(
        '💡 Вітаємо у Svitlo Bot!\n\n'
        '📅 Графік відключень на сьогодні та завтра, якщо опублікований.\n'
        '🔔 Сповіщення про зміни графіка та фактичний стан світла.\n'
        '📊 Статистика електропостачання за даними ваших джерел.\n\n'
        + offer + '\nПідтримка добровільна і не впливає на можливості бота. Для роботи потрібен доступ від адміністратора.\n'
        f'Повідомте адміністратору ваш Telegram ID: {message.from_user.id}.',
        reply_markup=buttons([('⭐ Керувати підтримкою' if active else '⭐ Підтримати бота', 'ui:subscription')]))


async def objects_menu(message, pool):
    rows = await db.list_locations(pool, message.from_user.id)
    items = [(row['name'], f"ui:object:{row['id']}") for row in rows]
    items.append(('➕ Додати об’єкт', 'ui:add'))
    if message.from_user.id != ADMIN_ID:
        items.append(('⭐ Підтримати бота', 'ui:subscription'))
    await message.answer('🏠 Мої об’єкти:' if rows else 'Об’єктів ще немає. Додайте перший об’єкт.', reply_markup=buttons(items))


async def object_menu(message, pool, owner_id, location_id):
    location = await db.get_location(pool, owner_id, location_id)
    if not location:
        await message.answer('Об’єкт не знайдено.')
        return
    await message.answer(f"📍 {location['name']}", reply_markup=buttons([
        ('💡 Стан світла', f'ui:status:{location_id}'),
        ('📅 Переглянути графік', f'ui:schedule:{location_id}'),
        ('📤 Надіслати графік', f'ui:sendlist:{location_id}'),
        ('📊 Статистика', f'ui:statsloc:{location_id}'),
        ('⚙️ Налаштувати графік', f'ui:loc:{location_id}'),
        ('📡 Джерело і тригер', f'ui:objectsources:{location_id}'),
        ('🔔 Отримувачі', f'ui:objectrec:{location_id}'),
        (f"{'✅' if location.get('emergency_notifications', True) else '⬜'} Екстрені відключення", f'ui:emergency:{location_id}'),
        ('✏️ Перейменувати', f'ui:renameloc:{location_id}'),
        ('🗑 Видалити об’єкт', f'ui:delete:{location_id}'),
        ('⬅️ Мої об’єкти', 'ui:locations')]))


@router.message(F.text.in_({"🏠 Мої об’єкти", "⚙️ Налаштування"}), F.chat.type == ChatType.PRIVATE)
async def settings_menu(message: Message, state: FSMContext, pool):
    await state.clear()
    await objects_menu(message, pool)


@router.message(F.text.in_({"💡 Стан світла", "📅 Графік відключень", "📊 Статистика", "🔔 Сповіщення"}), F.chat.type == ChatType.PRIVATE)
async def choose_location_message(message: Message, pool):
    action = {"💡 Стан світла": "status", "📅 Графік відключень": "schedule", "📊 Статистика": "statsloc", "🔔 Сповіщення": "objectrec"}[message.text]
    rows = await db.list_locations(pool, message.from_user.id)
    await message.answer("Оберіть об’єкт:" if rows else "Об’єктів ще немає. Додайте їх у налаштуваннях.",
                         reply_markup=buttons([(row['name'], f"ui:{action}:{row['id']}") for row in rows] + [("⬅️ Мої об’єкти", "ui:locations")]))


async def send_statistics(message, pool, owner_id, location_id, kind, bounds):
    location = await db.get_location(pool, owner_id, location_id)
    if not location:
        await message.answer("Об’єкт не знайдено.")
        return
    start, end, boundaries, labels = bounds
    intervals = await power_intervals(pool, owner_id, location_id, start, end)
    first_day = start.astimezone(ZoneInfo('Europe/Kyiv')).date()
    last_day = max(start, end - timedelta(microseconds=1)).astimezone(ZoneInfo('Europe/Kyiv')).date()
    if kind == 'day':
        plan = await reports.saved_plan(pool, owner_id, location_id, first_day)
    elif kind in ('week', 'month'):
        plan = await reports.saved_plans(pool, owner_id, location_id, first_day, last_day)
    else:
        plan = None
    result, picture = await asyncio.to_thread(lambda: (calculate(intervals, start, end), reports.chart(intervals, boundaries, labels, kind, plan)))
    await message.answer_photo(BufferedInputFile(picture, filename='statistics.png'),
                               caption=reports.summary(location['name'], kind, start, end, result, intervals, datetime.now(timezone.utc)))


@router.message(Command('paysupport'), F.chat.type == ChatType.PRIVATE)
async def payment_support(message: Message):
    await message.answer('З питань оплати зверніться до адміністратора бота:', reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='Написати адміністратору', url='tg://user?id=174100936')]]))


@router.message(Form.statistics_date, F.chat.type == ChatType.PRIVATE, F.text, ~F.text.startswith('/'), ~F.text.in_({'🛠 Адмін-меню', '📊 Статистика', '🔔 Сповіщення'}))
async def receive_statistics_date(message: Message, state: FSMContext, pool):
    value = (message.text or '').strip()
    if value == 'Скасувати':
        await state.clear()
        await message.answer('Скасовано.')
        return
    context = await state.get_data()
    kind, location_id = context.get('statistics_kind'), context.get('statistics_location')
    try:
        bounds = reports.selected_period(kind, value, datetime.now(timezone.utc))
    except ValueError:
        await message.answer('Невірна дата або період ще не настав. Введіть дату у вказаному форматі або «Скасувати».')
        return
    await state.clear()
    await send_statistics(message, pool, message.from_user.id, location_id, kind, bounds)


@router.message(Form.location_name, F.chat.type == ChatType.PRIVATE, F.text, ~F.text.startswith("/"), ~F.text.in_({"🛠 Адмін-меню", "📊 Статистика", "🔔 Сповіщення"}))
async def receive_location_name(message: Message, state: FSMContext, pool):
    name = (message.text or "").strip()
    if name == "Скасувати":
        await state.clear()
        await message.answer("Скасовано.")
    elif not 1 <= len(name) <= 100:
        await message.answer("Введіть назву завдовжки до 100 символів або «Скасувати».")
    else:
        location_id = await db.add_location_with_limit(pool, message.from_user.id, name)
        await state.clear()
        if location_id is None:
            await message.answer('Досягнуто дозволеної кількості об’єктів. Зверніться до адміністратора, щоб збільшити ліміт.')
            return
        await message.answer("Об’єкт додано. Отримувачів ще не налаштовано.")
        await object_menu(message, pool, message.from_user.id, location_id)


@router.message(Form.location_rename, F.chat.type == ChatType.PRIVATE, F.text, ~F.text.startswith('/'), ~F.text.in_({'🛠 Адмін-меню', '📊 Статистика', '🔔 Сповіщення'}))
async def receive_location_rename(message: Message, state: FSMContext, pool):
    name = (message.text or '').strip()
    if name == 'Скасувати':
        await state.clear()
        await message.answer('Скасовано.')
    elif not 1 <= len(name) <= 100:
        await message.answer('Введіть назву завдовжки до 100 символів або «Скасувати».')
    else:
        location_id = (await state.get_data()).get('rename_location_id')
        updated = await db.rename_location(pool, message.from_user.id, location_id, name) if location_id else False
        await state.clear()
        await message.answer('Назву об’єкта змінено.' if updated else 'Об’єкт не знайдено.')


@router.message(Form.dtek_address, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_dtek_address(message: Message, state: FSMContext, pool, source_cipher):
    try:
        await message.delete()
    except TelegramAPIError:
        await state.clear()
        await message.answer('Не вдалося видалити повідомлення. Налаштування скасовано.')
        return
    context = await state.get_data()
    await state.clear()
    if not source_cipher or not await db.get_location(pool, message.from_user.id, context.get('dtek_location')):
        await message.answer('Об’єкт або захищене сховище недоступні.')
        return
    parts = [part.strip() for part in message.text.split('|')]
    if len(parts) != 3 or any(not part or len(part) > 120 or any(ord(c) < 32 for c in part) for part in parts):
        await message.answer('Невірний формат. Відкрийте налаштування та повторіть введення.')
        return
    encrypted = source_cipher.encrypt(json.dumps(dict(zip(('city', 'street', 'house'), parts)), ensure_ascii=False).encode())
    saved = await db.set_address_source(pool, message.from_user.id, context['dtek_location'], encrypted)
    await message.answer('Адресне джерело збережено. ДТЕК буде перевірено автоматично.' if saved else 'Об’єкт не знайдено.')


@router.message(Form.recipient_id, F.chat.type == ChatType.PRIVATE, F.text, ~F.text.startswith("/"), ~F.text.in_({"🛠 Адмін-меню", "📊 Статистика", "🔔 Сповіщення"}))
async def receive_recipient_id(message: Message, state: FSMContext, pool, bot: Bot):
    if message.from_user.id != ADMIN_ID:
        await state.clear()
        return
    target = (message.text or "").strip()
    if target == "Скасувати":
        await state.clear()
        await message.answer("Скасовано.")
        return
    if not target.lstrip('-').isascii() or not target.lstrip('-').isdigit() or len(target.lstrip('-')) > 18:
        await message.answer("Введіть числовий ID чату або «Скасувати».")
        return
    data = await state.get_data()
    await state.clear()
    proxy = SimpleNamespace(text=f"/recipient {data['location_id']} {target}", from_user=message.from_user, answer=message.answer)
    await add_recipient(proxy, pool, bot)


@router.message(Form.zabbix_token, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_zabbix_token(message: Message, state: FSMContext, source_cipher, source_session, allowed_zabbix):
    token = message.text.strip()
    try:
        await message.delete()
    except TelegramAPIError:
        await state.clear()
        await message.answer("Не вдалося видалити повідомлення з токеном. Видаліть його вручну та відкличте токен; налаштування скасовано.")
        return
    if token.casefold() in ('скасувати', '/cancel'):
        await state.clear()
        await message.answer("Скасовано.")
        return
    if not token or len(token) > 512:
        await message.answer("Токен порожній або надто довгий. Спробуйте ще раз.")
        return
    context = await state.get_data()
    if source_cipher is None or not context.get('zabbix_url'):
        await state.clear()
        await message.answer("Налаштування застаріло. Почніть знову.")
        return
    try:
        client = ZabbixClient(source_session, context['zabbix_url'], token, allowed_zabbix)
        hosts = await client.request('host.get', {'output': ['hostid', 'name'], 'selectInterfaces': ['ip'], 'limit': 100, 'sortfield': 'name'})
    except (aiohttp.ClientError, TimeoutError, ValueError, ZabbixError):
        await message.answer("Не вдалося підключитися до Zabbix. Перевірте токен і надішліть його ще раз.")
        return
    hosts = [host for host in hosts if isinstance(host, dict) and str(host.get('hostid', '')).isdigit()]
    encrypted = source_cipher.encrypt(token.encode('utf-8')).decode('ascii')
    await state.update_data(zabbix_secret=encrypted, zabbix_hosts=[str(host['hostid']) for host in hosts])
    await state.set_state(None)
    choices = []
    for index, host in enumerate(hosts):
        interfaces = host.get('interfaces') or []
        ip = next((item.get('ip') for item in interfaces if isinstance(item, dict) and item.get('ip')), '')
        label = str(host.get('name') or host['hostid'])[:55] + (f" ({ip})" if ip else '')
        choices.append((label[:100], f"zb:host:{index}"))
    await message.answer("Оберіть хост (показано до 98):" if choices else "Доступних хостів немає. Перевірте права токена.",
                         reply_markup=buttons([("🔍 Пошук хоста", "zb:searchhost")] + choices[:98] + [("⬅️ До джерел", f"ui:objectsources:{context['location_id']}")]))


async def list_ha_entities(message, state, context, cipher, session, allowed, query=''):
    try:
        origin = validate_origin(context['ha_url'], allowed)
        token = cipher.decrypt(context['ha_secret'].encode('ascii')).decode('utf-8')
        async with session.get(origin + '/api/states', headers={'Authorization': 'Bearer ' + token},
                               timeout=aiohttp.ClientTimeout(total=20), allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError('Home Assistant response')
            rows = await response.json(content_type=None)
        if not isinstance(rows, list):
            raise ValueError('Home Assistant data')
    except (KeyError, AttributeError, aiohttp.ClientError, TimeoutError, ValueError, InvalidToken):
        await message.answer("Не вдалося отримати сутності. Перевірте адресу, токен і доступність сервера.")
        return
    choices = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('entity_id'), str):
            continue
        entity = row['entity_id']
        attrs = row.get('attributes') if isinstance(row.get('attributes'), dict) else {}
        name = str(attrs.get('friendly_name') or entity)
        if query.casefold() not in (entity + ' ' + name).casefold():
            continue
        choices.append((entity, name, str(row.get('state', 'unknown'))[:128]))
    choices.sort()
    choices = choices[:10]
    await state.update_data(ha_entities=[entity for entity, _, _ in choices], ha_values=[raw for _, _, raw in choices])
    await state.set_state(None)
    items = [("🔍 Пошук сутності", "ha:search")]
    items.extend((f'{name} ({entity})'[:50], f'ha:entity:{i}') for i, (entity, name, _) in enumerate(choices))
    items.append(('⬅️ До джерел', f"ui:objectsources:{context['location_id']}"))
    await message.answer("Оберіть сутність (показано до 10; для інших скористайтеся пошуком):" if choices else "Сутностей не знайдено.", reply_markup=buttons(items))


@router.message(Form.ha_url, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_ha_url(message: Message, state: FSMContext, pool, allowed_ha):
    context = await state.get_data()
    if not await db.get_location(pool, message.from_user.id, context.get('location_id', 0)):
        await state.clear()
        await message.answer("Об’єкт не знайдено. Почніть налаштування знову.")
        return
    try:
        origin = validate_origin(message.text.strip(), allowed_ha)
    except ValueError:
        await message.answer("Введіть публічну HTTPS-адресу без шляху. Приватні адреси дозволяє адміністратор.")
        return
    await state.update_data(ha_url=origin)
    await state.set_state(Form.ha_token)
    await message.answer("Надішліть довгостроковий токен Home Assistant. Бот спробує одразу видалити повідомлення та збереже токен зашифрованим.")


@router.message(Form.ha_token, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_ha_token(message: Message, state: FSMContext, source_cipher, ha_session, allowed_ha):
    token = message.text.strip()
    try:
        await message.delete()
    except TelegramAPIError:
        await state.clear()
        await message.answer("Не вдалося видалити повідомлення з токеном. Видаліть його вручну та відкличте токен; налаштування скасовано.")
        return
    if token.casefold() in ('скасувати', '/cancel'):
        await state.clear()
        await message.answer("Скасовано.")
        return
    if not token or len(token) > 4096 or source_cipher is None:
        await message.answer("Токен порожній, надто довгий або захищене зберігання недоступне.")
        return
    await state.update_data(ha_secret=source_cipher.encrypt(token.encode()).decode('ascii'))
    await list_ha_entities(message, state, await state.get_data(), source_cipher, ha_session, allowed_ha)


@router.message(Form.ha_search, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_ha_search(message: Message, state: FSMContext, source_cipher, ha_session, allowed_ha):
    query = message.text.strip()
    if not query or len(query) > 100:
        await message.answer("Введіть частину назви до 100 символів.")
        return
    await list_ha_entities(message, state, await state.get_data(), source_cipher, ha_session, allowed_ha, query)


@router.message(Form.ha_on, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_ha_on(message: Message, state: FSMContext):
    value = message.text.strip()
    if not value or len(value) > 128 or value in ('unknown', 'unavailable'):
        await message.answer("Введіть значення до 128 символів, окрім unknown та unavailable.")
        return
    await state.update_data(ha_on=value)
    await state.set_state(Form.ha_off)
    await message.answer("Введіть значення сутності, яке означає, що світла немає:")


@router.message(Form.ha_off, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_ha_off(message: Message, state: FSMContext, pool):
    value = message.text.strip()
    context = await state.get_data()
    if not value or len(value) > 128 or value in ('unknown', 'unavailable', context.get('ha_on')):
        await message.answer("Введіть інше значення до 128 символів, окрім unknown та unavailable.")
        return
    keys = ('location_id', 'ha_url', 'ha_entity_id', 'ha_on', 'ha_secret')
    if not all(context.get(key) for key in keys):
        await state.clear()
        await message.answer("Налаштування застаріло. Почніть знову.")
        return
    location_id = context['location_id']
    if ((os.environ.get('HA_LOCATION_ID') == str(location_id) and os.environ.get('HA_OWNER_ID') == str(message.from_user.id))
            or (os.environ.get('ZABBIX_LOCATION_ID') == str(location_id) and os.environ.get('ZABBIX_OWNER_ID') == str(message.from_user.id))):
        await state.clear()
        await message.answer("Цей об’єкт вже налаштовано через змінні сервера. Спочатку приберіть старі налаштування.")
        return
    settings = {'url': context['ha_url'], 'entity_id': context['ha_entity_id'], 'on_value': context['ha_on'], 'off_value': value}
    saved = await db.set_monitoring_source(pool, message.from_user.id, location_id, 'homeassistant', settings, context['ha_secret'].encode('ascii'))
    await state.clear()
    await message.answer("✅ Home Assistant збережено. Моніторинг запуститься автоматично." if saved else "Об’єкт не знайдено.")


@router.callback_query(F.data.startswith('ha:'))
async def ha_buttons(callback: CallbackQuery, state: FSMContext, pool, source_cipher, ha_session, allowed_ha):
    await callback.answer()
    parts = callback.data.split(':')
    action = parts[1]
    context = await state.get_data()
    if action == 'start':
        await state.clear()
        rows = await db.list_locations(pool, callback.from_user.id)
        await callback.message.answer("Оберіть об’єкт для Home Assistant:" if rows else "Спочатку додайте об’єкт.",
            reply_markup=buttons([(row['name'], f"ha:loc:{row['id']}") for row in rows] + [("⬅️ Мої об’єкти", "ui:locations")]))
    elif action == 'loc' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        if not await db.get_location(pool, callback.from_user.id, int(parts[2])):
            await callback.message.answer("Об’єкт не знайдено.")
            return
        if source_cipher is None:
            await callback.message.answer("Адміністратор ще не налаштував захищене зберігання токенів.")
            return
        await state.update_data(location_id=int(parts[2]))
        await state.set_state(Form.ha_url)
        await callback.message.answer("Введіть HTTPS-адресу Home Assistant без шляху. Приватні адреси дозволяє адміністратор.")
    elif action == 'search':
        if not context.get('ha_secret'):
            await callback.message.answer("Почніть налаштування знову.")
            return
        await state.set_state(Form.ha_search)
        await callback.message.answer("Введіть частину назви або entity_id:")
    elif action == 'entity' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 4:
        index = int(parts[2]); entities = context.get('ha_entities', [])
        if not 0 <= index < len(entities):
            await callback.message.answer("Оберіть сутність знову.")
            return
        await state.update_data(ha_entity_id=entities[index])
        await state.set_state(Form.ha_on)
        values = context.get('ha_values', [])
        current = values[index] if index < len(values) else 'unknown'
        await callback.message.answer(f"Обрано {entities[index]}. Поточне значення: {current}.\nВведіть точне значення стану, яке означає, що світло є:")


@router.message(Form.snmp_host, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_snmp_host(message: Message, state: FSMContext, pool, allowed_snmp):
    context = await state.get_data()
    if not await db.get_location(pool, message.from_user.id, context.get('location_id', 0)):
        await state.clear()
        await message.answer("Об’єкт не знайдено. Почніть налаштування знову.")
        return
    try:
        host = snmp.normalize_host(message.text)
        await asyncio.wait_for(snmp.resolve_target(host, allowed_snmp), 10)
    except (OSError, asyncio.TimeoutError, ValueError):
        await message.answer("Адреса недоступна або заборонена. Приватні адреси дозволяє адміністратор.")
        return
    await state.update_data(snmp_host=host)
    await state.set_state(None)
    await message.answer("Оберіть версію SNMP:", reply_markup=buttons([('SNMPv3 (SHA/AES)', 'sn:version:3'), ('SNMPv2c (без шифрування)', 'sn:version:2c'), ('⬅️ До джерел', f"ui:objectsources:{context['location_id']}")]))


async def read_snmp_secret(message, state):
    value = message.text.strip()
    try:
        await message.delete()
    except TelegramAPIError:
        await state.clear()
        await message.answer("Не вдалося видалити секретне повідомлення. Видаліть його вручну та змініть секрет; налаштування скасовано.")
        return None
    if value.casefold() in ('скасувати', '/cancel'):
        await state.clear()
        await message.answer("Скасовано.")
        return None
    if not value or len(value) > 128:
        await message.answer("Секрет має містити від 1 до 128 символів.")
        return None
    return value


async def show_snmp_interfaces(message, state, cipher, allowed_snmp):
    context = await state.get_data()
    try:
        secret = json.loads(cipher.decrypt(context['snmp_secret'].encode('ascii')).decode('utf-8'))
        entries = await asyncio.wait_for(snmp.interfaces(context['snmp_host'], secret, allowed_snmp), 45)
    except (KeyError, AttributeError, ValueError, InvalidToken, OSError, TimeoutError, snmp.snmp_error.PySnmpError):
        await message.answer("Не вдалося отримати інтерфейси. Перевірте доступ, адресу та облікові дані SNMP.")
        return
    await state.update_data(snmp_interfaces=entries)
    await state.set_state(None)
    await message.answer("Оберіть порт (показано до 99):" if entries else "Інтерфейсів не знайдено.",
        reply_markup=buttons([(f"{item['index']}: {item['description']}"[:100], f"sn:interface:{i}") for i, item in enumerate(entries)] + [("⬅️ До джерел", f"ui:objectsources:{context['location_id']}")]))


@router.message(Form.snmp_community, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_snmp_community(message: Message, state: FSMContext, source_cipher, allowed_snmp):
    value = await read_snmp_secret(message, state)
    if value is None:
        return
    secret = {'version': '2c', 'community': value}
    await state.update_data(snmp_secret=source_cipher.encrypt(json.dumps(secret).encode()).decode('ascii'))
    await show_snmp_interfaces(message, state, source_cipher, allowed_snmp)


@router.message(Form.snmp_user, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_snmp_user(message: Message, state: FSMContext):
    value = message.text.strip()
    if not value or len(value) > 128:
        await message.answer("Введіть ім’я користувача SNMPv3 до 128 символів.")
        return
    await state.update_data(snmp_username=value)
    await state.set_state(Form.snmp_auth)
    await message.answer("Надішліть пароль автентифікації SHA (мінімум 8 символів). Повідомлення буде видалено.")


@router.message(Form.snmp_auth, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_snmp_auth(message: Message, state: FSMContext, source_cipher):
    value = await read_snmp_secret(message, state)
    if value is None:
        return
    if len(value) < 8:
        await message.answer("Пароль має містити щонайменше 8 символів.")
        return
    await state.update_data(snmp_auth_secret=source_cipher.encrypt(value.encode()).decode('ascii'))
    await state.set_state(Form.snmp_privacy)
    await message.answer("Надішліть пароль шифрування AES (мінімум 8 символів). Повідомлення буде видалено.")


@router.message(Form.snmp_privacy, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_snmp_privacy(message: Message, state: FSMContext, source_cipher, allowed_snmp):
    value = await read_snmp_secret(message, state)
    if value is None:
        return
    if len(value) < 8:
        await message.answer("Пароль має містити щонайменше 8 символів.")
        return
    context = await state.get_data()
    try:
        auth = source_cipher.decrypt(context['snmp_auth_secret'].encode('ascii')).decode('utf-8')
        secret = {'version': '3', 'username': context['snmp_username'], 'auth': auth, 'privacy': value}
    except (KeyError, InvalidToken, UnicodeDecodeError):
        await state.clear()
        await message.answer("Налаштування застаріло. Почніть знову.")
        return
    await state.update_data(snmp_secret=source_cipher.encrypt(json.dumps(secret).encode()).decode('ascii'), snmp_auth_secret=None)
    await show_snmp_interfaces(message, state, source_cipher, allowed_snmp)


@router.callback_query(F.data.startswith('sn:'))
async def snmp_buttons(callback: CallbackQuery, state: FSMContext, pool, source_cipher, allowed_snmp):
    await callback.answer()
    parts = callback.data.split(':')
    action = parts[1]
    context = await state.get_data()
    if action == 'start':
        await state.clear()
        rows = await db.list_locations(pool, callback.from_user.id)
        await callback.message.answer("Оберіть об’єкт для SNMP:" if rows else "Спочатку додайте об’єкт.",
            reply_markup=buttons([(row['name'], f"sn:loc:{row['id']}") for row in rows] + [("⬅️ Мої об’єкти", "ui:locations")]))
    elif action == 'loc' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        if not await db.get_location(pool, callback.from_user.id, int(parts[2])):
            await callback.message.answer("Об’єкт не знайдено.")
            return
        if source_cipher is None:
            await callback.message.answer("Адміністратор ще не налаштував захищене зберігання секретів.")
            return
        await state.update_data(location_id=int(parts[2]))
        await state.set_state(Form.snmp_host)
        await callback.message.answer("Введіть IP-адресу або назву SNMP-пристрою. Приватні адреси дозволяє адміністратор.")
    elif action == 'version' and len(parts) == 3 and parts[2] in ('2c', '3') and context.get('snmp_host'):
        await state.set_state(Form.snmp_community if parts[2] == '2c' else Form.snmp_user)
        await callback.message.answer("Надішліть community SNMPv2c. Повідомлення буде видалено." if parts[2] == '2c' else "Введіть ім’я користувача SNMPv3:")
    elif action == 'interface' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 4:
        index = int(parts[2]); entries = context.get('snmp_interfaces', [])
        if not 0 <= index < len(entries) or not all(context.get(k) for k in ('location_id', 'snmp_host', 'snmp_secret')):
            await callback.message.answer("Налаштування застаріло. Почніть знову.")
            return
        location_id = context['location_id']
        if ((os.environ.get('HA_LOCATION_ID') == str(location_id) and os.environ.get('HA_OWNER_ID') == str(callback.from_user.id))
                or (os.environ.get('ZABBIX_LOCATION_ID') == str(location_id) and os.environ.get('ZABBIX_OWNER_ID') == str(callback.from_user.id))):
            await state.clear()
            await callback.message.answer("Цей об’єкт вже налаштовано через змінні сервера. Спочатку приберіть старі налаштування.")
            return
        selected = entries[index]
        try:
            secret = json.loads(source_cipher.decrypt(context['snmp_secret'].encode('ascii')).decode('utf-8'))
            description, interface_name = await asyncio.wait_for(snmp.identity(context['snmp_host'], secret, selected['index'], allowed_snmp), 15)
            if description != selected['description']:
                raise ValueError('Interface identity changed')
        except (KeyError, AttributeError, ValueError, InvalidToken, OSError, TimeoutError, snmp.snmp_error.PySnmpError):
            await callback.message.answer("Не вдалося підтвердити назву інтерфейсу. Перевірте SNMP ifName і повторіть налаштування.")
            return
        settings = {'host': context['snmp_host'], 'index': selected['index'], 'description': description, 'name': interface_name}
        saved = await db.set_monitoring_source(pool, callback.from_user.id, location_id, 'snmp', settings, context['snmp_secret'].encode('ascii'))
        await state.clear()
        await callback.message.answer("✅ SNMP збережено. Переконайтеся, що стан порту відповідає наявності електропостачання." if saved else "Об’єкт не знайдено.")


@router.message(Form.ping_host, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_ping_host(message: Message, state: FSMContext, pool, allowed_ping):
    raw = (message.text or '').strip()
    if raw.casefold() in ('скасувати', '/cancel'):
        await state.clear()
        await message.answer("Скасовано.")
        return
    context = await state.get_data()
    location_id = context.get('location_id', 0)
    if not await db.get_location(pool, message.from_user.id, location_id):
        await state.clear()
        await message.answer("Об’єкт не знайдено. Почніть налаштування знову.")
        return
    if ((os.environ.get('HA_LOCATION_ID') == str(location_id) and os.environ.get('HA_OWNER_ID') == str(message.from_user.id))
            or (os.environ.get('ZABBIX_LOCATION_ID') == str(location_id) and os.environ.get('ZABBIX_OWNER_ID') == str(message.from_user.id))):
        await state.clear()
        await message.answer("Цей об’єкт вже налаштовано через змінні сервера. Спочатку приберіть старі налаштування.")
        return
    try:
        host = ping.normalize_host(raw)
        await asyncio.wait_for(ping.resolve_target(host, allowed_ping), 10)
    except (OSError, asyncio.TimeoutError, ValueError):
        await message.answer("Адреса недоступна або заборонена. Приватні адреси дозволяє адміністратор.")
        return
    saved = await db.set_monitoring_source(pool, message.from_user.id, location_id, 'ping', {'host': host}, b'')
    await state.clear()
    if not saved:
        await message.answer("Об’єкт не знайдено.")
        return
    try:
        probe = await asyncio.wait_for(ping.sample(host, allowed_ping, attempts=1, timeout=2), 10)
    except (OSError, asyncio.TimeoutError, ValueError):
        probe = None
    if probe and probe['state'] == 'ON':
        await message.answer("✅ Ping збережено. Пристрій зараз відповідає; моніторинг запуститься автоматично.")
    elif probe and probe['state'] == 'OFF':
        await message.answer("✅ Ping збережено. Пристрій зараз не відповідає (світла немає або ICMP заблоковано); моніторинг запуститься автоматично.")
    else:
        await message.answer("✅ Ping збережено. Не вдалося виконати пробний ping; моніторинг запуститься автоматично.")


@router.callback_query(F.data.startswith('pg:'))
async def ping_buttons(callback: CallbackQuery, state: FSMContext, pool):
    await callback.answer()
    parts = callback.data.split(':')
    action = parts[1]
    if action == 'start':
        await state.clear()
        rows = await db.list_locations(pool, callback.from_user.id)
        await callback.message.answer("Оберіть об’єкт для Ping:" if rows else "Спочатку додайте об’єкт.",
            reply_markup=buttons([(row['name'], f"pg:loc:{row['id']}") for row in rows] + [("⬅️ Мої об’єкти", "ui:locations")]))
    elif action == 'loc' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        if not await db.get_location(pool, callback.from_user.id, int(parts[2])):
            await callback.message.answer("Об’єкт не знайдено.")
            return
        await state.update_data(location_id=int(parts[2]))
        await state.set_state(Form.ping_host)
        await callback.message.answer("Введіть IP-адресу або домен для перевірки через ICMP ping (або «Скасувати»). Приватні адреси дозволяє адміністратор.")


@router.message(Form.zabbix_host_search, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_zabbix_host_search(message: Message, state: FSMContext, source_cipher, source_session, allowed_zabbix):
    query = message.text.strip()
    if not query or len(query) > 100:
        await message.answer("Введіть частину назви до 100 символів.")
        return
    context = await state.get_data()
    try:
        token = source_cipher.decrypt(context['zabbix_secret'].encode('ascii')).decode('utf-8')
        client = ZabbixClient(source_session, context['zabbix_url'], token, allowed_zabbix)
        params = {'output': ['hostid', 'name'], 'selectInterfaces': ['ip'], 'limit': 100, 'sortfield': 'name'}
        try:
            ipaddress.ip_address(query)
        except ValueError:
            params['search'] = {'name': query}
        else:
            interfaces = await client.request('hostinterface.get', {'output': ['hostid', 'ip'], 'filter': {'ip': query}, 'limit': 100})
            host_ids = [row['hostid'] for row in interfaces if isinstance(row, dict) and str(row.get('hostid', '')).isdigit()]
            if not host_ids:
                await state.update_data(zabbix_hosts=[])
                await state.set_state(None)
                await message.answer("Хост із такою IP-адресою не знайдено.", reply_markup=buttons([("🔍 Пошук хоста", "zb:searchhost"), ("⬅️ До джерел", f"ui:objectsources:{context['location_id']}")]))
                return
            params['hostids'] = host_ids
        hosts = await client.request('host.get', params)
    except (KeyError, AttributeError, aiohttp.ClientError, TimeoutError, ValueError, InvalidToken, ZabbixError):
        await message.answer("Не вдалося отримати список. Почніть налаштування знову.")
        return
    hosts = [host for host in hosts if isinstance(host, dict) and str(host.get('hostid', '')).isdigit()][:98]
    await state.update_data(zabbix_hosts=[str(host['hostid']) for host in hosts])
    await state.set_state(None)
    choices = [(str(host.get('name') or host['hostid'])[:100], f"zb:host:{i}") for i, host in enumerate(hosts)]
    await message.answer("Оберіть хост:" if choices else "Нічого не знайдено.", reply_markup=buttons([("🔍 Пошук хоста", "zb:searchhost")] + choices + [("⬅️ До джерел", f"ui:objectsources:{context['location_id']}")]))


@router.message(Form.zabbix_on, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_zabbix_on(message: Message, state: FSMContext):
    value = message.text.strip()
    if not value or len(value) > 128:
        await message.answer("Введіть непорожнє значення до 128 символів.")
        return
    await state.update_data(zabbix_on=value)
    await state.set_state(Form.zabbix_off)
    await message.answer("Введіть значення, яке означає, що світла немає:")


async def list_zabbix_targets(message, state, context, mode, source_cipher, source_session, allowed_zabbix, query=''):
    try:
        token = source_cipher.decrypt(context['zabbix_secret'].encode('ascii')).decode('utf-8')
        client = ZabbixClient(source_session, context['zabbix_url'], token, allowed_zabbix)
        method = 'trigger.get' if mode == 'trigger' else 'item.get'
        key, name = ('triggerid', 'description') if mode == 'trigger' else ('itemid', 'name')
        params = {'hostids': [context['zabbix_host_id']], 'output': [key, name], 'limit': 100}
        if query:
            params['search'] = {name: query}
        rows = await client.request(method, params)
    except (KeyError, AttributeError, aiohttp.ClientError, TimeoutError, ValueError, InvalidToken, ZabbixError):
        await message.answer("Не вдалося отримати список. Почніть налаштування знову.")
        return
    entries = [(str(r[key]), str(r.get(name) or r[key])) for r in rows if isinstance(r, dict) and str(r.get(key, '')).isdigit()]
    await state.update_data(zabbix_mode=mode, zabbix_targets=[entry[0] for entry in entries])
    await state.set_state(None)
    choices = [("🔍 Пошук за назвою", f"zb:search:{mode}")]
    choices.extend((label[:100], f"zb:target:{i}") for i, (_, label) in enumerate(entries[:98]))
    choices.append(("⬅️ До джерел", f"ui:objectsources:{context['location_id']}"))
    await message.answer("Оберіть тригер або елемент (показано до 98):" if entries else "Нічого не знайдено.", reply_markup=buttons(choices))


@router.message(Form.zabbix_search, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_zabbix_search(message: Message, state: FSMContext, source_cipher, source_session, allowed_zabbix):
    query = message.text.strip()
    if not query or len(query) > 100:
        await message.answer("Введіть частину назви до 100 символів.")
        return
    context = await state.get_data()
    mode = context.get('zabbix_mode')
    if mode not in ('trigger', 'item'):
        await state.clear()
        await message.answer("Налаштування застаріло. Почніть знову.")
        return
    await list_zabbix_targets(message, state, context, mode, source_cipher, source_session, allowed_zabbix, query)


@router.message(Form.zabbix_url, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_zabbix_url(message: Message, state: FSMContext, pool, allowed_zabbix):
    context = await state.get_data()
    if not await db.get_location(pool, message.from_user.id, context.get('location_id', 0)):
        await state.clear()
        await message.answer("Об’єкт не знайдено. Почніть налаштування знову.")
        return
    try:
        origin = validate_origin(message.text.strip(), allowed_zabbix)
    except ValueError:
        await message.answer("Введіть публічну HTTPS-адресу без шляху. Приватні адреси дозволяє адміністратор.")
        return
    await state.update_data(zabbix_url=origin)
    await state.set_state(Form.zabbix_token)
    await message.answer("Надішліть API-токен Zabbix. Бот спробує одразу видалити повідомлення та збереже токен зашифрованим.")


@router.message(Form.zabbix_off, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_zabbix_off(message: Message, state: FSMContext, pool):
    value = message.text.strip()
    context = await state.get_data()
    if not value or len(value) > 128 or value == context.get('zabbix_on'):
        await message.answer("Введіть інше непорожнє значення до 128 символів.")
        return
    await save_zabbix_source(message, state, pool, context, context.get('zabbix_on'), value)


async def save_zabbix_source(message, state, pool, context, on_value, off_value):
    required = ('location_id', 'zabbix_url', 'zabbix_host_id', 'zabbix_mode', 'zabbix_target_id', 'zabbix_secret')
    if not all(context.get(key) for key in required):
        await state.clear()
        await message.answer("Налаштування застаріло. Почніть знову.")
        return
    location_id = context['location_id']
    if ((os.environ.get('HA_LOCATION_ID') == str(location_id) and os.environ.get('HA_OWNER_ID') == str(message.from_user.id))
            or (os.environ.get('ZABBIX_LOCATION_ID') == str(location_id) and os.environ.get('ZABBIX_OWNER_ID') == str(message.from_user.id))):
        await state.clear()
        await message.answer("Цей об’єкт вже налаштовано через змінні сервера. Спочатку приберіть старі налаштування.")
        return
    settings = {'url': context['zabbix_url'], 'host_id': context['zabbix_host_id'], 'mode': context['zabbix_mode'],
                'target_id': context['zabbix_target_id'], 'on_value': on_value, 'off_value': off_value}
    saved = await db.set_monitoring_source(pool, message.from_user.id, location_id, 'zabbix', settings, context['zabbix_secret'].encode('ascii'))
    await state.clear()
    await message.answer("✅ Джерело Zabbix збережено. Моніторинг запуститься автоматично." if saved else "Об’єкт не знайдено.")


@router.callback_query(F.data.startswith("zb:"))
async def zabbix_buttons(callback: CallbackQuery, state: FSMContext, pool, source_cipher, allowed_zabbix, source_session):
    await callback.answer()
    parts = callback.data.split(':')
    action = parts[1]
    context = await state.get_data()
    if action == 'start':
        await state.clear()
        rows = await db.list_locations(pool, callback.from_user.id)
        await callback.message.answer("Оберіть об’єкт для Zabbix:" if rows else "Спочатку додайте об’єкт.",
            reply_markup=buttons([(row['name'], f"zb:loc:{row['id']}") for row in rows] + [("⬅️ Мої об’єкти", "ui:locations")]))
    elif action == 'remove':
        rows = await db.list_locations(pool, callback.from_user.id)
        await callback.message.answer("Оберіть об’єкт:" if rows else "Об’єктів немає.",
            reply_markup=buttons([(row['name'], f"zb:stop:{row['id']}") for row in rows] + [("⬅️ Мої об’єкти", "ui:locations")]))
    elif action in ('stop', 'resume', 'delete', 'confirmdelete') and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        location_id, owner_id = int(parts[2]), callback.from_user.id
        source = await db.monitoring_source_status(pool, owner_id, location_id)
        if not source:
            await callback.message.answer('Збережене джерело не знайдено. Джерело зі змінних сервера вимикає адміністратор.')
            return
        if action == 'delete':
            await callback.message.answer('Видалити налаштування джерела та збережений токен? Історія спостережень залишиться.', reply_markup=buttons([
                ('🗑 Так, видалити', f'zb:confirmdelete:{location_id}'), ('⬅️ Скасувати', f'ui:objectsources:{location_id}')]))
        elif action == 'confirmdelete':
            removed = await db.remove_monitoring_source(pool, owner_id, location_id)
            await callback.message.answer('Налаштування джерела видалено.' if removed else 'Джерело не знайдено.')
        else:
            paused = action == 'stop'
            await db.pause_monitoring_source(pool, owner_id, location_id, paused)
            await callback.message.answer('Моніторинг на паузі. Налаштування збережено.' if paused else 'Моніторинг відновлюється.')
    elif action == 'loc' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        if not await db.get_location(pool, callback.from_user.id, int(parts[2])):
            await callback.message.answer("Об’єкт не знайдено.")
            return
        if source_cipher is None:
            await callback.message.answer("Адміністратор ще не налаштував захищене зберігання токенів.")
            return
        await state.update_data(location_id=int(parts[2]), zabbix_origins=allowed_zabbix)
        choices = [("✍️ Інша HTTPS-адреса", "zb:enterurl")]
        choices.extend((url, f"zb:origin:{i}") for i, url in enumerate(allowed_zabbix[:98]))
        choices.append(("⬅️ До джерел", f"ui:objectsources:{parts[2]}"))
        await callback.message.answer("Оберіть сервер Zabbix:", reply_markup=buttons(choices))
    elif action == 'enterurl':
        if not await db.get_location(pool, callback.from_user.id, context.get('location_id', 0)):
            await callback.message.answer("Оберіть об’єкт знову.")
            return
        await state.set_state(Form.zabbix_url)
        await callback.message.answer("Введіть публічну HTTPS-адресу сервера Zabbix без шляху:")
    elif action == 'origin' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 4:
        index = int(parts[2])
        origins = context.get('zabbix_origins', [])
        if not 0 <= index < len(origins) or origins[index] not in allowed_zabbix or not await db.get_location(pool, callback.from_user.id, context.get('location_id', 0)):
            await callback.message.answer("Налаштування застаріло. Почніть знову.")
            return
        await state.update_data(zabbix_url=origins[index])
        await state.set_state(Form.zabbix_token)
        await callback.message.answer("Надішліть API-токен Zabbix. Бот спробує одразу видалити повідомлення та збереже токен зашифрованим.")
    elif action == 'searchhost':
        await state.set_state(Form.zabbix_host_search)
        await callback.message.answer("Введіть частину назви або IP-адресу хоста:")
    elif action == 'host' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 4:
        index = int(parts[2]); hosts = context.get('zabbix_hosts', [])
        if not 0 <= index < len(hosts):
            await callback.message.answer("Оберіть сервер і хост знову.")
            return
        await state.update_data(zabbix_host_id=hosts[index])
        await callback.message.answer("Що відстежувати?", reply_markup=buttons([("Тригер", "zb:mode:trigger"), ("Елемент даних", "zb:mode:item"), ("⬅️ До джерел", f"ui:objectsources:{context['location_id']}")]))
    elif action == 'mode' and len(parts) == 3 and parts[2] in ('trigger', 'item'):
        await list_zabbix_targets(callback.message, state, context, parts[2], source_cipher, source_session, allowed_zabbix)
    elif action == 'search' and len(parts) == 3 and parts[2] in ('trigger', 'item'):
        await state.update_data(zabbix_mode=parts[2])
        await state.set_state(Form.zabbix_search)
        await callback.message.answer("Введіть частину назви для пошуку:")
    elif action == 'target' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 4:
        index = int(parts[2]); targets = context.get('zabbix_targets', [])
        if not 0 <= index < len(targets):
            await callback.message.answer("Оберіть тригер або елемент знову.")
            return
        await state.update_data(zabbix_target_id=targets[index])
        if context.get('zabbix_mode') == 'trigger':
            await callback.message.answer("Оберіть відповідність станів тригера:", reply_markup=buttons([
                ("OK = світло є; PROBLEM = немає", "zb:map:normal"), ("OK = немає; PROBLEM = світло є", "zb:map:reverse"), ("⬅️ До джерел", f"ui:objectsources:{context['location_id']}")]))
        else:
            await state.set_state(Form.zabbix_on)
            await callback.message.answer("Введіть значення, яке означає, що світло є:")
    elif action == 'map' and len(parts) == 3 and parts[2] in ('normal', 'reverse'):
        proxy = SimpleNamespace(from_user=callback.from_user, answer=callback.message.answer)
        on_value, off_value = ('0', '1') if parts[2] == 'normal' else ('1', '0')
        await save_zabbix_source(proxy, state, pool, context, on_value, off_value)


@router.callback_query(F.data.startswith("ui:"))
async def user_buttons(callback: CallbackQuery, state: FSMContext, pool, schedules):
    parts = callback.data.split(':')
    action = parts[1]
    await callback.answer()
    if action == 'welcome':
        await subscription_welcome(command_message(callback, ''), pool)
    elif action == 'add':
        await state.set_state(Form.location_name)
        await callback.message.answer("Введіть назву об’єкта або «Скасувати».")
    elif action == 'subscription':
        status = await db.subscription_status(pool, callback.from_user.id)
        now = datetime.now(timezone.utc)
        expires = status['expires_at'] if status else None
        if expires and expires > now:
            text = f"⭐ Регулярна підтримка активна до {expires.astimezone(ZoneInfo('Europe/Kyiv')):%d.%m.%Y %H:%M} (Київ)."
            items = [('Скасувати автопродовження', 'ui:unsub')] if status['charge_id'] else []
        else:
            text = '⭐ Добровільна підтримка: 69 Stars кожні 30 днів з автоматичним продовженням. Можливості бота не залежать від підтримки. Для допомоги: /paysupport.'
            items = [('⭐ Підтримувати за 69 Stars', 'ui:subscribe')]
        if not status or not status['approved']:
            text += f'\nДля роботи потрібен доступ від адміністратора. Ваш Telegram ID: {callback.from_user.id}.'
            items.append(('⬅️ До початку', 'ui:welcome'))
        else:
            items.append(('⬅️ Мої об’єкти', 'ui:locations'))
        await callback.message.answer(text, reply_markup=buttons(items))
    elif action == 'subscribe':
        status = await db.subscription_status(pool, callback.from_user.id)
        if status and status['expires_at'] and status['expires_at'] > datetime.now(timezone.utc):
            await callback.message.answer('Регулярна підтримка вже активна.')
            return
        payload = 'svitlo:' + uuid4().hex
        await db.create_subscription_invoice(pool, payload, callback.from_user.id, 69)
        try:
            url = await callback.bot.create_invoice_link(title='Підтримка Svitlo Bot',
                description='Добровільна підтримка: 69 Stars кожні 30 днів з автоматичним продовженням.',
                payload=payload, currency='XTR', prices=[LabeledPrice(label='30 днів', amount=69)], subscription_period=2592000)
        except TelegramAPIError:
            await callback.message.answer('Не вдалося створити рахунок. Спробуйте пізніше.')
            return
        notice = 'Добровільна підтримка автоматично продовжуватиметься кожні 30 днів. Її можна скасувати.'
        if not status or not status['approved']:
            notice += ' Доступ до бота надає адміністратор незалежно від підтримки.'
        await callback.message.answer(notice,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='⭐ Оплатити 69 Stars', url=url)],
                                                               [InlineKeyboardButton(text='⬅️ До підтримки', callback_data='ui:subscription')]]))
    elif action == 'unsub':
        status = await db.subscription_status(pool, callback.from_user.id)
        if not status or not status['charge_id'] or not status['expires_at'] or status['expires_at'] <= datetime.now(timezone.utc):
            await callback.message.answer('Активну регулярну підтримку не знайдено.')
            return
        try:
            await callback.bot.edit_user_star_subscription(user_id=callback.from_user.id, telegram_payment_charge_id=status['charge_id'], is_canceled=True)
        except TelegramAPIError:
            await callback.message.answer('Не вдалося скасувати автопродовження. Спробуйте ще раз або зверніться до підтримки /paysupport.')
            return
        await callback.message.answer('Автопродовження підтримки скасовано. Дякуємо!')
    elif action == 'locations':
        await state.clear()
        await objects_menu(command_message(callback, ''), pool)
    elif action == 'object' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        await state.clear()
        await object_menu(callback.message, pool, callback.from_user.id, int(parts[2]))
    elif action == 'emergency' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        location_id = int(parts[2])
        enabled = await db.toggle_emergency_notifications(pool, callback.from_user.id, location_id)
        if enabled is None:
            await callback.message.answer('Об’єкт не знайдено.')
        else:
            await object_menu(callback.message, pool, callback.from_user.id, location_id)
    elif action in ('delete', 'confirmdelete') and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        location_id = int(parts[2])
        if any(os.environ.get(prefix + '_LOCATION_ID') == str(location_id) and os.environ.get(prefix + '_OWNER_ID') == str(callback.from_user.id) for prefix in ('HA', 'ZABBIX')):
            await callback.message.answer('Об’єкт налаштовано через змінні сервера. Адміністратор має спочатку прибрати ці налаштування.')
            return
        if action == 'delete':
            if not await db.get_location(pool, callback.from_user.id, location_id):
                await callback.message.answer('Об’єкт не знайдено.')
                return
            await callback.message.answer('Видалити об’єкт? Його налаштування, отримувачі та вся історія будуть видалені без відновлення.', reply_markup=buttons([
                ('🗑 Так, видалити', f'ui:confirmdelete:{location_id}'), ('⬅️ Скасувати', f'ui:object:{location_id}')]))
        else:
            deleted = await db.delete_location(pool, callback.from_user.id, location_id)
            await state.clear()
            await callback.message.answer('Об’єкт видалено.' if deleted else 'Об’єкт не знайдено.')
            await objects_menu(command_message(callback, ''), pool)
    elif action in ('sendlist', 'sendto') and len(parts) in (3, 4) and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        location_id, owner_id = int(parts[2]), callback.from_user.id
        if not await db.get_location(pool, owner_id, location_id):
            await callback.message.answer('Об’єкт не знайдено.')
            return
        recipients = await db.list_recipients(pool, location_id)
        if action == 'sendlist' and len(parts) == 3:
            items = []
            for row in recipients[:99]:
                chat_id = row['chat_id']
                title = await recipient_name(callback.bot, chat_id)
                items.append((f'📨 {title}'[:100], f'ui:sendto:{location_id}:{chat_id}'))
            items.append(('⬅️ До об’єкта', f'ui:object:{location_id}'))
            await callback.message.answer('Оберіть отримувача графіка:' if recipients else 'Для об’єкта ще немає отримувачів.', reply_markup=buttons(items))
        elif action == 'sendto' and len(parts) == 4 and parts[3].lstrip('-').isascii() and parts[3].lstrip('-').isdigit() and len(parts[3]) <= 21:
            chat_id = int(parts[3])
            if not any(row['chat_id'] == chat_id for row in recipients) or (chat_id > 0 and chat_id != ADMIN_ID and not await db.approved(pool, chat_id)):
                await callback.message.answer('Отримувача не знайдено або його доступ відкликано.')
                return
            proxy = SimpleNamespace(text=f'/schedule {location_id}', from_user=callback.from_user, answer=callback.message.answer, bot=callback.bot)
            try:
                if await show_schedule(proxy, pool, schedules, target_chat_id=chat_id):
                    await callback.message.answer('✅ Графік надіслано.')
            except TelegramAPIError:
                await callback.message.answer('Не вдалося надіслати графік. Перевірте доступ бота до чату або каналу.')
    elif action == 'objectsources' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        location_id = int(parts[2])
        if not await db.get_location(pool, callback.from_user.id, location_id):
            await callback.message.answer('Об’єкт не знайдено.')
            return
        await state.clear()
        source = await db.monitoring_source_status(pool, callback.from_user.id, location_id)
        items = [
            ('📡 Zabbix: хост і тригер або елемент', f'zb:loc:{location_id}'),
            ('🏠 Home Assistant: сутність', f'ha:loc:{location_id}'),
            ('🔌 SNMP: порт', f'sn:loc:{location_id}'),
            ('📶 Ping: IP або домен', f'pg:loc:{location_id}')]
        if source:
            items.append(('▶️ Відновити моніторинг', f'zb:resume:{location_id}') if source['paused'] else ('⏸ Призупинити моніторинг', f'zb:stop:{location_id}'))
            items.append(('🗑 Видалити дані моніторингу', f'zb:delete:{location_id}'))
        items.append(('⬅️ До об’єкта', f'ui:object:{location_id}'))
        description = 'Моніторинг на паузі.' if source and source['paused'] else 'Моніторинг активний.' if source else 'Джерело ще не налаштовано.'
        await callback.message.answer(f'{description}\nОберіть джерело. Для об’єкта може бути активним одне джерело:', reply_markup=buttons(items))
    elif action in ('objectrec', 'selfadd', 'selfremove') and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        location_id, owner_id = int(parts[2]), callback.from_user.id
        if not await db.get_location(pool, owner_id, location_id):
            await callback.message.answer('Об’єкт не знайдено.')
            return
        if action == 'selfadd':
            await db.add_self_recipient(pool, owner_id, location_id)
        elif action == 'selfremove':
            await db.remove_recipient(pool, location_id, owner_id)
        rows = await db.list_recipients(pool, location_id)
        personal = any(row['chat_id'] == owner_id for row in rows)
        items = [('➖ Прибрати себе', f'ui:selfremove:{location_id}') if personal else ('➕ Додати себе', f'ui:selfadd:{location_id}')]
        if personal:
            items.append(('⚙️ Мої сповіщення', f'ui:notloc:{location_id}'))
        if owner_id == ADMIN_ID:
            items.append(('➕ Додати отримувача', f'adm:add:{location_id}'))
            for row in rows[:99]:
                chat_id = row['chat_id']
                items.append((f'⚙️ {await recipient_name(callback.bot, chat_id)}', f'adm:target:{location_id}:{chat_id}'))
        items.append(('⬅️ До об’єкта', f'ui:object:{location_id}'))
        description = 'Ви отримуєте сповіщення.' if personal else 'Ви не отримуєте сповіщення.'
        if owner_id != ADMIN_ID:
            description += '\nГрупи, канали та інших отримувачів додає адміністратор.'
        elif rows:
            description += '\nНатисніть ⚙️ біля отримувача, щоб налаштувати його сповіщення.'
        await callback.message.answer(f'🔔 Отримувачів: {len(rows)}.\n{description}', reply_markup=buttons(items))
    elif action == 'rename' and len(parts) == 2:
        rows = await db.list_locations(pool, callback.from_user.id)
        await callback.message.answer('Оберіть об’єкт:' if rows else 'Об’єктів ще немає.',
            reply_markup=buttons([(row['name'], f"ui:renameloc:{row['id']}") for row in rows] + [("⬅️ Мої об’єкти", "ui:locations")]))
    elif action == 'renameloc' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        location_id = int(parts[2])
        if not await db.get_location(pool, callback.from_user.id, location_id):
            await callback.message.answer('Об’єкт не знайдено.')
            return
        await state.update_data(rename_location_id=location_id)
        await state.set_state(Form.location_rename)
        await callback.message.answer('Введіть нову назву об’єкта або «Скасувати».')
    elif action in ('notloc', 'notreport', 'notschedule', 'notactual') and len(parts) in (3, 4):
        raw_id = parts[2]
        if not raw_id.isascii() or not raw_id.isdigit() or len(raw_id) > 18:
            return
        location_id, owner_id = int(raw_id), callback.from_user.id
        if not await db.get_location(pool, owner_id, location_id):
            await callback.message.answer('Об’єкт не знайдено.')
            return
        rows = await db.list_recipients(pool, location_id)
        row = next((item for item in rows if item['chat_id'] == owner_id), None)
        if not row:
            await callback.message.answer('Особисті сповіщення не налаштовано. Для налаштування чатів і каналів відкрийте «Отримувачі» в картці об’єкта.')
            return
        if action == 'notreport':
            if len(parts) != 4 or parts[3] not in ('day', 'week', 'month', 'year'):
                return
            await db.toggle_report(pool, location_id, owner_id, parts[3])
        elif action == 'notschedule':
            if len(parts) != 4 or parts[3] not in ('updates', 'warnings', '15', '30', '60'):
                return
            await db.change_schedule_preference(pool, location_id, owner_id, parts[3])
        elif action == 'notactual':
            if len(parts) != 3:
                return
            await db.toggle_actual(pool, location_id, owner_id)
        elif len(parts) != 3:
            return
        if action != 'notloc':
            rows = await db.list_recipients(pool, location_id)
            row = next((item for item in rows if item['chat_id'] == owner_id), None)
            if row is None:
                await callback.message.answer('Отримувача не знайдено.')
                return
        items = [(f"{'✅' if row[column] else '⬜'} {label}", f'ui:notreport:{location_id}:{kind}')
                 for label, kind, column in [('Щодня', 'day', 'daily_since'), ('Щотижня', 'week', 'weekly_since'), ('Щомісяця', 'month', 'monthly_since'), ('Щороку', 'year', 'yearly_since')]]
        items.extend([(f"{'✅' if row['schedule_updates'] else '⬜'} Зміни графіка", f'ui:notschedule:{location_id}:updates'),
                      (f"{'✅' if row['schedule_warnings'] else '⬜'} Попередження", f'ui:notschedule:{location_id}:warnings'),
                      (f"{'✅' if row['actual_enabled'] else '⬜'} Фактичний стан", f'ui:notactual:{location_id}')])
        items.extend((f"{'🔘' if row['warning_minutes'] == minutes else '⚪'} За {minutes} хв", f'ui:notschedule:{location_id}:{minutes}') for minutes in (15, 30, 60))
        items.append(('⬅️ До отримувачів', f'ui:objectrec:{location_id}'))
        await callback.message.answer('Ваші сповіщення для об’єкта:', reply_markup=buttons(items))
    elif action in ('status', 'schedule') and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        proxy = command_message(callback, f"/{action} {parts[2]}")
        if action == 'status':
            await show_status(proxy, pool)
        else:
            await show_schedule(proxy, pool, schedules)
    elif action == 'statsloc' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        location_id = int(parts[2])
        if not await db.get_location(pool, callback.from_user.id, location_id):
            await callback.message.answer("Об’єкт не знайдено.")
            return
        await callback.message.answer("Оберіть період:", reply_markup=buttons([
            ("Сьогодні", f"ui:stats:{location_id}:day:0"), ("Учора", f"ui:stats:{location_id}:day:1"),
            ("Останні 7 днів", f"ui:stats:{location_id}:week:0"),
            ("Цей місяць", f"ui:stats:{location_id}:month:0"), ("Минулий місяць", f"ui:stats:{location_id}:month:1"),
            ("Цей рік", f"ui:stats:{location_id}:year:0"), ("Минулий рік", f"ui:stats:{location_id}:year:1"),
            ("📆 Обрати дату", f"ui:statdate:{location_id}"), ("⬅️ До об’єкта", f"ui:object:{location_id}")]))
    elif action == 'statdate' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        location_id = int(parts[2])
        if not await db.get_location(pool, callback.from_user.id, location_id):
            await callback.message.answer("Об’єкт не знайдено.")
            return
        await callback.message.answer('Оберіть тип періоду:', reply_markup=buttons([
            ('Доба', f'ui:statinput:{location_id}:day'), ('Місяць', f'ui:statinput:{location_id}:month'), ('Рік', f'ui:statinput:{location_id}:year'), ('⬅️ До періодів', f'ui:statsloc:{location_id}')]))
    elif action == 'statinput' and len(parts) == 4 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18 and parts[3] in ('day', 'month', 'year'):
        location_id, kind = int(parts[2]), parts[3]
        if not await db.get_location(pool, callback.from_user.id, location_id):
            await callback.message.answer("Об’єкт не знайдено.")
            return
        await state.update_data(statistics_location=location_id, statistics_kind=kind)
        await state.set_state(Form.statistics_date)
        example = {'day': 'ДД.ММ.РРРР', 'month': 'ММ.РРРР', 'year': 'РРРР'}[kind]
        await callback.message.answer(f'Введіть період у форматі {example} або «Скасувати».')
    elif action == 'stats' and len(parts) == 5 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18 and parts[3] in ('day', 'week', 'month', 'year') and parts[4] in ('0', '1'):
        location_id, kind, previous = int(parts[2]), parts[3], parts[4] == '1'
        await send_statistics(callback.message, pool, callback.from_user.id, location_id, kind,
                              reports.period(kind, datetime.now(timezone.utc), previous))
    elif action == 'setup':
        rows = await db.list_locations(pool, callback.from_user.id)
        await callback.message.answer("Оберіть об’єкт:" if rows else "Спочатку додайте об’єкт у налаштуваннях.",
            reply_markup=buttons([(row['name'], f"ui:loc:{row['id']}") for row in rows] + [("⬅️ Мої об’єкти", "ui:locations")]))
    elif action in ('dtek', 'dtekset', 'dtekdel') and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        location_id = int(parts[2])
        if not await db.get_location(pool, callback.from_user.id, location_id):
            await callback.message.answer('Об’єкт не знайдено.')
            return
        if action == 'dtekset':
            await state.update_data(dtek_location=location_id)
            await state.set_state(Form.dtek_address)
            await callback.message.answer('Введіть українською назви з сайту ДТЕК у форматі: населений пункт | вулиця | номер будинку. Повідомлення буде видалено, адресу буде зашифровано.')
        elif action == 'dtekdel':
            await db.remove_address_source(pool, callback.from_user.id, location_id)
            await callback.message.answer('Адресне джерело видалено.')
        else:
            saved = await pool.fetchrow('SELECT checked_at FROM address_sources WHERE location_id=$1', location_id)
            status = ('Остання успішна перевірка: ' + saved['checked_at'].astimezone(ZoneInfo('Europe/Kyiv')).strftime('%d.%m.%Y %H:%M')) if saved and saved['checked_at'] else ('Ще не перевірено.' if saved else 'Не налаштовано.')
            await callback.message.answer(f'ДТЕК Київська область. Об’єкт №{location_id}. ' + status, reply_markup=buttons([
                ('Налаштувати адресу', f'ui:dtekset:{location_id}'), ('Видалити адресу', f'ui:dtekdel:{location_id}'),
                ('⬅️ До налаштувань графіка', f'ui:loc:{location_id}')]))
    elif action == 'loc' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        location_id = int(parts[2])
        location = await db.get_location(pool, callback.from_user.id, location_id)
        if not location:
            await callback.message.answer("Об’єкт не знайдено.")
            return
        await state.update_data(location_id=location_id)
        current = SOURCE_NAMES.get(location.get('schedule_source'), 'не налаштовано')
        await callback.message.answer(f"Поточне джерело графіка: {current}\nОберіть джерело графіка:", reply_markup=buttons([(SOURCE_NAMES[i], f"ui:src:{i}") for i in (1, 2, 3)] + [('🏘 ДТЕК: відключення за адресою', f'ui:dtek:{location_id}'), ("⬅️ До об’єкта", f"ui:object:{location_id}")]))
    elif action == 'src' and len(parts) == 3 and parts[2] in ('1', '2', '3'):
        context = await state.get_data()
        if not context.get('location_id') or not await db.get_location(pool, callback.from_user.id, context['location_id']):
            await callback.message.answer("Оберіть об’єкт у налаштуваннях.")
            return
        try:
            data, _, stale = await schedules.get(URLS[2] + 'overview' if parts[2] == '3' else URLS[int(parts[2]) - 1])
        except (aiohttp.ClientError, TimeoutError, ValueError):
            await callback.message.answer("Джерело графіків тимчасово недоступне.")
            return
        regions = [(r['cpu'], r.get('name_ua') or r['cpu']) for r in data['regions'] if isinstance(r, dict) and isinstance(r.get('cpu'), str) and (parts[2] == '3' or isinstance(r.get('schedule'), dict) and r['schedule'])]
        await state.update_data(source=int(parts[2]), regions=[r[0] for r in regions], areas=[r[0] for r in regions] if parts[2] == '3' else [])
        await callback.message.answer(("⚠️ Дані можуть бути застарілими.\n" if stale else "") + "Оберіть регіон:" if regions else "Регіони недоступні.",
            reply_markup=buttons([(name, f"ui:{'area' if parts[2] == '3' else 'region'}:{i}") for i, (_, name) in enumerate(regions)] + [("⬅️ До джерел", f"ui:loc:{context['location_id']}")]))
    elif action == 'area' and len(parts) == 3 and parts[2].isdigit():
        context = await state.get_data()
        index = int(parts[2])
        if context.get('source') != 3 or not 0 <= index < len(context.get('areas', [])) or not await db.get_location(pool, callback.from_user.id, context.get('location_id')):
            await callback.message.answer("Оберіть область повторно.")
            return
        area = context['areas'][index]
        try:
            data, _, stale = await schedules.get(schedule_url(3, area))
        except (aiohttp.ClientError, TimeoutError, ValueError):
            await callback.message.answer("Дані області тимчасово недоступні. Повторіть вибір пізніше.")
            return
        operators = [(r['cpu'], r['name_ua']) for r in data['regions'] if r.get('schedule')]
        await state.update_data(regions=[r[0] for r in operators])
        await callback.message.answer(("⚠️ Дані можуть бути застарілими.\n" if stale else "") + "Оберіть оператора:" if operators else "Оператори недоступні.",
            reply_markup=buttons([(name, f"ui:region:{i}") for i, (_, name) in enumerate(operators)] + [("⬅️ До областей", "ui:src:3")]))
    elif action == 'region' and len(parts) == 3 and parts[2].isdigit():
        context = await state.get_data()
        index = int(parts[2])
        if not 0 <= index < len(context.get('regions', [])) or context.get('source') not in (1, 2, 3):
            await callback.message.answer("Оберіть джерело повторно.")
            return
        region_id = context['regions'][index]
        try:
            data, _, stale = await schedules.get(schedule_url(context['source'], region_id))
        except (aiohttp.ClientError, TimeoutError, ValueError):
            await callback.message.answer("Джерело графіків тимчасово недоступне.")
            return
        region = next((r for r in data['regions'] if isinstance(r, dict) and r.get('cpu') == region_id), None)
        choices = region.get('schedule') if region else None
        queues = sorted(choices, key=lambda value: [(0, int(part)) if part.isdigit() else (1, part.casefold())
                                                     for part in re.split(r'(\d+)', value)]) if isinstance(choices, dict) else []
        await state.update_data(region=region_id, queues=queues)
        await callback.message.answer(("⚠️ Дані можуть бути застарілими.\n" if stale else "") + "Оберіть чергу:" if queues else "Черги недоступні.",
            reply_markup=buttons([(str(queue), f"ui:queue:{i}") for i, queue in enumerate(queues)] + [("⬅️ До джерела", f"ui:src:{context['source']}")]))
    elif action == 'queue' and len(parts) == 3 and parts[2].isdigit():
        context = await state.get_data()
        index = int(parts[2])
        if not 0 <= index < len(context.get('queues', [])) or context.get('source') not in (1, 2, 3) or not context.get('region') or not context.get('location_id'):
            await callback.message.answer("Оберіть чергу повторно.")
            return
        try:
            data, _, stale = await schedules.get(schedule_url(context['source'], context['region']))
        except (aiohttp.ClientError, TimeoutError, ValueError):
            await callback.message.answer("Джерело графіків тимчасово недоступне.")
            return
        region = next((r for r in data['regions'] if isinstance(r, dict) and r.get('cpu') == context['region']), None)
        choices = region.get('schedule') if region else None
        queue = context['queues'][index]
        if not isinstance(choices, dict) or queue not in choices:
            await callback.message.answer("Черга більше недоступна. Почніть налаштування знову.")
            return
        saved = await db.set_schedule(pool, callback.from_user.id, context['location_id'], context['source'], context['region'], queue)
        await state.clear()
        await callback.message.answer(("Налаштування збережено." + (" Дані можуть бути застарілими." if stale else "")) if saved else "Об’єкт не знайдено.")


async def send_test_notification(message, event):
    prefix = '🧪 ТЕСТОВЕ ПОВІДОМЛЕННЯ\n\n'
    name = 'Тестовий об’єкт'
    now = datetime.now(timezone.utc)
    if event in ('power_off', 'power_on'):
        state = 'OFF' if event == 'power_off' else 'ON'
        next_slot = '🟢 22:30–24:00' if state == 'OFF' else '🔴 22:30–24:00'
        text = f'{db.POWER_MESSAGES[TEST_POWER_EVENTS[event]]}\n📍 {name}\n\n' + power_alerts.outage_message(timedelta(minutes=27), True, 'planned', next_slot, state)
    elif event in TEST_POWER_EVENTS:
        text = db.POWER_MESSAGES[TEST_POWER_EVENTS[event]] + f'\n📍 {name}'
    elif event in ('warning_off', 'warning_on'):
        text = schedule_alerts.warning_message(name, 'OFF' if event == 'warning_off' else 'ON', now + timedelta(minutes=30), now)
    elif event in ('schedule', 'emergency', 'unavailable'):
        today = now.astimezone(ZoneInfo('Europe/Kyiv')).date()
        slots = {f'{hour:02d}:{minute:02d}': ('OFF' if 6 <= hour < 12 or 18 <= hour < 22 else 'ON')
                 for hour in range(24) for minute in (0, 30)}
        result = {'available': event != 'unavailable', 'emergency': event == 'emergency', 'slots': slots}
        results = {today: result}
        if event == 'schedule':
            results[today + timedelta(days=1)] = {'available': True, 'emergency': False, 'slots': slots}
        text = schedule_alerts.format_schedule_update(name, today, results)
    elif event in ('report_day', 'report_week', 'report_month', 'report_year'):
        kind = event.removeprefix('report_')
        start, end, boundaries, labels = reports.period(kind, now, previous=True)
        span = end - start
        intervals = [Interval(start, start + span / 2, 'ON'), Interval(start + span / 2, start + span * 3 / 4, 'OFF')]
        slots = {f'{hour:02d}:{minute:02d}': ('OFF' if 6 <= hour < 12 or 18 <= hour < 22 else 'ON')
                 for hour in range(24) for minute in (0, 30)}
        plan = {'schedule': {'date': start.astimezone(ZoneInfo('Europe/Kyiv')).date().isoformat(), 'available': True, 'emergency': False, 'slots': slots},
                'fetched_at': now, 'checked_at': now} if kind == 'day' else None
        result, picture = await asyncio.to_thread(lambda: (calculate(intervals, start, end), reports.chart(intervals, boundaries, labels, kind, plan)))
        caption = prefix + reports.summary(name, kind, start, end, result, intervals, now)
        await message.answer_photo(BufferedInputFile(picture, filename='test-report.png'), caption=caption)
        return
    else:
        return
    await message.answer(prefix + text)


@router.message(Command("admin"), F.chat.type == ChatType.PRIVATE)
@router.message(F.text == "🛠 Адмін-меню", F.chat.type == ChatType.PRIVATE)
async def admin_menu(message: Message, pool) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer("🛠 Адмін-меню", reply_markup=buttons([
        ("➕ Додати користувача", "adm:adduser"), ("👥 Користувачі", "adm:users"),
        ("🔔 Отримувачі", "adm:locations"), ("👤 Ліміти об’єктів", "adm:limits"), ("🧪 Тестові повідомлення", "adm:tests"),
        ("🩺 Діагностика", "adm:diagnostics"), ("ℹ️ ID чату", "adm:chatid")]))


@router.callback_query(F.data.startswith("adm:"))
async def admin_buttons(callback: CallbackQuery, state: FSMContext, pool):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Доступ заборонено.", show_alert=True)
        return
    await callback.answer()
    parts = callback.data.split(':')
    action = parts[1]
    if action == 'menu' and len(parts) == 2:
        await state.clear()
        await admin_menu(command_message(callback, ''), pool)
    elif action == 'tests' and len(parts) == 2:
        await callback.message.answer('Оберіть тестове повідомлення. Воно надійде лише вам і не змінить історію.', reply_markup=buttons([
            ('🔴 Світло зникло', 'adm:test:power_off'), ('🟢 Світло відновлено', 'adm:test:power_on'),
            ('⚠️ Стан невідомий', 'adm:test:power_unknown'), ('🟢 Зв’язок відновлено: світло є', 'adm:test:link_on'),
            ('🔴 Зв’язок відновлено: світла немає', 'adm:test:link_off'),
            ('📅 Оновлення графіка', 'adm:test:schedule'), ('⚠️ Аварійні відключення', 'adm:test:emergency'),
            ('⚪ Графік не опубліковано', 'adm:test:unavailable'),
            ('⏰ Планове відключення', 'adm:test:warning_off'), ('⏰ Планове відновлення', 'adm:test:warning_on'),
            ('📊 Щоденний звіт', 'adm:test:report_day'), ('📊 Щотижневий звіт', 'adm:test:report_week'), ('📊 Щомісячний звіт', 'adm:test:report_month'),
            ('📊 Щорічний звіт', 'adm:test:report_year'), ('⬅️ Адмін-меню', 'adm:menu')]))
    elif action == 'test' and len(parts) == 3:
        await send_test_notification(callback.message, parts[2])
    elif action == 'diagnostics':
        await callback.message.answer(diagnostics.text(await diagnostics.snapshot(pool)))
    elif action == 'adduser' and len(parts) == 2:
        await state.set_state(Form.add_user)
        await callback.message.answer('Введіть Telegram ID або @username користувача. Для пошуку за @username користувач має спочатку написати боту.',
            reply_markup=buttons([('⬅️ Адмін-меню', 'adm:menu')]))
    elif action == 'grant' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 16 and 0 < int(parts[2]) < 2**52:
        user_id = int(parts[2])
        if not await db.has_donation(pool, user_id):
            await callback.message.answer('Підтверджений платіж не знайдено.')
            return
        await db.add_user(pool, user_id)
        await callback.message.answer('Доступ користувачу надано.')
    elif action == 'limits' and len(parts) == 2:
        rows = await db.approved_users(pool)
        items = [(f"@{r['username']} ({r['id']})" if r['username'] else str(r['id']), f"adm:limit:{r['id']}") for r in rows]
        items.append(('⬅️ Адмін-меню', 'adm:menu'))
        await callback.message.answer('Оберіть користувача:', reply_markup=buttons(items))
    elif action == 'limit' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        await state.update_data(limit_user_id=int(parts[2]))
        await state.set_state(Form.object_limit)
        await callback.message.answer('Введіть дозволену кількість об’єктів від 1 до 1000. Існуючі об’єкти залишаться доступними.')
    elif action == 'users':
        rows = await db.approved_users(pool)
        await callback.message.answer("Оберіть користувача для відкликання доступу:" if rows else "Список порожній.",
            reply_markup=buttons([(f"🚫 @{r['username']} ({r['id']})" if r['username'] else f"🚫 {r['id']}", f"adm:revoke:{r['id']}") for r in rows] + [("⬅️ Адмін-меню", "adm:menu")]))
    elif action == 'revoke' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        updated = await db.set_approval(pool, int(parts[2]), False)
        await callback.message.answer("Доступ відкликано." if updated else "Користувача не знайдено.")
    elif action == 'locations':
        rows = await db.all_locations(pool)
        await callback.message.answer("Оберіть об’єкт:" if rows else "Об’єктів немає.",
            reply_markup=buttons([(f"{r['name']} ({r['owner_id']})", f"adm:loc:{r['id']}") for r in rows] + [("⬅️ Адмін-меню", "adm:menu")]))
    elif action == 'loc' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        location_id = int(parts[2])
        if not await db.recipient_location(pool, location_id):
            await callback.message.answer("Об’єкт не знайдено.")
            return
        rows = await db.list_recipients(pool, location_id)
        items = [("➕ Додати отримувача", f"adm:add:{location_id}")]
        for row in rows[:99]:
            chat_id = row['chat_id']
            items.append((f'⚙️ {await recipient_name(callback.bot, chat_id)}', f'adm:target:{location_id}:{chat_id}'))
        items.append(("⬅️ До об’єктів", "adm:locations"))
        await callback.message.answer("Отримувачі об’єкта:", reply_markup=buttons(items))
    elif action in ('target', 'toggle', 'schedule', 'actual') and len(parts) in (4, 5):
        raw_location, raw_chat = parts[2], parts[3]
        if (not raw_location.isascii() or not raw_location.isdigit() or len(raw_location) > 18 or
                not raw_chat.lstrip('-').isascii() or not raw_chat.lstrip('-').isdigit() or len(raw_chat.lstrip('-')) > 18):
            return
        location_id, chat_id = int(raw_location), int(raw_chat)
        if action == 'toggle':
            if len(parts) != 5 or parts[4] not in ('day', 'week', 'month', 'year'):
                return
            await db.toggle_report(pool, location_id, chat_id, parts[4])
        elif action == 'schedule':
            if len(parts) != 5 or parts[4] not in ('updates', 'warnings', '15', '30', '60'):
                return
            await db.change_schedule_preference(pool, location_id, chat_id, parts[4])
        elif action == 'actual':
            if len(parts) != 4:
                return
            await db.toggle_actual(pool, location_id, chat_id)
        rows = await db.list_recipients(pool, location_id)
        row = next((r for r in rows if r['chat_id'] == chat_id), None)
        if not row:
            await callback.message.answer("Отримувача не знайдено.")
            return
        items = [(f"{'✅' if row[column] else '⬜'} {label}", f"adm:toggle:{location_id}:{chat_id}:{kind}")
                 for label, kind, column in [('Щодня', 'day', 'daily_since'), ('Щотижня', 'week', 'weekly_since'), ('Щомісяця', 'month', 'monthly_since'), ('Щороку', 'year', 'yearly_since')]]
        items.extend([(f"{'✅' if row['schedule_updates'] else '⬜'} Зміни графіка", f"adm:schedule:{location_id}:{chat_id}:updates"),
                      (f"{'✅' if row['schedule_warnings'] else '⬜'} Попередження", f"adm:schedule:{location_id}:{chat_id}:warnings"),
                      (f"{'✅' if row['actual_enabled'] else '⬜'} Фактичний стан", f"adm:actual:{location_id}:{chat_id}")])
        items.extend((f"{'🔘' if row['warning_minutes'] == minutes else '⚪'} За {minutes} хв", f"adm:schedule:{location_id}:{chat_id}:{minutes}") for minutes in (15, 30, 60))
        items.append(("🗑 Видалити отримувача", f"adm:del:{location_id}:{chat_id}"))
        items.append(('⬅️ До отримувачів', f'adm:loc:{location_id}'))
        name = await recipient_name(callback.bot, chat_id)
        await callback.message.answer(f"🔔 Сповіщення для {name}:", reply_markup=buttons(items))
    elif action == 'add' and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18:
        if not await db.recipient_location(pool, int(parts[2])):
            await callback.message.answer("Об’єкт не знайдено.")
            return
        await state.update_data(location_id=int(parts[2]))
        await state.set_state(Form.recipient_id)
        await callback.message.answer("Введіть ID користувача, групи або каналу. У групі ID можна дізнатися командою /chatid. Для скасування введіть «Скасувати».")
    elif action == 'del' and len(parts) == 4 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18 and parts[3].lstrip('-').isascii() and parts[3].lstrip('-').isdigit() and len(parts[3].lstrip('-')) <= 18:
        removed = await db.remove_recipient(pool, int(parts[2]), int(parts[3]))
        await callback.message.answer("Отримувача видалено." if removed else "Отримувача не знайдено.")
    elif action == 'chatid':
        await callback.message.answer("Ваш ID: 174100936. Щоб дізнатися ID групи, надішліть у ній /chatid. ID каналу можна отримати в його налаштуваннях або через Telegram-клієнт.")


@router.message(Form.add_user, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_add_user(message: Message, state: FSMContext, pool):
    if message.from_user.id != ADMIN_ID:
        return
    value = (message.text or '').strip()
    if value.isascii() and value.isdigit() and len(value) <= 16 and 0 < int(value) < 2**52:
        user_id, username = int(value), None
    elif value.startswith('@') and re.fullmatch(r'[A-Za-z0-9_]{1,32}', value[1:]):
        username = value[1:]
        candidates = await db.users_by_username(pool, username)
        if len(candidates) > 20:
            await message.answer('Не вдалося однозначно визначити користувача. Введіть його Telegram ID.')
            return
        matches = []
        for row in candidates:
            try:
                chat = await message.bot.get_chat(row['id'])
            except TelegramAPIError:
                await message.answer('Не вдалося перевірити @username. Введіть Telegram ID користувача.')
                return
            if chat.type == ChatType.PRIVATE and isinstance(chat.username, str) and chat.username.casefold() == username.casefold():
                matches.append(row['id'])
        if len(matches) != 1:
            await message.answer('Користувача не знайдено. Він має написати боту зі своїм поточним @username, або введіть його Telegram ID.')
            return
        user_id = matches[0]
    else:
        await message.answer('Введіть коректний Telegram ID або @username.')
        return
    if user_id == ADMIN_ID:
        await message.answer('Це адміністратор бота; додавати його не потрібно.')
        return
    await db.add_user(pool, user_id, username)
    await state.clear()
    await message.answer(f'Доступ користувачу {user_id} надано. Ліміт об’єктів можна налаштувати в адмін-меню.')


@router.message(Form.object_limit, F.chat.type == ChatType.PRIVATE, F.text)
async def receive_object_limit(message: Message, state: FSMContext, pool):
    if message.from_user.id != ADMIN_ID:
        return
    value = (message.text or '').strip()
    if not value.isascii() or not value.isdigit() or len(value) > 4 or not 1 <= int(value) <= 1000:
        await message.answer('Введіть ціле число від 1 до 1000.')
        return
    context = await state.get_data()
    user_id = context.get('limit_user_id')
    await state.clear()
    if not user_id:
        await message.answer('Оберіть користувача повторно.')
        return
    saved = await db.set_object_limit(pool, user_id, int(value))
    await message.answer('Ліміт збережено.' if saved else 'Користувача не знайдено.')


@router.message(Command("revoke"), F.chat.type == ChatType.PRIVATE)
async def revoke_user(message: Message, pool) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or '').split()
    if len(parts) != 2 or not parts[1].isascii() or not parts[1].isdigit() or len(parts[1]) > 18:
        await message.answer('Формат: /revoke ID')
        return
    updated = await db.set_approval(pool, int(parts[1]), False)
    await message.answer('Доступ відкликано.' if updated else 'Користувача не знайдено.')


@router.message(Command("chatid"))
async def chat_id(message: Message) -> None:
    if message.from_user and message.from_user.id == ADMIN_ID:
        await message.answer(f"ID цього чату: {message.chat.id}")


@router.message(Command("recipient"), F.chat.type == ChatType.PRIVATE)
async def add_recipient(message: Message, pool, bot: Bot) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    args = (message.text or "").split()
    if len(args) != 3 or not args[1].isascii() or not args[1].isdigit() or len(args[1]) > 18 or not args[2].lstrip('-').isascii() or not args[2].lstrip('-').isdigit() or len(args[2].lstrip('-')) > 18:
        await message.answer("Формат: /recipient ID_ОБʼЄКТА CHAT_ID")
        return
    location_id, target = int(args[1]), int(args[2])
    if not await db.recipient_location(pool, location_id):
        await message.answer("Об’єкт не знайдено.")
        return
    if target > 0:
        if target != ADMIN_ID and not await db.approved(pool, target):
            await message.answer("Отримувач має спочатку отримати доступ до бота.")
            return
    else:
        try:
            chat = await bot.get_chat(target)
            bot_user = await bot.get_me()
            bot_member = await bot.get_chat_member(target, bot_user.id)
            admin_member = await bot.get_chat_member(target, ADMIN_ID)
        except TelegramAPIError:
            await message.answer("Не вдалося перевірити чат. Додайте бота та адміністратора до чату.")
            return
        if (chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL)
                or admin_member.status not in ('creator', 'administrator')
                or bot_member.status not in ('creator', 'administrator')
                or (chat.type == ChatType.CHANNEL and not getattr(bot_member, 'can_post_messages', False))):
            await message.answer("Потрібні права адміністратора для бота й адміністратора; у каналі бот має мати право публікації.")
            return
    await db.add_recipient(pool, location_id, target)
    await message.answer("Отримувача додано.")


@router.message(Command("recipients", "remove_recipient"), F.chat.type == ChatType.PRIVATE)
async def manage_recipients(message: Message, pool) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    remove = parts[0].split('@')[0] == '/remove_recipient'
    if (len(parts) != (3 if remove else 2) or not parts[1].isascii() or not parts[1].isdigit()
            or len(parts[1]) > 18 or (remove and (not parts[2].lstrip('-').isascii()
            or not parts[2].lstrip('-').isdigit() or len(parts[2].lstrip('-')) > 18))):
        await message.answer("Формат: /recipients ID_ОБʼЄКТА або /remove_recipient ID_ОБʼЄКТА CHAT_ID")
        return
    location_id = int(parts[1])
    if not await db.recipient_location(pool, location_id):
        await message.answer("Об’єкт не знайдено.")
        return
    if remove:
        removed = await db.remove_recipient(pool, location_id, int(parts[2]))
        await message.answer("Отримувача видалено." if removed else "Отримувача не знайдено.")
    else:
        rows = await db.list_recipients(pool, location_id)
        await message.answer("Отримувачі:\n" + "\n".join(str(row['chat_id']) for row in rows) if rows else "Отримувачів немає.")


@router.pre_checkout_query()
async def subscription_checkout(query, pool):
    allowed = query.currency == 'XTR' and await db.reserve_subscription_checkout(pool, query.invoice_payload, query.from_user.id, query.total_amount)
    await query.answer(ok=True) if allowed else await query.answer(ok=False, error_message='Не вдалося підтвердити платіж. Зверніться до підтримки /paysupport.')


@router.message(F.successful_payment, F.chat.type == ChatType.PRIVATE)
async def subscription_paid(message: Message, pool):
    payment = message.successful_payment
    if (payment.currency != 'XTR' or not payment.is_recurring or not payment.subscription_expiration_date
            or not await db.valid_subscription_invoice(pool, payment.invoice_payload, message.from_user.id, payment.total_amount)):
        logging.error('Не вдалося зіставити платіж підтримки з рахунком')
        await message.answer('Не вдалося підтвердити платіж. Зверніться до підтримки /paysupport.')
        return
    expiry = datetime.fromtimestamp(payment.subscription_expiration_date, timezone.utc)
    await db.record_subscription_payment(pool, payment.invoice_payload, message.from_user.id, payment.total_amount,
                                         payment.telegram_payment_charge_id, expiry, bool(payment.is_first_recurring))
    text = f"⭐ Дякуємо за підтримку! Оплачений період до {expiry.astimezone(ZoneInfo('Europe/Kyiv')):%d.%m.%Y %H:%M} (Київ)."
    if message.from_user.id != ADMIN_ID and not await db.approved(pool, message.from_user.id):
        text += f" Для роботи потрібен доступ від адміністратора. Ваш Telegram ID: {message.from_user.id}."
    await message.answer(text)


@router.message(F.refunded_payment, F.chat.type == ChatType.PRIVATE)
async def subscription_refunded(message: Message, pool):
    payment = message.refunded_payment
    if payment.currency == 'XTR':
        await db.refund_subscription_payment(pool, message.from_user.id, payment.telegram_payment_charge_id)


@router.message(CommandStart(), F.chat.type == ChatType.PRIVATE)
async def start(message: Message) -> None:
    keyboard = menu
    if message.from_user.id == ADMIN_ID:
        keyboard = ReplyKeyboardMarkup(keyboard=menu.keyboard + [[KeyboardButton(text="🛠 Адмін-меню")]], resize_keyboard=True)
    await message.answer("Вітаю! Я допоможу стежити за електропостачанням. Натисніть «🏠 Мої об’єкти», щоб додати або налаштувати об’єкт.", reply_markup=keyboard)


@router.message(Command("add"), F.chat.type == ChatType.PRIVATE)
async def add(message: Message, pool) -> None:
    name = (message.text or "").partition(" ")[2].strip()
    if not 1 <= len(name) <= 100:
        await message.answer("Вкажіть назву об’єкта після команди /add (до 100 символів).")
        return
    created = await db.add_location_with_limit(pool, message.from_user.id, name)
    await message.answer("Об’єкт додано." if created else "Досягнуто дозволеної кількості об’єктів. Зверніться до адміністратора, щоб збільшити ліміт.")


@router.message(Command("locations"), F.chat.type == ChatType.PRIVATE)
async def locations(message: Message, pool) -> None:
    rows = await db.list_locations(pool, message.from_user.id)
    await message.answer("Ваші об’єкти:\n" + "\n".join(f"• {row['id']}: {row['name']}" for row in rows) if rows else "Об’єктів ще немає. Додайте перший: /add Назва")


@router.message(Command("regions"), F.chat.type == ChatType.PRIVATE)
async def regions(message: Message, schedules) -> None:
    lines = ["Оберіть джерело та регіон для /queues НОМЕР ID_РЕГІОНУ:"]
    for index, url in enumerate(URLS, 1):
        try:
            data, _, stale = await schedules.get(url + 'overview' if index == 3 else url)
            if index == 3:
                lines.append('\nAlerts Energy: оберіть область у меню налаштувань.')
                continue
            if stale:
                lines.append(f"\nДжерело {index}: дані можуть бути застарілими")
            else:
                lines.append(f"\nДжерело {index}:")
            lines.extend(f"{r.get('name_ua', r['cpu'])}: {r['cpu']}" for r in data['regions']
                         if isinstance(r, dict) and isinstance(r.get('cpu'), str) and isinstance(r.get('schedule'), dict))
        except (aiohttp.ClientError, TimeoutError, ValueError):
            lines.append(f"\nДжерело {index}: тимчасово недоступне")
    for offset in range(0, len(lines), 35):
        await message.answer("\n".join(lines[offset:offset + 35]))


@router.message(Command("queues"), F.chat.type == ChatType.PRIVATE)
async def queues(message: Message, schedules) -> None:
    args = (message.text or "").split()
    if len(args) != 3 or args[1] not in ("1", "2", "3"):
        await message.answer("Формат: /queues НОМЕР_ДЖЕРЕЛА ID_РЕГІОНУ")
        return
    try:
        data, _, stale = await schedules.get(schedule_url(int(args[1]), args[2]))
    except (aiohttp.ClientError, TimeoutError, ValueError):
        await message.answer("Джерело графіків тимчасово недоступне.")
        return
    region = next((r for r in data['regions'] if isinstance(r, dict) and r.get('cpu') == args[2]), None)
    choices = region.get('schedule') if region else None
    if not isinstance(choices, dict) or not choices:
        await message.answer("Черги для цього регіону недоступні.")
        return
    prefix = "Дані можуть бути застарілими.\n" if stale else ""
    await message.answer(prefix + "Черги: " + ", ".join(choices) + "\nНалаштування: /set_schedule ID_ОБʼЄКТА НОМЕР_ДЖЕРЕЛА ID_РЕГІОНУ ЧЕРГА")


@router.message(Command("set_schedule"), F.chat.type == ChatType.PRIVATE)
async def set_schedule(message: Message, pool, schedules) -> None:
    args = (message.text or "").split()
    if len(args) != 5 or not args[1].isascii() or not args[1].isdigit() or len(args[1]) > 18 or args[2] not in ("1", "2", "3"):
        await message.answer("Формат: /set_schedule ID_ОБʼЄКТА НОМЕР_ДЖЕРЕЛА ID_РЕГІОНУ ЧЕРГА")
        return
    try:
        data, _, stale = await schedules.get(schedule_url(int(args[2]), args[3]))
    except (aiohttp.ClientError, TimeoutError, ValueError):
        await message.answer("Джерело графіків тимчасово недоступне.")
        return
    region = next((r for r in data['regions'] if isinstance(r, dict) and r.get('cpu') == args[3]), None)
    choices = region.get('schedule') if region else None
    if not isinstance(choices, dict) or args[4] not in choices:
        await message.answer("Регіон або чергу не знайдено. Перевірте /regions та /queues.")
        return
    saved = await db.set_schedule(pool, message.from_user.id, int(args[1]), int(args[2]), args[3], args[4])
    await message.answer(("Налаштування збережено." + (" Дані джерела можуть бути застарілими." if stale else "")) if saved else "Об’єкт не знайдено.")


@router.message(Command("schedule"), F.chat.type == ChatType.PRIVATE)
@router.message(F.text == "📅 Графік відключень", F.chat.type == ChatType.PRIVATE)
async def show_schedule(message: Message, pool, schedules, target_chat_id=None) -> None:
    args = (message.text or "").split()
    if len(args) != 2 or not args[1].isascii() or not args[1].isdigit() or len(args[1]) > 18:
        await message.answer("Вкажіть об’єкт: /schedule ID. Список: /locations")
        return
    location = await db.get_location(pool, message.from_user.id, int(args[1]))
    if not location:
        await message.answer("Об’єкт не знайдено.")
        return
    if location['schedule_source'] not in (1, 2, 3) or not location['region'] or not location['queue']:
        await message.answer("Спочатку налаштуйте графік: /regions")
        return
    today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
    days = (today, today + timedelta(days=1))
    results, details, notes = {}, [], {}
    try:
        data, fetched, stale = await schedules.get(schedule_url(location['schedule_source'], location['region']))
    except (aiohttp.ClientError, TimeoutError, ValueError):
        details.append("⚠️ Джерело графіків недоступне. Збережені дані можуть бути застарілими.")
        for day in days:
            saved = await db.saved_schedule(pool, message.from_user.id, int(args[1]), day)
            if saved:
                content = json.loads(saved['content']) if isinstance(saved['content'], str) else saved['content']
                stamp = saved['fetched_at'].astimezone(ZoneInfo('Europe/Kyiv')).strftime('%d.%m.%Y %H:%M')
                results[day] = content['schedule']
                notes[day] = f'Отримано: {stamp}'
    else:
        details.append("Отримано: " + fetched.astimezone(ZoneInfo("Europe/Kyiv")).strftime("%d.%m.%Y %H:%M") + (" ⚠️ джерело недоступне, дані можуть бути застарілими" if stale else ""))
        if data.get('date_today') != today.isoformat():
            details.append("⚠️ Дата даних джерела не відповідає сьогоднішній; графік може бути застарілим.")
        region = region_for(data, location['region'])
        queues = region.get('schedule') if region else None
        if (not stale and data.get('date_today') == today.isoformat() and isinstance(queues, dict) and queues
                and region.get('emergency') is not True and not region.get('emergency_days') and location['queue'] not in queues):
            details.append('⚠️ Налаштованої черги немає в джерелі. Оберіть актуальну чергу в налаштуваннях графіка.')
        results = {day: schedule_for(data, location['region'], location['queue'], day) for day in days}
    text = schedule_alerts.format_schedule_update(f"{location['name']} — черга {location['queue']}", today, results,
        heading='📅 ГРАФІК ВІДКЛЮЧЕНЬ', details=details, day_notes=notes)
    if target_chat_id is None:
        await message.answer(text)
    else:
        await message.bot.send_message(target_chat_id, text)
    return True


@router.message(Command("status"), F.chat.type == ChatType.PRIVATE)
@router.message(F.text == "💡 Стан світла", F.chat.type == ChatType.PRIVATE)
async def show_status(message: Message, pool) -> None:
    args = (message.text or "").split()
    if len(args) != 2 or not args[1].isascii() or not args[1].isdigit() or len(args[1]) > 18:
        await message.answer("Вкажіть об’єкт: /status ID. Список: /locations")
        return
    location_id = int(args[1])
    if not await db.get_location(pool, message.from_user.id, location_id):
        await message.answer("Об’єкт не знайдено.")
        return
    now = datetime.now(timezone.utc)
    row = await db.latest_observation(pool, message.from_user.id, location_id)
    if not row or row['valid_until'] <= now or row['state'] == 'UNKNOWN':
        status = "⚪ Стан електропостачання невідомий."
    else:
        status = "🟢 Світло є." if row['state'] == 'ON' else "🔴 Світла немає."
    start, _, _, _ = reports.period('day', now)
    intervals = await power_intervals(pool, message.from_user.id, location_id, start, now)
    result = calculate(intervals, start, now)
    await message.answer(f"{status}\n\nЗа сьогодні:\n🟢 Зі світлом: {reports.duration(result.on)}\n"
                         f"🔴 Без світла: {reports.duration(result.off)}\n⚪ Немає даних: {reports.duration(result.unknown)}")



async def main() -> None:
    token = os.environ.get("BOT_TOKEN", "").strip()
    dsn = os.environ.get("DATABASE_URL", "").strip()
    if not token or not dsn:
        raise SystemExit("Необхідно задати BOT_TOKEN і DATABASE_URL.")
    names = ("HA_URL", "HA_TOKEN", "HA_ENTITY_ID", "HA_OWNER_ID", "HA_LOCATION_ID", "HA_ON_VALUE", "HA_OFF_VALUE")
    config = {name: os.environ.get(name, "").strip() for name in names}
    if any(config.values()) and (not all(config.values()) or config["HA_ON_VALUE"] == config["HA_OFF_VALUE"]):
        raise SystemExit("Для Home Assistant необхідно задати всі параметри HA_* і різні значення станів.")
    if all(config.values()) and (not config['HA_OWNER_ID'].isascii() or not config['HA_OWNER_ID'].isdigit() or len(config['HA_OWNER_ID']) > 18 or not config['HA_LOCATION_ID'].isascii() or not config['HA_LOCATION_ID'].isdigit() or len(config['HA_LOCATION_ID']) > 18):
        raise SystemExit("HA_OWNER_ID і HA_LOCATION_ID мають бути числовими ідентифікаторами.")
    z_names = ("ZABBIX_URL", "ZABBIX_TOKEN", "ZABBIX_HOST_ID", "ZABBIX_MODE", "ZABBIX_TARGET_ID", "ZABBIX_OWNER_ID", "ZABBIX_LOCATION_ID", "ZABBIX_ON_VALUE", "ZABBIX_OFF_VALUE")
    z_config = {name: os.environ.get(name, "").strip() for name in z_names}
    if any(z_config.values()) and (not all(z_config.values()) or z_config['ZABBIX_MODE'] not in ('item', 'trigger') or z_config['ZABBIX_ON_VALUE'] == z_config['ZABBIX_OFF_VALUE']):
        raise SystemExit("Для Zabbix необхідно задати всі параметри ZABBIX_*, режим trigger або item і різні значення станів.")
    if all(z_config.values()) and any(not z_config[key].isascii() or not z_config[key].isdigit() or len(z_config[key]) > 18 for key in ('ZABBIX_OWNER_ID', 'ZABBIX_LOCATION_ID', 'ZABBIX_HOST_ID', 'ZABBIX_TARGET_ID')):
        raise SystemExit("Ідентифікатори Zabbix мають бути числовими.")
    if all(config.values()) and all(z_config.values()):
        raise SystemExit("Налаштуйте одне джерело моніторингу: Home Assistant або Zabbix.")
    key = os.environ.get('SOURCE_ENCRYPTION_KEY', '').strip()
    webhook_secret = os.environ.get('ZABBIX_WEBHOOK_SECRET', '').strip()
    webhook_port = os.environ.get('ZABBIX_WEBHOOK_PORT', '8081')
    if webhook_secret and (len(webhook_secret.encode('utf-8')) < 32 or not webhook_port.isascii() or not webhook_port.isdigit() or not 1 <= int(webhook_port) <= 65535):
        raise SystemExit('Невірний секрет або порт webhook Zabbix.')
    try:
        source_cipher = source_manager.cipher_from_env(key) if key else None
        allowed_zabbix = list(dict.fromkeys(normalize_origin(url.strip()) for url in os.environ.get('ZABBIX_ALLOWED_PRIVATE_ORIGINS', '').split(',') if url.strip()))
        if all(z_config.values()):
            legacy_origin = normalize_origin(z_config['ZABBIX_URL'])
            if legacy_origin not in allowed_zabbix:
                allowed_zabbix.append(legacy_origin)
        for url in allowed_zabbix:
            validate_origin(url, allowed_zabbix)
        if len(allowed_zabbix) > 99:
            raise ValueError('Забагато адрес Zabbix')
        allowed_ha = list(dict.fromkeys(normalize_origin(url.strip()) for url in os.environ.get('HA_ALLOWED_PRIVATE_ORIGINS', '').split(',') if url.strip()))
        if all(config.values()):
            legacy_ha_origin = normalize_origin(config['HA_URL'])
            if legacy_ha_origin not in allowed_ha:
                allowed_ha.append(legacy_ha_origin)
        for url in allowed_ha:
            validate_origin(url, allowed_ha)
        if len(allowed_ha) > 99:
            raise ValueError('Забагато адрес Home Assistant')
        allowed_snmp = list(dict.fromkeys(snmp.normalize_host(host) for host in os.environ.get('SNMP_ALLOWED_PRIVATE_HOSTS', '').split(',') if host.strip()))
        if len(allowed_snmp) > 99:
            raise ValueError('Забагато адрес SNMP')
        allowed_ping = list(dict.fromkeys(ping.normalize_host(host) for host in os.environ.get('PING_ALLOWED_PRIVATE_HOSTS', '').split(',') if host.strip()))
        if len(allowed_ping) > 99:
            raise ValueError('Забагато адрес Ping')
    except ValueError as exc:
        raise SystemExit("Невірні параметри захищеного зберігання або адрес Zabbix.") from exc
    pool = await db.connect(dsn)
    try:
        async with Bot(token) as bot, aiohttp.ClientSession() as session, aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(resolver=SafeResolver(allowed_zabbix), use_dns_cache=False), trust_env=False) as source_session, aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(resolver=SafeResolver(allowed_ha), use_dns_cache=False), trust_env=False,
                trace_configs=[no_redirect_trace()]) as ha_session:
            dispatcher = Dispatcher()
            dispatcher.include_router(router)
            sources = await db.active_monitoring_sources(pool)
            if source_cipher is None and (await db.encrypted_monitoring_sources_exist(pool) or await pool.fetchval('SELECT EXISTS(SELECT 1 FROM address_sources)')):
                raise SystemExit("Для збережених джерел потрібен SOURCE_ENCRYPTION_KEY.")
            legacy_location = int(config['HA_LOCATION_ID']) if all(config.values()) else int(z_config['ZABBIX_LOCATION_ID']) if all(z_config.values()) else None
            if any(row['location_id'] == legacy_location for row in sources):
                raise SystemExit("Для одного об’єкта задано джерело і в меню, і через змінні сервера.")
            worker = None
            zabbix_wakes = {}
            if all(config.values()):
                owner_id, location_id = int(config['HA_OWNER_ID']), int(config['HA_LOCATION_ID'])
                if not await db.get_location(pool, owner_id, location_id):
                    raise SystemExit("Об’єкт Home Assistant не знайдено у вказаного власника.")
                worker = asyncio.create_task(ha_worker.run(pool, ha_session, owner_id, location_id, config['HA_URL'], config['HA_TOKEN'], config['HA_ENTITY_ID'], {config['HA_ON_VALUE']: 'ON', config['HA_OFF_VALUE']: 'OFF'}, allowed_private=allowed_ha))
            elif all(z_config.values()):
                owner_id, location_id = int(z_config['ZABBIX_OWNER_ID']), int(z_config['ZABBIX_LOCATION_ID'])
                if not await db.get_location(pool, owner_id, location_id):
                    raise SystemExit("Об’єкт Zabbix не знайдено у вказаного власника.")
                wake = asyncio.Event()
                zabbix_wakes[location_id] = wake
                worker = asyncio.create_task(zabbix_worker.run(pool, source_session, owner_id, location_id,
                    z_config['ZABBIX_URL'], z_config['ZABBIX_TOKEN'], z_config['ZABBIX_HOST_ID'], z_config['ZABBIX_MODE'],
                    z_config['ZABBIX_TARGET_ID'], z_config['ZABBIX_ON_VALUE'], z_config['ZABBIX_OFF_VALUE'], allowed_private=allowed_zabbix, wake=wake))
            sender = asyncio.create_task(notifications.run(pool, bot))
            scheduler = asyncio.create_task(report_scheduler.run(pool))
            schedule_cache = ScheduleCache(session)
            schedule_worker = asyncio.create_task(schedule_alerts.run(pool, schedule_cache))
            address_worker = asyncio.create_task(dtek_address.run(pool, session, source_cipher)) if source_cipher else None
            manager = asyncio.create_task(source_manager.run(pool, source_session, source_cipher, allowed_zabbix, ha_session=ha_session, ha_allowed=allowed_ha, snmp_allowed=allowed_snmp, zabbix_wakes=zabbix_wakes, ping_allowed=allowed_ping))
            webhook_runner = None
            polling = None
            health_path = os.environ.get('HEALTHCHECK_PATH', '').strip()
            heartbeat = asyncio.create_task(health.run(pool, health_path)) if health_path else None
            try:
                if webhook_secret:
                    from aiohttp import web
                    webhook_runner = web.AppRunner(zabbix_webhook.application(webhook_secret, zabbix_wakes), access_log=None)
                    await webhook_runner.setup()
                    await web.TCPSite(webhook_runner, os.environ.get('ZABBIX_WEBHOOK_BIND', '127.0.0.1'), int(webhook_port)).start()
                polling = asyncio.create_task(dispatcher.start_polling(bot, pool=pool, schedules=schedule_cache,
                    source_cipher=source_cipher, allowed_zabbix=allowed_zabbix, source_session=source_session,
                    allowed_ha=allowed_ha, ha_session=ha_session, allowed_snmp=allowed_snmp, allowed_ping=allowed_ping))
                supervised = {task for task in (polling, sender, scheduler, schedule_worker, address_worker, worker, manager, heartbeat) if task}
                done, _ = await asyncio.wait(supervised, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    await task
            finally:
                if worker:
                    worker.cancel()
                if manager:
                    manager.cancel()
                sender.cancel()
                scheduler.cancel()
                schedule_worker.cancel()
                if address_worker:
                    address_worker.cancel()
                if polling:
                    polling.cancel()
                if heartbeat:
                    heartbeat.cancel()
                await asyncio.gather(*(task for task in (worker, polling, sender, scheduler, schedule_worker, address_worker, manager, heartbeat) if task), return_exceptions=True)
                if webhook_runner:
                    await webhook_runner.cleanup()
    finally:
        await pool.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    asyncio.run(main())
