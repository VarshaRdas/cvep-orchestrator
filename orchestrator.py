from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

try:
    import tomllib

    def load_toml(path: Path) -> dict[str, Any]:
        with path.open("rb") as stream:
            return tomllib.load(stream)

except ImportError:
    import toml

    def load_toml(path: Path) -> dict[str, Any]:
        return toml.load(path)


ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "configs" / "session.toml"


class OrchestratorError(RuntimeError):
    pass


@dataclass
class ManagedProcess:
    name: str
    process: subprocess.Popen
    output_stream: Any


class DareplaneClient:
    def __init__(self, name: str, host: str, port: int):
        self.name = name
        self.host = host
        self.port = port
        self.socket: socket.socket | None = None

    def connect(self, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        last_error: OSError | None = None
        while time.monotonic() < deadline:
            try:
                client = socket.create_connection((self.host, self.port), timeout=0.5)
                client.settimeout(1.0)
                try:
                    client.recv(2048)
                except socket.timeout:
                    pass
                self.socket = client
                return
            except OSError as error:
                last_error = error
                time.sleep(0.25)
        raise OrchestratorError(
            f"{self.name} did not accept a connection on {self.host}:{self.port} "
            f"within {timeout_s:.1f}s: {last_error}"
        )

    def send(self, command: str) -> None:
        if self.socket is None:
            raise OrchestratorError(f"{self.name} client is not connected")
        # Dareplane supports semicolon-separated commands. Always adding a
        # delimiter prevents adjacent button-like commands being concatenated.
        payload = command.rstrip(";") + ";"
        self.socket.sendall(payload.encode("ascii"))

    def get_pcomms(self) -> set[str]:
        if self.socket is None:
            raise OrchestratorError(f"{self.name} client is not connected")
        self.socket.sendall(b"GET_PCOMMS")
        response = self.socket.recv(16_384).decode("ascii")
        return {value for value in response.split("|") if value}

    def close(self) -> None:
        if self.socket is not None:
            try:
                self.socket.close()
            except OSError:
                pass
            self.socket = None


class SessionOrchestrator:
    def __init__(self, config_path: Path, *, dry_run: bool, skip_fit: bool):
        self.config_path = config_path.resolve()
        self.cfg = load_toml(self.config_path)
        self.dry_run = dry_run
        self.skip_fit = skip_fit
        self.processes: list[ManagedProcess] = []
        self.clients: dict[str, DareplaneClient] = {}
        self.logs_dir = ROOT / "logs"
        self.runtime_dir = ROOT / "runtime"
        self.combined_log = self.logs_dir / "dareplane_cr_all.log"
        self.runtime_decoder_config = self.runtime_dir / "decoder_runtime.toml"

    @property
    def python(self) -> Path:
        return Path(self.cfg["python"]["executable"])

    def path(self, key: str) -> Path:
        return Path(self.cfg["paths"][key])

    def timeout(self, key: str) -> float:
        return float(self.cfg["timeouts"][key])

    def validate(self) -> None:
        required_files = {
            "Conda Python": self.python,
            "decoder config": self.path("decoder_config"),
            "Unity executable": self.path("unity_exe"),
        }
        required_dirs = {
            "Control Room": self.path("control_room"),
            "decoder": self.path("decoder"),
            "speller": self.path("speller"),
        }
        missing = [f"{name}: {path}" for name, path in required_files.items() if not path.is_file()]
        missing += [f"{name}: {path}" for name, path in required_dirs.items() if not path.is_dir()]
        if missing:
            raise OrchestratorError("Missing required paths:\n  " + "\n  ".join(missing))

        decoder_cfg = load_toml(self.path("decoder_config"))
        mode = str(decoder_cfg.get("decoder", {}).get("training_mode", "")).lower()
        if mode != "zero":
            raise OrchestratorError(
                f"Automated zero-training mode requires training_mode='zero'; found {mode!r}. "
                "The orchestrator will not edit the existing decoder config."
            )

        if not self.skip_fit:
            for key in ("decoder_file", "decoder_meta_file"):
                if key not in decoder_cfg.get("decoder", {}):
                    raise OrchestratorError(f"Decoder config is missing decoder.{key}")

        if not self.dry_run:
            tcp_ports = [
                int(self.cfg["ports"]["log_server"]),
                int(self.cfg["ports"]["decoder"]),
                int(self.cfg["ports"]["speller"]),
            ]
            occupied = [port for port in tcp_ports if self._tcp_port_is_open(port)]
            if occupied:
                raise OrchestratorError(
                    "Required TCP ports are already occupied: "
                    + ", ".join(map(str, occupied))
                    + ". Stop the manual Control Room session before automated mode."
                )

    @staticmethod
    def _tcp_port_is_open(port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return True
        except OSError:
            return False

    def describe(self) -> None:
        decoder_port = int(self.cfg["ports"]["decoder"])
        speller_port = int(self.cfg["ports"]["speller"])
        print("Automated zero-training session")
        print(f"  Python:  {self.python}")
        print(f"  Unity:   {self.path('unity_exe')}")
        print(f"  EEG LSL: {self.cfg['streams']['eeg']}")
        print("  XDF recording: disabled")
        print("  Existing Control Room/decoder/speller files: not modified")
        print("  Planned module commands:")
        if not self.skip_fit:
            print(f"    decoder@{decoder_port}: FIT MODEL")
        print(f"    decoder@{decoder_port}: LOAD MODEL")
        print(f"    decoder@{decoder_port}: CONNECT DECODER")
        print(f"    decoder@{decoder_port}: DECODE ONLINE")
        print(f"    speller@{speller_port}: UNITY ONLINE")

    def _start_process(
        self,
        name: str,
        command: list[str],
        cwd: Path,
        *,
        visible: bool = False,
        extra_python_path: Path | None = None,
    ) -> subprocess.Popen:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        output_path = self.logs_dir / f"{name}.log"
        output_stream = output_path.open("a", encoding="utf-8")
        output_stream.write(f"\n--- started {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
        output_stream.flush()

        env = os.environ.copy()
        if extra_python_path is not None:
            old_path = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = str(extra_python_path) + (os.pathsep + old_path if old_path else "")

        creationflags = 0
        if os.name == "nt":
            creationflags |= subprocess.CREATE_NEW_PROCESS_GROUP
            if not visible:
                creationflags |= subprocess.CREATE_NO_WINDOW

        process = subprocess.Popen(
            command,
            cwd=str(cwd),
            env=env,
            stdout=output_stream,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
        self.processes.append(ManagedProcess(name, process, output_stream))
        print(f"Started {name} (PID {process.pid})")
        return process

    def start_services(self) -> None:
        self._prepare_runtime_decoder_config()
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        if self.combined_log.exists():
            archived = self.logs_dir / f"dareplane_{time.strftime('%Y%m%d_%H%M%S')}.log"
            self.combined_log.replace(archived)

        self._start_process(
            "log_server",
            [str(self.python), "-m", "control_room.utils.logserver"],
            self.logs_dir,
            extra_python_path=self.path("control_room"),
        )
        self._wait_for_tcp_port(
            int(self.cfg["ports"]["log_server"]), self.timeout("module_start_s"), "log server"
        )

        decoder_port = int(self.cfg["ports"]["decoder"])
        self._start_process(
            "decoder",
            [
                str(self.python), "-m", "api.server",
                f"--port={decoder_port}", "--ip=127.0.0.1", "--loglevel=10",
                f"--conf_pth={self.runtime_decoder_config}",
            ],
            self.path("decoder"),
        )

        speller_port = int(self.cfg["ports"]["speller"])
        self._start_process(
            "speller",
            [
                str(self.python), "-m", "api.server",
                f"--port={speller_port}", "--ip=127.0.0.1", "--loglevel=10",
                "--frontend=unity",
            ],
            self.path("speller"),
        )

        self._connect_module(
            "decoder", decoder_port, self.timeout("module_start_s"),
            {"FIT MODEL", "LOAD MODEL", "CONNECT DECODER", "DECODE ONLINE"},
        )
        self._connect_module(
            "speller", speller_port, self.timeout("module_start_s"), {"UNITY ONLINE"},
        )

    def _connect_module(
        self, name: str, port: int, timeout_s: float, required_commands: set[str]
    ) -> None:
        client = DareplaneClient(name, "127.0.0.1", port)
        client.connect(timeout_s)
        pcomms = client.get_pcomms()
        missing = required_commands - pcomms
        if missing:
            client.close()
            raise OrchestratorError(f"{name} is missing commands: {sorted(missing)}")
        self.clients[name] = client
        print(f"Connected to {name}; commands verified")

    def _wait_for_tcp_port(self, port: int, timeout_s: float, name: str) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._tcp_port_is_open(port):
                return
            self._ensure_children_alive()
            time.sleep(0.2)
        raise OrchestratorError(f"{name} did not open port {port} within {timeout_s:.1f}s")

    def _ensure_children_alive(self) -> None:
        failed = [item for item in self.processes if item.process.poll() is not None]
        if failed:
            details = ", ".join(
                f"{item.name} exited with {item.process.returncode}" for item in failed
            )
            raise OrchestratorError(details + f". See {self.logs_dir}")

    def launch_unity(self) -> subprocess.Popen:
        unity_exe = self.path("unity_exe")
        process = self._start_process(
            "unity",
            [str(unity_exe), "-logFile", str(self.logs_dir / "unity_player.log")],
            unity_exe.parent,
            visible=True,
        )
        deadline = time.monotonic() + self.timeout("unity_startup_s")
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise OrchestratorError(
                    f"Unity exited during startup with code {process.returncode}. "
                    f"See {self.logs_dir / 'unity_player.log'}"
                )
            time.sleep(0.2)
        print("Unity process is running")
        return process

    def _prepare_runtime_decoder_config(self) -> None:
        """Create an orchestrator-owned config/model area without editing the source setup."""
        try:
            import toml
        except ImportError as error:
            raise OrchestratorError(
                "The existing 'toml' package is required to create the isolated runtime config"
            ) from error

        cfg = load_toml(self.path("decoder_config"))
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        decoder = cfg["decoder"]
        decoder["decoder_file"] = str((self.runtime_dir / "decoder.joblib").resolve())
        decoder["decoder_meta_file"] = str((self.runtime_dir / "decoder_meta.json").resolve())
        decoder["decoder_subset_layout_file"] = str(
            (self.runtime_dir / "decoder_subset_layout.json").resolve()
        )
        with self.runtime_decoder_config.open("w", encoding="utf-8") as stream:
            toml.dump(cfg, stream)
        print(f"Prepared isolated decoder runtime config: {self.runtime_decoder_config}")

    def wait_for_lsl_stream(self, stream_name: str, timeout_s: float) -> None:
        try:
            import pylsl
        except ImportError as error:
            raise OrchestratorError(
                "pylsl is not installed in the orchestrator Python environment"
            ) from error

        print(f"Waiting for live, advancing LSL stream {stream_name!r}...")
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            self._ensure_children_alive()
            streams = pylsl.resolve_byprop("name", stream_name, minimum=1, timeout=0.5)
            for stream in streams:
                remaining = max(0.1, deadline - time.monotonic())
                if self._lsl_stream_is_advancing(pylsl, stream, min(3.0, remaining)):
                    print(
                        f"Found live EEG stream {stream_name!r}: "
                        f"{stream.channel_count()} channels @ {stream.nominal_srate():.2f} Hz"
                    )
                    return
            if streams:
                print(
                    f"Stream {stream_name!r} is visible but no advancing EEG samples "
                    "have arrived yet; waiting for OpenBCI data streaming..."
                )
        raise OrchestratorError(
            f"LSL stream {stream_name!r} did not provide advancing samples within "
            f"{timeout_s:.1f}s. In OpenBCI, start the board data stream—not only the LSL outlet."
        )

    @staticmethod
    def _lsl_stream_is_advancing(pylsl: Any, stream: Any, probe_s: float) -> bool:
        """Require multiple samples spanning time, not merely discoverable LSL metadata."""
        inlet = pylsl.StreamInlet(stream, max_buflen=5)
        timestamps: list[float] = []
        deadline = time.monotonic() + probe_s
        try:
            while time.monotonic() < deadline:
                _, chunk_timestamps = inlet.pull_chunk(timeout=0.25, max_samples=1024)
                timestamps.extend(float(value) for value in chunk_timestamps)
                if SessionOrchestrator._timestamps_are_advancing(timestamps):
                    return True
            return False
        finally:
            inlet.close_stream()

    @staticmethod
    def _timestamps_are_advancing(timestamps: list[float]) -> bool:
        if len(timestamps) < 10:
            return False
        finite = [value for value in timestamps if value == value]
        return len(finite) >= 10 and finite[-1] - finite[0] >= 0.1

    def _log_position(self) -> int:
        return self.combined_log.stat().st_size if self.combined_log.exists() else 0

    def _wait_for_log(
        self, text: str, start_position: int, timeout_s: float, action: str
    ) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            self._ensure_children_alive()
            if self.combined_log.exists():
                with self.combined_log.open("r", encoding="utf-8", errors="replace") as stream:
                    stream.seek(start_position)
                    if text in stream.read():
                        print(action)
                        return
            time.sleep(0.2)
        raise OrchestratorError(
            f"Timed out waiting for {action!r}. Expected log text {text!r}. "
            f"See {self.combined_log}"
        )

    def run_zero_training_sequence(self) -> None:
        decoder_cfg = load_toml(self.runtime_decoder_config)
        decoder_section = decoder_cfg["decoder"]

        if not self.skip_fit:
            model_path = Path(decoder_section["decoder_file"])
            old_mtime = model_path.stat().st_mtime_ns if model_path.exists() else None
            print("Creating zero-training model...")
            self.clients["decoder"].send("FIT MODEL")
            self._wait_for_file_change(
                model_path, old_mtime, self.timeout("model_create_s"), "zero-training model"
            )
        else:
            model_path = Path(decoder_section["decoder_file"])
            if not model_path.is_file():
                raise OrchestratorError(f"--skip-fit requested but model does not exist: {model_path}")
            print(f"Reusing model {model_path}")

        position = self._log_position()
        self.clients["decoder"].send("LOAD MODEL")
        self._wait_for_log(
            "[CHECK] LOAD MODEL finished", position, self.timeout("model_load_s"), "Model loaded"
        )

        position = self._log_position()
        self.clients["decoder"].send("CONNECT DECODER")
        self._wait_for_log(
            "[CHECK] Decoder output stream", position, self.timeout("decoder_connect_s"),
            "Decoder connected to EEG",
        )

        position = self._log_position()
        self.clients["decoder"].send("DECODE ONLINE")
        self._wait_for_log(
            "[CHECK] UDP marker listener started", position, self.timeout("decode_start_s"),
            "Online decoder active",
        )

        position = self._log_position()
        self.clients["speller"].send("UNITY ONLINE")
        self._wait_for_log(
            "[CHECK] Sent Unity frontend command", position, self.timeout("decode_start_s"),
            "Unity online command sent",
        )

    @staticmethod
    def _wait_for_file_change(
        path: Path, old_mtime: int | None, timeout_s: float, description: str
    ) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if path.is_file() and (old_mtime is None or path.stat().st_mtime_ns != old_mtime):
                print(f"Created {description}: {path}")
                return
            time.sleep(0.2)
        raise OrchestratorError(f"Timed out waiting for {description}: {path}")

    def monitor(self, unity: subprocess.Popen) -> None:
        print("\nSession is ready. Press C in Unity to begin.")
        print("Close Unity or press Ctrl+C here to stop the automated session.\n")
        while unity.poll() is None:
            self._ensure_children_alive()
            time.sleep(0.5)
        print(f"Unity exited with code {unity.returncode}")

    def shutdown(self) -> None:
        if self.clients:
            print("Stopping module commands...")
        decoder = self.clients.get("decoder")
        if decoder is not None:
            try:
                decoder.send("STOP")
                decoder.send("CLOSE")
            except OSError:
                pass
        speller = self.clients.get("speller")
        if speller is not None:
            try:
                speller.send("STOP")
                speller.send("CLOSE")
            except OSError:
                pass
        for client in self.clients.values():
            client.close()
        self.clients.clear()

        deadline = time.monotonic() + self.timeout("shutdown_s")
        for item in reversed(self.processes):
            process = item.process
            if process.poll() is None:
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        process.kill()
            item.output_stream.close()
        self.processes.clear()
        print("Automated session stopped; only orchestrator-owned processes were cleaned up")

    def run(self) -> int:
        self.validate()
        self.describe()
        if self.dry_run:
            print("\nDry run complete; no processes were started")
            return 0

        unity: subprocess.Popen | None = None
        try:
            self.start_services()
            unity = self.launch_unity()
            self.wait_for_lsl_stream(
                str(self.cfg["streams"]["eeg"]), self.timeout("eeg_stream_s")
            )
            self.run_zero_training_sequence()
            self.monitor(unity)
            return 0
        except KeyboardInterrupt:
            print("\nStop requested")
            return 130
        finally:
            self.shutdown()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the cVEP Unity zero-training pipeline without modifying existing modules."
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument(
        "--dry-run", action="store_true", help="Validate and print the plan without starting anything."
    )
    parser.add_argument(
        "--skip-fit", action="store_true", help="Reuse the existing zero-training model file."
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        return SessionOrchestrator(
            args.config, dry_run=args.dry_run, skip_fit=args.skip_fit
        ).run()
    except OrchestratorError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
