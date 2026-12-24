import asyncio
import socket
import threading
import httpx
import pytest
from hypo_agent.core.assembly import build_http_client
from hypo_agent.runtime.worker.drivers import PiWorkerDriver


def _start_stalling_connect_proxy():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(32)
    stop = threading.Event()
    conns: list[socket.socket] = []

    def handle(conn: socket.socket):
        try:
            conn.settimeout(1.0)
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            # Stall TLS handshake until client times out.
            stop.wait(1.0)
        except OSError:
            pass
        finally:
            conn.close()

    def accept_loop():
        srv.settimeout(0.1)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
                conns.append(conn)
                threading.Thread(target=handle, args=(conn,), daemon=True).start()
            except socket.timeout:
                continue
            except OSError:
                break

    thread = threading.Thread(target=accept_loop, daemon=True)
    thread.start()
    return srv, stop, thread


@pytest.mark.asyncio
async def test_proxy_tunnel_tls_failure_does_not_leak_pool_slots(monkeypatch):
    srv, stop, thread = _start_stalling_connect_proxy()
    port = srv.getsockname()[1]
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("all_proxy", raising=False)
    try:
        limits = httpx.Limits(max_connections=2, max_keepalive_connections=2)
        async with build_http_client(limits=limits, timeout=0.25) as client:
            https_pool = next(
                tr._pool for pat, tr in client._mounts.items()
                if pat.pattern == "https://" and tr is not None
            )
            for _ in range(5):
                with pytest.raises((httpx.ConnectTimeout, httpx.ConnectError)) as exc_info:
                    await client.get("https://example.com/")
                assert not isinstance(exc_info.value, httpx.PoolTimeout)
            assert https_pool._connections == []
    finally:
        stop.set()
        srv.close()
        thread.join(timeout=2)


@pytest.mark.asyncio
async def test_proxy_tunnel_early_cancel_does_not_leak_pool_slots(monkeypatch):
    srv, stop, thread = _start_stalling_connect_proxy()
    port = srv.getsockname()[1]
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("all_proxy", raising=False)
    try:
        limits = httpx.Limits(max_connections=2, max_keepalive_connections=2)
        async with build_http_client(limits=limits, timeout=0.3) as client:
            https_pool = next(
                tr._pool for pat, tr in client._mounts.items()
                if pat.pattern == "https://" and tr is not None
            )
            for _ in range(4):
                task = asyncio.create_task(client.get("https://example.com/"))
                await asyncio.sleep(0)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert https_pool._connections == []
            with pytest.raises((httpx.ConnectTimeout, httpx.ConnectError)) as exc_info:
                await client.get("https://example.com/")
            assert not isinstance(exc_info.value, httpx.PoolTimeout)
            assert https_pool._connections == []
    finally:
        stop.set()
        srv.close()
        thread.join(timeout=2)


def test_pi_worker_driver_recognizes_upstream_network():
    assert PiWorkerDriver.error_code({"error": "upstream_network", "reason": "inference_failed"}) == "upstream_network"
    assert PiWorkerDriver.error_code({"error": 'Post "https://example.com": EOF'}) == "upstream_network"
