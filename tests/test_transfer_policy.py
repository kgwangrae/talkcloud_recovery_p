import base64
import hashlib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, call

import requests

from recovery import CloudClient, PauseRecovery, download_item
from test_fallback import CDN, JPEG
from test_recovery import StubResponse


def response(status=200, body=JPEG, **headers):
    reply = StubResponse(body)
    reply.status_code = status
    reply.is_redirect = False
    reply.headers.update(headers)
    reply.close = Mock()
    return reply


def digest(data):
    return "sha-256=:" + base64.b64encode(hashlib.sha256(data).digest()).decode() + ":"


class TransferPolicyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.stop = Mock(spec=threading.Event)
        self.stop.is_set.return_value = self.stop.wait.return_value = False
        self.client = CloudClient([], "test", self.stop)
        self.session = Mock()
        self.client.session = lambda: self.session

    def download(self, *responses, **fields):
        self.session.get.side_effect = responses
        return download_item(self.client, self.root, "MEDIA", "one",
                             {"urlHq": CDN + "one", **fields}, self.stop)

    def test_header_and_body_failures_share_a_budget(self):
        short = response(**{"Content-Length": str(len(JPEG) + 1)})
        result = self.download(requests.Timeout(), response(502), short, response())
        self.assertEqual(result.status, "failed")
        self.assertEqual(self.session.get.call_count, 3)
        self.assertEqual(self.stop.wait.call_args_list, [call(1), call(2)])
        self.assertFalse(list(self.root.rglob("*.part")))

    def test_request_timeout_then_success(self):
        self.assertEqual(self.download(response(408), response()).status, "done")

    def test_tls_failure_skips_repeat_but_keeps_other_address(self):
        result = self.download(requests.exceptions.SSLError("private"), response(), urlNormal=CDN + "two")
        self.assertEqual(result.status, "done")
        self.assertEqual(self.session.get.call_args.args[0], CDN + "two")
        self.stop.wait.assert_not_called()

    def test_retry_after_date_stops_before_fallback(self):
        with self.assertRaisesRegex(PauseRecovery, "2099-01-01 10:02:03"):
            self.download(response(503, **{"Retry-After": "Thu, 01 Jan 2099 01:02:03 GMT"}),
                          urlNormal=CDN + "two")
        self.assertEqual(self.session.get.call_count, 1)
        self.stop.wait.assert_not_called()

    def test_retry_after_seconds_and_invalid_value(self):
        for value in ("120", "private-link", "9" * 100):
            with self.assertRaises(PauseRecovery) as error:
                self.download(response(429, **{"Retry-After": value}))
            message = str(error.exception)
            self.assertNotIn("private-link", message)
            if value == "120":
                self.assertIn("한국시간", message)
                self.assertIn("120초", message)

    def test_same_length_wrong_digest_then_correct_copy(self):
        header = {"Content-Digest": digest(JPEG)}
        wrong = JPEG[:10] + bytes([JPEG[10] ^ 1]) + JPEG[11:]
        result = self.download(response(body=wrong, **header), response(**header))
        self.assertEqual(result.status, "done")
        self.assertEqual(Path(result.path).read_bytes(), JPEG)
        self.assertEqual(self.session.get.call_count, 2)

    def test_persistent_digest_mismatch_uses_alternate(self):
        bad = response(**{"Content-Digest": digest(b"other")})
        result = self.download(bad, bad, response(), urlNormal=CDN + "two")
        self.assertEqual(result.status, "done")
        self.assertEqual(self.session.get.call_args.args[0], CDN + "two")
        self.assertEqual(len(list(self.root.rglob("*.jpg"))), 1)

    def test_encoded_digest_is_not_compared_to_decoded_image(self):
        reply = response(**{"Content-Encoding": "gzip", "Content-Length": "100",
                            "Content-Digest": digest(b"compressed")})
        self.assertEqual(self.download(reply).status, "done")

    def test_read_timeout_restarts_large_file_only_once(self):
        def interrupted(chunk_size):
            yield JPEG[:20]
            raise requests.ConnectionError("read timeout")
        reply = response()
        reply.iter_content = interrupted
        result = self.download(reply, reply, response())
        self.assertEqual(result.status, "failed")
        self.assertEqual(self.session.get.call_count, 2)
        self.assertFalse(list(self.root.rglob("*.part")))

    def test_chunked_attachment_with_server_digest_has_size_evidence(self):
        data = b"file sent in chat"
        reply = response(body=data, **{"Content-Digest": "sha-512=:AAAA:, " + digest(data),
                                      "Content-Type": "application/octet-stream"})
        del reply.headers["Content-Length"]
        self.session.get.return_value = reply
        result = download_item(self.client, self.root, "FILE", "one", {"url": CDN + "one"}, self.stop)
        self.assertEqual(result.status, "done")
        self.assertEqual(result.transfer_size, len(data))

    def test_mismatch_never_published_and_opaque_etag_is_ignored(self):
        bad = response(**{"Content-Digest": digest(b"wrong")})
        result = self.download(bad, bad)
        self.assertEqual(result.status, "failed")
        self.assertIn("SHA-256", result.error)
        self.assertFalse(list(self.root.rglob("*.jpg")))
        self.assertEqual(self.download(response(ETag="unrelated")).status, "done")

    def test_wait_instruction_on_redirect_is_not_bypassed(self):
        reply = response(302, **{"Retry-After": "60", "Location": CDN + "two"})
        reply.is_redirect = True
        with self.assertRaises(PauseRecovery):
            self.download(reply)
        reply.close.assert_called_once()
        self.assertEqual(self.session.get.call_count, 1)

    def test_item_mismatch_survives_missing_alternate_without_stopping_queue(self):
        bad = response(**{"Content-Digest": digest(b"wrong")})
        result = self.download(bad, bad, response(404), urlNormal=CDN + "two")
        self.assertIn("SHA-256", result.error)
        self.assertFalse(result.service_failure)
