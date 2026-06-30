# cVEP Unity Standalone Orchestrator

The standalone orchestrator automates the zero-training cVEP Unity startup
pipeline. It starts and coordinates the existing Dareplane decoder and Unity
speller modules, waits for live OpenBCI EEG over Lab Streaming Layer (LSL),
launches Unity, and sends the commands that would otherwise be clicked manually
in Control Room.

To note that the orchestrator does not modify the existing Control Room, decoder, speller, Unity build, or their source configuration files. The original manual workflow remains available.

## What is and is not automated

The orchestrator automates the following steps:

1. Validates the configured Python environment and required file paths.
2. Confirms that the decoder source configuration is in zero-training mode.
3. Checks that the Dareplane TCP ports are not already occupied.
4. Creates a private runtime copy of the decoder configuration.
5. Starts the Dareplane log server.
6. Starts the existing decoder and Unity-speller Dareplane API servers.
7. Connects to the servers and verifies their available macros.
8. Launches the standalone Unity executable.
9. Waits for the OpenBCI LSL stream `obci_eeg1`.
10. Verifies that real EEG samples and advancing timestamps are arriving.
11. Creates and loads the zero-training decoder model.
12. Connects the decoder to live EEG and starts online decoding.
13. Sends `UNITY ONLINE` to place Unity in zero-training online mode.
14. Monitors the owned processes and cleans them up when the session stops.

The following steps are **not** automated in this version:

- starting or configuring the OpenBCI GUI;
- checking electrode contact quality;
- starting Lab Recorder or controlling its recording buttons;
- saving an XDF recording;
- pressing `C` inside Unity to begin the trials.

## Dareplane and LSL roles

The orchestrator replaces manual Control Room button clicks, but it does not
replace Dareplane.

```text
Manual mode:
Operator -> Control Room UI -> Dareplane module servers

Automated mode:
Operator -> Orchestrator -> Dareplane module servers
```

The decoder and speller still run as Dareplane API servers and receive the same
macros, including `FIT MODEL`, `LOAD MODEL`, `CONNECT DECODER`, `DECODE ONLINE`,
and `UNITY ONLINE`. Dareplane also provides centralized logging.

LSL carries timestamped EEG samples from OpenBCI to the decoder:

```text
OpenBCI GUI -> LSL stream "obci_eeg1" -> cVEP decoder
```

Unity trial events are additionally bridged into the LSL marker stream
`cvep-speller-stream` after Unity online mode starts.

## Important ports

|     Port | Purpose                                       |
| -------: | --------------------------------------------- |
| `9020` | Dareplane centralized logging                 |
| `8083` | Dareplane decoder command server              |
| `8084` | Dareplane Unity-speller command server        |
| `9098` | Unity markers to the Python LSL marker bridge |
| `9099` | Unity trial markers to the online decoder     |
| `9110` | Unity commands and decoder results            |

These ports already belong to the existing cVEP/Dareplane integration. They
were not introduced by the orchestrator.

## Prerequisites

Before starting a session, confirm that:

- The Python environment configured in `configs/session.toml` must exist and contain all cVEP dependencies (dp-cvep-new).
- the OpenBCI board is connected;
- the OpenBCI GUI is receiving live EEG data;
- OpenBCI LSL output is enabled with stream name `obci_eeg1`;
- Lab Recorder is open in the background if required by the lab procedure;
- no manual Control Room session is running;
- no previous orchestrator session is still running;
- the Unity build exists at the path configured in `configs/session.toml`.

> **Lab Recorder note:** this orchestrator does not currently start or control
> Lab Recorder and does not automatically save XDF files. If an XDF recording is
> required, operate Lab Recorder manually. After the Unity marker bridge starts,
> click **Update**, select both `obci_eeg1` and `cvep-speller-stream`, choose the
> desired file path, and start recording.

## Recommended startup procedure

### 1. Start OpenBCI

Open the OpenBCI GUI and connect to the board. Start the board data stream and
confirm that live EEG traces are moving.

Enable LSL output and use this stream name:

```text
obci_eeg1
```

Making the LSL stream name visible is not sufficient: the board must actively
publish samples with advancing timestamps.

### 2. Start Lab Recorder if needed

Open Lab Recorder and leave it running in the background. Recording is optional
for decoding, but it is required if the session must be saved as XDF.

Do not expect `cvep-speller-stream` to appear until the orchestrator has sent
`UNITY ONLINE` and the Unity marker bridge has started.

### 3. Activate the Conda environment

Open PowerShell and run:

```powershell
conda activate dp-cvep-new
cd C:\Users\path_to_project\2025_FaPra_final\cvep-orchestrator
```

Confirm the active interpreter if needed:

```powershell
python -c "import sys; print(sys.executable)"
```

It should point to:

```text
C:\Users\path_desired\miniconda3\envs\dp-cvep-new\python.exe
```

### 4. Perform a dry run

Run:

```powershell
python orchestrator.py --dry-run
```

The dry run:

- loads the orchestrator configuration;
- verifies the Python, decoder, speller and Unity paths;
- verifies that the source decoder configuration uses `training_mode = "zero"`;
- verifies the required decoder model-output settings;
- prints the exact module commands that would be sent.

A successful dry run confirms static setup, not live-session readiness.

### 5. Start the automated session

Ensure the manual Control Room is stopped, then run:

```powershell
python orchestrator.py
```

The orchestrator will report each startup stage. Wait until it prints:

```text
Session is ready. Press C in Unity to begin.
```

Focus the Unity window and press `C` to start the trials.

## How the automated sequence works

The orchestrator sends commands only after the preceding readiness condition is
confirmed:

```text
Start Dareplane log server
        |
Start decoder and speller API servers
        |
Verify GET_PCOMMS responses
        |
Launch Unity
        |
Wait for live obci_eeg1 samples
        |
FIT MODEL      -> wait for private model file
        |
LOAD MODEL     -> wait for "LOAD MODEL finished"
        |
CONNECT DECODER -> wait for decoder output stream
        |
DECODE ONLINE  -> wait for UDP marker listener
        |
UNITY ONLINE   -> wait for Unity command confirmation
        |
Operator presses C in Unity
```

Commands are terminated with semicolons before being sent over TCP. This avoids
adjacent commands being accidentally combined into an invalid message such as
`LOAD MODELCONNECT DECODER`.

## Stopping safely

Use one of these methods:

- close Unity tab, (preferred) or
- press `Ctrl+C` in the main terminal.

The orchestrator then sends `STOP` and `CLOSE` to its Dareplane modules and
terminates only the processes it created.

## Files created by automated mode

Automation-specific files stay inside the orchestrator directory:

```text
cvep-orchestrator/
|-- logs/       # combined Dareplane, decoder, speller and Unity logs
`-- runtime/    # private decoder config and zero-training model files
```

Existing source files, TOML files and manual-workflow model files remain
untouched.

## Troubleshooting

### Required TCP ports are already occupied

Example:

```text
ERROR: Required TCP ports are already occupied: 9020, 8083
```

Find the owning processes:

```powershell
Get-NetTCPConnection -State Listen |
    Where-Object LocalPort -in 9020,8083,8084 |
    Select-Object LocalPort,OwningProcess
```

Stop only a confirmed stale process:

```powershell
Stop-Process -Id <PID>
```

Do not terminate every Python process because OpenBCI or unrelated experiments
may also use Python.

### `obci_eeg1` is visible but not advancing

If the orchestrator reports that the stream is visible but no samples are
advancing, return to OpenBCI and verify that the board data stream itself is
running. Enabling only the LSL outlet can expose a stream with no live EEG.

### Decoder exits during `CONNECT DECODER`

Inspect:

```text
cvep-orchestrator/logs/decoder.log
cvep-orchestrator/logs/dareplane_cr_all.log
```

Typical causes include a stopped OpenBCI stream, non-advancing timestamps, a
sampling-rate problem, or an unexpected EEG channel count.

## Return to manual mode

Stop the orchestrator completely, then run the original Control Room workflow:

```powershell
cd C:\Users\path_desired\Lab_EEG\2025_FaPra_final\cVEP-Unity\cvep_speller_env\dp-control-room
python -m control_room.main --setup_cfg_path="configs\cvep_speller.toml"
```

Manual and automated control must not run simultaneously because each Dareplane
module server currently supports only one controlling TCP connection.