"""Background SMS batch progress without a database or gateway."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from public.services.sms_batch_processor import batch_progress, process_sms_batch


class SmsBatchProcessorTests(unittest.TestCase):
    def test_progress_counts_pending_sent_and_failed(self):
        self.assertEqual(
            batch_progress('processing', {'pending': 2, 'sent': 3, 'failed': 1}),
            {'status': 'processing', 'total': 6, 'pending': 2, 'sent': 3, 'failed': 1},
        )

    def test_pending_recipient_is_sent_then_batch_completes(self):
        batch = SimpleNamespace(
            status='processing', sender_id='AFRICANHUB', batch_name='Welcome',
            created_by=4, completed_at=None, updated_at=None,
        )
        recipient = SimpleNamespace(
            id=5, phone='+255712345678', message='Dear Hamis', recipient_name='Hamis',
            sender_id=None, status='pending', error_message=None, processed_at=None, updated_at=None,
        )
        session = self.session_returning(batch, recipient, None)
        send = Mock(return_value={'success': True, 'message': 'SMS accepted by provider'})

        with patch('public.services.sms_batch_processor._open_batch_session', return_value=session), \
                patch('public.services.sms_batch_processor._batch_models', return_value=(Mock(), Mock())), \
                patch('public.services.sms_batch_processor._send_recipient', send):
            process_sms_batch(9)

        self.assertEqual(recipient.status, 'sent')
        self.assertIsNone(recipient.error_message)
        self.assertEqual(batch.status, 'completed')
        self.assertEqual(send.call_args.args[0].message, 'Dear Hamis')
        self.assertEqual(send.call_args.args[1].batch_name, 'Welcome')
        session.commit.assert_called()

    def test_provider_failure_is_recorded_and_batch_still_completes(self):
        batch = SimpleNamespace(
            status='processing', sender_id=None, batch_name=None,
            created_by=None, completed_at=None, updated_at=None,
        )
        recipient = SimpleNamespace(
            id=6, phone='123', message='Hello', recipient_name=None,
            sender_id=None, status='pending', error_message=None, processed_at=None, updated_at=None,
        )
        session = self.session_returning(batch, recipient, None)
        send = Mock(return_value={'success': False, 'message': 'Invalid phone number or empty message'})

        with patch('public.services.sms_batch_processor._open_batch_session', return_value=session), \
                patch('public.services.sms_batch_processor._batch_models', return_value=(Mock(), Mock())), \
                patch('public.services.sms_batch_processor._send_recipient', send):
            process_sms_batch(9)

        self.assertEqual(recipient.status, 'failed')
        self.assertEqual(recipient.error_message, 'Invalid phone number or empty message')
        self.assertEqual(batch.status, 'completed')

    def session_returning(self, *first_results):
        session = Mock()
        chain = Mock()
        chain.filter.return_value = chain
        chain.order_by.return_value = chain
        chain.update.return_value = 1
        chain.count.return_value = 0
        chain.first.side_effect = list(first_results)
        session.query.return_value = chain
        return session


if __name__ == '__main__':
    unittest.main()
