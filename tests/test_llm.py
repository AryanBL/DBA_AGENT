import io
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import Mock, call, patch

from dba_agent.cancellation import ModelCancellation, model_cancellation
from dba_agent.config import Config
from dba_agent.llm import LLMClient, LLMError, parse_json


class _Response:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self):
        return json.dumps({
            "choices": [{"message": {"content": '{"ok": true}'}}]
        }).encode("utf-8")


class LLMClientTests(unittest.TestCase):
    def test_parser_rejects_other_trailing_data(self):
        for suffix in (" {}", " explanation", "}}"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(LLMError, "Extra data"):
                parse_json('{"design": {}}' + suffix)

    @patch("dba_agent.llm.urllib.request.OpenerDirector.open", return_value=_Response())
    def test_anonymous_request_omits_authorization_header(self, open_request):
        client = LLMClient(Config(api_key=""))

        result = client._http(
            "https://ai-gateway.kilo.ai/api/v1/chat/completions",
            "",
            {"model": "kilo-auto/free", "messages": []},
            10,
        )

        request = open_request.call_args.args[0]
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(result, '{"ok": true}')

    @patch("dba_agent.llm.urllib.request.OpenerDirector.open", return_value=_Response())
    def test_authenticated_request_uses_bearer_header(self, open_request):
        client = LLMClient(Config(api_key="secret"))

        client._http(
            "https://ai-gateway.kilo.ai/api/v1/chat/completions",
            "secret",
            {"model": "some/paid-model", "messages": []},
            10,
        )

        request = open_request.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")

    def test_tls_timeout_retries_with_a_separate_response_timeout(self):
        response_socket = Mock()
        response_socket.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\n\r\n" + _Response().read())

        def finish_tls(connection):
            self.assertEqual(connection.timeout, 5)
            if connect.call_count == 1:
                raise TimeoutError("_ssl.c:1063: The handshake operation timed out")
            connection.sock = response_socket

        with tempfile.TemporaryDirectory() as output_dir:
            config = Config(base_url="https://gateway.example/v1", timeout=180, connect_timeout=5,
                            llm_attempts=2, output_dir=Path(output_dir))
            client = LLMClient(config)
            with patch("dba_agent.llm.http.client.HTTPSConnection.connect", autospec=True,
                       side_effect=finish_tls) as connect, patch("dba_agent.llm.sleep") as wait:
                self.assertEqual(client.ask("interview", "assess", {}), {"ok": True})

        self.assertEqual(connect.call_count, 2)
        wait.assert_called_once_with(1)
        response_socket.settimeout.assert_called_once_with(180)
        self.assertEqual(client.records[0]["error_kind"], "network")
        self.assertIn("gateway connection to gateway.example timed out during setup", client.records[0]["error"])
        self.assertIn("handshake operation timed out", client.records[0]["error"])
        self.assertIsNone(client.records[1]["error"])

    def test_tls_timeout_tries_another_resolved_address_with_the_same_hostname(self):
        stalled, available, response_socket = Mock(), Mock(), Mock()
        stalled.getpeername.return_value = ("192.0.2.1", 443)
        response_socket.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\n\r\n" + _Response().read())
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443))
                     for ip in ("192.0.2.1", "192.0.2.2")]
        client = LLMClient(Config(connect_timeout=5))

        with patch("dba_agent.llm.urllib.request.getproxies", return_value={}), \
                patch("dba_agent.llm.socket.create_connection", side_effect=[stalled, available]) as connect, \
                patch("dba_agent.llm.socket.getaddrinfo", return_value=addresses), \
                patch("ssl.SSLContext.wrap_socket", side_effect=[TimeoutError(), response_socket]) as wrap:
            result = client._http("https://gateway.example/v1/chat/completions", "", {}, 180)

        self.assertEqual(result, '{"ok": true}')
        self.assertEqual(connect.call_args_list, [call(("gateway.example", 443), 5, None),
                                                  call(("192.0.2.2", 443), 5, None)])
        self.assertEqual(wrap.call_args_list, [call(stalled, server_hostname="gateway.example"),
                                               call(available, server_hostname="gateway.example")])
        stalled.sendall.assert_not_called()
        response_socket.settimeout.assert_called_once_with(180)

    def test_dns_failure_is_logged_per_attempt_with_the_actual_lookup_host(self):
        with tempfile.TemporaryDirectory() as output_dir:
            config = Config(base_url="https://gateway.example/v1", api_key="fixture-secret",
                            output_dir=Path(output_dir), llm_attempts=2)
            client = LLMClient(config)
            error = socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
            token = model_cancellation.set(ModelCancellation())
            try:
                with patch("dba_agent.llm.urllib.request.getproxies",
                           return_value={"https": "http://user:proxy-secret@proxy.example:8080"}), \
                        patch("dba_agent.llm.urllib.request.proxy_bypass", return_value=False), \
                        patch("dba_agent.llm.socket.getaddrinfo", side_effect=error), \
                        patch.object(ModelCancellation, "wait") as wait:
                    with self.assertRaisesRegex(LLMError, "Temporary failure in name resolution"):
                        client.ask("design", "design", {}, session_id="dns-test")
            finally:
                model_cancellation.reset(token)

            wait.assert_called_once_with(1)
            for attempt in (1, 2):
                path = config.output_dir / "dns-test" / "trace" / "04_design" / f"call_{attempt:03}"
                metadata = json.loads((path / "metadata.json").read_text())
                output = json.loads((path / "output.json").read_text())
                self.assertEqual(output["gateway"], metadata["gateway"])
                self.assertEqual(output["gateway"], {
                    "gateway_host": "gateway.example", "phase": "dns",
                    "connection_host": "proxy.example", "connection_port": 8080,
                    "error_type": "gaierror", "errno": socket.EAI_AGAIN,
                })
                self.assertIsNone(output["http_status"])
                self.assertEqual(metadata["retry"]["will_retry"], attempt == 1)

            log = client.log_path.read_text()
            self.assertNotIn("fixture-secret", log)
            self.assertNotIn("proxy-secret", log)
            for record in map(json.loads, log.splitlines()):
                self.assertEqual(record["gateway"]["phase"], "dns")
                self.assertEqual(record["status"], "network_error")

    def test_response_body_timeout_keeps_http_status_and_phase(self):
        response = Mock(status=200)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.side_effect = TimeoutError("read timed out")
        with tempfile.TemporaryDirectory() as output_dir:
            client = LLMClient(Config(llm_attempts=1, output_dir=Path(output_dir)))
            with patch("dba_agent.llm.urllib.request.OpenerDirector.open", return_value=response):
                with self.assertRaisesRegex(LLMError, "timed out after connecting"):
                    client.ask("intake", "intake", {})

        self.assertEqual(client.records[0]["gateway"]["phase"], "response_body")
        self.assertEqual(client.records[0]["http_status"], 200)

    def test_rate_limit_waits_before_retrying_the_same_request(self):
        for header, delay in (("17", 17), (None, 30), ("invalid", 30)):
            with self.subTest(header=header), tempfile.TemporaryDirectory() as output_dir:
                headers = {"Retry-After": header} if header else {}
                rejected = HTTPError("https://gateway.example", 429, "Too Many Requests", headers, io.BytesIO())
                client = LLMClient(Config(llm_attempts=2, output_dir=Path(output_dir)))
                with patch("dba_agent.llm.urllib.request.OpenerDirector.open",
                           side_effect=[rejected, _Response()]) as open_request, patch("dba_agent.llm.sleep") as wait:
                    self.assertEqual(client.ask("design", "design", {}), {"ok": True})

                wait.assert_called_once_with(delay)
                self.assertEqual(open_request.call_args_list[0].args[0].data,
                                 open_request.call_args_list[1].args[0].data)
                self.assertEqual(client.records[0]["error_kind"], "rate_limit")

    def test_rate_limit_reports_a_long_provider_wait_without_retrying_early(self):
        rejected = HTTPError("https://gateway.example", 429, "Too Many Requests",
                             {"Retry-After": "600"}, io.BytesIO())
        with tempfile.TemporaryDirectory() as output_dir:
            client = LLMClient(Config(llm_attempts=2, output_dir=Path(output_dir)))
            with patch("dba_agent.llm.urllib.request.OpenerDirector.open", side_effect=rejected) as open_request, \
                    patch("dba_agent.llm.sleep") as wait:
                with self.assertRaisesRegex(LLMError, r"design failed after 1 attempt.*HTTP 429.*600s"):
                    client.ask("design", "design", {})
            open_request.assert_called_once()
            wait.assert_not_called()

    def test_kilo_api_key_is_supported_as_fallback(self):
        with patch.dict(os.environ, {"KILO_API_KEY": "kilo-secret"}, clear=True):
            self.assertEqual(Config.from_env().api_key, "kilo-secret")

    def test_project_api_key_takes_precedence(self):
        values = {"DBA_AGENT_API_KEY": "project-secret", "KILO_API_KEY": "kilo-secret"}
        with patch.dict(os.environ, values, clear=True):
            self.assertEqual(Config.from_env().api_key, "project-secret")


if __name__ == "__main__":
    unittest.main()
