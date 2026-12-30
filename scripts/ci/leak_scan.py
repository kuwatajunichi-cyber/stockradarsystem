"""追跡ファイルに秘密・個人情報・ホームパス・Drive ID が混入していないか検査する。

python scripts/ci/leak_scan.py
検出時は終了コード 1。検出した値そのものは出力しない。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
BINARY = {".xlsx", ".xls", ".png", ".jpg", ".gif", ".ico", ".woff", ".woff2", ".zip", ".gz", ".parquet", ".pdf"}
SKIP_NAMES = {"uv.lock", "package-lock.json"}

RULES: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"(?<![\w.+%-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b"),
    "home_path": re.compile(r"(?i)(?:\b[a-z]:[\\/]+users[\\/]+|(?<![\w.])/home/|(?<![\w.])/Users/)[A-Za-z0-9._-]+"),
    "drive_id": re.compile(r"(?<![\w-])(?:1[A-Za-z0-9_-]{32}|0A[A-Za-z0-9_-]{17})(?![\w-])"),
    "drive_url": re.compile(r"drive\.google\.com/(?:drive/(?:u/\d/)?folders|file/d)/[A-Za-z0-9_-]{20,}"),
    "password": re.compile(r"""(?im)^\s*#?\s*["']?[\w.-]*passw(?:or)?d["']?\s*[:=]\s*["']?(?!\$|<|\{|null|none|true|false|""|''|\s)[^\s"'#]{4,}"""),
    "private_key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----\s*[A-Za-z0-9+/]{40}"),
    "github_token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{50,})\b"),
    "supabase_secret": re.compile(r"\bsb_secret_[A-Za-z0-9_-]{20,}"),
    "jwt": re.compile(r"\beyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}"),
    "aws_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "google_oauth": re.compile(r"\b(?:GOCSPX-[A-Za-z0-9_-]{20,}|1//0[A-Za-z0-9_-]{40,})"),
    "healthchecks_ping": re.compile(r"hc-ping\.com/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"),
    "dropbox_token": re.compile(r"\bsl\.[A-Za-z0-9_-]{100,}"),
    "signed_url": re.compile(r"X-Amz-Signature=[0-9a-f]{64}"),
}
ALLOWED_EMAIL = re.compile(r"(?i)@(?:example\.(?:com|org|net|jp)|[\w.-]*\.example|[\w.-]*\.invalid|[\w.-]*\.test"
                           r"|users\.noreply\.github\.com)$|^git@github\.com$|^noreply@")
ALLOWED_HOME = re.compile(r"(?i)[\\/](?:runner|user|username|me|you|example|public|shared|ubuntu|app|node)$")


def _drive_like(v: str) -> bool:
    return any(c.isupper() for c in v) and any(c.islower() for c in v) and sum(c.isdigit() for c in v) >= 2


def scan_text(path: str, text: str, allow: list[dict] | None = None) -> list[tuple[str, int, str]]:
    hits = []
    for rule, pat in RULES.items():
        if rule == "password" and not path.endswith((".yaml", ".yml", ".json", ".toml", ".ini", ".env", ".example", ".md")):
            continue
        for m in pat.finditer(text):
            v = m.group(0)
            if rule == "email" and (ALLOWED_EMAIL.search(v) or re.search(r"\.(png|js|css|svg|py|md)$", v)):
                continue
            if rule == "home_path" and ALLOWED_HOME.search(v):
                continue
            if rule == "drive_id" and not _drive_like(v):
                continue
            if any(a["path"] == path and a["rule"] == rule for a in allow or []):
                continue
            hits.append((path, text.count("\n", 0, m.start()) + 1, rule))
    return hits


def check_evidence(path: str, text: str, schema: dict) -> list[tuple[str, int, str]]:
    """証跡 JSON の項目を許可リストで制限する。"""
    name = path.rsplit("/", 1)[-1]
    try:
        data = json.loads(text)
    except ValueError:
        return [(path, 1, "evidence_invalid_json")]
    allowed = set(schema["frozen"].get(name) or schema["allowed_keys"])
    hits = []
    if not isinstance(data, dict):
        return [(path, 1, "evidence_not_object")]
    hits += [(f"{path}:{k}", 1, "evidence_key_not_allowed") for k in data if k not in allowed]
    banned = re.compile(schema["banned_key_pattern"], re.I)

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if banned.fullmatch(k):
                    hits.append((f"{path}:{k}", 1, "evidence_banned_key"))
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    return hits


def tracked(root: Path = ROOT) -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=root,
                         check=True, capture_output=True).stdout
    return [p for p in out.decode("utf-8").split("\0") if p]


def scan_repo(root: Path = ROOT) -> list[tuple[str, int, str]]:
    policy = yaml.safe_load((root / "config" / "leak_scan.yaml").read_text(encoding="utf-8"))
    hits = []
    for rel in tracked(root):
        p = root / rel
        if p.suffix.lower() in BINARY or p.name in SKIP_NAMES or not p.is_file():
            continue
        raw = p.read_bytes()
        text = raw.decode("utf-16", "replace") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8", "replace")
        hits += scan_text(rel, text, policy.get("allow"))
        if rel.startswith("docs/operations/evidence/") and rel.endswith(".json"):
            hits += check_evidence(rel, text, policy["evidence"])
    return hits


def main() -> int:
    hits = scan_repo()
    for path, line, rule in hits:
        print(f"{path}:{line}: {rule}")
    print(f"leak scan: {len(hits)} finding(s)")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
