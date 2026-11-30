# Copyright (c) 2026 MiniStack Contributors. SPDX-License-Identifier: MIT
# Copies or substantial portions, including AI-assisted ports or rewrites, must retain this notice (see LICENSE).
"""ElastiCache IAM authentication for serverless caches with AUTH=true.

The engine compares passwords by hash, so it cannot check an IAM token. With
AUTH=true a serverless cache's endpoint is a TLS proxy here: on AUTH (or HELLO
... AUTH) for an iam user it verifies the token and sends the engine the
user's internal password, or a wrong one, so the engine answers in order with
its own WRONGPASS. Everything else is relayed unchanged.
"""

import asyncio
import datetime as dt
import hashlib
import logging
import os
import re
import secrets
import ssl
import tempfile
import threading
import time
from urllib.parse import parse_qsl, urlsplit

from ministack.core.iam_evaluator import CredentialResolutionError, resolve_credential
from ministack.core.sigv4 import build_canonical_request, build_string_to_sign, calculate_signature, signatures_match

logger = logging.getLogger("elasticache")

# The password every iam user has on a proxied engine; clients never see it.
INTERNAL_PASSWORD = secrets.token_hex(32)
INTERNAL_PASSWORD_HASH = hashlib.sha256(INTERNAL_PASSWORD.encode()).hexdigest()

_REQUIRED = frozenset({"Action", "User", "X-Amz-Algorithm", "X-Amz-Credential", "X-Amz-Date",
                       "X-Amz-Expires", "X-Amz-SignedHeaders", "X-Amz-Signature"})
_OPTIONAL = frozenset({"ResourceType", "X-Amz-Security-Token"})
_EMPTY_PAYLOAD_HASH = hashlib.sha256(b"").hexdigest()
_MAX_FUTURE_SKEW_SECONDS = 300


def verify_token(token, *, cache_name, user, region, account_id):
    """True when ``token`` is a current SigV4 presigned ``connect`` for ``user`` on ``cache_name``,
    signed by a known credential of ``account_id`` (AWS docs, "Authenticating with IAM": valid
    15 minutes). Does not evaluate elasticache:Connect."""
    if not isinstance(token, str) or not token or len(token) > 65536 or not token.isascii():
        return False
    try:
        parsed = urlsplit("//" + token)
        pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=16)
    except ValueError:
        return False
    params = dict(pairs)
    if (parsed.netloc.lower() != cache_name.lower() or parsed.path not in ("", "/") or parsed.fragment
            or len(params) != len(pairs) or not _REQUIRED.issubset(params) or params.keys() - _REQUIRED - _OPTIONAL
            or params["Action"] != "connect" or params["User"] != user
            or params["X-Amz-Algorithm"] != "AWS4-HMAC-SHA256" or params["X-Amz-SignedHeaders"] != "host"):
        return False
    scope, amz_date = params["X-Amz-Credential"].split("/"), params["X-Amz-Date"]
    if (len(scope) != 5 or scope[1] != amz_date[:8] or scope[2:] != [region, "elasticache", "aws4_request"]
            or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", amz_date) or not re.fullmatch(r"[0-9]{1,3}", params["X-Amz-Expires"])):
        return False
    try:
        signed_at = dt.datetime.strptime(amz_date, "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return False
    lifetime, now = int(params["X-Amz-Expires"]), time.time()
    if not 1 <= lifetime <= 900 or signed_at > now + _MAX_FUTURE_SKEW_SECONDS or now >= signed_at + lifetime:
        return False
    credential = resolve_credential(scope[0], account_id, params.get("X-Amz-Security-Token", ""))
    if isinstance(credential, CredentialResolutionError):
        return False
    canonical = build_canonical_request("GET", "/", {"host": parsed.netloc}, params, "host",
                                        payload_hash=_EMPTY_PAYLOAD_HASH)
    string_to_sign = build_string_to_sign(amz_date, scope[1], region, "elasticache", canonical)
    signature = calculate_signature(credential.secret_access_key, scope[1], region, "elasticache", string_to_sign)
    return signatures_match(signature, params["X-Amz-Signature"])


def _encode(parts):
    return b"".join([b"*%d\r\n" % len(parts), *(b"$%d\r\n%s\r\n" % (len(p), p) for p in parts)])


async def _read_command(reader):
    """One client command as ``(parts, raw)``; parts is None for what is not a plain array of bulk strings."""
    line = await reader.readline()
    if not line:
        return None
    if line[:1] != b"*":
        return line.split(), line  # inline command
    try:
        count = int(line[1:])
    except ValueError:
        return None, line
    parts, raw = [], [line]
    for _ in range(max(count, 0)):
        header = await reader.readline()
        raw.append(header)
        if header[:1] != b"$":
            return None, b"".join(raw)
        data = await reader.readexactly(int(header[1:]) + 2)
        raw.append(data)
        parts.append(data[:-2])
    return parts, b"".join(raw)


class _Proxy:
    def __init__(self, cache_name, account_id, region, backend, is_iam_user):
        self.cache_name, self.account_id, self.region = cache_name, account_id, region
        self.backend, self.is_iam_user = backend, is_iam_user
        self.server = None

    def _password(self, user, token):
        try:
            name = user.decode()
            if not self.is_iam_user(name):
                return token
            ok = verify_token(token.decode(), cache_name=self.cache_name, user=name,
                              region=self.region, account_id=self.account_id)
        except Exception:
            logger.warning("ElastiCache: IAM token check failed on %s", self.cache_name, exc_info=True)
            ok = False
        return INTERNAL_PASSWORD.encode() if ok else secrets.token_hex(16).encode()

    def _rewrite(self, parts):
        name = parts[0].upper() if parts else b""
        if name == b"AUTH" and len(parts) == 3:
            return [parts[0], parts[1], self._password(parts[1], parts[2])]
        if name == b"HELLO":
            upper = [p.upper() for p in parts]
            if b"AUTH" in upper[2:]:
                i = upper.index(b"AUTH", 2)
                if i + 2 < len(parts):
                    return [*parts[:i + 2], self._password(parts[i + 1], parts[i + 2]), *parts[i + 3:]]
        return None

    async def _handle(self, c_reader, c_writer):
        backend_ctx = ssl.create_default_context()
        backend_ctx.check_hostname, backend_ctx.verify_mode = False, ssl.CERT_NONE
        try:
            b_reader, b_writer = await asyncio.open_connection(*self.backend, ssl=backend_ctx)
        except OSError as e:
            logger.warning("ElastiCache: proxy for %s cannot reach its engine: %s", self.cache_name, e)
            c_writer.close()
            return

        async def relay():
            try:
                while data := await b_reader.read(65536):
                    c_writer.write(data)
                    await c_writer.drain()
            except (OSError, ConnectionError):
                pass
            finally:
                c_writer.close()

        task = asyncio.ensure_future(relay())
        try:
            while (command := await _read_command(c_reader)) is not None:
                parts, raw = command
                rewritten = self._rewrite(parts) if parts else None
                b_writer.write(_encode(rewritten) if rewritten else raw)
                await b_writer.drain()
        except (OSError, ConnectionError, asyncio.IncompleteReadError, ValueError):
            pass
        finally:
            b_writer.close()
            await asyncio.gather(task, return_exceptions=True)


_loop = None
_loop_lock = threading.Lock()
_proxies = {}  # engine container id -> _Proxy


def _event_loop():
    global _loop
    with _loop_lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, name="ministack-elasticache-iam", daemon=True).start()
        return _loop


def _server_context(cert_pem, key_pem):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.TemporaryDirectory() as d:
        cert, key = os.path.join(d, "cert.pem"), os.path.join(d, "key.pem")
        for path, pem in ((cert, cert_pem), (key, key_pem)):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(pem if isinstance(pem, str) else pem.decode())
        ctx.load_cert_chain(cert, key)
    return ctx


def start_proxy(container_id, port, *, cache_name, account_id, region, backend, cert_pem, key_pem, is_iam_user):
    """Listen on ``port`` for ``cache_name``, relaying to the engine at ``backend`` (host, port)."""
    proxy = _Proxy(cache_name, account_id, region, backend, is_iam_user)
    ctx = _server_context(cert_pem, key_pem)

    async def start():
        proxy.server = await asyncio.start_server(proxy._handle, os.environ.get("BIND_HOST", "0.0.0.0"), port, ssl=ctx)

    asyncio.run_coroutine_threadsafe(start(), _event_loop()).result(timeout=10)
    _proxies[container_id] = proxy


def stop_proxy(container_id):
    proxy = _proxies.pop(container_id, None)
    if proxy and proxy.server:
        _loop.call_soon_threadsafe(proxy.server.close)
