"""Regenerate and compare both official protocol bundles without modifying the pinned copy."""

import subprocess
import tempfile
from pathlib import Path

from baton.codex import child_env, file_hash, pinned_codex


def main():
    exe, pin = pinned_codex()
    for name, flags in (("protocol.json", []), ("protocol.experimental.json", ["--experimental"])):
        with tempfile.TemporaryDirectory(prefix="baton-protocol-") as folder:
            subprocess.run([exe, "app-server", "generate-json-schema", *flags, "--out", folder],
                           check=True, cwd=folder, env=child_env(), timeout=60)
            digest = file_hash(Path(folder) / "codex_app_server_protocol.schemas.json")
            if digest != pin["schemas"][name]:
                raise SystemExit(f"{name} generator mismatch: {digest}")
            print(f"{name} {digest}")


if __name__ == "__main__":
    main()
