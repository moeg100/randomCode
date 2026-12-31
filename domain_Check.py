#!/usr/bin/env python3
"""Check whether a single domain name is available using terminal tools.

Combines authoritative registration lookups (curl/RDAP, whois), DNS queries
(dig, host, nslookup), and supplemental live-service probes (nc, openssl).

Exit codes:
    0  Available
    1  Taken
    2  Invalid domain or CLI error
    3  Unknown / inconclusive
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
import json
import re
import shutil
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlparse


LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
TLD_RE = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9]{2,59})$")
HTTP_CODE_MARKER = "__HTTP_CODE__:"

COMMON_MULTI_PART_TLDS = frozenset(
    {
        "co.uk",
        "org.uk",
        "ac.uk",
        "gov.uk",
        "me.uk",
        "net.uk",
        "com.au",
        "net.au",
        "org.au",
        "edu.au",
        "gov.au",
        "co.nz",
        "net.nz",
        "org.nz",
        "co.jp",
        "ne.jp",
        "or.jp",
        "ac.jp",
        "go.jp",
        "com.br",
        "net.br",
        "org.br",
        "co.in",
        "net.in",
        "org.in",
        "co.za",
        "com.mx",
        "com.cn",
        "net.cn",
        "org.cn",
        "com.sg",
        "com.hk",
        "co.kr",
        "com.tw",
        "com.ar",
        "com.tr",
    }
)

WHOIS_ERROR_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bno whois server\b",
        r"\bthis tld has no whois server\b",
        r"\blimit exceeded\b",
        r"\bquota exceeded\b",
        r"\btoo many requests\b",
        r"\btry again later\b",
        r"\bconnection refused\b",
        r"\bconnection reset\b",
        r"\btimed out\b",
    )
]

WHOIS_NOT_FOUND_PATTERNS = [
    re.compile(p, re.IGNORECASE | re.MULTILINE)
    for p in (
        r"\bno match for\b",
        r"\bdomain not found\b",
        r"^not found\b",
        r":\s*not found\b",
        r"\bno entries found\b",
        r"\bstatus:\s*(?:free|available)\b",
        r"\bno data found\b",
        r"\bno object found\b",
        r"\bobject does not exist\b",
        r"\bdomain is available\b",
        r"\bis free\b",
        r"\bnot registered\b",
        r"\bnothing found\b",
        r"\bno such domain\b",
        r"\bthis query returned 0 objects\b",
        r"\bthe queried object does not exist\b",
    )
]

WHOIS_REGISTERED_LINE_RE = re.compile(
    r"^\s*(?:Domain Name|Registry Domain ID|Creation Date|Created(?: On)?|"
    r"Registration Time|Registrar|Name Server|nserver|Registry Expiry Date|"
    r"Expir(?:y|ation) Date|paid-till|Registrant(?: Name| Organization)?|Holder)"
    r"\s*:\s*\S+",
    re.IGNORECASE | re.MULTILINE,
)

DIG_STATUS_RE = re.compile(r"status:\s*([A-Z]+)")
CERT_BLOCK_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.DOTALL
)

ANSI = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "cyan": "\033[36m",
}


@dataclass
class CheckResult:
    tool: str
    tier: int
    status: str
    summary: str
    details: dict[str, Any] = field(default_factory=dict)
    duration_ms: int = 0
    command: list[str] = field(default_factory=list)


def normalize_domain(raw: str) -> tuple[str, list[str]]:
    """Normalize and validate a single domain or URL string.

    Returns (normalized_ascii_domain, warnings). Raises ValueError if invalid.
    """
    text = raw.strip()
    if not text:
        raise ValueError("Domain name cannot be empty.")

    warnings: list[str] = []
    if "://" in text:
        parsed = urlparse(text)
        host = parsed.hostname or ""
    else:
        # Strip path, query, fragment, and optional port before validating.
        candidate = re.split(r"[/\?#]", text, maxsplit=1)[0]
        if any(ch.isspace() for ch in candidate):
            raise ValueError(f"Invalid domain name (contains whitespace): {raw!r}")
        if ":" in candidate:
            host_part, port_part = candidate.rsplit(":", 1)
            if not port_part.isdigit():
                raise ValueError(f"Invalid domain name (invalid port): {raw!r}")
            host = host_part
        else:
            host = candidate

    host = host.rstrip(".").lower()
    if not host:
        raise ValueError(f"Could not extract a domain name from: {raw!r}")

    try:
        ascii_domain = host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError(f"Invalid internationalized domain name {raw!r}: {exc}") from exc

    if len(ascii_domain) > 253:
        raise ValueError(f"Domain name exceeds 253 characters: {ascii_domain!r}")

    labels = ascii_domain.split(".")
    if len(labels) < 2:
        raise ValueError(
            f"Invalid domain name {raw!r}: must contain at least a name and TLD (e.g., example.com)."
        )

    for label in labels:
        if not LABEL_RE.match(label):
            raise ValueError(
                f"Invalid domain label {label!r} in {raw!r}."
            )

    if not TLD_RE.match(labels[-1]):
        raise ValueError(f"Invalid TLD {labels[-1]!r} in {raw!r}.")

    if len(labels) > 2:
        suffix = ".".join(labels[-2:])
        if suffix not in COMMON_MULTI_PART_TLDS or len(labels) > 3:
            warnings.append(
                f"'{ascii_domain}' appears to be a subdomain; WHOIS/RDAP generally apply to the registrable apex domain."
            )

    return ascii_domain, warnings


def run_cmd(
    cmd: list[str],
    timeout: float,
    *,
    input_bytes: bytes | None = None,
    stdin_devnull: bool = False,
) -> tuple[int, str, str, int]:
    """Run a command without a shell and return (rc, stdout, stderr, duration_ms)."""
    start = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            shell=False,
            input=input_bytes,
            stdin=subprocess.DEVNULL if stdin_devnull and input_bytes is None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
        duration_ms = int((time.monotonic() - start) * 1000)
        return (
            proc.returncode,
            proc.stdout.decode("utf-8", errors="replace"),
            proc.stderr.decode("utf-8", errors="replace"),
            duration_ms,
        )
    except subprocess.TimeoutExpired:
        duration_ms = int((time.monotonic() - start) * 1000)
        return -1, "", f"Timed out after {timeout:g}s", duration_ms
    except OSError as exc:
        duration_ms = int((time.monotonic() - start) * 1000)
        return -2, "", str(exc), duration_ms


def _extract_vcard_fn(vcard_array: Any) -> str | None:
    if not isinstance(vcard_array, list) or len(vcard_array) < 2:
        return None
    entries = vcard_array[1]
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if (
            isinstance(entry, list)
            and len(entry) >= 4
            and entry[0] == "fn"
            and isinstance(entry[3], str)
            and entry[3].strip()
        ):
            return entry[3].strip()
    return None


def check_rdap(domain: str, timeout: float) -> CheckResult:
    """Check authoritative registration status via RDAP using curl (IPv4)."""
    tool_name = "curl (RDAP)"
    if not shutil.which("curl"):
        return CheckResult(tool_name, 1, "skipped", "curl not installed")

    url = f"https://rdap.org/domain/{domain}"
    cmd = [
        "curl",
        "-4",
        "-sS",
        "-L",
        "--max-time",
        str(timeout),
        "-H",
        "Accept: application/rdap+json",
        "-w",
        f"\n{HTTP_CODE_MARKER}%{{http_code}}",
        url,
    ]
    rc, stdout, stderr, ms = run_cmd(cmd, timeout=timeout + 2)

    http_code = 0
    body = stdout
    if HTTP_CODE_MARKER in stdout:
        body, code_str = stdout.rsplit(HTTP_CODE_MARKER, 1)
        code_match = re.search(r"(\d{3})", code_str)
        if code_match:
            http_code = int(code_match.group(1))
        elif code_str.strip().isdigit():
            http_code = int(code_str.strip())

    # Inspect HTTP code first: Verisign closes TLS on HTTP 404 without close_notify,
    # causing curl exit code 56 even though the 404 status was received.
    if http_code == 404:
        return CheckResult(
            tool_name,
            1,
            "available",
            "HTTP 404 \u2014 Not found in RDAP registry",
            details={"http_code": 404, "curl_exit": rc},
            duration_ms=ms,
            command=cmd,
        )

    if http_code == 200:
        details: dict[str, Any] = {"http_code": 200}
        summary = "HTTP 200 \u2014 Registered"
        try:
            data = json.loads(body.strip())
            if isinstance(data, dict):
                if isinstance(data.get("ldhName"), str):
                    details["ldh_name"] = data["ldhName"]
                if isinstance(data.get("status"), list):
                    details["statuses"] = [str(s) for s in data["status"] if s]
                nameservers: list[str] = []
                for ns in data.get("nameservers") or []:
                    if isinstance(ns, dict) and isinstance(ns.get("ldhName"), str):
                        nameservers.append(ns["ldhName"].rstrip(".").lower())
                if nameservers:
                    details["nameservers"] = sorted(set(nameservers))
                for entity in data.get("entities") or []:
                    if not isinstance(entity, dict):
                        continue
                    roles = entity.get("roles") or []
                    if "registrar" in roles:
                        fn = _extract_vcard_fn(entity.get("vcardArray"))
                        if fn:
                            details["registrar"] = fn
                            break
                for event in data.get("events") or []:
                    if not isinstance(event, dict):
                        continue
                    action = str(event.get("eventAction", "")).lower()
                    date_val = event.get("eventDate")
                    if not isinstance(date_val, str) or not date_val:
                        continue
                    if action == "registration":
                        details["created"] = date_val
                    elif action == "expiration":
                        details["expires"] = date_val
                    elif action == "last changed":
                        details["updated"] = date_val
                if "registrar" in details:
                    summary = f"HTTP 200 \u2014 Registered at {details['registrar']}"
        except json.JSONDecodeError:
            details["parse_warning"] = "Invalid JSON body with HTTP 200"

        return CheckResult(
            tool_name,
            1,
            "taken",
            summary,
            details=details,
            duration_ms=ms,
            command=cmd,
        )

    if rc == -1:
        return CheckResult(
            tool_name,
            1,
            "error",
            stderr or f"Timed out after {timeout:g}s",
            details={"http_code": http_code, "curl_exit": rc},
            duration_ms=ms,
            command=cmd,
        )

    if http_code in (400, 403, 429) or http_code >= 500:
        return CheckResult(
            tool_name,
            1,
            "unknown",
            f"HTTP {http_code} from RDAP server",
            details={"http_code": http_code, "curl_exit": rc, "stderr": stderr.strip()},
            duration_ms=ms,
            command=cmd,
        )

    err_msg = stderr.strip().splitlines()[0] if stderr.strip() else f"HTTP {http_code}, curl exit {rc}"
    return CheckResult(
        tool_name,
        1,
        "error" if http_code == 0 else "unknown",
        f"RDAP query failed ({err_msg})",
        details={"http_code": http_code, "curl_exit": rc},
        duration_ms=ms,
        command=cmd,
    )


def _extract_whois_details(text: str) -> dict[str, Any]:
    details: dict[str, Any] = {}
    nameservers: list[str] = []
    statuses: list[str] = []

    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        k = key.strip().lower()
        v = value.strip()
        if not v:
            continue

        if k == "registrar" and "registrar" not in details:
            details["registrar"] = v
        elif k in ("creation date", "created", "created on", "registration time") and "created" not in details:
            details["created"] = v
        elif k in ("registry expiry date", "expiry date", "expiration date", "registrar registration expiration date", "paid-till") and "expires" not in details:
            details["expires"] = v
        elif k in ("updated date", "last updated", "last modified") and "updated" not in details:
            details["updated"] = v
        elif k in ("name server", "nserver"):
            ns_host = v.split()[0].rstrip(".").lower()
            if ns_host:
                nameservers.append(ns_host)
        elif k in ("domain status", "status"):
            status_token = v.split()[0]
            if status_token and status_token not in statuses:
                statuses.append(status_token)

    if nameservers:
        details["nameservers"] = sorted(set(nameservers))
    if statuses:
        details["statuses"] = statuses[:10]
    return details


def check_whois(domain: str, timeout: float) -> CheckResult:
    """Check authoritative registration status using whois."""
    tool_name = "whois"
    if not shutil.which("whois"):
        return CheckResult(tool_name, 1, "skipped", "whois not installed")

    cmd = ["whois", domain]
    rc, stdout, stderr, ms = run_cmd(cmd, timeout=timeout)
    combined = f"{stdout}\n{stderr}".strip()

    if rc == -1 and not stdout.strip():
        return CheckResult(
            tool_name, 1, "error", f"Timed out after {timeout:g}s", duration_ms=ms, command=cmd
        )

    if not combined:
        return CheckResult(
            tool_name, 1, "error", f"Empty response (exit {rc})", duration_ms=ms, command=cmd
        )

    # Check explicit error / rate-limit / unsupported-TLD messages first.
    for pat in WHOIS_ERROR_PATTERNS:
        m = pat.search(combined)
        if m:
            return CheckResult(
                tool_name,
                1,
                "unknown",
                f"WHOIS inconclusive ({m.group(0)})",
                details={"exit_code": rc},
                duration_ms=ms,
                command=cmd,
            )

    # Check "not found" patterns BEFORE registration field patterns because Verisign's
    # "No match for" response includes a NOTICE/TERMS footer mentioning expiration/registrar.
    for pat in WHOIS_NOT_FOUND_PATTERNS:
        m = pat.search(combined)
        if m:
            return CheckResult(
                tool_name,
                1,
                "available",
                f"Not found ({m.group(0).strip()})",
                details={"exit_code": rc, "matched_pattern": m.group(0).strip()},
                duration_ms=ms,
                command=cmd,
            )

    if WHOIS_REGISTERED_LINE_RE.search(combined):
        details = _extract_whois_details(combined)
        details["exit_code"] = rc
        parts = ["Matched registration record"]
        if details.get("nameservers"):
            parts.append(f"{len(details['nameservers'])} NS")
        if details.get("registrar"):
            parts.append(details["registrar"])
        summary = parts[0] if len(parts) == 1 else f"{parts[0]} ({', '.join(parts[1:])})"
        return CheckResult(
            tool_name,
            1,
            "taken",
            summary,
            details=details,
            duration_ms=ms,
            command=cmd,
        )

    return CheckResult(
        tool_name,
        1,
        "unknown",
        f"Unrecognized WHOIS response (exit {rc})",
        details={"exit_code": rc},
        duration_ms=ms,
        command=cmd,
    )


def check_dig(domain: str, timeout: float) -> CheckResult:
    """Query DNS records (NS, SOA, A, AAAA, MX) using dig."""
    tool_name = "dig"
    if not shutil.which("dig"):
        return CheckResult(tool_name, 2, "skipped", "dig not installed")

    dns_t = min(4, max(1, int(timeout)))
    cmd = [
        "dig",
        f"+time={dns_t}",
        "+tries=1",
        "+noall",
        "+comments",
        "+answer",
        domain,
        "NS",
        domain,
        "SOA",
        domain,
        "A",
        domain,
        "AAAA",
        domain,
        "MX",
    ]
    rc, stdout, stderr, ms = run_cmd(cmd, timeout=timeout + 2)

    if rc == -1:
        return CheckResult(tool_name, 2, "error", stderr or "Timed out", duration_ms=ms, command=cmd)

    statuses = DIG_STATUS_RE.findall(stdout)
    records_by_type: dict[str, list[str]] = {}
    counts: Counter[str] = Counter()

    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(";"):
            continue
        parts = stripped.split(None, 4)
        if len(parts) >= 5 and parts[2] == "IN":
            rtype = parts[3].upper()
            rdata = parts[4].strip()
            counts[rtype] += 1
            records_by_type.setdefault(rtype, []).append(rdata)

    details: dict[str, Any] = {
        "statuses": statuses,
        "record_counts": dict(counts),
    }
    if records_by_type:
        details["records"] = records_by_type
        if "NS" in records_by_type:
            details["nameservers"] = sorted(
                {v.rstrip(".").lower() for v in records_by_type["NS"]}
            )

    if counts:
        ordered = ", ".join(
            f"{rtype}({counts[rtype]})"
            for rtype in ("NS", "SOA", "A", "AAAA", "MX", "CNAME")
            if rtype in counts
        )
        extras = ", ".join(
            f"{rtype}({cnt})"
            for rtype, cnt in sorted(counts.items())
            if rtype not in ("NS", "SOA", "A", "AAAA", "MX", "CNAME")
        )
        summary_counts = ", ".join(p for p in (ordered, extras) if p)
        status_label = "NOERROR" if "NOERROR" in statuses else (statuses[0] if statuses else "OK")
        return CheckResult(
            tool_name,
            2,
            "taken",
            f"{status_label} \u2014 {summary_counts}",
            details=details,
            duration_ms=ms,
            command=cmd,
        )

    if statuses and all(s == "NXDOMAIN" for s in statuses):
        return CheckResult(
            tool_name,
            2,
            "not_found",
            "NXDOMAIN \u2014 No DNS records",
            details=details,
            duration_ms=ms,
            command=cmd,
        )

    if "NOERROR" in statuses:
        return CheckResult(
            tool_name,
            2,
            "unknown",
            "NOERROR (empty answer)",
            details=details,
            duration_ms=ms,
            command=cmd,
        )

    status_summary = ", ".join(sorted(set(statuses))) if statuses else (stderr.strip() or f"exit {rc}")
    return CheckResult(
        tool_name,
        2,
        "error",
        f"DNS query issue ({status_summary})",
        details=details,
        duration_ms=ms,
        command=cmd,
    )


def _parse_host_records(output: str) -> list[str]:
    found_types: list[str] = []
    checks = (
        ("has address", "A"),
        ("has IPv6 address", "AAAA"),
        ("mail is handled by", "MX"),
        ("is an alias for", "CNAME"),
        ("name server", "NS"),
    )
    for needle, label in checks:
        if needle in output and label not in found_types:
            found_types.append(label)
    return found_types


def check_host(domain: str, timeout: float) -> CheckResult:
    """Query DNS using host."""
    tool_name = "host"
    if not shutil.which("host"):
        return CheckResult(tool_name, 2, "skipped", "host not installed")

    dns_t = min(4, max(1, int(timeout)))
    cmd = ["host", "-W", str(dns_t), domain]
    rc, stdout, stderr, ms = run_cmd(cmd, timeout=timeout + 2)
    combined = f"{stdout}\n{stderr}"

    if rc == -1:
        return CheckResult(tool_name, 2, "error", stderr or "Timed out", duration_ms=ms, command=cmd)

    if "3(NXDOMAIN)" in combined:
        return CheckResult(
            tool_name,
            2,
            "not_found",
            "NXDOMAIN \u2014 Host not found",
            details={"exit_code": rc},
            duration_ms=ms,
            command=cmd,
        )

    found = _parse_host_records(stdout)
    total_ms = ms
    if not found:
        cmd_ns = ["host", "-t", "NS", "-W", str(dns_t), domain]
        rc2, stdout2, stderr2, ms2 = run_cmd(cmd_ns, timeout=timeout + 2)
        total_ms += ms2
        combined2 = f"{stdout2}\n{stderr2}"
        if "3(NXDOMAIN)" in combined2:
            return CheckResult(
                tool_name,
                2,
                "not_found",
                "NXDOMAIN \u2014 Host not found",
                details={"exit_code": rc2},
                duration_ms=total_ms,
                command=cmd_ns,
            )
        found = _parse_host_records(stdout2)
        if found:
            cmd = cmd_ns
            rc = rc2

    if found:
        return CheckResult(
            tool_name,
            2,
            "taken",
            f"{', '.join(found)} records found",
            details={"record_types": found, "exit_code": rc},
            duration_ms=total_ms,
            command=cmd,
        )

    if rc != 0:
        msg = combined.strip().splitlines()[0] if combined.strip() else f"exit {rc}"
        return CheckResult(
            tool_name, 2, "error", msg, details={"exit_code": rc}, duration_ms=total_ms, command=cmd
        )

    return CheckResult(
        tool_name,
        2,
        "unknown",
        "No records returned",
        details={"exit_code": rc},
        duration_ms=total_ms,
        command=cmd,
    )


def check_nslookup(domain: str, timeout: float) -> CheckResult:
    """Query DNS using nslookup, ignoring resolver header Address lines."""
    tool_name = "nslookup"
    if not shutil.which("nslookup"):
        return CheckResult(tool_name, 2, "skipped", "nslookup not installed")

    dns_t = min(4, max(1, int(timeout)))
    cmd = ["nslookup", f"-timeout={dns_t}", "-type=NS", domain]
    rc, stdout, stderr, ms = run_cmd(cmd, timeout=timeout + 2)
    combined = f"{stdout}\n{stderr}"

    if rc == -1:
        return CheckResult(tool_name, 2, "error", stderr or "Timed out", duration_ms=ms, command=cmd)

    nameservers = sorted(
        {
            m.group(1).rstrip(".").lower()
            for m in re.finditer(r"nameserver\s*=\s*(\S+)", stdout, re.IGNORECASE)
        }
    )
    if nameservers:
        return CheckResult(
            tool_name,
            2,
            "taken",
            f"{len(nameservers)} nameserver{'s' if len(nameservers) != 1 else ''} resolved",
            details={"nameservers": nameservers},
            duration_ms=ms,
            command=cmd,
        )

    if "NXDOMAIN" in combined or "can't find" in combined.lower():
        return CheckResult(
            tool_name,
            2,
            "not_found",
            "NXDOMAIN \u2014 Can't find domain",
            details={"exit_code": rc},
            duration_ms=ms,
            command=cmd,
        )

    # Fallback to A record query; only count Address lines AFTER a "Name:" line
    # so the resolver's own Server/Address header is never mistaken for a record.
    cmd_a = ["nslookup", f"-timeout={dns_t}", "-type=A", domain]
    rc2, stdout2, stderr2, ms2 = run_cmd(cmd_a, timeout=timeout + 2)
    total_ms = ms + ms2
    combined2 = f"{stdout2}\n{stderr2}"

    if "NXDOMAIN" in combined2 or "can't find" in combined2.lower():
        return CheckResult(
            tool_name,
            2,
            "not_found",
            "NXDOMAIN \u2014 Can't find domain",
            details={"exit_code": rc2},
            duration_ms=total_ms,
            command=cmd_a,
        )

    addresses: list[str] = []
    seen_name = False
    for line in stdout2.splitlines():
        stripped = line.strip()
        if stripped.startswith("Name:"):
            seen_name = True
        elif seen_name and stripped.startswith("Address:"):
            addr = stripped.split(":", 1)[1].strip()
            if addr:
                addresses.append(addr)

    if addresses:
        return CheckResult(
            tool_name,
            2,
            "taken",
            f"{len(addresses)} A record{'s' if len(addresses) != 1 else ''} resolved",
            details={"addresses": addresses},
            duration_ms=total_ms,
            command=cmd_a,
        )

    if rc != 0 and rc2 != 0:
        return CheckResult(
            tool_name,
            2,
            "error",
            f"nslookup failed (exit {rc})",
            details={"exit_code": rc},
            duration_ms=total_ms,
            command=cmd,
        )

    return CheckResult(
        tool_name,
        2,
        "unknown",
        "No NS or A records returned",
        details={"exit_code": rc2},
        duration_ms=total_ms,
        command=cmd_a,
    )


def check_tcp_nc(domain: str, timeout: float) -> CheckResult:
    """Supplemental TCP reachability probe on ports 443 and 80 using nc."""
    tool_name = "nc"
    if not shutil.which("nc"):
        return CheckResult(tool_name, 3, "skipped", "nc not installed")

    nc_t = str(min(3, max(1, int(timeout))))
    open_ports: list[int] = []
    total_ms = 0
    last_cmd: list[str] = []

    for port in (443, 80):
        cmd = ["nc", "-z", "-w", nc_t, domain, str(port)]
        last_cmd = cmd
        rc, _out, _err, ms = run_cmd(cmd, timeout=float(nc_t) + 2)
        total_ms += ms
        if rc == 0:
            open_ports.append(port)

    if open_ports:
        ports_str = ", ".join(str(p) for p in open_ports)
        return CheckResult(
            tool_name,
            3,
            "live",
            f"Open ports: {ports_str}",
            details={"open_ports": open_ports},
            duration_ms=total_ms,
            command=last_cmd,
        )

    return CheckResult(
        tool_name,
        3,
        "not_reachable",
        "Ports 443, 80 closed or unresolved",
        details={"open_ports": []},
        duration_ms=total_ms,
        command=last_cmd,
    )


def check_tls_openssl(domain: str, timeout: float, port_443_open: bool) -> CheckResult:
    """Supplemental TLS certificate check using openssl when port 443 is open."""
    tool_name = "openssl"
    if not shutil.which("openssl"):
        return CheckResult(tool_name, 3, "skipped", "openssl not installed")

    if not port_443_open:
        return CheckResult(
            tool_name,
            3,
            "not_reachable",
            "Skipped (port 443 not reachable)",
            details={},
            duration_ms=0,
            command=[],
        )

    tls_t = min(4.0, max(1.0, float(timeout)))
    cmd = ["openssl", "s_client", "-servername", domain, "-connect", f"{domain}:443"]
    rc, stdout, _stderr, ms = run_cmd(cmd, timeout=tls_t, stdin_devnull=True)

    cert_match = CERT_BLOCK_RE.search(stdout)
    if not cert_match:
        return CheckResult(
            tool_name,
            3,
            "not_reachable",
            "No TLS certificate presented",
            details={"exit_code": rc},
            duration_ms=ms,
            command=cmd,
        )

    cert_pem = cert_match.group(0).encode("ascii", errors="ignore")
    x509_cmd = ["openssl", "x509", "-noout", "-subject", "-issuer", "-dates"]
    rc2, x509_out, _x509_err, ms2 = run_cmd(x509_cmd, timeout=3.0, input_bytes=cert_pem)
    total_ms = ms + ms2

    if rc2 != 0 or not x509_out.strip():
        return CheckResult(
            tool_name,
            3,
            "not_reachable",
            "Could not parse TLS certificate",
            details={"exit_code": rc2},
            duration_ms=total_ms,
            command=cmd,
        )

    details: dict[str, Any] = {}
    for line in x509_out.splitlines():
        if line.startswith("subject="):
            details["tls_subject"] = line.split("=", 1)[1].strip()
        elif line.startswith("issuer="):
            details["tls_issuer"] = line.split("=", 1)[1].strip()
        elif line.startswith("notAfter="):
            details["tls_not_after"] = line.split("=", 1)[1].strip()

    subj = details.get("tls_subject", "certificate present")
    return CheckResult(
        tool_name,
        3,
        "live",
        f"TLS cert: {subj}",
        details=details,
        duration_ms=total_ms,
        command=cmd,
    )


def check_tcp_and_tls(domain: str, timeout: float) -> tuple[CheckResult, CheckResult]:
    nc_res = check_tcp_nc(domain, timeout)
    port_443_open = 443 in (nc_res.details.get("open_ports") or [])
    tls_res = check_tls_openssl(domain, timeout, port_443_open)
    return nc_res, tls_res


def collect_metadata(results: list[CheckResult]) -> dict[str, Any]:
    """Merge extracted registration, DNS, and live-probe metadata across checks."""
    metadata: dict[str, Any] = {
        "registrar": None,
        "created": None,
        "expires": None,
        "updated": None,
        "nameservers": [],
        "statuses": [],
        "dns_records": {},
        "open_ports": [],
        "tls_subject": None,
        "tls_issuer": None,
        "tls_not_after": None,
    }
    ns_set: set[str] = set()
    status_list: list[str] = []

    for res in results:
        d = res.details
        for field_name in ("registrar", "created", "expires", "updated", "tls_subject", "tls_issuer", "tls_not_after"):
            if not metadata[field_name] and d.get(field_name):
                metadata[field_name] = d[field_name]
        for ns in d.get("nameservers") or []:
            ns_set.add(ns)
        for st in d.get("statuses") or []:
            if res.tier == 1 and st not in status_list:
                status_list.append(st)
        if res.tool == "dig" and d.get("records"):
            metadata["dns_records"] = d["records"]
        if res.tool == "nc" and d.get("open_ports"):
            metadata["open_ports"] = d["open_ports"]

    metadata["nameservers"] = sorted(ns_set)
    metadata["statuses"] = status_list
    return metadata


def compute_verdict(
    results: list[CheckResult],
) -> tuple[str, bool | None, str, str, list[str]]:
    """Return (verdict, available, confidence, reason, extra_notes)."""
    tier1 = [r for r in results if r.tier == 1]
    tier2 = [r for r in results if r.tier == 2]

    t1_taken = [r.tool for r in tier1 if r.status == "taken"]
    t1_avail = [r.tool for r in tier1 if r.status == "available"]
    t2_taken = [r.tool for r in tier2 if r.status == "taken"]
    t2_not_found = [r.tool for r in tier2 if r.status == "not_found"]

    notes: list[str] = []

    if t1_taken:
        confirmers = list(t1_taken)
        if t2_taken:
            confirmers.append("active DNS records")
        return (
            "taken",
            False,
            "high",
            f"Registered according to {', '.join(confirmers)}.",
            notes,
        )

    if t1_avail:
        if t2_taken:
            return (
                "unknown",
                None,
                "low",
                f"Registry ({', '.join(t1_avail)}) reported not found, but DNS ({', '.join(t2_taken)}) returned active records.",
                ["Conflict between registry and DNS; verify directly with a registrar."],
            )
        confidence = "high" if len(t1_avail) >= 2 else "medium"
        parts = [f"Not found in {', '.join(t1_avail)}"]
        if t2_not_found:
            parts.append(f"DNS returned NXDOMAIN ({', '.join(t2_not_found)})")
        notes.append("Verify with a registrar in case the domain is reserved, restricted, or premium.")
        return (
            "available",
            True,
            confidence,
            "; ".join(parts) + ".",
            notes,
        )

    if t2_taken:
        return (
            "taken",
            False,
            "medium",
            f"Active DNS records found ({', '.join(t2_taken)}), though authoritative WHOIS/RDAP checks were unavailable.",
            notes,
        )

    return (
        "unknown",
        None,
        "low",
        "Authoritative WHOIS/RDAP checks failed; DNS alone cannot confirm availability.",
        notes,
    )


def _color(text: str, color_name: str, use_color: bool) -> str:
    if not use_color:
        return text
    return f"{ANSI[color_name]}{text}{ANSI['reset']}"


def _status_badge(status: str, use_color: bool) -> str:
    label = f"[{status.upper():<13}]"
    if status == "taken":
        return _color(label, "red", use_color)
    if status in ("available", "not_found"):
        return _color(label, "green", use_color)
    if status == "live":
        return _color(label, "cyan", use_color)
    if status in ("unknown", "error"):
        return _color(label, "yellow", use_color)
    return _color(label, "dim", use_color)


def render_terminal(payload: dict[str, Any], use_color: bool) -> str:
    lines: list[str] = []
    verdict = payload["verdict"]

    if verdict == "taken":
        avail_text = _color("NO (taken)", "red", use_color)
    elif verdict == "available":
        avail_text = _color("YES (available)", "green", use_color)
    else:
        avail_text = _color("UNKNOWN (inconclusive)", "yellow", use_color)

    lines.append(f"Domain:    {_color(payload['domain'], 'bold', use_color)}")
    lines.append(f"Available: {avail_text}")
    lines.append(f"Reason:    {payload['reason']}")
    lines.append(f"Confidence:{' '}{payload['confidence']}")

    for w in payload.get("warnings") or []:
        lines.append(f"Note:      {_color(w, 'yellow', use_color)}")

    meta = payload["metadata"]
    detail_rows: list[tuple[str, str]] = []
    if meta.get("registrar"):
        detail_rows.append(("Registrar:", meta["registrar"]))
    if meta.get("created"):
        detail_rows.append(("Created:", meta["created"]))
    if meta.get("expires"):
        detail_rows.append(("Expires:", meta["expires"]))
    if meta.get("nameservers"):
        detail_rows.append(("Name Servers:", ", ".join(meta["nameservers"])))
    if meta.get("tls_subject"):
        tls_info = meta["tls_subject"]
        if meta.get("tls_not_after"):
            tls_info = f"{tls_info} (valid until {meta['tls_not_after']})"
        detail_rows.append(("TLS Cert:", tls_info))

    if detail_rows:
        lines.append("")
        lines.append(_color("Registration & Live Details:", "bold", use_color))
        for label, val in detail_rows:
            lines.append(f"  {label:<14}{val}")

    lines.append("")
    lines.append(_color("Tool Checks:", "bold", use_color))
    for chk in payload["checks"]:
        badge = _status_badge(chk["status"], use_color)
        tool = f"{chk['tool']:<12}"
        ms = f"({chk['duration_ms']:>4}ms)"
        lines.append(f"  {badge} {tool} {ms}  {chk['summary']}")

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check if a single domain name is available using terminal tools (RDAP/curl, whois, dig, host, nslookup, nc, openssl)."
    )
    parser.add_argument("domain", help="Domain name (or URL) to check, e.g. google.com")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output structured JSON instead of the terminal summary.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=8.0,
        help="Timeout in seconds per tool (default: 8).",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI color output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.timeout <= 0:
        if args.json:
            print(json.dumps({"error": "--timeout must be greater than 0."}, indent=2))
        else:
            print("Error: --timeout must be greater than 0.", file=sys.stderr)
        return 2

    try:
        domain, warnings = normalize_domain(args.domain)
    except ValueError as exc:
        if args.json:
            print(json.dumps({"input": args.domain, "error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 2

    with ThreadPoolExecutor(max_workers=6) as executor:
        f_rdap = executor.submit(check_rdap, domain, args.timeout)
        f_whois = executor.submit(check_whois, domain, args.timeout)
        f_dig = executor.submit(check_dig, domain, args.timeout)
        f_host = executor.submit(check_host, domain, args.timeout)
        f_nslookup = executor.submit(check_nslookup, domain, args.timeout)
        f_live = executor.submit(check_tcp_and_tls, domain, args.timeout)

        nc_res, tls_res = f_live.result()
        results = [
            f_rdap.result(),
            f_whois.result(),
            f_dig.result(),
            f_host.result(),
            f_nslookup.result(),
            nc_res,
            tls_res,
        ]

    verdict, available, confidence, reason, notes = compute_verdict(results)
    all_warnings = warnings + notes
    metadata = collect_metadata(results)

    payload: dict[str, Any] = {
        "domain": domain,
        "input": args.domain,
        "available": available,
        "verdict": verdict,
        "confidence": confidence,
        "reason": reason,
        "warnings": all_warnings,
        "metadata": metadata,
        "checks": [asdict(r) for r in results],
    }

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        use_color = sys.stdout.isatty() and not args.no_color
        print(render_terminal(payload, use_color))

    if verdict == "available":
        return 0
    if verdict == "taken":
        return 1
    return 3


if __name__ == "__main__":
    raise SystemExit(main())

