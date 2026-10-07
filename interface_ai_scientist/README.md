# Kaggle SSH for AI Scientist

This directory owns the Kaggle SDK/bootstrap/Tailcat logic previously prototyped
in AI-Scientist-v2/tools/kaggle_tailcat. Account credentials remain local. The
private notebook contains only its tunnel server key and the SSH public key.

Tailcat v0.7.0 archives are checked against SHA-256 hashes. Every new session
uses --region=tok --embed-derp-map; a direct path can still replace the relay.

## MCP

Only kaggle_ssh_start is exposed for this interface. A normal call prepares and
submits a new bootstrap, waits for SSH, then returns ssh_status=READY and a
shell_command. Execute that command once and keep the terminal open.

```json
{
  "account": "jhin_access_token.txt",
  "accelerator": "NvidiaTeslaT4",
  "ttl_seconds": 480,
  "wait_seconds": 240,
  "competition_sources": ["soil-grain-size-from-photos"]
}
```

The old kaggle_ssh_connection tool is merged into start. To wait again after a
slow boot or lost submit response, call kaggle_ssh_start with the same account
and the returned session_id. That mode never submits; it uses the saved
accelerator, TTL and data sources. It also works for an UNKNOWN submit outcome.
SSH READY confirms access, but UNKNOWN still means no SDK acknowledgment was
received. Confirm the notebook on Kaggle when its submit outcome matters.

wait_seconds bounds SSH probing (default 240). A timeout returns PENDING;
it does not cancel Kaggle or submit again. The MCP client request timeout must
cover preparation, SDK upload and this wait. If the client itself times out,
use the CLI connect command to select the saved latest session and avoid
accidentally starting another notebook.

## Accelerators and SDK

| accelerator | Kaggle machine_shape | Legacy compatibility flags |
|---|---|---|
| cpu / CPU | Empty string | GPU=false, TPU=false |
| NvidiaTeslaT4 / NvidiaT4 / gpu / t4 | NvidiaTeslaT4 (T4 x2) | GPU=true, TPU=false |
| TpuV5E8 / TPU / tpu | TpuV5E8 (TPU v5e-8) | GPU=false, TPU=true |
| TpuV6E8 | TpuV6E8 (TPU v6e-8) | GPU=false, TPU=true |

The outgoing SDK request uses machine_shape and preserves matching legacy
flags, following the official CLI implementation. requested_accelerator in the
response describes the request; it is not a hardware allocation confirmation.
Account eligibility, available capacity and Kaggle quota still apply.

References: [official accelerator list](https://github.com/Kaggle/kaggle-cli/blob/main/docs/kernels.md#kaggle-kernels-push),
[metadata format](https://github.com/Kaggle/kaggle-cli/blob/main/docs/kernels_metadata.md),
[CLI SDK implementation](https://github.com/Kaggle/kaggle-cli/blob/main/src/kaggle/api/kaggle_api_extended.py).

Use the SDK inside MCP: the official CLI also calls KaggleClient and
ApiSaveKernelRequest/save_kernel. Direct integration avoids another process,
stdout parsing and global credential configuration. This is a simplicity
decision, not a measured network speed improvement. The CLI remains useful
for manual Kaggle operations.

## CLI

### Backend Working integration

`kaggle_ssh_start` also accepts a UUID `request_id`. AI Scientist uses its run ID
and saves admission before calling MCP. Reusing the ID discovers the same saved
bootstrap; it never submits that notebook again. Submission and cancellation are
serialized across MCP/CLI processes. A cancellation recorded before submission
prevents a later startup request from pushing that ID.

The backend uses `python -m interface_ai_scientist bridge --session <id>` to keep
one SSH transport and one persistent Bash process. `terminal_remote.py` exchanges
JSON lines for commands, files and STOP; cwd and exports persist. It inherits the
notebook environment through the existing launcher. The backend's local gateway
lets Codex send commands without account tokens, SSH keys or Kaggle MCP tools.

`status --session <id> --account <alias>` reads the notebook's current execution
state using the selected token. Each bootstrap has a unique notebook slug and is
submitted once, so this read refers to its run. A 404 or unreadable response is
not evidence that Kaggle stopped. `inspect --account <alias> --kernel-ref <owner/slug>`
provides the same read for old notebooks whose local SSH state does not exist.

`stop --session <id> --account <alias>` records cancellation, then sends STOP over
SSH if submitted. It does not claim the remote session has stopped until status
confirms it. For a cancelled ID with no submission intent, status can prove that
no notebook was submitted. Main Working commands use the existing bridge; restart
or emergency stop may open a separate SSH connection.

Local checks: `python -m pytest test_ai_scientist_ssh.py test_mvp0_mcp_tools.py -q`.
They use fixtures and local Bash, with no Kaggle submission.

Run in D:\Documents\kaggle_token:

```powershell
$kagglePython = 'D:\Documents\kaggle_token\.venv\Scripts\python.exe'
& $kagglePython -m interface_ai_scientist prepare --account jhin_access_token.txt --ttl 480 --competition-source soil-grain-size-from-photos
& $kagglePython -m interface_ai_scientist push
& $kagglePython -m interface_ai_scientist connect
& $kagglePython -m interface_ai_scientist shell
```

prepare creates local state without submitting. push explicitly submits once.
connect waits for the existing bootstrap. shell opens one persistent terminal.
The default accelerator is CPU. prepare --accelerator NvidiaTeslaT4 requests
T4 x2; --accelerator TPU requests v5e-8. Use TpuV6E8 for v6e-8.
connect --wait-seconds 240 only waits for the saved bootstrap and never submits.

The caller chooses TTL, which defaults to 480 seconds and controls the bootstrap
lifetime. Kaggle may reject requests outside its account limits.

In the terminal, inspect /kaggle/input, upload/edit files and execute your
workload. End the session using the exact stop_command returned by the MCP tool:
touch /kaggle/working/ai-scientist/<session_id>/STOP.
The local CLI stop command performs this through SSH. If SSH is unavailable, TTL
ends the bootstrap; immediate platform cancellation may require Kaggle's UI.

## State and transfer

State lives in .runtime/ai-scientist-ssh/<session_id>/.
--session <id> selects a session. --state <path> and --state-root <path> support
the old experiment launcher. Connection descriptors expose local ssh_config
paths and aliases without putting the tunnel address/key into MCP output.

The launcher restores the Kaggle notebook environment from the Tailcat parent
process inside the VM. Tailcat's default SSH command environment omitted CUDA
library paths and Kaggle authentication, making torch report zero GPUs even
when both T4 devices were allocated. Restoration keeps these values in process
memory; no credential is copied from the local profile or written to outputs.
Native ssh via the returned config applies this launcher as RemoteCommand.
For a custom native command, use ssh -o RemoteCommand=none and handle the
notebook environment explicitly, or use this interface's CLI ssh action.
SSH keepalives detect an unreachable server after two missed 10-second probes.

```powershell
ssh -F '<returned ssh_config>' '<returned ssh_alias>'
scp -F '<returned ssh_config>' .\workload.py '<returned ssh_alias>:/kaggle/working/workload.py'
```

session.py prepares the bootstrap, submits through SDK and starts native SSH.
bootstrap.py runs in Kaggle and owns the server until STOP/TTL.
mcp_tools.py exposes one startup tool with built-in connection discovery.

The CPU experiment predates the refactor. On 2026-10-07, a full MNIST CNN
workflow confirmed two Tesla T4 GPUs, three epochs, test accuracy 98.78%,
a public dataset upload directly from the persistent SSH terminal using
Kaggle's environment credentials, and notebook COMPLETE after STOP.
The environment was restored manually in that live terminal; the launcher
fix was then checked locally without another notebook submission. TPU has
not been verified on Kaggle.
