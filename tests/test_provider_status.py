"""Synthetic account and worker fixtures. No live credentials or network."""
import os
from queue import Queue
import unittest
from unittest.mock import MagicMock, patch

import requests

from mna_case_reports import deepseek_client, main, report_generation
from mna_weekly_tracker import deepseek, provider_status as status


def response(code, available=True):
    result = MagicMock()
    result.__enter__.return_value = result
    result.status_code = code
    result.text = "temperature response_format never-print-this"
    result.json.return_value = {"is_available": available}
    return result


@patch.dict(os.environ, {"DEEPSEEK_API_KEY": "fixture", "REPORT_ARTICLE_MODEL_PROVIDER": "deepseek"}, clear=True)
class AccountCheckTests(unittest.TestCase):
    @patch("requests.get")
    def test_read_only(self, get):
        get.return_value = response(200)
        status.ensure_ready()
        get.assert_called_once()
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertEqual(get.call_args.args[0], "https://api.deepseek.com/user/balance")

    @patch("requests.get")
    def test_depleted_balance_not_retried(self, get):
        for result in (response(200, False), response(402)):
            get.reset_mock()
            get.return_value = result
            with self.assertRaisesRegex(status.InsufficientBalance, "402") as caught:
                status.ensure_ready()
            self.assertNotIn("never-print", str(caught.exception))
            get.assert_called_once()

    @patch("requests.get")
    def test_wrong_endpoint_and_redirect(self, get):
        with patch.dict(os.environ, {"DEEPSEEK_BASE_URL": "https://example.invalid"}):
            with self.assertRaises(status.DeepSeekError):
                status.ensure_ready()
            get.assert_not_called()
        get.return_value = response(302)
        with self.assertRaisesRegex(status.DeepSeekError, "302"):
            status.ensure_ready()
        get.assert_called_once()

    @patch("time.sleep")
    @patch("requests.get")
    def test_transient_recovery(self, get, sleep):
        get.side_effect = [requests.Timeout(), response(503), response(200)]
        status.ensure_ready()
        self.assertEqual(get.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    @patch("time.sleep")
    @patch("requests.get")
    def test_unknown_state_not_accepted(self, get, sleep):
        get.return_value = response(200, "false")
        with self.assertRaises(status.DeepSeekError):
            status.ensure_ready()
        self.assertEqual(get.call_count, 3)

    @patch("requests.post")
    def test_generation_stops_even_when_error_mentions_options(self, post):
        for operation in (deepseek_client.chat_json, report_generation.article_chat_json, deepseek.deepseek_chat):
            post.reset_mock()
            post.return_value = response(402)
            with self.assertRaises(status.InsufficientBalance) as caught:
                operation([{"role": "user", "content": "fixture"}])
            post.assert_called_once()
            self.assertNotIn("never-print", str(caught.exception))

    @patch.object(deepseek_client, "_post_chat")
    def test_quota_exhausted_during_repair(self, post):
        post.side_effect = ["{invalid}", status.InsufficientBalance()]
        with self.assertRaises(status.InsufficientBalance):
            deepseek_client.chat_json([])
        self.assertEqual(post.call_count, 2)

    @patch.object(main, "set_progress_queue")
    @patch.object(main, "generate_article", side_effect=status.InsufficientBalance())
    def test_worker_handoff(self, generate, progress):
        queue = Queue()
        main._generate_article_worker(None, queue)
        self.assertEqual(queue.get_nowait(), {"type": "result", "ok": False, "balance_exhausted": True})

    @patch.object(main.multiprocessing, "get_context")
    def test_worker_failure_not_generic(self, ctx):
        ctx.return_value.Queue.return_value.get.return_value = {"type": "result", "balance_exhausted": True}
        from queue import Empty
        ctx.return_value.Queue.return_value.get_nowait.side_effect = Empty
        with self.assertRaises(status.InsufficientBalance):
            main.generate_article_with_timeout(None, 10)
