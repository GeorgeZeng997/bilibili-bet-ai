import http.client
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ESPORTS_MAX_COINS_PER_QUESTION = 10
MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MiB safety cap

_SENSITIVE_COOKIE_KEYS = (
    "SESSDATA",
    "bili_jct",
    "DedeUserID__ckMd5",
    "refresh_token",
    "sid",
    "buvid_fp",
)

_SENSITIVE_KV_RE = re.compile(
    r"(?i)\b(SESSDATA|bili_jct|csrf|refresh_token|DedeUserID__ckMd5|qrcode_key|access_key|sid)=([^&\s;,'\"}\]]+)"
)
_SENSITIVE_JSON_RE = re.compile(
    r"""(?i)(["'])(SESSDATA|bili_jct|csrf|refresh_token|DedeUserID__ckMd5|qrcode_key|access_key|sid)\1\s*:\s*(["'])([^"']*)\3"""
)
_SENSITIVE_HEADER_RE = re.compile(
    r"(?im)^(Cookie|Set-Cookie|Authorization)\s*:\s*([^\r\n]+)"
)
_FAKE_IP_NET = ipaddress.IPv4Network("198.18.0.0/15")


def redact_secrets(text: str, extra_secrets: Optional[Iterable[str]] = None) -> str:
    """Scrubs Bilibili session cookies, CSRF tokens, and auth keys from logs and errors."""
    if not text:
        return ""
    scrubbed = str(text)
    if extra_secrets:
        for secret in sorted(
            {str(s) for s in extra_secrets if s and len(str(s)) >= 4},
            key=len,
            reverse=True,
        ):
            scrubbed = scrubbed.replace(secret, "[REDACTED]")
    scrubbed = _SENSITIVE_KV_RE.sub(r"\1=[REDACTED]", scrubbed)
    scrubbed = _SENSITIVE_JSON_RE.sub(r"\1\2\1: \3[REDACTED]\3", scrubbed)
    scrubbed = _SENSITIVE_HEADER_RE.sub(r"\1: [REDACTED]", scrubbed)
    return scrubbed


def _is_valid_public_ipv4(ip: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip)
    except ValueError:
        return False
    return addr not in _FAKE_IP_NET


def _safe_nonneg_float(value: Any, default: float = 0.0) -> float:
    try:
        val = float(value)
    except (ValueError, TypeError):
        return default
    if not math.isfinite(val) or val < 0.0:
        return default
    return val


class DirectHTTPSConnection(urllib.request.HTTPSHandler):
    """
    Bypasses local Clash/Mihomo Fake-IP (198.18.0.0/15) TLS EOF issues by resolving
    bilibili/hdslb domains against domestic public DNS (223.5.5.5)
    while preserving proper SNI for TLS handshake.
    """

    _dns_cache: Dict[str, str] = {}

    @classmethod
    def resolve_host(cls, host: str) -> str:
        if host in cls._dns_cache:
            return cls._dns_cache[host]
        # Query AliDNS DoH JSON API over direct IP 223.5.5.5 (validates IP SAN TLS cert)
        try:
            ctx = ssl.create_default_context()
            url = f"https://223.5.5.5/resolve?name={urllib.parse.quote(host)}&type=A"
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=ctx),
            )
            with opener.open(req, timeout=3) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) <= MAX_RESPONSE_BYTES:
                    data = json.loads(raw.decode("utf-8", errors="replace"))
                    answers = data.get("Answer") if isinstance(data, dict) else None
                    if isinstance(answers, list):
                        for ans in answers:
                            if isinstance(ans, dict) and ans.get("type") == 1 and ans.get("data"):
                                ip = str(ans["data"]).strip()
                                if _is_valid_public_ipv4(ip):
                                    cls._dns_cache[host] = ip
                                    return ip
        except Exception:
            pass
        # Fallback to system socket; only cache valid non-Fake-IP resolutions
        try:
            ip = socket.gethostbyname(host)
            if _is_valid_public_ipv4(ip):
                cls._dns_cache[host] = ip
            return ip
        except Exception:
            return host


class SNIHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        real_ip = DirectHTTPSConnection.resolve_host(self.host)
        sock = socket.create_connection((real_ip, self.port), self.timeout, self.source_address)
        if self._tunnel_host:
            self.sock = sock
            self._tunnel()
        server_hostname = self.host
        self.sock = self._context.wrap_socket(sock, server_hostname=server_hostname)


class SNIHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(SNIHTTPSConnection, req, context=self._context)


class BiliClient:
    """
    Unified client for Bilibili Prediction Plaza (/x/act-community/predict/*)
    and Esports Match Guess (/x/esports/guess/*).
    """

    PLAZA_REFERER = "https://www.bilibili.com/blackboard/era/FrfMUTqjlci54bkq.html"
    ESPORTS_REFERER = "https://www.bilibili.com/v/game/match/"
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    def __init__(self, cookie_path: Optional[Path] = None, use_doh_sni: bool = False):
        self.cookie_path = cookie_path or (Path(__file__).parent / "data" / "cookies.json")
        self.cookies: Dict[str, str] = {}
        self.load_cookies()
        if "buvid3" not in self.cookies:
            self.cookies["buvid3"] = f"{uuid.uuid4()}infoc".upper()
        if "b_nut" not in self.cookies:
            self.cookies["b_nut"] = str(int(time.time()))

        ctx = ssl.create_default_context()
        https_handler = SNIHTTPSHandler(context=ctx) if use_doh_sni else urllib.request.HTTPSHandler(context=ctx)
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            https_handler,
        )

    def __repr__(self) -> str:
        keys = sorted(self.cookies.keys())
        return f"BiliClient(logged_in={self.is_logged_in}, cookie_keys={keys!r})"

    def _sensitive_values(self) -> List[str]:
        vals: List[str] = []
        for k in _SENSITIVE_COOKIE_KEYS:
            v = self.cookies.get(k)
            if v:
                vals.append(v)
        return vals

    def _redact(self, text: Any) -> str:
        return redact_secrets(str(text), extra_secrets=self._sensitive_values())

    def load_cookies(self) -> None:
        if self.cookie_path.exists():
            try:
                data = json.loads(self.cookie_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for k, v in data.items():
                        if k and v is not None:
                            ck = str(k).replace("\r", "").replace("\n", "").replace("\x00", "").strip()
                            cv = str(v).replace("\r", "").replace("\n", "").replace("\x00", "").strip()
                            if ck:
                                self.cookies[ck] = cv
            except Exception:
                pass

    def save_cookies(self, new_cookies: Dict[str, str]) -> None:
        sanitized: Dict[str, str] = {}
        for k, v in new_cookies.items():
            if not k or v is None:
                continue
            ck = str(k).replace("\r", "").replace("\n", "").replace("\x00", "").strip()
            cv = str(v).replace("\r", "").replace("\n", "").replace("\x00", "").strip()
            if ck:
                sanitized[ck] = cv
        self.cookies.update(sanitized)
        self.cookie_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.cookies, ensure_ascii=False, indent=2)
        tmp_path = self.cookie_path.with_name(
            f".{self.cookie_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        )
        try:
            if os.name != "nt":
                fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(payload)
            else:
                tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, self.cookie_path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    @property
    def is_logged_in(self) -> bool:
        return bool(self.cookies.get("SESSDATA") and self.cookies.get("bili_jct"))

    @property
    def csrf(self) -> str:
        return self.cookies.get("bili_jct", "")

    def _cookie_header(self) -> str:
        parts = []
        for k, v in self.cookies.items():
            if not k or not v:
                continue
            ck = str(k).replace("\r", "").replace("\n", "").replace("\x00", "").strip()
            cv = str(v).replace("\r", "").replace("\n", "").replace("\x00", "").strip()
            if ck and cv:
                parts.append(f"{ck}={cv}")
        return "; ".join(parts)

    @staticmethod
    def _is_retryable_exception(exc: Exception) -> bool:
        if isinstance(exc, urllib.error.HTTPError):
            return exc.code == 429 or 500 <= exc.code < 600
        return isinstance(
            exc,
            (
                urllib.error.URLError,
                TimeoutError,
                socket.timeout,
                OSError,
                http.client.HTTPException,
                json.JSONDecodeError,
                ValueError,
            ),
        )

    def request_json(
        self,
        url: str,
        method: str = "GET",
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        referer: Optional[str] = None,
        retries: int = 6,
        timeout: float = 8.0,
    ) -> Dict[str, Any]:
        parsed_url = urllib.parse.urlparse(url)
        if parsed_url.scheme != "https" or not parsed_url.netloc:
            raise ValueError(f"Only HTTPS URLs are permitted, got: {self._redact(url)}")

        if params:
            qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{qs}"

        safe_timeout = timeout if (math.isfinite(timeout) and timeout > 0.0) else 8.0
        method_upper = method.upper()
        headers = {
            "User-Agent": self.USER_AGENT,
            "Referer": referer or self.PLAZA_REFERER,
            "Origin": "https://www.bilibili.com",
            "Accept": "application/json, text/plain, */*",
            "Cookie": self._cookie_header(),
        }

        body_bytes = None
        if method_upper == "POST":
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body_str = urllib.parse.urlencode(data or {})
            body_bytes = body_str.encode("utf-8")

        max_attempts = max(1, int(retries))
        last_err: Optional[Exception] = None
        for attempt in range(max_attempts):
            try:
                req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method_upper)
                with self.opener.open(req, timeout=safe_timeout) as resp:
                    raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
                    if len(raw_bytes) > MAX_RESPONSE_BYTES:
                        raise ValueError(f"Response exceeded {MAX_RESPONSE_BYTES} byte limit")
                    raw = raw_bytes.decode("utf-8", errors="replace")
                    parsed = json.loads(raw)
                    if not isinstance(parsed, dict):
                        raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
                    return parsed
            except Exception as e:
                last_err = e
                if attempt + 1 < max_attempts and self._is_retryable_exception(e):
                    backoff = min(8.0, 0.4 * (2 ** attempt))
                    time.sleep(backoff)
                    continue
                break

        safe_url = self._redact(url)
        safe_err = self._redact(last_err)
        raise RuntimeError(f"Request failed after {attempt + 1} attempt(s) ({safe_url}): {safe_err}")

    # =========================================================================
    # Account & Auth APIs
    # =========================================================================
    def get_nav_info(self) -> Dict[str, Any]:
        return self.request_json("https://api.bilibili.com/x/web-interface/nav")

    def get_coin_balance(self) -> float:
        res = self.request_json("https://account.bilibili.com/site/getCoin")
        data = res.get("data")
        if res.get("code") == 0 and isinstance(data, dict):
            money = data.get("money")
            if money is not None:
                parsed = _safe_nonneg_float(money, default=-1.0)
                if parsed >= 0.0:
                    return parsed
        nav = self.get_nav_info()
        nav_data = nav.get("data")
        if nav.get("code") == 0 and isinstance(nav_data, dict):
            return _safe_nonneg_float(nav_data.get("money"), default=0.0)
        return 0.0

    # =========================================================================
    # Channel 1: Prediction Plaza (Gaming/Sports/Entertainment/Tech/ACG/Life)
    # =========================================================================
    def get_plaza_tags(self) -> List[Dict[str, Any]]:
        res = self.request_json("https://api.bilibili.com/x/act-community/predict/tags")
        if res.get("code") != 0:
            raise RuntimeError(f"get_plaza_tags error: {self._redact(res)}")
        data = res.get("data")
        if not isinstance(data, dict):
            return []
        lst = data.get("list")
        return lst if isinstance(lst, list) else []

    def get_plaza_list(
        self,
        classify_id: int = 0,
        state_filter: int = 1,
        order_type: int = 0,
        scene: int = 1,
        group_id: Optional[int] = None,
        page: int = 1,
        page_size: int = 30,
        displayed_list: str = "",
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "scene": scene,
            "state_filter": state_filter,
            "displayed_list": displayed_list,
            "page": page,
            "page_size": page_size,
        }
        if scene == 1:
            payload["classify_id"] = classify_id
            payload["order_type"] = order_type
        elif scene == 2 and group_id is not None:
            payload["group_id"] = group_id

        res = self.request_json(
            "https://api.bilibili.com/x/act-community/predict/list",
            method="POST",
            data=payload,
        )
        if res.get("code") != 0:
            raise RuntimeError(f"get_plaza_list error: {self._redact(res)}")
        data = res.get("data")
        return data if isinstance(data, dict) else {"list": [], "has_more": False}

    def get_plaza_all_items(
        self,
        classify_id: int = 0,
        state_filter: int = 1,
        order_type: int = 0,
        expand_groups: bool = True,
        max_pages: int = 5,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Fetches all prediction items and topic groups under a classify_id.
        If expand_groups is True, automatically queries scene=2 for each topic group
        so no sub-questions inside a topic are missed.
        """
        predicts_by_id: Dict[int, Dict[str, Any]] = {}
        groups_by_id: Dict[int, Dict[str, Any]] = {}
        displayed: List[str] = []

        for page in range(1, max(1, int(max_pages)) + 1):
            data = self.get_plaza_list(
                classify_id=classify_id,
                state_filter=state_filter,
                order_type=order_type,
                scene=1,
                page=page,
                page_size=30,
                displayed_list=",".join(displayed),
            )
            items = data.get("list")
            if not isinstance(items, list):
                break
            for item in items:
                if not isinstance(item, dict):
                    continue
                ct = item.get("card_type")
                if ct == 1 and isinstance(item.get("predict"), dict):
                    p = item["predict"]
                    pid = p.get("id")
                    if pid is not None:
                        predicts_by_id[int(pid)] = p
                        displayed.append(str(pid))
                elif ct == 2 and isinstance(item.get("group"), dict):
                    g = item["group"]
                    gid = g.get("id")
                    if gid is not None:
                        groups_by_id[int(gid)] = g
                        for sub in g.get("preview_predicts") or []:
                            if isinstance(sub, dict) and sub.get("id"):
                                displayed.append(str(sub["id"]))

            if not data.get("has_more") or not items:
                break

        if expand_groups:
            for gid, ginfo in groups_by_id.items():
                g_displayed: List[str] = []
                for gpage in range(1, 5):
                    gdata = self.get_plaza_list(
                        scene=2,
                        group_id=gid,
                        state_filter=state_filter,
                        page=gpage,
                        page_size=30,
                        displayed_list=",".join(g_displayed),
                    )
                    gitems = gdata.get("list")
                    if not isinstance(gitems, list):
                        break
                    for item in gitems:
                        if isinstance(item, dict) and item.get("card_type") == 1 and isinstance(item.get("predict"), dict):
                            p = item["predict"]
                            pid = p.get("id")
                            if pid is not None:
                                p["_group_id"] = gid
                                p["_group_title"] = ginfo.get("title", "")
                                predicts_by_id[int(pid)] = p
                                g_displayed.append(str(pid))
                    if not gdata.get("has_more") or not gitems:
                        break

        return list(predicts_by_id.values()), list(groups_by_id.values())

    def get_plaza_detail(self, predict_id: int) -> Dict[str, Any]:
        """Requires login cookie; returns full detail including settle_reason and coin_cnt per option."""
        return self.request_json(
            "https://api.bilibili.com/x/act-community/predict/detail",
            params={"predict_id": int(predict_id)},
        )

    def calc_plaza_award(self, predict_id: int, opt_idx: int, coins: int) -> float:
        """
        Official Bilibili payout estimator (works WITHOUT login!).
        Returns the predicted total coins received (including stake) if `coins` are bet on `opt_idx` right now.
        """
        if isinstance(coins, bool) or not isinstance(coins, int) or coins <= 0:
            return 0.0
        res = self.request_json(
            "https://api.bilibili.com/x/act-community/predict/calc",
            params={"predict_id": int(predict_id), "opt_idx": int(opt_idx), "coins": coins},
        )
        data = res.get("data")
        if res.get("code") == 0 and isinstance(data, dict):
            return _safe_nonneg_float(data.get("predicted"), default=0.0)
        return 0.0

    def place_plaza_bet(
        self,
        predict_id: int,
        opt_idx: int,
        coins: int,
        platform: str = "h5",
    ) -> Dict[str, Any]:
        """Places a coin bet on a Prediction Plaza item."""
        if not self.is_logged_in:
            raise RuntimeError("Not logged in! Run `python cli.py login` first.")
        if isinstance(coins, bool) or not isinstance(coins, int) or coins <= 0:
            raise ValueError(f"coins must be a positive integer, got {coins!r}")
        if int(predict_id) <= 0 or int(opt_idx) < 0:
            raise ValueError(f"Invalid plaza bet target predict_id={predict_id}, opt_idx={opt_idx}")
        payload = {
            "predict_id": int(predict_id),
            "opt_idx": int(opt_idx),
            "coins": coins,
            "platform": platform,
            "csrf": self.csrf,
        }
        res: Dict[str, Any] = {}
        for attempt in range(3):
            res = self.request_json(
                "https://api.bilibili.com/x/act-community/predict/bet",
                method="POST",
                data=payload,
                retries=1,
                timeout=12.0,
            )
            if res.get("code") == -702 and attempt < 2:
                time.sleep(3.5 * (attempt + 1))
                continue
            return res
        return res

    def get_plaza_mine_overview(self) -> Dict[str, Any]:
        return self.request_json("https://api.bilibili.com/x/act-community/predict/mine/overview")

    def get_plaza_mine_records(self, page: int = 1, page_size: int = 20) -> Dict[str, Any]:
        return self.request_json(
            "https://api.bilibili.com/x/act-community/predict/mine/records",
            params={"page": max(1, int(page)), "page_size": max(1, int(page_size))},
        )

    # =========================================================================
    # Channel 2: Esports Match Center (/x/esports/guess/*)
    # =========================================================================
    def get_esports_questions(self, pn: int = 1, ps: int = 50) -> List[Dict[str, Any]]:
        res = self.request_json(
            "https://api.bilibili.com/x/esports/guess/collection/question",
            params={"pn": max(1, int(pn)), "ps": max(1, int(ps))},
            referer=self.ESPORTS_REFERER,
        )
        if res.get("code") != 0:
            return []
        data = res.get("data")
        if not isinstance(data, dict):
            return []
        lst = data.get("list")
        return lst if isinstance(lst, list) else []

    def place_esports_bet(
        self,
        contest_id: int,
        question_id: int,
        detail_id: int,
        coins: int,
    ) -> Dict[str, Any]:
        if not self.is_logged_in:
            raise RuntimeError("Not logged in! Run `python cli.py login` first.")
        if isinstance(coins, bool) or not isinstance(coins, int) or coins <= 0:
            raise ValueError(f"coins must be a positive integer, got {coins!r}")
        if coins > ESPORTS_MAX_COINS_PER_QUESTION:
            raise ValueError(
                f"Esports Match Center caps each question at {ESPORTS_MAX_COINS_PER_QUESTION} coins; got {coins}"
            )
        if int(contest_id) <= 0 or int(question_id) <= 0 or int(detail_id) <= 0:
            raise ValueError(
                f"Invalid esports bet target contest_id={contest_id}, question_id={question_id}, detail_id={detail_id}"
            )
        payload = {
            "oid": int(contest_id),
            "main_id": int(question_id),
            "detail_id": int(detail_id),
            "count": coins,
            "is_fav": 0,
            "csrf": self.csrf,
        }
        return self.request_json(
            "https://api.bilibili.com/x/esports/guess/add",
            method="POST",
            data=payload,
            referer=self.ESPORTS_REFERER,
            retries=1,
            timeout=12.0,
        )
