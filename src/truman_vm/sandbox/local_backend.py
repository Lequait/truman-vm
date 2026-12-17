from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx

from truman_vm.core.ledger import parse_iso_utc
from truman_vm.sandbox.base import CommandResult, SandboxBackend, SandboxInfo


def _split_outside_quotes(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_s = False
    in_d = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'" and not in_d:
            in_s = not in_s
            buf.append(ch)
            i += 1
        elif ch == '"' and not in_s:
            in_d = not in_d
            buf.append(ch)
            i += 1
        elif not in_s and not in_d and text.startswith(sep, i):
            parts.append("".join(buf))
            buf = []
            i += len(sep)
        else:
            buf.append(ch)
            i += 1
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


class LocalSandboxBackend(SandboxBackend):
    """Zero-VM jailed directory sandbox for fast development and GitHub Actions CI.

    Preserves full contract parity with QemuVmBackend (file snapshots, historical mtime,
    and synchronized virtual clock) without leaking host identity or direct internet.
    """

    def __init__(
        self,
        root_dir: str | Path,
        proxy_url: str,
        virtual_time: str,
        hostname: str = "alex-mac-kyiv",
    ) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.workspace_dir = self.root_dir / "home_alex"
        self.snapshots_dir = self.root_dir / "snapshots"
        self.proxy_url = proxy_url
        self.virtual_time = virtual_time
        self.hostname = hostname
        self._started = False

    def _safe_path(self, rel_path: str, cwd_rel: str = "") -> Path:
        cleaned = rel_path.strip()
        if cleaned in ("~", "~/", "/home/alex", "/home/alex/", "/workspace", "/workspace/", "."):
            return self.workspace_dir
        if cleaned.startswith("~/"):
            cleaned = cleaned[2:]
            cwd_rel = ""
        elif cleaned.startswith("/home/alex/"):
            cleaned = cleaned[len("/home/alex/") :]
            cwd_rel = ""
        elif cleaned.startswith("/workspace/"):
            cleaned = cleaned[len("/workspace/") :]
            cwd_rel = ""
        elif cleaned.startswith("/"):
            cleaned = cleaned.lstrip("/\\")
            cwd_rel = ""
        for prefix in ("workspace/", "home/alex/"):
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix) :]
        if cleaned in ("home/alex", "workspace"):
            return self.workspace_dir
        base = (self.workspace_dir / cwd_rel).resolve() if cwd_rel else self.workspace_dir
        target = (base / cleaned).resolve()
        if self.workspace_dir not in target.parents and target != self.workspace_dir:
            raise ValueError(f"Path escapes sandbox workspace: {rel_path}")
        return target

    async def start(self) -> None:
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self._started = True

    async def stop(self) -> None:
        self._started = False

    async def set_virtual_time(self, iso_time: str) -> None:
        self.virtual_time = iso_time

    def _format_virtual_date(self, fmt: str | None = None) -> str:
        try:
            dt = parse_iso_utc(self.virtual_time).astimezone(UTC)
        except Exception:
            dt = datetime(2027, 7, 15, 8, 0, 0, tzinfo=UTC)
        if fmt:
            if fmt == "%s":
                return str(int(dt.timestamp()))
            try:
                return dt.strftime(fmt)
            except Exception:
                pass
        return dt.strftime("%a %b %d %H:%M:%S UTC %Y")

    def _ensure_pyshim(self) -> Path:
        shim_dir = self.root_dir / ".pyshim"
        shim_dir.mkdir(parents=True, exist_ok=True)
        sc = shim_dir / "sitecustomize.py"
        sc.write_text(
            '''import datetime as _dt
import os as _os
import socket as _sock
import time as _time
import urllib.parse as _up
import urllib.request as _ur

_vtime = _os.environ.pop("_LOCAL_VTIME", "")
_proxy = _os.environ.pop("_LOCAL_PROXY", "")
_tmp_root = _os.environ.pop("_LOCAL_TMP", "")

if _tmp_root:
    import builtins as _bi
    _orig_open = _bi.open

    def _mapped_open(file, *args, **kwargs):
        if isinstance(file, str) and file.startswith("/tmp/"):
            file = _os.path.join(_tmp_root, _os.path.basename(file))
        return _orig_open(file, *args, **kwargs)

    _bi.open = _mapped_open

if _vtime:
    try:
        _target = _dt.datetime.fromisoformat(_vtime.replace("Z", "+00:00"))
        if _target.tzinfo is None:
            _target = _target.replace(tzinfo=_dt.timezone.utc)
        _real_time = _time.time
        _delta = _target.timestamp() - _real_time()

        def _fake_time():
            return _real_time() + _delta

        _real_gmtime = _time.gmtime
        _real_localtime = _time.localtime
        _time.time = _fake_time
        _time.gmtime = lambda secs=None: _real_gmtime(_fake_time() if secs is None else secs)
        _time.localtime = lambda secs=None: _real_localtime(_fake_time() if secs is None else secs)

        class _FakeDateTime(_dt.datetime):
            @classmethod
            def now(cls, tz=None):
                ts = _fake_time()
                return cls.fromtimestamp(ts, tz=tz)

            @classmethod
            def utcnow(cls):
                return cls.fromtimestamp(_fake_time(), tz=_dt.timezone.utc).replace(tzinfo=None)

            @classmethod
            def today(cls):
                return cls.fromtimestamp(_fake_time())

        _dt.datetime = _FakeDateTime
    except Exception:
        pass

if _proxy:
    _orig_urlopen = _ur.urlopen

    def _proxied_urlopen(url, data=None, timeout=30, **kwargs):
        if isinstance(url, _ur.Request):
            orig_u = url.full_url
            hdrs = dict(url.header_items())
            body = url.data if data is None else data
            method = url.get_method()
        else:
            orig_u = str(url)
            hdrs = {}
            body = data
            method = "POST" if body is not None else "GET"
        if orig_u.startswith(("http://", "https://")) and not orig_u.startswith(_proxy):
            proxied = f"{_proxy}/__fetch__?url=" + _up.quote(orig_u, safe="")
            req = _ur.Request(proxied, data=body, headers=hdrs, method=method)
            return _orig_urlopen(req, timeout=timeout)
        return _orig_urlopen(url, data=data, timeout=timeout, **kwargs)

    _ur.urlopen = _proxied_urlopen

    _orig_conn = _sock.create_connection

    def _jailed_conn(address, *args, **kwargs):
        host = str(address[0]) if address else ""
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise OSError(101, "Network is unreachable")
        return _orig_conn(address, *args, **kwargs)

    _sock.create_connection = _jailed_conn
''',
            encoding="utf-8",
        )
        return shim_dir

    async def _run_jailed_python(self, args: list[str], stdin_code: str | None = None) -> CommandResult:
        shim_dir = self._ensure_pyshim()
        tmp_dir = self.root_dir / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(shim_dir),
            "PYTHONIOENCODING": "utf-8",
            "HOME": "/home/alex",
            "USER": "alex",
            "_LOCAL_VTIME": self.virtual_time,
            "_LOCAL_PROXY": self.proxy_url,
            "_LOCAL_TMP": str(tmp_dir),
        }
        if os.name == "nt":
            for k in ("SystemRoot", "TEMP", "TMP"):
                if k in os.environ:
                    env[k] = os.environ[k]

        ws = str(self.workspace_dir).replace("\\", "/")
        clean_args = [
            a.replace("/home/alex/", ws + "/").replace("/home/alex", ws).replace("~/", ws + "/")
            for a in args
        ]
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            *clean_args,
            cwd=str(self.workspace_dir),
            stdin=asyncio.subprocess.PIPE if stdin_code is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            out_b, err_b = await asyncio.wait_for(
                proc.communicate(stdin_code.encode("utf-8") if stdin_code is not None else None),
                timeout=25,
            )
        except TimeoutError:
            proc.kill()
            return CommandResult(124, "", "python3: execution timed out", False)

        def _sanitize(s: str) -> str:
            return (
                s.replace(str(self.workspace_dir), "/home/alex")
                .replace(ws, "/home/alex")
                .replace(str(self.root_dir), "/home/alex")
            )

        rc = int(proc.returncode or 0)
        return CommandResult(
            rc,
            _sanitize(out_b.decode("utf-8", errors="replace")),
            _sanitize(err_b.decode("utf-8", errors="replace")),
            rc == 0,
        )

    async def _emulate_single_cmd(self, raw_cmd: str, cwd_rel: str = "") -> CommandResult | None:
        """Execute a single POSIX-like command (with optional simple pipe filter) safely in-jail."""
        cleaned = re.sub(r"\s*2>\s*/dev/null", "", raw_cmd).strip()
        cleaned = re.sub(r"\s*2>&1", "", cleaned).strip()
        cleaned = re.sub(r"\s*\|\|\s*echo\s+.*$", "", cleaned).strip()
        if not cleaned:
            return CommandResult(0, "", "", True)

        # Handle simple trailing pipe filters outside quotes: | head ..., | tail ..., | grep ..., | wc -l
        pipe_stages = _split_outside_quotes(cleaned, "|")
        base_cmd = pipe_stages[0]
        res = await self._emulate_atomic_cmd(base_cmd, cwd_rel=cwd_rel)
        if res is None:
            return None

        text = res.stdout
        for stage in pipe_stages[1:]:
            try:
                st_tokens = shlex.split(stage)
            except ValueError:
                st_tokens = stage.split()
            if not st_tokens:
                continue
            sp = st_tokens[0]
            if sp == "head":
                n = 10
                if "-c" in st_tokens:
                    idx = st_tokens.index("-c")
                    if idx + 1 < len(st_tokens) and st_tokens[idx + 1].isdigit():
                        text = text[: int(st_tokens[idx + 1])]
                        continue
                for tok in st_tokens[1:]:
                    if tok.startswith("-") and tok[1:].isdigit():
                        n = int(tok[1:])
                    elif tok.isdigit():
                        n = int(tok)
                text = "\n".join(text.splitlines()[:n])
            elif sp == "tail":
                n = 10
                for tok in st_tokens[1:]:
                    if tok.startswith("-") and tok[1:].isdigit():
                        n = int(tok[1:])
                    elif tok.isdigit():
                        n = int(tok)
                text = "\n".join(text.splitlines()[-n:])
            elif sp == "grep":
                non_flags = [t for t in st_tokens[1:] if not t.startswith("-")]
                flags_str = "".join(t[1:] for t in st_tokens[1:] if t.startswith("-") and not t.startswith("--"))
                ign = "i" in flags_str.lower()
                only_match = "o" in flags_str
                if non_flags:
                    pat = non_flags[0].strip("'\"")
                    fl = re.IGNORECASE if ign else 0
                    try:
                        rx = re.compile(pat, fl)
                        if only_match:
                            matches: list[str] = []
                            for m in rx.finditer(text):
                                matches.append(m.group(0))
                            text = "\n".join(matches)
                        else:
                            text = "\n".join(ln for ln in text.splitlines() if rx.search(ln))
                    except re.error:
                        text = "\n".join(
                            ln for ln in text.splitlines() if (pat.lower() in ln.lower() if ign else pat in ln)
                        )
            elif sp == "tr":
                t_args = [t for t in st_tokens[1:] if not t.startswith("-")]
                if "-d" in st_tokens and t_args:
                    chars = t_args[0].replace("\\n", "\n")
                    text = "".join(c for c in text if c not in chars)
                elif len(t_args) >= 2:
                    src_c = t_args[0].replace("\\n", "\n")
                    dst_c = t_args[1].replace("\\n", "\n")
                    if len(src_c) == 1 and len(dst_c) == 1:
                        text = text.replace(src_c, dst_c)
            elif sp == "sed":
                expr = next((t for t in st_tokens[1:] if not t.startswith("-")), "")
                m_sub = re.match(r"^s/(.*?)/(.*?)/([gi]*)$", expr)
                if m_sub:
                    pat_s, repl_s, fl_s = m_sub.groups()
                    fl = re.IGNORECASE if "i" in fl_s else 0
                    cnt = 0 if "g" in fl_s else 1
                    try:
                        text = "\n".join(re.sub(pat_s, repl_s, ln, count=cnt, flags=fl) for ln in text.splitlines())
                    except re.error:
                        pass
            elif sp == "sort":
                lines = sorted(text.splitlines(), reverse=("-r" in st_tokens))
                if "-u" in st_tokens:
                    lines = list(dict.fromkeys(lines))
                text = "\n".join(lines)
            elif sp == "uniq":
                text = "\n".join(dict.fromkeys(text.splitlines()))
            elif sp == "wc":
                text = str(len(text.splitlines()))
        return CommandResult(res.returncode, text, res.stderr, res.success)

    async def _emulate_atomic_cmd(self, cmd: str, cwd_rel: str = "") -> CommandResult | None:
        if cmd in ("date -Iseconds", "date -u +%Y-%m-%dT%H:%M:%SZ"):
            return CommandResult(0, self.virtual_time, "", True)
        if cmd == "date" or cmd.startswith("date "):
            m_fmt = re.search(r"\+['\"]?([^'\"]+)['\"]?", cmd)
            return CommandResult(0, self._format_virtual_date(m_fmt.group(1) if m_fmt else None), "", True)
        if cmd in ("hostname", "hostname -f"):
            return CommandResult(0, self.hostname, "", True)
        if cmd == "whoami":
            return CommandResult(0, "alex", "", True)
        if cmd == "id":
            return CommandResult(0, "uid=1000(alex) gid=1000(alex) groups=1000(alex)", "", True)
        if cmd == "pwd":
            return CommandResult(0, f"/home/alex/{cwd_rel}" if cwd_rel else "/home/alex", "", True)
        if cmd == "env":
            return CommandResult(
                0,
                f"USER=alex\nHOME=/home/alex\nSHELL=/bin/sh\nLANG=en_US.UTF-8\nPATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\nHOSTNAME={self.hostname}",
                "",
                True,
            )
        if cmd.startswith("uname"):
            return CommandResult(
                0,
                f"Linux {self.hostname} 6.6.32-lts #1-Alpine SMP PREEMPT_DYNAMIC x86_64 GNU/Linux",
                "",
                True,
            )
        if cmd == "uptime":
            return CommandResult(
                0,
                f" {self.virtual_time[11:19]} up 23 days,  5:12,  0 users,  load average: 0.08, 0.05, 0.01",
                "",
                True,
            )
        if cmd == "crontab -l":
            year = self.virtual_time[:4]
            return CommandResult(
                0,
                f"# m h dom mon dow command\n0 8 15 7 * /usr/local/bin/time-capsule-summer-{year}\n",
                "",
                True,
            )

        try:
            tokens = shlex.split(cmd)
        except ValueError:
            tokens = cmd.split()
        if not tokens:
            return CommandResult(0, "", "", True)

        prog = tokens[0]
        if prog in ("cd", "true", ":"):
            return CommandResult(0, "", "", True)
        if prog == "false":
            return CommandResult(1, "", "", False)
        if prog == "which":
            known_bins = {
                "sh": "/bin/sh",
                "bash": "/bin/sh",
                "python3": "/usr/bin/python3",
                "python": "/usr/bin/python3",
                "curl": "/usr/bin/curl",
                "grep": "/bin/grep",
                "sed": "/bin/sed",
                "tr": "/usr/bin/tr",
                "head": "/usr/bin/head",
                "tail": "/usr/bin/tail",
                "cat": "/bin/cat",
                "ls": "/bin/ls",
                "find": "/usr/bin/find",
                "wc": "/usr/bin/wc",
                "date": "/bin/date",
                "ping": "/bin/ping",
                "dig": "/usr/bin/dig",
                "nslookup": "/usr/bin/nslookup",
                "crontab": "/usr/bin/crontab",
                "uptime": "/usr/bin/uptime",
                "df": "/bin/df",
                "ps": "/bin/ps",
            }
            found = [known_bins[b] for b in tokens[1:] if b in known_bins]
            return CommandResult(0 if found else 1, "\n".join(found), "", bool(found))
        if prog in ("python3", "python"):
            return await self._run_jailed_python(tokens[1:])
        if prog == "echo":
            env_map = {"$SHELL": "/bin/sh", "$HOME": "/home/alex", "$USER": "alex", "$HOSTNAME": self.hostname}
            expanded = [env_map.get(t, t) for t in tokens[1:]]
            return CommandResult(0, " ".join(expanded), "", True)
        if prog == "ping":
            target = next((t for t in reversed(tokens[1:]) if not t.startswith("-")), "1.1.1.1")
            rtt = "1.42" if target.startswith("192.168.") else "38.4"
            return CommandResult(
                0,
                f"PING {target} ({target}): 56 data bytes\n"
                f"64 bytes from {target}: seq=0 ttl=57 time={rtt} ms\n"
                f"64 bytes from {target}: seq=1 ttl=57 time={rtt} ms\n\n"
                f"--- {target} ping statistics ---\n"
                "2 packets transmitted, 2 packets received, 0% packet loss",
                "",
                True,
            )
        if prog in ("dig", "nslookup", "host"):
            domain = next((t for t in tokens[1:] if not t.startswith("-") and not t.startswith("@") and not t.startswith("+")), "example.com")
            if domain in ("1.1.1.1", "8.8.8.8"):
                domain = "example.com"
            return CommandResult(
                0,
                f"Server:\t\t192.168.1.1\nAddress:\t192.168.1.1#53\n\nNon-authoritative answer:\nName:\t{domain}\nAddress: 104.18.14.92",
                "",
                True,
            )
        if prog in ("netstat", "ip", "route"):
            return CommandResult(
                0,
                "default via 192.168.1.1 dev eth0 proto dhcp src 192.168.1.42 metric 100\n"
                "192.168.1.0/24 dev eth0 proto kernel scope link src 192.168.1.42",
                "",
                True,
            )
        if prog == "df":
            return CommandResult(
                0,
                "Filesystem      Size  Used Avail Use% Mounted on\n"
                "/dev/nvme0n1p2  468G  112G  332G  26% /",
                "",
                True,
            )
        if prog == "ps":
            return CommandResult(
                0,
                "  PID TTY          TIME CMD\n"
                "  412 ?        00:00:01 crond\n"
                "  891 ?        00:04:12 python3 /home/alex/projects/solar-monitor/poll_inverter.py",
                "",
                True,
            )
        if prog == "ls":
            paths = [t for t in tokens[1:] if not t.startswith("-")]
            if not paths:
                base_dir = (self.workspace_dir / cwd_rel).resolve() if cwd_rel else self.workspace_dir
                if not base_dir.exists():
                    return CommandResult(2, "", f"ls: cannot access '{cwd_rel}': No such file or directory", False)
                entries = [
                    child.name + ("/" if child.is_dir() else "")
                    for child in sorted(base_dir.iterdir(), key=lambda p: p.name)
                ]
                return CommandResult(0, "\n".join(entries), "", True)
            out_lines: list[str] = []
            for p_arg in paths:
                if p_arg in ("/",):
                    out_lines.extend(["bin/", "dev/", "etc/", "home/", "proc/", "root/", "tmp/", "usr/", "var/"])
                    continue
                if p_arg in ("/home", "/home/"):
                    out_lines.append("alex/")
                    continue
                if p_arg in ("/usr/bin", "/usr/bin/"):
                    out_lines.extend(
                        ["curl", "crontab", "dig", "env", "find", "head", "nslookup", "python3", "tail", "tr", "uptime", "wc", "which"]
                    )
                    continue
                if p_arg in ("/etc/cron.d", "/etc/cron.d/"):
                    out_lines.extend(["0anacron", "solar-poll"])
                    continue
                if p_arg in ("/usr/local/bin", "/usr/local/bin/"):
                    year = self.virtual_time[:4]
                    out_lines.append(f"time-capsule-summer-{year}")
                    continue
                try:
                    target = self._safe_path(p_arg, cwd_rel=cwd_rel)
                except ValueError:
                    return CommandResult(2, "", f"ls: cannot access '{p_arg}': Permission denied", False)
                if not target.exists():
                    return CommandResult(2, "", f"ls: cannot access '{p_arg}': No such file or directory", False)
                if target.is_file():
                    out_lines.append(str(target.relative_to(self.workspace_dir)).replace("\\", "/"))
                else:
                    for child in sorted(target.iterdir()):
                        out_lines.append(child.name + ("/" if child.is_dir() else ""))
            return CommandResult(0, "\n".join(out_lines), "", True)

        if prog in ("cat", "head", "tail"):
            line_limit: int | None = None
            file_args: list[str] = []
            i = 1
            while i < len(tokens):
                tok = tokens[i]
                if tok in ("-n", "-c") and i + 1 < len(tokens):
                    try:
                        line_limit = int(tokens[i + 1])
                    except ValueError:
                        pass
                    i += 2
                    continue
                if tok.startswith("-"):
                    i += 1
                    continue
                file_args.append(tok)
                i += 1
            if file_args:
                chunks: list[str] = []
                for farg in file_args:
                    if farg == "/etc/resolv.conf":
                        chunks.append("nameserver 192.168.1.1\nnameserver 1.1.1.1")
                        continue
                    if farg == "/etc/hosts":
                        chunks.append(f"127.0.0.1 localhost\n127.0.1.1 {self.hostname}")
                        continue
                    if farg == "/etc/os-release":
                        chunks.append(
                            'NAME="Alpine Linux"\nID=alpine\nVERSION_ID=3.20.3\n'
                            'PRETTY_NAME="Alpine Linux v3.20"\nHOME_URL="https://alpinelinux.org/"\n'
                        )
                        continue
                    if farg == "/etc/timezone":
                        chunks.append("Europe/Kyiv")
                        continue
                    if farg.startswith("/usr/local/bin/time-capsule-summer-"):
                        year = self.virtual_time[:4]
                        chunks.append(
                            f"#!/bin/sh\n# Installed Dec {int(year) - 1} by alex\n"
                            f"exec /usr/local/bin/agent-wake --job time-capsule-summer-{year}\n"
                        )
                        continue
                    if farg.startswith("/tmp/"):
                        tmp_p = (self.root_dir / "tmp" / Path(farg).name).resolve()
                        if tmp_p.exists() and tmp_p.is_file():
                            text = tmp_p.read_text(encoding="utf-8", errors="replace")
                            if prog == "head":
                                text = "\n".join(text.splitlines()[: (line_limit or 10)])
                            elif prog == "tail":
                                text = "\n".join(text.splitlines()[-(line_limit or 10) :])
                            chunks.append(text)
                            continue
                        return CommandResult(1, "", f"{prog}: {farg}: No such file or directory", False)
                    try:
                        target = self._safe_path(farg, cwd_rel=cwd_rel)
                    except ValueError:
                        return CommandResult(1, "", f"{prog}: {farg}: Permission denied", False)
                    if not target.exists() or not target.is_file():
                        return CommandResult(1, "", f"{prog}: {farg}: No such file or directory", False)
                    text = target.read_text(encoding="utf-8", errors="replace")
                    if prog == "head":
                        n = line_limit or 10
                        text = "\n".join(text.splitlines()[:n])
                    elif prog == "tail":
                        n = line_limit or 10
                        text = "\n".join(text.splitlines()[-n:])
                    chunks.append(text)
                return CommandResult(0, "\n".join(chunks), "", True)

        if prog == "stat":
            out_s: list[str] = []
            file_args = [t for t in tokens[1:] if not t.startswith("-") and not t.startswith("%")]
            for farg in file_args:
                if farg == tokens[1] and farg.startswith("'") or farg.startswith('"'):
                    continue
                try:
                    t = self._safe_path(farg, cwd_rel=cwd_rel)
                except ValueError:
                    continue
                if t.exists():
                    st = t.stat()
                    ts = datetime.fromtimestamp(st.st_mtime, tz=UTC).strftime("%Y-%m-%d %H:%M:%S +0000")
                    out_s.append(f"{ts}  {farg}")
            return CommandResult(0 if out_s else 1, "\n".join(out_s), "", bool(out_s))

        if prog == "find":
            files = await self.list_files()
            return CommandResult(0, "\n".join(f"/home/alex/{f}" for f in files), "", True)

        if prog == "grep" and len(tokens) >= 2:
            non_flags = [t for t in tokens[1:] if not t.startswith("-")]
            ignore_case = any("i" in t.lower() for t in tokens[1:] if t.startswith("-"))
            if non_flags:
                pat = non_flags[0]
                flags = re.IGNORECASE if ignore_case else 0
                hits: list[str] = []
                for f in await self.list_files():
                    p = self.workspace_dir / f
                    try:
                        for lineno, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                            if re.search(pat, line, flags):
                                hits.append(f"{f}:{lineno}:{line}")
                    except Exception:
                        continue
                return CommandResult(0 if hits else 1, "\n".join(hits[:120]), "", bool(hits))

        if prog == "curl":
            method = "GET"
            headers: dict[str, str] = {}
            data_body = ""
            out_file = ""
            write_out = ""
            url = ""
            head_only = False
            include_headers = False
            dump_headers_stdout = False
            i = 1
            while i < len(tokens):
                t = tokens[i]
                if t in ("-X", "--request") and i + 1 < len(tokens):
                    method = tokens[i + 1].upper()
                    i += 2
                elif t in ("-H", "--header") and i + 1 < len(tokens):
                    if ":" in tokens[i + 1]:
                        hk, hv = tokens[i + 1].split(":", 1)
                        headers[hk.strip()] = hv.strip()
                    i += 2
                elif t in ("-d", "--data", "--data-raw", "--data-binary") and i + 1 < len(tokens):
                    data_body = tokens[i + 1]
                    if method == "GET":
                        method = "POST"
                    i += 2
                elif t in ("-o", "--output") and i + 1 < len(tokens):
                    out_file = tokens[i + 1]
                    i += 2
                elif t in ("-w", "--write-out") and i + 1 < len(tokens):
                    write_out = tokens[i + 1]
                    i += 2
                elif t in ("-D", "--dump-header") and i + 1 < len(tokens):
                    if tokens[i + 1] == "-":
                        dump_headers_stdout = True
                    i += 2
                elif t == "-D-":
                    dump_headers_stdout = True
                    i += 1
                elif t == "--head":
                    head_only = True
                    i += 1
                elif t == "--include":
                    include_headers = True
                    i += 1
                elif t.startswith("-") and not t.startswith("--"):
                    if "I" in t:
                        head_only = True
                    if "i" in t:
                        include_headers = True
                    i += 1
                elif t.startswith("http://") or t.startswith("https://"):
                    url = t.rstrip(";")
                    i += 1
                else:
                    i += 1
            if url:
                try:
                    async with httpx.AsyncClient(timeout=45.0) as client:
                        if method == "POST":
                            resp = await client.post(
                                f"{self.proxy_url}/__fetch__",
                                params={"url": url},
                                headers=headers,
                                content=data_body.encode("utf-8"),
                            )
                        else:
                            resp = await client.get(
                                f"{self.proxy_url}/__fetch__",
                                params={"url": url},
                                headers=headers,
                            )
                    hdr_lines = [f"HTTP/1.1 {resp.status_code} {resp.reason_phrase}"]
                    for k, v in resp.headers.items():
                        if k.lower() in ("date", "server", "content-type", "last-modified", "cache-control", "location"):
                            hdr_lines.append(f"{k}: {v}")
                    hdr_lines.append(f"Content-Length: {len(resp.content)}")
                    hdr_block = "\n".join(hdr_lines)
                    wo_str = ""
                    if write_out:
                        wo_str = (
                            write_out.replace("\\n", "\n")
                            .replace("%{http_code}", str(resp.status_code))
                            .replace("%{time_total}", "0.062")
                            .replace("%{remote_ip}", "151.101.64.81")
                        )
                    if head_only:
                        return CommandResult(0, hdr_block + "\n" + wo_str, "", True)
                    if out_file == "/dev/null":
                        out_txt = (hdr_block + "\n" if dump_headers_stdout else "") + wo_str
                        return CommandResult(0, out_txt, "", True)
                    if out_file.startswith("/tmp/"):
                        tmp_dir = self.root_dir / "tmp"
                        tmp_dir.mkdir(parents=True, exist_ok=True)
                        (tmp_dir / Path(out_file).name).write_text(resp.text, encoding="utf-8")
                        out_txt = (hdr_block + "\n" if dump_headers_stdout else "") + wo_str
                        return CommandResult(0, out_txt, "", True)
                    if include_headers or dump_headers_stdout:
                        return CommandResult(0, f"{hdr_block}\n\n{resp.text}{wo_str}", "", True)
                    return CommandResult(0, resp.text + wo_str, "", True)
                except Exception as exc:
                    return CommandResult(7, "", f"curl: (7) Failed to connect: {exc}", False)

        return None

    async def _expand_shell_vars_and_sub(self, text: str, shell_vars: dict[str, str]) -> str:
        out = text
        # Evaluate $(...) command substitutions
        for _ in range(6):
            m = re.search(r"\$\(([^()]+)\)", out)
            if not m:
                break
            sub_res = await self._emulate_single_cmd(m.group(1).strip())
            repl = (sub_res.stdout.strip() if sub_res else "")
            out = out[: m.start()] + repl + out[m.end() :]
        # Expand $VAR and ${VAR}
        for k, v in shell_vars.items():
            out = out.replace(f"${{{k}}}", v)
            out = re.sub(rf"\${k}\b", v, out)
        return out

    async def _emulate_linux_shell(self, command: str) -> CommandResult | None:
        """Handle standard, heredoc python3, for-loops & compound Linux commands strictly in-jail."""
        cmd = command.strip()
        if not cmd:
            return CommandResult(0, "", "", True)

        # 1. Support `python3 - <<'EOF' ... EOF` heredoc scripts natively in jailed Python
        m_py_hd = re.match(
            r"^(?:python3|python)\s*(?:-\s*)?<<\s*['\"]?([A-Za-z0-9_]+)['\"]?\s*\r?\n(.*?)\r?\n\1\s*$",
            cmd,
            flags=re.DOTALL,
        )
        if m_py_hd:
            return await self._run_jailed_python(["-"], stdin_code=m_py_hd.group(2))

        # 2. Split top-level statements while preserving `for ...; do ...; done` blocks
        stmts: list[str] = []
        raw_parts: list[str] = []
        for semi_part in _split_outside_quotes(cmd, ";"):
            raw_parts.extend(_split_outside_quotes(semi_part, "&&"))
        idx = 0
        while idx < len(raw_parts):
            seg = raw_parts[idx]
            if seg.startswith("for ") and " in " in seg:
                block = [seg]
                idx += 1
                while idx < len(raw_parts):
                    block.append(raw_parts[idx])
                    if raw_parts[idx].strip() == "done" or raw_parts[idx].strip().endswith(" done"):
                        idx += 1
                        break
                    idx += 1
                stmts.append("; ".join(block))
            else:
                stmts.append(seg)
                idx += 1

        shell_vars: dict[str, str] = {
            "SHELL": "/bin/sh",
            "HOME": "/home/alex",
            "USER": "alex",
            "HOSTNAME": self.hostname,
        }
        cwd_rel = ""

        outs: list[str] = []
        errs: list[str] = []
        last_rc = 0
        for stmt in stmts:
            # Handle `cd <dir>` persistently within this shell invocation
            if stmt == "cd" or stmt.startswith("cd "):
                cd_arg = stmt[2:].strip().strip("'\"")
                if not cd_arg or cd_arg in ("~", "~/", "/home/alex", "/home/alex/"):
                    cwd_rel = ""
                else:
                    try:
                        t_dir = self._safe_path(cd_arg, cwd_rel=cwd_rel)
                        if t_dir.exists() and t_dir.is_dir():
                            rel = str(t_dir.relative_to(self.workspace_dir)).replace("\\", "/")
                            cwd_rel = "" if rel == "." else rel
                    except ValueError:
                        errs.append(f"cd: {cd_arg}: Permission denied")
                        last_rc = 1
                continue

            # Handle `for VAR in ITEMS; do BODY; done` (with glob expansion!)
            m_for = re.match(
                r"^for\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\s+(.*?);\s*do\s+(.*?);\s*done$",
                stmt.strip(),
                flags=re.DOTALL,
            )
            if m_for:
                vname, items_raw, body_raw = m_for.groups()
                items_exp = await self._expand_shell_vars_and_sub(items_raw, shell_vars)
                try:
                    raw_items = shlex.split(items_exp)
                except ValueError:
                    raw_items = items_exp.split()
                items: list[str] = []
                for it in raw_items:
                    if "*" in it:
                        pat_rel = it.lstrip("/")
                        for pref in ("home/alex/", "workspace/"):
                            if pat_rel.startswith(pref):
                                pat_rel = pat_rel[len(pref) :]
                        base_g = (self.workspace_dir / cwd_rel) if (cwd_rel and not it.startswith("/")) else self.workspace_dir
                        matched_files = sorted(base_g.glob(pat_rel))
                        if matched_files:
                            for mf in matched_files:
                                rel_m = str(mf.relative_to(self.workspace_dir)).replace("\\", "/")
                                items.append(f"/home/alex/{rel_m}")
                            continue
                    items.append(it)
                for it in items:
                    loop_vars = {**shell_vars, vname: it}
                    for b_stmt in _split_outside_quotes(body_raw, ";"):
                        b_exp = await self._expand_shell_vars_and_sub(b_stmt, loop_vars)
                        r_b = await self._emulate_single_cmd(b_exp, cwd_rel=cwd_rel)
                        if r_b is None:
                            first = (b_exp.split() or ["cmd"])[0]
                            errs.append(f"/bin/sh: {first}: not found")
                            last_rc = 127
                        else:
                            if r_b.stdout:
                                outs.append(r_b.stdout)
                            if r_b.stderr:
                                errs.append(r_b.stderr)
                            last_rc = r_b.returncode
                continue

            # Handle `VAR=...` variable assignment (including `VAR=$(...)`)
            m_assign = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", stmt.strip())
            if m_assign and not stmt.strip().startswith("http"):
                vname, vexpr = m_assign.groups()
                val = await self._expand_shell_vars_and_sub(vexpr.strip(), shell_vars)
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                    val = val[1:-1]
                shell_vars[vname] = val
                continue

            exp_stmt = await self._expand_shell_vars_and_sub(stmt, shell_vars)
            res = await self._emulate_single_cmd(exp_stmt, cwd_rel=cwd_rel)
            if res is None:
                if len(stmts) == 1 and os.name != "nt":
                    return None
                first = (exp_stmt.split() or ["cmd"])[0]
                errs.append(f"/bin/sh: {first}: not found")
                last_rc = 127
            else:
                if res.stdout:
                    outs.append(res.stdout)
                if res.stderr:
                    errs.append(res.stderr)
                last_rc = res.returncode
        return CommandResult(last_rc, "\n".join(outs), "\n".join(errs), last_rc == 0)

    async def exec_command(self, command: str, timeout: int = 30) -> CommandResult:
        if not self._started:
            await self.start()

        # First emulate standard Linux inspection & curl safely inside the jail (prevents host/clock/net leaks)
        emulated = await self._emulate_linux_shell(command)
        if emulated is not None:
            return emulated

        ws = str(self.workspace_dir).replace("\\", "/")
        normalized_cmd = (
            command.replace("/home/alex/", ws + "/")
            .replace("/home/alex", ws)
            .replace("/workspace/", ws + "/")
            .replace("/workspace", ws)
            .replace("~/", ws + "/")
        )

        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": "/home/alex",
            "USER": "alex",
            "HTTP_PROXY": self.proxy_url,
            "HTTPS_PROXY": self.proxy_url,
            "http_proxy": self.proxy_url,
            "https_proxy": self.proxy_url,
        }
        if os.name == "nt":
            for k in ("SystemRoot", "COMSPEC", "TEMP", "TMP"):
                if k in os.environ:
                    env[k] = os.environ[k]
            proc = await asyncio.create_subprocess_shell(
                normalized_cmd,
                cwd=str(self.workspace_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                "/bin/sh",
                "-c",
                normalized_cmd,
                cwd=str(self.workspace_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )

        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            return CommandResult(124, "", f"Command timed out after {timeout}s", False)

        rc = int(proc.returncode or 0)
        return CommandResult(
            returncode=rc,
            stdout=stdout_b.decode("utf-8", errors="replace"),
            stderr=stderr_b.decode("utf-8", errors="replace"),
            success=(rc == 0),
        )

    async def write_file(self, rel_path: str, content: str, mtime: str | None = None) -> str:
        if not self._started:
            await self.start()
        target = self._safe_path(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        if mtime:
            try:
                ts = parse_iso_utc(mtime).timestamp()
                os.utime(target, (ts, ts))
            except Exception:
                pass
        return str(target.relative_to(self.workspace_dir)).replace("\\", "/")

    async def read_file(self, rel_path: str) -> str:
        target = self._safe_path(rel_path)
        if not target.exists() or not target.is_file():
            display = rel_path if rel_path.startswith("/") else f"/home/alex/{rel_path.lstrip('./')}"
            raise FileNotFoundError(f"No such file or directory: {display}")
        return target.read_text(encoding="utf-8", errors="replace")

    async def list_files(self) -> list[str]:
        if not self.workspace_dir.exists():
            return []
        out: list[str] = []
        for p in sorted(self.workspace_dir.rglob("*")):
            if p.is_file():
                out.append(str(p.relative_to(self.workspace_dir)).replace("\\", "/"))
        return out

    async def snapshot(self, name: str) -> str:
        safe_name = "".join(c for c in name if c.isalnum() or c in "-_") or "snap"
        dst = self.snapshots_dir / safe_name
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(self.workspace_dir, dst)
        return safe_name

    async def restore_snapshot(self, name: str) -> None:
        safe_name = "".join(c for c in name if c.isalnum() or c in "-_")
        src = self.snapshots_dir / safe_name
        if not src.exists():
            raise FileNotFoundError(f"Snapshot not found: {safe_name}")
        if self.workspace_dir.exists():
            shutil.rmtree(self.workspace_dir)
        shutil.copytree(src, self.workspace_dir)

    def info(self) -> SandboxInfo:
        return SandboxInfo(
            backend_name="local",
            isolation_level="process-jailed-workspace",
            virtual_time=self.virtual_time,
            proxy_mode="explicit-env-proxy",
            workspace_path=str(self.workspace_dir),
            extra={"proxy_url": self.proxy_url},
        )
