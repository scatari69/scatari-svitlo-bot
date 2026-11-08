import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from svitlo_bot.__main__ import subscription_checkout, subscription_paid, user_buttons


class SubscriptionTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_shows_offer_without_granting_access(self):
        from svitlo_bot.__main__ import AccessControl, CallbackAccess
        message, handler = AsyncMock(), AsyncMock()
        message.text, message.chat.type, message.from_user.id = '/start', 'private', 42
        with patch('svitlo_bot.__main__.db.remember_user', AsyncMock(return_value=False)), \
             patch('svitlo_bot.__main__.db.subscription_status', AsyncMock(return_value={'expires_at': None})):
            await AccessControl()(handler, message, {'pool': object()})
        handler.assert_not_awaited()
        text = message.answer.await_args.args[0]
        self.assertIn('69 Stars', text)
        self.assertIn('добровільна', text)
        self.assertIn('не впливає', text)
        self.assertIn('доступ від адміністратора', text)
        self.assertIn('Графік', text)
        self.assertEqual(message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data, 'ui:subscription')
        callback = AsyncMock()
        callback.message.chat.type, callback.from_user.id, callback.data = 'private', 42, 'ui:subscription'
        with patch('svitlo_bot.__main__.db.remember_user', AsyncMock()), \
             patch('svitlo_bot.__main__.db.approved', AsyncMock(return_value=False)):
            await CallbackAccess()(handler, callback, {'pool': object()})
            handler.assert_awaited_once()
            callback.data = 'ui:add'
            await CallbackAccess()(handler, callback, {'pool': object()})
            self.assertEqual(handler.await_count, 1)
            self.assertTrue(callback.answer.await_args.kwargs['show_alert'])

    async def test_admin_can_grant_access_from_donation_notification(self):
        from svitlo_bot.__main__ import admin_buttons
        callback = AsyncMock()
        callback.from_user.id, callback.data = 174100936, 'adm:grant:42'
        with patch('svitlo_bot.__main__.db.has_donation', AsyncMock(return_value=True)), \
             patch('svitlo_bot.__main__.db.add_user', AsyncMock()) as grant:
            await admin_buttons(callback, AsyncMock(), object())
            self.assertEqual(grant.await_args.args[1], 42)
            callback.from_user.id = 999
            await admin_buttons(callback, AsyncMock(), object())
            grant.assert_awaited_once()
        callback.from_user.id = 174100936
        with patch('svitlo_bot.__main__.db.has_donation', AsyncMock(return_value=False)), \
             patch('svitlo_bot.__main__.db.add_user', AsyncMock()) as grant:
            await admin_buttons(callback, AsyncMock(), object())
            grant.assert_not_awaited()

    async def test_checkout_only_approves_verified_invoice(self):
        query = AsyncMock()
        query.currency, query.invoice_payload, query.total_amount = 'XTR', 'svitlo:test', 69
        query.from_user.id = 42
        with patch('svitlo_bot.__main__.db.reserve_subscription_checkout', AsyncMock(return_value=True)) as reserve:
            await subscription_checkout(query, object())
            reserve.assert_awaited_once()
            query.answer.assert_awaited_once_with(ok=True)
            query.currency = 'USD'
            query.answer.reset_mock()
            await subscription_checkout(query, object())
            self.assertFalse(query.answer.await_args.kwargs['ok'])
            self.assertEqual(reserve.await_count, 1)

    async def test_only_valid_recurring_payments_recorded(self):
        message = AsyncMock()
        message.from_user.id = 42
        payment = SimpleNamespace(currency='XTR', is_recurring=True, subscription_expiration_date=int((datetime.now(timezone.utc) + timedelta(days=30)).timestamp()),
                                  invoice_payload='svitlo:test', total_amount=69, telegram_payment_charge_id='charge', is_first_recurring=True)
        message.successful_payment = payment
        with patch('svitlo_bot.__main__.db.valid_subscription_invoice', AsyncMock(return_value=True)), \
             patch('svitlo_bot.__main__.db.record_subscription_payment', AsyncMock()) as record, \
             patch('svitlo_bot.__main__.db.approved', AsyncMock(return_value=False)):
            await subscription_paid(message, object())
            record.assert_awaited_once()
            self.assertIn('доступ від адміністратора', message.answer.await_args.args[0])
            payment.currency = 'USD'
            await subscription_paid(message, object())
            record.assert_awaited_once()

    async def test_invoice_uses_stars_and_30_days(self):
        callback = AsyncMock()
        callback.from_user.id = 42
        callback.data = 'ui:subscribe'
        callback.bot.create_invoice_link.return_value = 'https://t.me/example'
        with patch('svitlo_bot.__main__.db.subscription_status', AsyncMock(return_value=None)), \
             patch('svitlo_bot.__main__.db.create_subscription_invoice', AsyncMock()) as invoice:
            await user_buttons(callback, AsyncMock(), object(), AsyncMock())
        invoice.assert_awaited_once()
        self.assertEqual(invoice.await_args.args[2:], (42, 69))
        self.assertEqual(callback.bot.create_invoice_link.await_args.kwargs['currency'], 'XTR')
        self.assertEqual(callback.bot.create_invoice_link.await_args.kwargs['subscription_period'], 2592000)
