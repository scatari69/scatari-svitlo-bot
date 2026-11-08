import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from svitlo_bot.__main__ import subscription_checkout, subscription_paid, user_buttons


class SubscriptionTests(unittest.IsolatedAsyncioTestCase):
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
             patch('svitlo_bot.__main__.db.record_subscription_payment', AsyncMock()) as record:
            await subscription_paid(message, object())
            record.assert_awaited_once()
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
