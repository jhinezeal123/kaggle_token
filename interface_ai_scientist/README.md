# Kaggle SSH for AI Scientist

This directory owns the Kaggle SDK/bootstrap/Tailcat logic previously prototyped
in AI-Scientist-v2/tools/kaggle_tailcat. Account credentials remain local. The
private notebook contains only its tunnel server key and the SSH public key.

Tailcat v0.7.0 archives are checked against SHA-256 hashes. Every new session
uses --region=tok --embed-derp-map; a direct path can still replace the relay.

## CLI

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
The default accelerator is CPU; prepare --accelerator gpu requests GPU.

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

```powershell
ssh -F '<returned ssh_config>' '<returned ssh_alias>'
scp -F '<returned ssh_config>' .\workload.py '<returned ssh_alias>:/kaggle/working/workload.py'
```

session.py prepares the bootstrap, submits through SDK and starts native SSH.
bootstrap.py runs in Kaggle and owns the server until STOP/TTL.
mcp_tools.py exposes only startup and connection discovery.

The real CPU experiment predates this refactor. No new notebook has been
submitted for this revision; earlier evidence does not verify a new live run.