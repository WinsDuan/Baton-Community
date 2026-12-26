# Baton Community

See one live Windows display in your phone or tablet browser. Tap the picture to click on the computer. In landscape, you can keep an optional Codex conversation open to the left of the screen.

This is an independent Windows prototype for a **trusted private network**. The browser connects directly to the PC over HTTPS. There is no Internet relay, ChatGPT Remote connection or unattended access. Display sharing works without a Codex account.

## Start on Windows

Use Windows x64 with Python 3.12 and Tk. Run these commands in PowerShell from the repository folder.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-remote.txt
.\.venv\Scripts\python.exe -m scripts.display_host
```

1. Put the PC and mobile device on the same trusted network. Hide private windows and notifications. **Anything visible on the selected display may be seen by the paired device.**
2. Choose the display and the PC's private IPv4 address. Leave both boxes unchecked for a first, view-only session. Select **Share this display**.
3. Scan the QR code or open the exact HTTPS address in the mobile browser. The QR contains only the address. Compare the certificate's SHA-256 fingerprint with the one on the PC before entering the separate pairing code. If you cannot check it or it differs, stop and use a browser that lets you verify it.
4. Select **Connect**. Move a window on the PC to check that the view updates. Select **Stop sharing** on the PC to end the session.

The pairing code is single-use and expires in two minutes. Select **New code** for a fresh invite. A session ends after 30 seconds without authenticated activity or after 30 minutes. If the page times out before pairing, check the selected address and whether the network isolates devices. Restart sharing after changing networks. Do not forward the port or disable the firewall.

## Tap and type

Start a new share with **Allow mouse clicks and typing** checked. After pairing, minimize the host panel and bring an ordinary, non-elevated application to the foreground. Tap a harmless control to see the computer's pointer move and click.

- A tap sends a real left click. Baton checks the frame age, focus and pixels near the tap before dispatch. The desktop can still change during input. If a result is unclear, check the PC before repeating the action.
- Tap a writable native Windows `EDIT` control, then **Keyboard**. New text is sent as you type or commit an input method selection. Changes to previously sent text must be made on the PC. Password fields, rich text and web inputs are unsupported.
- **Auto** adjusts image quality. Try **Smooth** for a slow link or **Detail** for small text. Auto and Smooth can transfer only the changed rectangle. This viewer uses JPEG updates.

## Optional Codex chat

Select **Allow Codex chat with my account** on the PC before sharing, then open **Chat** in the browser. A paired user can send text to Codex using the host's signed-in account and quota. Baton opens a new, temporary read-only thread. It sends chat text to the model and keeps the display stream separate. The browser can request **Stop** or decline a tool request. The adapter refuses tool approvals.

Chat requires an official ChatGPT login in Codex, access to `gpt-6.2-sol`, and the matching Windows x64 build of [Codex CLI 0.180.0-alpha.5.1](https://github.com/openai/codex/releases/tag/rust-v0.180.0-alpha.5.1). The adapter checks `codex.exe` on PATH and the current user's Codex desktop package. The [pin file](schemas/codex/pin.json) lists both supported SHA-256 digests. For a standalone installation, verify the release asset `codex-x86_64-pc-windows-msvc.exe` against `release_exe_sha256` before using it as `codex.exe` on PATH.

Run the following to check the local installation and regenerate both protocol bundles in temporary folders. A different version, a modified binary or a changed schema fails verification. You can keep using the display with chat off.

```powershell
codex.exe --version
codex.exe login status
.\.venv\Scripts\python.exe -m scripts.codex_schema
```

## Run the checks

The browser check needs Microsoft Edge. These commands use synthetic pixels and test conversations. They do not read your screen, inject system input or start a model turn.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-test.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
.\.venv\Scripts\python.exe -m scripts.display_browser_smoke
```

For a separate, opt-in test of real chat, use a Git checkout and an unused output directory. This sends two synthetic requests through your account and interrupts the second. It uses Edge and a loopback gateway with a simulated display outage.

```powershell
.\.venv\Scripts\python.exe -m scripts.task_viewer_smoke --live --output sandbox/chat-check
```

To measure the viewer on a real tablet, append `#measure` to the paired address and press **Measure 10s**. Move a test window during the sample. **Save JSON** stores frame timings, dimensions and byte counts locally. The timing ends at a browser animation callback and excludes the physical display refresh. It cannot measure tap-to-visible latency by itself.

## License

Baton Community code is available under the [MIT License](LICENSE). The generated OpenAI Codex schemas retain the [upstream license](schemas/codex/LICENSE) and [notice](schemas/codex/NOTICE). See [third-party notices](THIRD_PARTY_NOTICES.md) for dependencies. This project is independent of OpenAI.
