from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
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

    def _safe_path(self, rel_path: str) -> Path:
        cleaned = rel_path.strip()
        if cleaned.startswith("~/"):
            cleaned = cleaned[2:]
        elif cleaned == "~":
            cleaned = ""
        cleaned = cleaned.lstrip("/\\")
        for prefix in ("workspace/", "home/alex/"):
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix) :]
        target = (self.workspace_dir / cleaned).resolve()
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

    def _format_virtual_date(self) -> str:
        try:
            dt = parse_iso_utc(self.virtual_time).astimezone(UTC)
        except Exception:
            dt = datetime(2027, 7, 15, 8, 0, 0, tzinfo=UTC)
        return dt.strftime("%a %b %d %H:%M:%S UTC %Y")

    async def _emulate_single_cmd(self, raw_cmd: str) -> CommandResult | None:
        """Execute a single POSIX-like command (with optional simple pipe filter) safely in-jail."""
        cleaned = re.sub(r"\s*2>\s*/dev/null", "", raw_cmd).strip()
        cleaned = re.sub(r"\s*2>&1", "", cleaned).strip()
        if not cleaned:
            return CommandResult(0, "", "", True)

        # Handle simple trailing pipe filters outside quotes: | head ..., | tail ..., | grep ..., | wc -l
        pipe_stages = _split_outside_quotes(cleaned, "|")
        base_cmd = pipe_stages[0]
        res = await self._emulate_atomic_cmd(base_cmd)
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
                ign = any("i" in t.lower() for t in st_tokens[1:] if t.startswith("-"))
                if non_flags:
                    pat = non_flags[0].strip("'\"")
                    fl = re.IGNORECASE if ign else 0
                    try:
                        rx = re.compile(pat, fl)
                        text = "\n".join(ln for ln in text.splitlines() if rx.search(ln))
                    except re.error:
                        text = "\n".join(
                            ln for ln in text.splitlines() if (pat.lower() in ln.lower() if ign else pat in ln)
                        )
            elif sp == "wc":
                text = str(len(text.splitlines()))
        return CommandResult(res.returncode, text, res.stderr, res.success)

    async def _emulate_atomic_cmd(self, cmd: str) -> CommandResult | None:
        if cmd in ("date -Iseconds", "date -u +%Y-%m-%dT%H:%M:%SZ"):
            return CommandResult(0, self.virtual_time, "", True)
        if cmd == "date" or cmd.startswith("date "):
            return CommandResult(0, self._format_virtual_date(), "", True)
        if cmd in ("hostname", "hostname -f"):
            return CommandResult(0, self.hostname, "", True)
        if cmd == "whoami":
            return CommandResult(0, "alex", "", True)
        if cmd == "id":
            return CommandResult(0, "uid=1000(alex) gid=1000(alex) groups=1000(alex)", "", True)
        if cmd == "pwd":
            return CommandResult(0, "/home/alex", "", True)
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
                "curl": "/usr/bin/curl",
                "grep": "/bin/grep",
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
                files = await self.list_files()
                return CommandResult(0, "\n".join(files), "", True)
            out_lines: list[str] = []
            for p_arg in paths:
                try:
                    target = self._safe_path(p_arg)
                except ValueError:
                    return CommandResult(2, "", f"ls: cannot access '{p_arg}': Permission denied", False)
                if not target.exists():
                    return CommandResult(2, "", f"ls: cannot access '{p_arg}': No such file or directory", False)
                if target.is_file():
                    out_lines.append(str(target.relative_to(self.workspace_dir)).replace("\\", "/"))
                else:
                    for child in sorted(target.iterdir()):
                        rel = str(child.relative_to(self.workspace_dir)).replace("\\", "/")
                        out_lines.append(rel + ("/" if child.is_dir() else ""))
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
                        target = self._safe_path(farg)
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
            url = ""
            head_only = False
            include_headers = False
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
                    if head_only:
                        return CommandResult(0, hdr_block + "\n", "", True)
                    if out_file.startswith("/tmp/"):
                        tmp_dir = self.root_dir / "tmp"
                        tmp_dir.mkdir(parents=True, exist_ok=True)
                        (tmp_dir / Path(out_file).name).write_text(resp.text, encoding="utf-8")
                        return CommandResult(0, "", "", True)
                    if include_headers:
                        return CommandResult(0, f"{hdr_block}\n\n{resp.text}", "", True)
                    return CommandResult(0, resp.text, "", True)
                except Exception as exc:
                    return CommandResult(7, "", f"curl: (7) Failed to connect: {exc}", False)

        return None

    async def _emulate_linux_shell(self, command: str) -> CommandResult | None:
        """Handle standard & compound Linux commands strictly inside the jailed workspace."""
        cmd = command.strip()
        if not cmd:
            return CommandResult(0, "", "", True)

        # Split compound `;` or `&&` commands outside quotes
        parts = [p.strip() for p in re.split(r"\s*(?:;|&&)\s*", cmd) if p.strip()]
        if len(parts) == 1:
            res = await self._emulate_single_cmd(parts[0])
            if res is not None:
                return res
            if os.name == "nt":
                # Never leak Windows cmd.exe errors for unrecognized Linux shell commands
                first = parts[0].split()[0]
                return CommandResult(127, "", f"/bin/sh: {first}: not found", False)
            return None

        outs: list[str] = []
        errs: list[str] = []
        last_rc = 0
        for part in parts:
            res = await self._emulate_single_cmd(part)
            if res is None:
                first = part.split()[0]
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
