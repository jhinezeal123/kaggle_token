"""Build a private, immutable Kaggle deployment copy from a verified local bundle."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from agent_platform.execution.bundle import load_verified

_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,49}\Z")
_MAX_ARCHIVE = 22_000_000
_MAX_NOTEBOOK_TEXT = 31_000_000
_INCLUDED_TOP = {"manifest.json", "manifest.sha256", "workload.py", "workload.sha256",
                 "config.json", "dependencies.lock.json", "run_bundle.py", "notebook.ipynb",
                 "source", "harness", "input", "wheelhouse"}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_files(bundle: Path, manifest: dict[str, Any], manifest_sha256: str) -> list[tuple[str, bytes]]:
    expected = {"manifest.json": manifest_sha256, "manifest.sha256": None,
                "workload.py": manifest["source"]["sha256"], "workload.sha256": None,
                "config.json": manifest["config_sha256"], "dependencies.lock.json": None,
                "run_bundle.py": manifest["protected_harness_sha256"], "notebook.ipynb": None}
    for item in manifest.get("source_files", []): expected[item["path"]] = item["sha256"]
    for item in manifest.get("harness_files", []): expected[item["path"]] = item["sha256"]
    for item in manifest.get("inputs", {}).get("files", []): expected[item["path"]] = item["sha256"]
    for item in manifest.get("dependencies", {}).get("packages", []): expected[item["path"]] = item["sha256"]
    files: list[tuple[str, bytes]] = []
    total = 0
    for path in sorted(bundle.rglob("*")):
        if path.is_symlink():
            raise ValueError("Pinned bundle cannot contain symbolic links")
        if not path.is_file():
            continue
        rel = path.relative_to(bundle).as_posix()
        if rel.startswith("output/"):
            continue
        posix = PurePosixPath(rel)
        if posix.is_absolute() or ".." in posix.parts or not posix.parts or posix.parts[0] not in _INCLUDED_TOP:
            raise ValueError("Pinned bundle contains a path outside the remote package allowlist")
        if any(part.casefold() in {".git", ".venv", "venv", "__pycache__", "node_modules"} for part in posix.parts):
            raise ValueError("Pinned bundle contains a forbidden development or runtime directory")
        resolved = path.resolve()
        if bundle not in resolved.parents:
            raise ValueError("Pinned bundle path resolves outside its immutable root")
        if rel not in expected:
            raise ValueError("Pinned bundle contains an unrecorded file; refuse to package mutable content")
        data = resolved.read_bytes()
        digest = _sha(data)
        if expected[rel] is not None and digest != expected[rel]:
            raise ValueError("Pinned bundle file differs from its durable manifest hash")
        if rel == "manifest.sha256" and data.decode("ascii").strip() != manifest_sha256:
            raise ValueError("Pinned manifest digest marker is inconsistent")
        if rel == "workload.sha256" and data.decode("ascii").strip() != manifest["source"]["sha256"]:
            raise ValueError("Pinned workload digest marker is inconsistent")
        total += len(data)
        if total > _MAX_ARCHIVE:
            raise ValueError("Kaggle private package exceeds the 22 MB transfer limit")
        files.append((rel, data))
    required = {"manifest.json", "manifest.sha256", "workload.py", "config.json", "run_bundle.py", "notebook.ipynb"}
    names={name for name, _ in files}
    if not required.issubset(names) or not set(expected).issubset(names):
        raise ValueError("Verified bundle is missing required protected files")
    return files


def build_private_package(bundle_ref: str | Path, manifest_sha256: str, username: str,
                          run_id: str) -> dict[str, Any]:
    """Return deterministic ZIP bytes and a four-cell private notebook request.

    This only constructs a deployment copy. It makes no Kaggle request and does
    not mutate the original source bundle.
    """
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", username):
        raise ValueError("A verified Kaggle username is required for a private package slug")
    if not isinstance(run_id, str) or not re.fullmatch(r"run_[a-f0-9]{32}", run_id):
        raise ValueError("Invalid run identity for private package")
    bundle = Path(bundle_ref).resolve()
    manifest = load_verified(bundle, manifest_sha256)
    if manifest.get("run_id") != run_id:
        raise ValueError("Remote package run identity differs from its pinned manifest")
    if not isinstance(manifest.get("target_runtime"),dict) or manifest["target_runtime"].get("provider")!="kaggle":
        raise ValueError("Remote packaging requires an immutable Kaggle target-runtime pin")
    files = _safe_files(bundle, manifest, manifest_sha256)
    archive_io = io.BytesIO()
    with zipfile.ZipFile(archive_io, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for name, data in files:
            info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, data)
    archive_bytes = archive_io.getvalue()
    if len(archive_bytes) > _MAX_ARCHIVE:
        raise ValueError("Compressed Kaggle private package exceeds the 22 MB transfer limit")
    archive_hash = _sha(archive_bytes)
    encoded = base64.b64encode(archive_bytes).decode("ascii")
    slug = f"{username}/ailab-{run_id.removeprefix('run_')}"
    if not _SLUG.fullmatch(slug.split("/", 1)[1]):
        raise ValueError("Generated private kernel slug is invalid")
    config = {"run_id": run_id, "manifest_sha256": manifest_sha256,
              "archive_sha256": archive_hash, "archive_base64": encoded,
              "target_python": manifest["target_runtime"]["python"]}
    config_text = json.dumps(config, sort_keys=True, separators=(",", ":"))
    code = {
        "CONFIG": (
            "import base64, hashlib, json, os, zipfile\nfrom pathlib import Path\n"
            f"_CONFIG = json.loads({config_text!r})\n"
            "_archive = base64.b64decode(_CONFIG['archive_base64'], validate=True)\n"
            "assert hashlib.sha256(_archive).hexdigest() == _CONFIG['archive_sha256']\n"
            "BUNDLE_PATH = Path('/kaggle/working/ailab_bundle')\n"
            "os.makedirs(BUNDLE_PATH, exist_ok=True)\n"
            "with zipfile.ZipFile(__import__('io').BytesIO(_archive)) as _z:\n"
            "    assert all(not n.startswith('/') and '..' not in n.split('/') for n in _z.namelist())\n"
            "    _z.extractall(BUNDLE_PATH)\n"
            "os.makedirs(BUNDLE_PATH / 'input', exist_ok=True)\n"
            "os.makedirs(BUNDLE_PATH / 'output', exist_ok=True)\n"
            "_manifest_bytes = open(os.path.join(BUNDLE_PATH, 'manifest.json'), 'rb').read()\n"
            "assert hashlib.sha256(_manifest_bytes).hexdigest() == _CONFIG['manifest_sha256']\n"
            "os.environ['AILAB_BUNDLE_PATH'] = str(BUNDLE_PATH)\n"
        ),
        "INSTALL": (
            "import os, sys\n"
            "sys.path.insert(0, os.path.join(BUNDLE_PATH, 'harness'))\n"
            "from agent_platform.execution.runner import verify_dependencies, install_bundle_dependencies\n"
            "verify_dependencies(BUNDLE_PATH, _CONFIG['manifest_sha256'])\n"
            "BUNDLE_PYTHON = install_bundle_dependencies(BUNDLE_PATH, _CONFIG['manifest_sha256'])\n"
        ),
        "RUN": (
            "from agent_platform.execution.runner import run_bundle_subprocess\n"
            "RESULT = run_bundle_subprocess(BUNDLE_PATH, _CONFIG['manifest_sha256'], BUNDLE_PYTHON)\n"
        ),
        "RESULT": (
            "import json, os\n"
            "from agent_platform.execution.runner import validate_result\n"
            "RESULT = validate_result(BUNDLE_PATH / 'output' / 'result.json', _CONFIG['manifest_sha256'])\n"
            "print(json.dumps({'terminal_outcome': RESULT['terminal_outcome'], 'measurements': RESULT.get('measurements', {})}, sort_keys=True))\n"
        ),
    }
    cells = []
    for name, source in code.items():
        cells.append({"cell_type": "code", "execution_count": None,
                      "id": f"{run_id}-{name.lower()}", "metadata": {"tags": ["protected", name.lower()],
                      "sha256": _sha(source.encode("utf-8"))}, "outputs": [], "source": source.splitlines(True)})
    notebook = {"cells": cells, "metadata": {"kernelspec": {"display_name": "Python 3",
                "language": "python", "name": "python3"}, "ailab_manifest_sha256": manifest_sha256,
                "ailab_archive_sha256": archive_hash}, "nbformat": 4, "nbformat_minor": 5}
    text = json.dumps(notebook, separators=(",", ":"), ensure_ascii=False)
    if len(text.encode("utf-8")) > _MAX_NOTEBOOK_TEXT:
        raise ValueError("Generated Kaggle notebook exceeds the 31 MB text limit")
    return {"slug": slug, "title": f"AILab {run_id[-8:]}", "text": text, "archive_bytes": archive_bytes,
            "manifest": manifest,
            "archive_sha256": archive_hash, "archive_size_bytes": len(archive_bytes),
            "manifest_sha256": manifest_sha256, "run_id": run_id, "private": True,
            "resource_limits": manifest["resource_limits"],
            "files": [{"path": name, "sha256": _sha(data), "size_bytes": len(data)} for name, data in files]}
