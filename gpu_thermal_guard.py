r"""
NVIDIA Thermal Guard  v2.3 (2026-04-17)

The motherboard doesn't know when the GPU is hot - it only ramps case fans 
when the ambient case temperature rises, which is too late. By then the GPU
is already throttling. This tool watches GPU power draw and temperature
directly and forces motherboard fans to 100% when the GPU needs cooling.
GPU fans are never touched - the card's own BIOS curve handles those.

Modes:
  Default:      Monitor GPU temp, force fans when hot, release when cool
  --log FILE:   Background service - fans locked at 100%, output to log file
  --stress:     Stress test at current/specified power limit
  --auto-tune:  Find optimal power limit via 4-phase search

Usage:
    python gpu_thermal_guard.py
    python gpu_thermal_guard.py --power-limit 280
	python gpu_thermal_guard.py --power-limit 280 --log C:\logs\gpu.log
    python gpu_thermal_guard.py --stress
    python gpu_thermal_guard.py --auto-tune
    python gpu_thermal_guard.py --reset

Requires Administrator privileges.
"""

import subprocess
import signal
import time
import sys
import argparse
import ctypes
import threading
import queue
from pathlib import Path
from datetime import datetime

VERSION = "2.3"
BUILD_DATE = "2026-04-17"

# Fan control thresholds example ZOTAC Gaming GeForce RTX 3090 Trinity OC
# GPU core: throttles at 83C, keep under 78C
# Hotspot: typically 15-20C above core, concerning above 95C
# VRAM (GDDR6X): Micron TjMax 95C, NVIDIA throttles at 110C, keep under 90C
# Power: idle ~34W, transcoding ~177W, full stress 300W+
FANS_ON_POWER = 80   # Force fans when power draw exceeds this (preemptive)
FANS_ON_GPU   = 70   # Force fans when GPU core reaches this
FANS_ON_HOT   = 85   # Force fans when hotspot reaches this
FANS_ON_VRAM  = 80   # Force fans when VRAM junction reaches this
FANS_ON_FAN   = 60   # Force fans when GPU fan speed reaches this %
FANS_OFF_GPU  = 65   # Release when GPU core drops to this
FANS_OFF_HOT  = 80   # Release when hotspot drops to this
FANS_OFF_VRAM = 75   # Release when VRAM drops to this
FANS_OFF_FAN  = 60   # Release when GPU fan drops below this %
POWER_OFF_W   = 75   # Power must stay below this...
POWER_OFF_S   = 120  # ...for this many seconds before releasing

# Try to import psutil for CPU/network stats
try:
    import psutil
    _has_psutil = True
except ImportError:
    _has_psutil = False


# ---------------------------------------------------------------------------
# Globals for cleanup
# ---------------------------------------------------------------------------
_lhm_proc = None          # PowerShell process holding LHM open for mobo fans
_original_power_limit = None
_mobo_fans_forced = False
_shutdown_requested = False
_fancontrol_was_running = False


# ---------------------------------------------------------------------------
# Admin check
# ---------------------------------------------------------------------------
def check_admin():
    if sys.platform != "win32":
        import os
        return os.geteuid() == 0
    try:
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# NVML wrapper - single init, persistent handle, all monitoring via DLL
# ---------------------------------------------------------------------------
class NVMLMonitor:
    """Wraps nvml.dll for all GPU monitoring. Init once, call read methods."""

    # Throttle reason bitmasks
    THROTTLE_HW_THERMAL     = 0x0000000000000040
    THROTTLE_SW_THERMAL     = 0x0000000000000020
    THROTTLE_HW_POWER_BRAKE = 0x0000000000000080
    THROTTLE_SW_POWER_CAP   = 0x0000000000000004

    def __init__(self):
        self.nvml = None
        self.handle = None
        self.num_fans = 0
        self.gpu_index = 0
        self._ok = False

    def init(self, gpu_index=0):
        """Initialize NVML and get GPU handle. Returns True on success."""
        self.gpu_index = gpu_index
        try:
            self.nvml = ctypes.CDLL("nvml.dll")
            ret = self.nvml.nvmlInit_v2()
            if ret != 0:
                log(f"NVML init failed: error {ret}")
                return False

            # Check how many GPUs are present
            count = ctypes.c_uint()
            self.nvml.nvmlDeviceGetCount_v2(ctypes.byref(count))
            if gpu_index >= count.value:
                log(f"ERROR: GPU index {gpu_index} requested but only {count.value} GPU(s) found.")
                return False

            self.handle = ctypes.c_void_p()
            ret = self.nvml.nvmlDeviceGetHandleByIndex_v2(gpu_index, ctypes.byref(self.handle))
            if ret != 0:
                log(f"NVML get handle failed for GPU {gpu_index}: error {ret}")
                return False

            nf = ctypes.c_uint()
            ret = self.nvml.nvmlDeviceGetNumFans(self.handle, ctypes.byref(nf))
            self.num_fans = nf.value if ret == 0 else 0

            self._ok = True
            return True

        except Exception as e:
            log(f"NVML init error: {e}")
            return False

    def shutdown(self):
        if self.nvml and self._ok:
            try:
                self.nvml.nvmlShutdown()
            except Exception:
                pass
            self._ok = False

    @property
    def ok(self):
        return self._ok

    def get_gpu_name(self):
        buf = ctypes.create_string_buffer(256)
        ret = self.nvml.nvmlDeviceGetName(self.handle, buf, 256)
        return buf.value.decode() if ret == 0 else "Unknown GPU"

    def get_temp(self):
        """GPU core temperature in C."""
        t = ctypes.c_uint()
        ret = self.nvml.nvmlDeviceGetTemperature(self.handle, 0, ctypes.byref(t))
        return t.value if ret == 0 else 0

    def get_fan_speeds(self):
        """Per-fan speed percentages. Returns list of ints."""
        speeds = []
        for i in range(self.num_fans):
            s = ctypes.c_uint()
            ret = self.nvml.nvmlDeviceGetFanSpeed_v2(self.handle, i, ctypes.byref(s))
            speeds.append(s.value if ret == 0 else 0)
        return speeds

    def get_power(self):
        """Current power draw in watts."""
        mw = ctypes.c_uint()
        ret = self.nvml.nvmlDeviceGetPowerUsage(self.handle, ctypes.byref(mw))
        return mw.value / 1000.0 if ret == 0 else 0.0

    def get_power_limit(self):
        """Current power limit in watts."""
        mw = ctypes.c_uint()
        ret = self.nvml.nvmlDeviceGetPowerManagementLimit(self.handle, ctypes.byref(mw))
        return mw.value / 1000.0 if ret == 0 else 0.0

    def get_default_power_limit(self):
        """Factory default power limit in watts."""
        mw = ctypes.c_uint()
        ret = self.nvml.nvmlDeviceGetPowerManagementDefaultLimit(self.handle, ctypes.byref(mw))
        return mw.value / 1000.0 if ret == 0 else None

    def set_power_limit(self, watts):
        """Set power limit. Returns True on success."""
        mw = int(watts * 1000)
        ret = self.nvml.nvmlDeviceSetPowerManagementLimit(self.handle, mw)
        return ret == 0

    def get_clock(self):
        """Current graphics clock in MHz."""
        mhz = ctypes.c_uint()
        ret = self.nvml.nvmlDeviceGetClockInfo(self.handle, 0, ctypes.byref(mhz))
        return mhz.value if ret == 0 else 0

    def get_max_clock(self):
        """Max graphics clock in MHz."""
        mhz = ctypes.c_uint()
        ret = self.nvml.nvmlDeviceGetMaxClockInfo(self.handle, 0, ctypes.byref(mhz))
        return mhz.value if ret == 0 else 0

    def get_utilization(self):
        """Returns (gpu_util%, mem_util%)."""
        class Util(ctypes.Structure):
            _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]
        u = Util()
        ret = self.nvml.nvmlDeviceGetUtilizationRates(self.handle, ctypes.byref(u))
        return (u.gpu, u.memory) if ret == 0 else (0, 0)

    def get_memory(self):
        """Returns (used_mb, total_mb)."""
        class MemInfo(ctypes.Structure):
            _fields_ = [("total", ctypes.c_ulonglong),
                        ("free", ctypes.c_ulonglong),
                        ("used", ctypes.c_ulonglong)]
        m = MemInfo()
        ret = self.nvml.nvmlDeviceGetMemoryInfo(self.handle, ctypes.byref(m))
        if ret == 0:
            return (m.used // (1024 * 1024), m.total // (1024 * 1024))
        return (0, 0)

    def get_pstate(self):
        """Performance state (0-15)."""
        ps = ctypes.c_uint()
        ret = self.nvml.nvmlDeviceGetPerformanceState(self.handle, ctypes.byref(ps))
        return f"P{ps.value}" if ret == 0 else "N/A"

    def get_pcie_link(self):
        """Returns (gen, width) or (None, None)."""
        gen = ctypes.c_uint()
        width = ctypes.c_uint()
        r1 = self.nvml.nvmlDeviceGetCurrPcieLinkGeneration(self.handle, ctypes.byref(gen))
        r2 = self.nvml.nvmlDeviceGetCurrPcieLinkWidth(self.handle, ctypes.byref(width))
        g = gen.value if r1 == 0 else None
        w = width.value if r2 == 0 else None
        return (g, w)

    def get_encoder_util(self):
        """Encoder utilization %."""
        util = ctypes.c_uint()
        period = ctypes.c_uint()
        ret = self.nvml.nvmlDeviceGetEncoderUtilization(
            self.handle, ctypes.byref(util), ctypes.byref(period))
        return util.value if ret == 0 else None

    def get_decoder_util(self):
        """Decoder utilization %."""
        util = ctypes.c_uint()
        period = ctypes.c_uint()
        ret = self.nvml.nvmlDeviceGetDecoderUtilization(
            self.handle, ctypes.byref(util), ctypes.byref(period))
        return util.value if ret == 0 else None

    def get_throttle_reasons(self):
        """Returns list of active throttle reason strings."""
        reasons_bits = ctypes.c_ulonglong()
        ret = self.nvml.nvmlDeviceGetCurrentClocksThrottleReasons(
            self.handle, ctypes.byref(reasons_bits))
        if ret != 0:
            return []

        bits = reasons_bits.value
        reasons = []
        if bits & self.THROTTLE_HW_THERMAL:
            reasons.append("HW Thermal")
        if bits & self.THROTTLE_SW_THERMAL:
            reasons.append("SW Thermal")
        if bits & self.THROTTLE_HW_POWER_BRAKE:
            reasons.append("HW Power Brake")
        if bits & self.THROTTLE_SW_POWER_CAP:
            reasons.append("SW Power Cap")
        return reasons

    def set_fan_speed(self, fan_idx, speed_pct):
        return self.nvml.nvmlDeviceSetFanSpeed_v2(self.handle, fan_idx, speed_pct) == 0

    def reset_fan(self, fan_idx):
        return self.nvml.nvmlDeviceSetDefaultFanSpeed_v2(self.handle, fan_idx) == 0

    def set_all_fans(self, speed_pct):
        """Set all GPU fans. Returns count set."""
        count = 0
        for i in range(self.num_fans):
            if self.set_fan_speed(i, speed_pct):
                count += 1
        return count

    def reset_all_fans(self):
        for i in range(self.num_fans):
            self.reset_fan(i)

    def get_all_stats(self):
        """Single call to gather everything for the monitoring loop."""
        gpu_util, mem_util = self.get_utilization()
        mem_used, mem_total = self.get_memory()
        pcie_gen, pcie_width = self.get_pcie_link()
        fan_speeds = self.get_fan_speeds()

        return {
            "temp_c": self.get_temp(),
            "fan_speeds": fan_speeds,
            "fan_pct": sum(fan_speeds) // len(fan_speeds) if fan_speeds else 0,
            "power_w": self.get_power(),
            "power_limit_w": self.get_power_limit(),
            "clock_mhz": self.get_clock(),
            "gpu_util_pct": gpu_util,
            "mem_used_mb": mem_used,
            "mem_total_mb": mem_total,
            "pcie_gen": pcie_gen,
            "pcie_width": pcie_width,
            "enc_util": self.get_encoder_util(),
            "dec_util": self.get_decoder_util(),
            "vram_temp_c": None,   # filled by NVAPI
            "hotspot_c": None,     # filled by NVAPI
        }


# Global NVML monitor instance
_nvml = NVMLMonitor()


# ---------------------------------------------------------------------------
# NVAPI - VRAM junction + hotspot temps (undocumented, consumer cards only)
# ---------------------------------------------------------------------------
_nvapi_gpu_handle = None
_nvapi_thermal_fn = None
_nvapi_available = False


def _init_nvapi_thermal():
    """Initialize NVAPI for reading VRAM junction + hotspot temperatures.
    Uses undocumented NvAPI_GPU_ThermalGetSensors (0x65FE3AAD).
    Struct: 168 bytes, version 2, mask 0x3FF, temps at dword[10..19] in 1/256 C.
    Sensor mapping (RTX 3090 Zotac Trinity): 0=core, 1=hotspot, 9=VRAM junction."""
    global _nvapi_gpu_handle, _nvapi_thermal_fn, _nvapi_available

    if sys.platform != "win32":
        return False

    try:
        nvapi = ctypes.WinDLL("nvapi64.dll")
        qi = nvapi.nvapi_QueryInterface
        qi.restype = ctypes.c_void_p
        qi.argtypes = [ctypes.c_uint]

        init_fn = ctypes.CFUNCTYPE(ctypes.c_int)(qi(0x0150E828))
        if init_fn() != 0:
            return False

        handles = (ctypes.c_void_p * 64)()
        count = ctypes.c_uint32(0)
        enum_fn = ctypes.CFUNCTYPE(
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p * 64),
            ctypes.POINTER(ctypes.c_uint32)
        )(qi(0xE5AC921F))
        if enum_fn(ctypes.byref(handles), ctypes.byref(count)) != 0:
            return False

        _nvapi_gpu_handle = handles[_nvml.gpu_index]

        func_ptr = qi(0x65FE3AAD)
        if not func_ptr:
            return False
        _nvapi_thermal_fn = ctypes.CFUNCTYPE(
            ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p
        )(func_ptr)

        temps = _read_nvapi_temps()
        if temps is not None:
            _nvapi_available = True
            return True
        return False

    except Exception as e:
        log(f"NVAPI thermal init failed: {e}")
        return False


def _read_nvapi_temps():
    """Read all thermal sensors via NVAPI. Returns dict {index: temp_c} or None."""
    if _nvapi_thermal_fn is None or _nvapi_gpu_handle is None:
        return None

    try:
        buf = (ctypes.c_uint32 * 42)()  # 168 bytes
        buf[0] = 168 | (2 << 16)        # version
        buf[1] = 0x3FF                   # mask: 10 sensors

        ret = _nvapi_thermal_fn(_nvapi_gpu_handle, ctypes.byref(buf))
        if ret != 0:
            return None

        temps = {}
        for i in range(10):
            raw = ctypes.c_int32(buf[10 + i]).value
            if raw != 0:
                temps[i] = raw / 256.0
        return temps

    except Exception:
        return None


def apply_nvapi_temps(stats):
    """Add VRAM junction and hotspot temps to a stats dict."""
    if not _nvapi_available:
        return
    temps = _read_nvapi_temps()
    if not temps:
        return
    if 9 in temps:
        stats["vram_temp_c"] = int(round(temps[9]))
    if 1 in temps:
        stats["hotspot_c"] = int(round(temps[1]))


# ---------------------------------------------------------------------------
# Motherboard fan control via LibreHardwareMonitor
# ---------------------------------------------------------------------------
def _find_lhm_dll():
    candidates = [
        Path(r"C:\Program Files (x86)\FanControl\LibreHardwareMonitorLib.dll"),
        Path(r"C:\Program Files\FanControl\LibreHardwareMonitorLib.dll"),
        Path.home() / "AppData" / "Local" / "Programs" / "FanControl" / "LibreHardwareMonitorLib.dll",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return None


def _is_fancontrol_running():
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq FanControl.exe", "/NH"],
            capture_output=True, text=True, timeout=5
        )
        return "FanControl.exe" in r.stdout
    except Exception:
        return False


def _stop_fancontrol():
    try:
        subprocess.run(["taskkill", "/IM", "FanControl.exe", "/F"],
                        capture_output=True, timeout=10)
        time.sleep(3)
        return True
    except Exception:
        return False


def _find_fancontrol_exe():
    candidates = [
        Path(r"C:\Program Files (x86)\FanControl\FanControl.exe"),
        Path(r"C:\Program Files\FanControl\FanControl.exe"),
        Path.home() / "AppData" / "Local" / "Programs" / "FanControl" / "FanControl.exe",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return None


def set_mobo_fans(speed_pct):
    """Set motherboard fans via LHM. Returns a long-running PowerShell process."""
    if sys.platform != "win32":
        log("Motherboard fan control only supported on Windows.")
        return None

    lhm_dll = _find_lhm_dll()
    if not lhm_dll:
        log("LibreHardwareMonitorLib.dll not found. Is FanControl installed?")
        return None

    global _fancontrol_was_running
    _fancontrol_was_running = _is_fancontrol_running()
    if _fancontrol_was_running:
        log("Stopping FanControl for exclusive SuperIO access...")
        _stop_fancontrol()

    ps_script = f'''
$ErrorActionPreference = "Stop"
Add-Type -Path "{lhm_dll}"
$computer = New-Object LibreHardwareMonitor.Hardware.Computer
$computer.IsMotherboardEnabled = $true
$computer.IsControllerEnabled = $true
$computer.Open()

$fanCount = 0
foreach ($hw in $computer.Hardware) {{
    $hw.Update()
    foreach ($sub in $hw.SubHardware) {{
        $sub.Update()
        foreach ($sensor in $sub.Sensors) {{
            if ($sensor.SensorType -eq [LibreHardwareMonitor.Hardware.SensorType]::Control) {{
                $sensor.Control.SetSoftware({speed_pct})
                $fanCount++
                Write-Host "  Fan set to {speed_pct}%: $($sensor.Name) on $($sub.Name)"
            }}
        }}
    }}
}}

Write-Host "FANS_SET:$fanCount"
while ($true) {{ Start-Sleep -Seconds 60 }}
'''

    try:
        proc = subprocess.Popen(
            ["powershell", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )

        q = queue.Queue()

        def _reader(pipe, q):
            for line in pipe:
                q.put(line)
            q.put(None)

        t = threading.Thread(target=_reader, args=(proc.stdout, q), daemon=True)
        t.start()

        fan_count = 0
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                line = q.get(timeout=0.5)
                if line is None:
                    break
                line = line.strip()
                if line:
                    log(line)
                if line.startswith("FANS_SET:"):
                    fan_count = int(line.split(":")[1])
                elif line.startswith("ERROR:"):
                    log(f"LHM error: {line}")
                    return None
            except queue.Empty:
                pass
            if fan_count > 0:
                break

        if fan_count > 0:
            log(f"{fan_count} motherboard fan(s) set to {speed_pct}%.")
            return proc
        else:
            log("WARNING: Could not confirm motherboard fans were set.")
            if proc.poll() is not None:
                err = proc.stderr.read()
                if err:
                    log(f"PowerShell error: {err[:500]}")
            return proc

    except Exception as e:
        log(f"Failed to set mobo fans: {e}")
        return None


def release_mobo_fans(proc):
    """Kill the LHM holder process. EC takes back fan control automatically."""
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        log("LHM process terminated - motherboard fans returning to BIOS curves.")
    else:
        log("LHM process already exited.")

    time.sleep(2)

    global _fancontrol_was_running
    if _fancontrol_was_running:
        fc_exe = _find_fancontrol_exe()
        if fc_exe:
            try:
                subprocess.Popen([fc_exe], creationflags=0x00000008)
                log("FanControl restarted.")
            except Exception:
                log("Could not restart FanControl - start it manually.")
        else:
            log("FanControl exe not found - start it manually.")


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
_log_file = None


def log(msg):
    ts = datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    if _log_file:
        try:
            _log_file.write(line + "\n")
            _log_file.flush()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# System stats (CPU / Network)
# ---------------------------------------------------------------------------
_last_net_bytes = None
_last_net_time = None


def get_system_stats():
    global _last_net_bytes, _last_net_time
    if not _has_psutil:
        return None

    cpu_pct = psutil.cpu_percent(interval=None)
    net = psutil.net_io_counters()
    now = time.time()
    net_mbps = None

    if _last_net_bytes is not None and _last_net_time is not None:
        dt = now - _last_net_time
        if dt > 0:
            total_bytes = (net.bytes_sent + net.bytes_recv) - _last_net_bytes
            net_mbps = (total_bytes * 8) / (dt * 1_000_000)

    _last_net_bytes = net.bytes_sent + net.bytes_recv
    _last_net_time = now
    return {"cpu_pct": cpu_pct, "net_mbps": net_mbps}


# ---------------------------------------------------------------------------
# Status display
# ---------------------------------------------------------------------------
def log_status(stats, throttle):
    """Print a compact status line. All fields always present for stable columns."""
    # Throttle: 2-letter codes
    thr_codes = {
        "HW Thermal": "HT",
        "SW Thermal": "ST",
        "HW Power Brake": "PB",
        "SW Power Cap": "PC",
    }
    thr = ",".join(thr_codes.get(r, r[:2]) for r in throttle) if throttle else "--"

    # Temps
    vram = stats.get("vram_temp_c")
    vram_str = f"{vram}C" if vram is not None else "--C"

    hotspot = stats.get("hotspot_c")
    hot_str = f"{hotspot}C" if hotspot is not None else "--C"

    # Per-fan speeds
    fan_speeds = stats.get("fan_speeds", [])
    if len(fan_speeds) == 2:
        fan_str = f"{fan_speeds[0]:>3}/{fan_speeds[1]:>3}%"
    elif len(fan_speeds) == 1:
        fan_str = f"{fan_speeds[0]:>3}%"
    else:
        fan_str = f"{stats.get('fan_pct', 0):>3}%"

    # VRAM usage
    vram_used_gb = stats["mem_used_mb"] / 1024
    vram_total_gb = stats["mem_total_mb"] / 1024

    # Encoder/Decoder utilization
    enc_u = stats.get("enc_util")
    dec_u = stats.get("dec_util")
    enc_str = f"{enc_u}%" if enc_u is not None else "--%"
    dec_str = f"{dec_u}%" if dec_u is not None else "--%"

    # PCIe
    pcie_str = f"Gen{stats.get('pcie_gen', '?')}x{stats.get('pcie_width', '?')}"

    # CPU only (no network)
    cpu_str = ""
    sys_stats = get_system_stats()
    if sys_stats:
        cpu_str = f" CPU:{sys_stats['cpu_pct']:>3.0f}%"

    line = (
        f"GPU:{stats['temp_c']:>3}C"
        f" Hot:{hot_str:>4}"
        f" VRAM:{vram_str:>4}"
        f" Fan:{fan_str}"
        f" {stats['power_w']:>4.0f}/{stats['power_limit_w']:.0f}W"
        f" {stats['clock_mhz']:>4}MHz"
        f" GPU:{stats['gpu_util_pct']:>3}%"
        f" VRAM:{vram_used_gb:>4.1f}/{vram_total_gb:.0f}GB"
        f" Enc:{enc_str:>4}"
        f" Dec:{dec_str:>4}"
        f" Thr:{thr}"
        f" {pcie_str}"
        f"{cpu_str}"
    )
    print(line, flush=True)
    if _log_file:
        try:
            ts = datetime.now().strftime("%H:%M:%S")
            _log_file.write(f"[{ts}] {line}\n")
            _log_file.flush()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Signal handling
# ---------------------------------------------------------------------------
def _signal_handler(signum, frame):
    global _shutdown_requested
    _shutdown_requested = True
    log(f"Shutdown signal received ({signal.Signals(signum).name}). Cleaning up...")


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def run_manager(args):
    global _lhm_proc, _original_power_limit, _shutdown_requested, _mobo_fans_forced

    # --- Initialize NVML ---
    if not _nvml.init(args.gpu):
        log("ERROR: NVML init failed. Is the NVIDIA driver installed?")
        return 1

    # --- Startup banner ---
    gpu_name = _nvml.get_gpu_name()
    stats = _nvml.get_all_stats()

    log("=" * 70)
    log(f"GPU THERMAL GUARD v{VERSION} ({BUILD_DATE})")
    log("=" * 70)

    # Initialize NVAPI for VRAM temp
    if _init_nvapi_thermal():
        apply_nvapi_temps(stats)
        vram_t = stats.get("vram_temp_c")
        hot_t = stats.get("hotspot_c")
        parts = []
        if vram_t: parts.append(f"VRAM: {vram_t}C")
        if hot_t: parts.append(f"Hotspot: {hot_t}C")
        log(f"NVAPI:         OK ({', '.join(parts)})" if parts else "NVAPI:         OK")
    else:
        log(f"NVAPI:         Not available (VRAM temp will show N/A)")

    log(f"NVML:          OK ({_nvml.num_fans} GPU fans detected)")

    if _has_psutil:
        log(f"psutil:        OK (CPU + network monitoring)")
        psutil.cpu_percent(interval=None)
        get_system_stats()
    else:
        log(f"psutil:        Not installed (pip install psutil for CPU/network)")

    log(f"GPU:           [{_nvml.gpu_index}] {gpu_name}")
    log(f"Current state: {stats['temp_c']}C | Fan {stats['fan_pct']}% | "
        f"{stats['power_w']:.0f}W | {stats['clock_mhz']}MHz")

    if args.duration:
        log(f"Will run for:  {args.duration}s ({args.duration // 60}m)")
    else:
        log(f"Will run until stopped (Ctrl+C / taskkill / Task Scheduler)")

    if args.stop_file:
        log(f"Stop file:     {args.stop_file}")

    # --- Save original power limit (for display only) ---
    _original_power_limit = _nvml.get_power_limit()

    # --- Check fan state at startup ---
    log("")
    fan_speeds = stats.get("fan_speeds", [])
    max_fan = max(fan_speeds) if fan_speeds else 0
    hot = stats.get("hotspot_c") or 0
    vram = stats.get("vram_temp_c") or 0

    # Check all triggers
    power = stats["power_w"]
    reasons = []
    if power >= FANS_ON_POWER:
        reasons.append(f"Pwr:{power:.0f}>={FANS_ON_POWER}W")
    if stats['temp_c'] >= FANS_ON_GPU:
        reasons.append(f"GPU:{stats['temp_c']}>={FANS_ON_GPU}C")
    if hot >= FANS_ON_HOT:
        reasons.append(f"Hot:{hot}>={FANS_ON_HOT}C")
    if vram >= FANS_ON_VRAM:
        reasons.append(f"VRAM:{vram}>={FANS_ON_VRAM}C")
    if max_fan >= FANS_ON_FAN:
        reasons.append(f"GPUFan:{max_fan}%>={FANS_ON_FAN}%")

    if reasons:
        log(f"Threshold - {', '.join(reasons)} - forcing mobo fans to 100%")
        _force_all_fans(args)
    else:
        log(f"GPU:{stats['temp_c']}C Hot:{hot}C VRAM:{vram}C Pwr:{power:.0f}W Fan:{max_fan}% - below thresholds, watching")

    log("")
    log(f"Monitoring every {args.interval}s (NVML + NVAPI, zero subprocess overhead)")
    log(f"Fans ON:  Pwr>={FANS_ON_POWER}W  GPU>={FANS_ON_GPU}C  Hot>={FANS_ON_HOT}C  VRAM>={FANS_ON_VRAM}C  Fan>={FANS_ON_FAN}%")
    log(f"Fans OFF: Pwr<{POWER_OFF_W}W for {POWER_OFF_S}s  GPU<={FANS_OFF_GPU}C  Hot<={FANS_OFF_HOT}C  VRAM<={FANS_OFF_VRAM}C  Fan<{FANS_OFF_FAN}%")
    if args.log:
        log(f"Logging to: {args.log}")
    log("-" * 70)

    # --- Main monitoring loop ---
    start_time = time.time()
    sample_count = 0
    power_low_since = None  # when power first dropped below POWER_OFF_W

    while not _shutdown_requested:
        if args.duration:
            if time.time() - start_time >= args.duration:
                log(f"Duration reached ({args.duration}s). Shutting down.")
                break

        if args.stop_file and Path(args.stop_file).exists():
            log(f"Stop file detected: {args.stop_file}")
            try:
                Path(args.stop_file).unlink()
            except Exception:
                pass
            break

        stats = _nvml.get_all_stats()
        apply_nvapi_temps(stats)

        # --- Fan control ---
        gpu_t = stats["temp_c"]
        hot_t = stats.get("hotspot_c") or 0
        vram_t = stats.get("vram_temp_c") or 0
        power_w = stats["power_w"]
        fan_speeds = stats.get("fan_speeds", [])
        max_fan = max(fan_speeds) if fan_speeds else 0

        if not _mobo_fans_forced:
            # ANY trigger -> force mobo fans
            reasons = []
            if power_w >= FANS_ON_POWER:
                reasons.append(f"Pwr:{power_w:.0f}>={FANS_ON_POWER}W")
            if gpu_t >= FANS_ON_GPU:
                reasons.append(f"GPU:{gpu_t}>={FANS_ON_GPU}C")
            if hot_t >= FANS_ON_HOT:
                reasons.append(f"Hot:{hot_t}>={FANS_ON_HOT}C")
            if vram_t >= FANS_ON_VRAM:
                reasons.append(f"VRAM:{vram_t}>={FANS_ON_VRAM}C")
            if max_fan >= FANS_ON_FAN:
                reasons.append(f"Fan:{max_fan}>={FANS_ON_FAN}%")
            if reasons:
                log(f"Threshold - {', '.join(reasons)} - forcing mobo fans to 100%")
                _force_all_fans(args)
                power_low_since = None  # reset hold timer

        else:
            # Check if power has dropped - start/continue 2-min hold timer
            if power_w >= POWER_OFF_W:
                # Power still high - reset timer
                if power_low_since is not None:
                    power_low_since = None
            else:
                # Power is low - start timer if not already running
                if power_low_since is None:
                    power_low_since = time.time()

            # Check temps (always, regardless of timer)
            temps_cool = (gpu_t <= FANS_OFF_GPU
                          and (hot_t <= FANS_OFF_HOT or hot_t == 0)
                          and (vram_t <= FANS_OFF_VRAM or vram_t == 0)
                          and max_fan < FANS_OFF_FAN)

            # Release only when: power held low for 2 min AND temps are cool
            if temps_cool and power_low_since is not None:
                hold_elapsed = int(time.time() - power_low_since)
                if hold_elapsed >= POWER_OFF_S:
                    log(f"All clear (GPU:{gpu_t}C Hot:{hot_t}C VRAM:{vram_t}C "
                        f"Pwr:{power_w:.0f}W <{POWER_OFF_W}W for {hold_elapsed}s) - releasing fans")
                    _release_all_fans()
                    power_low_since = None

            # Temps still high - keep fans on regardless of power/timer
            elif not temps_cool and power_low_since is not None:
                # Timer is running but temps haven't dropped - that's fine, keep waiting
                pass

        throttle = _nvml.get_throttle_reasons()
        log_status(stats, throttle)
        sample_count += 1

        if sample_count % 20 == 0:
            log("-" * 70)

        for _ in range(args.interval):
            if _shutdown_requested:
                break
            time.sleep(1)

    return 0


def _force_all_fans(args):
    """Force motherboard fans to 100%. GPU fans are left to the card's own BIOS curve."""
    global _mobo_fans_forced, _lhm_proc

    if _lhm_proc is None or _lhm_proc.poll() is not None:
        _lhm_proc = set_mobo_fans(100)
    _mobo_fans_forced = True


def _release_all_fans():
    """Release motherboard fans back to BIOS/FanControl curves."""
    global _mobo_fans_forced, _lhm_proc

    if _lhm_proc:
        release_mobo_fans(_lhm_proc)
        _lhm_proc = None
    _mobo_fans_forced = False
    log("  Motherboard fans released to auto.")


def cleanup(args):
    """Restore everything to pre-run state."""
    global _lhm_proc, _original_power_limit, _mobo_fans_forced

    log("")
    log("=" * 70)
    log("CLEANING UP")
    log("=" * 70)

    # --- Cooldown ---
    temp = _nvml.get_temp() if _nvml.ok else 0
    if temp > 50:
        log(f"GPU at {temp}C - holding fans at 100% while cooling...")
        log(f"(Press Ctrl+C again to skip cooldown)")
        # Restore default SIGINT so Ctrl+C raises KeyboardInterrupt
        signal.signal(signal.SIGINT, signal.default_int_handler)
        cooldown_start = time.time()
        try:
            while time.time() - cooldown_start < 120:
                t = _nvml.get_temp() if _nvml.ok else 0
                if t <= 45 or t == 0:
                    break
                elapsed = int(time.time() - cooldown_start)
                print(f"\r  Cooling: {t}C (target <=45C, {elapsed}s)  ", end="", flush=True)
                time.sleep(3)
        except KeyboardInterrupt:
            pass
        print("\n  Cooldown done.")

    # --- Release motherboard fans ---
    if _lhm_proc:
        log("Releasing motherboard fan control (returning to BIOS curves)...")
        release_mobo_fans(_lhm_proc)
        _lhm_proc = None
    _mobo_fans_forced = False

    _nvml.shutdown()
    log("Cleanup complete.")


def reset_all(gpu_index=0):
    """Manual reset: restore power limit and release fan control."""
    log("Resetting everything to defaults...")

    if _nvml.init(gpu_index):
        default_pl = _nvml.get_default_power_limit()
        if default_pl:
            if _nvml.set_power_limit(default_pl):
                log(f"Power limit reset to {default_pl:.0f}W")
            else:
                log("Failed to reset power limit.")
        _nvml.shutdown()
    else:
        log("NVML unavailable, trying nvidia-smi...")
        try:
            r = subprocess.run(
                ["nvidia-smi", "--query-gpu=power.default_limit",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5
            )
            default_pl = float(r.stdout.strip())
            subprocess.run(["nvidia-smi", "-pl", str(int(default_pl))],
                           capture_output=True, timeout=5)
            log(f"Power limit reset to {default_pl:.0f}W")
        except Exception:
            log("Failed to reset power limit.")

    try:
        subprocess.run(
            ["powershell", "-Command",
             "Get-Process powershell | Where-Object {$_.CommandLine -match 'LibreHardwareMonitor'} "
             "| Stop-Process -Force -ErrorAction SilentlyContinue"],
            capture_output=True, timeout=10
        )
    except Exception:
        pass

    fc = _find_fancontrol_exe()
    if fc:
        try:
            subprocess.Popen([fc], creationflags=0x00000008)
            log("FanControl restarted.")
        except Exception:
            log("Could not restart FanControl.")

    log("Reset complete.")


# ---------------------------------------------------------------------------
# Stress test - PyTorch matmul burn loop
# ---------------------------------------------------------------------------
def check_pytorch():
    """Check if PyTorch with CUDA is available."""
    try:
        result = subprocess.run(
            [sys.executable, "-c", "import torch; print(torch.cuda.is_available())"],
            capture_output=True, text=True, timeout=10
        )
        return "True" in result.stdout
    except Exception:
        return False


def start_stress():
    """Start a GPU stress load using PyTorch matmul. Returns subprocess or None."""
    stress_script = '''
import torch
import time
device = torch.device("cuda")
print("Stress load started on GPU via PyTorch", flush=True)
a = torch.randn(4096, 4096, device=device)
b = torch.randn(4096, 4096, device=device)
while True:
    c = torch.matmul(a, b)
    torch.cuda.synchronize()
'''
    try:
        proc = subprocess.Popen(
            [sys.executable, "-c", stress_script],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        time.sleep(3)
        if proc.poll() is None:
            return proc
        else:
            err = proc.stderr.read().decode()[:300]
            log(f"Stress process died: {err}")
            return None
    except Exception as e:
        log(f"Failed to start stress: {e}")
        return None


def stop_stress(proc):
    """Stop the stress process."""
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


# ---------------------------------------------------------------------------
# Monitoring round - collect samples for a duration
# ---------------------------------------------------------------------------
def run_round(duration, interval):
    """Run a monitoring round with NVML+NVAPI. Returns (samples, thermal_throttled, thermal_count)."""
    samples = []
    thermal_throttled = False
    thermal_count = 0
    start_time = time.time()

    while not _shutdown_requested:
        elapsed = int(time.time() - start_time)
        if elapsed >= duration:
            break

        stats = _nvml.get_all_stats()
        apply_nvapi_temps(stats)
        throttle = _nvml.get_throttle_reasons()

        thermal_reasons = [r for r in throttle if "Thermal" in r]
        if thermal_reasons:
            thermal_count += 1
            if elapsed >= 30:  # ignore warmup
                thermal_throttled = True

        samples.append(stats)
        log_status(stats, throttle)

        if len(samples) % 20 == 0:
            log("-" * 70)

        time.sleep(interval)

    return samples, thermal_throttled, thermal_count


def wait_for_cooldown(target=50, timeout=120):
    """Wait for GPU to cool down between probes."""
    _nvml.set_power_limit(100)  # minimize heat generation
    log(f"Cooling to {target}C...")
    start = time.time()
    while time.time() - start < timeout:
        t = _nvml.get_temp()
        if t <= target:
            elapsed = int(time.time() - start)
            log(f"  {t}C reached in {elapsed}s")
            return True
        print(".", end="", flush=True)
        time.sleep(5)
    t = _nvml.get_temp()
    log(f"  Timeout at {t}C")
    return False


def summarize_round(samples, power_limit):
    """Analyze samples from a round. Returns result dict."""
    if not samples:
        return None
    tail = max(1, len(samples) // 3)
    return {
        "power_limit": power_limit,
        "peak_temp": max(s["temp_c"] for s in samples),
        "steady_temp": sum(s["temp_c"] for s in samples[-tail:]) / tail,
        "steady_clock": sum(s["clock_mhz"] for s in samples[-tail:]) / tail,
        "peak_hotspot": max(s.get("hotspot_c") or 0 for s in samples),
        "peak_vram": max(s.get("vram_temp_c") or 0 for s in samples),
    }


# ---------------------------------------------------------------------------
# Stress test mode - run at current or specified power limit
# ---------------------------------------------------------------------------
def run_stress_test(args):
    """Run a stress test for --duration seconds (default 300)."""
    duration = args.duration or 300

    if not check_pytorch():
        log("ERROR: PyTorch with CUDA not available.")
        log("Install: pip install torch --index-url https://download.pytorch.org/whl/cu124")
        return

    idle_temp = _nvml.get_temp()
    log(f"Idle temp: {idle_temp}C")
    log(f"Starting stress test for {duration}s ({duration // 60}m)...")
    log("")

    stress_proc = start_stress()
    if not stress_proc:
        log("ERROR: Could not start stress load.")
        return

    log("Stress load active (PyTorch 4096x4096 matmul)")
    log("-" * 70)

    try:
        samples, thermal_throttled, thermal_count = run_round(duration, args.interval)
    finally:
        stop_stress(stress_proc)

    if not samples:
        log("No samples collected.")
        return

    # Summary
    result = summarize_round(samples, _nvml.get_power_limit())
    peak_power = max(s["power_w"] for s in samples)

    log("")
    log("=" * 70)
    log("STRESS TEST RESULTS")
    log("=" * 70)
    log(f"Duration:        {duration}s ({len(samples)} samples)")
    log(f"Idle temp:       {idle_temp}C")
    log(f"Peak GPU temp:   {result['peak_temp']}C")
    log(f"Steady GPU temp: {result['steady_temp']:.0f}C")
    log(f"Peak hotspot:    {result['peak_hotspot']}C")
    log(f"Peak VRAM:       {result['peak_vram']}C")
    log(f"Peak power:      {peak_power:.0f}W")
    log(f"Steady clock:    {result['steady_clock']:.0f}MHz")
    log(f"Thermal events:  {thermal_count}")
    log("")

    if result['peak_temp'] < 75:
        log("EXCELLENT: Well below throttle temps. No repaste needed.")
    elif result['peak_temp'] < 80:
        log("GOOD: Healthy temps under full load.")
    elif result['peak_temp'] < 83:
        log("WARM: Getting close to throttle point. Consider repaste.")
    else:
        log("HOT: GPU hit throttle temperature! Repaste/repad recommended.")

    if thermal_count > 0:
        log(f"WARNING: {thermal_count} thermal throttle events detected.")
    else:
        log("No throttling detected.")


# ---------------------------------------------------------------------------
# Auto-tune mode - find highest stable power limit
# ---------------------------------------------------------------------------
def run_auto_tune(args):
    """4-phase search for optimal power limit.
    Phase 1: Coarse  - step down by 50W until pass
    Phase 2: Medium  - step up by 15W until fail
    Phase 3: Fine    - step down by 5W until pass
    Phase 4: Precise - step up by 1W until fail
    Final:   Stability test at highest passing level
    """
    start_power = args.start_power or int(_nvml.get_default_power_limit() or 350)
    min_power = args.min_power or 200
    max_temp = args.max_temp or 80
    stable_duration = args.stable_duration or 300

    if not check_pytorch():
        log("ERROR: PyTorch with CUDA not available.")
        log("Install: pip install torch --index-url https://download.pytorch.org/whl/cu124")
        return None

    log("")
    log("=" * 70)
    log("AUTO-TUNE MODE (4-phase search)")
    log("=" * 70)
    log(f"  Starting power:   {start_power}W")
    log(f"  Phase 1: -50W steps (60s probes)")
    log(f"  Phase 2: +15W steps (90s probes)")
    log(f"  Phase 3:  -5W steps (90s probes)")
    log(f"  Phase 4:  +1W steps (120s probes)")
    log(f"  Stability test:   {stable_duration}s ({stable_duration // 60}m)")
    log(f"  Max temp:         {max_temp}C")
    log(f"  Min power:        {min_power}W")
    log("")

    stress_proc = start_stress()
    if not stress_proc:
        log("ERROR: Could not start stress load.")
        return None

    log("Stress load active")
    all_results = []

    def probe(pl, duration):
        """Test a power level. Returns (passed, result)."""
        log("")
        log(f"{'*' * 50}")
        log(f"  TESTING: {pl}W ({duration}s)")
        log(f"{'*' * 50}")

        _nvml.set_power_limit(pl)
        time.sleep(3)

        samples, throttled, thermal_count = run_round(duration, args.interval)
        if not samples:
            return None, None

        result = summarize_round(samples, pl)
        result["thermal_throttled"] = throttled
        result["thermal_count"] = thermal_count

        passed = not throttled and result["peak_temp"] < max_temp
        status = "PASSED" if passed else "FAILED"
        reason = ""
        if not passed:
            reason = f" (thermal throttle)" if throttled else f" (peak {result['peak_temp']}C >= {max_temp}C)"

        log(f"  {pl}W: peak {result['peak_temp']}C, steady {result['steady_temp']:.0f}C, "
            f"clock {result['steady_clock']:.0f}MHz -> {status}{reason}")

        return passed, result

    try:
        # =================================================================
        # Phase 1: Coarse - step down by 50W
        # =================================================================
        log("PHASE 1: Coarse search (-50W)")
        current_pl = start_power
        last_pass = None

        while current_pl >= min_power and not _shutdown_requested:
            passed, result = probe(current_pl, 60)
            if result is None:
                return None
            all_results.append(result)

            if passed:
                last_pass = current_pl
                break

            current_pl -= 50
            wait_for_cooldown()

        if last_pass is None:
            log(f"Reached minimum ({min_power}W) without passing. Repaste needed.")
            return None

        if last_pass == start_power:
            log(f"Passed at starting power ({last_pass}W)! Skipping refinement.")
        else:
            # =============================================================
            # Phase 2: Medium - step up by 15W from last pass
            # =============================================================
            log(f"PHASE 2: Medium search (+15W from {last_pass}W)")
            test_pl = last_pass + 15
            phase2_fail = None

            while test_pl <= last_pass + 50 and not _shutdown_requested:
                wait_for_cooldown()
                passed, result = probe(test_pl, 90)
                if result is None:
                    return None
                all_results.append(result)

                if not passed:
                    phase2_fail = test_pl
                    break
                last_pass = test_pl
                test_pl += 15

            # =============================================================
            # Phase 3: Fine - step down by 5W from fail point
            # =============================================================
            if phase2_fail and not _shutdown_requested:
                log(f"PHASE 3: Fine search (-5W from {phase2_fail}W)")
                test_pl = phase2_fail - 5

                while test_pl > last_pass and not _shutdown_requested:
                    wait_for_cooldown()
                    passed, result = probe(test_pl, 90)
                    if result is None:
                        return None
                    all_results.append(result)

                    if passed:
                        last_pass = test_pl
                        break
                    test_pl -= 5

            # =============================================================
            # Phase 4: Precise - step up by 1W from last pass
            # =============================================================
            if not _shutdown_requested:
                log(f"PHASE 4: Precise search (+1W from {last_pass}W)")
                test_pl = last_pass + 1
                ceiling = last_pass + 5  # don't go past the last known fail

                while test_pl <= ceiling and not _shutdown_requested:
                    wait_for_cooldown()
                    passed, result = probe(test_pl, 120)
                    if result is None:
                        return None
                    all_results.append(result)

                    if not passed:
                        break
                    last_pass = test_pl
                    test_pl += 1

        # =================================================================
        # Stability test
        # =================================================================
        optimal = last_pass
        if not _shutdown_requested:
            log("")
            log(f"STABILITY TEST: {stable_duration // 60}min at {optimal}W")
            wait_for_cooldown()
            passed, result = probe(optimal, stable_duration)

            if result:
                all_results.append(result)
                if not passed:
                    optimal -= 5
                    log(f"Failed stability. Conservative recommendation: {optimal}W")
                    _nvml.set_power_limit(optimal)

        log("")
        log("=" * 70)
        log(f"AUTO-TUNE COMPLETE: {optimal}W")
        log("=" * 70)
        log(f"  Optimal power limit: {optimal}W")
        log(f"  To persist after reboot: nvidia-smi -pl {optimal}")

        # Results table
        log("")
        log(f"  {'Power':>7}  {'Peak':>5}  {'Steady':>7}  {'Clock':>7}  {'Hotspot':>8}  {'VRAM':>5}  {'Result'}")
        log(f"  {'-' * 60}")
        for r in all_results:
            status = "THROTTLED" if r.get("thermal_throttled") else "OK"
            log(f"  {r['power_limit']:>6}W  {r['peak_temp']:>4}C  {r['steady_temp']:>5.0f}C  "
                f"{r['steady_clock']:>5.0f}MHz  {r.get('peak_hotspot', 0):>6}C  "
                f"{r.get('peak_vram', 0):>4}C  {status}")

        return optimal

    finally:
        stop_stress(stress_proc)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description=f"GPU Manual Cooling Manager v{VERSION} ({BUILD_DATE})",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=r"""
Modes:
  Default:      Fan management + monitoring (run until stopped)
  --stress:     Stress test at current/specified power limit
  --auto-tune:  Find optimal power limit via 3-phase search

Examples:
  python gpu_cooling_manager.py --power-limit 280
  python gpu_cooling_manager.py --stress
  python gpu_cooling_manager.py --stress --power-limit 300 --duration 600
  python gpu_cooling_manager.py --auto-tune
  python gpu_cooling_manager.py --auto-tune --start-power 350 --max-temp 80
  python gpu_cooling_manager.py --reset
"""
    )

    # Common options
    parser.add_argument("--gpu", type=int, default=0,
                        help="GPU index to monitor (default: 0, use nvidia-smi to list GPUs)")
    parser.add_argument("--duration", type=int, default=None,
                        help="Duration in seconds (default: unlimited for monitor, 300 for stress)")
    parser.add_argument("--interval", type=int, default=5,
                        help="Monitoring interval in seconds (default: 5)")
    parser.add_argument("--reset", action="store_true",
                        help="Kill any LHM fan control processes and restart FanControl")

    # Monitor mode options
    parser.add_argument("--stop-file", type=str, default=None,
                        help="Path to a flag file - if it appears, the manager exits cleanly")
    parser.add_argument("--log", type=str, default=None,
                        help="Log output to file (for background/Task Scheduler use)")

    # Stress test mode
    parser.add_argument("--stress", action="store_true",
                        help="Run a stress test (PyTorch matmul) and report thermals")
    parser.add_argument("--power-limit", type=int, default=None,
                        help="GPU power limit in watts for stress/auto-tune (e.g. 300)")

    # Auto-tune mode
    parser.add_argument("--auto-tune", action="store_true",
                        help="Find optimal power limit via 3-phase search")
    parser.add_argument("--start-power", type=int, default=None,
                        help="Starting power limit for auto-tune (default: card max)")
    parser.add_argument("--min-power", type=int, default=None,
                        help="Minimum power limit to try (default: 200)")
    parser.add_argument("--max-temp", type=int, default=None,
                        help="Max acceptable GPU temp (default: 80)")
    parser.add_argument("--stable-duration", type=int, default=None,
                        help="Stability test duration in seconds (default: 300)")

    args = parser.parse_args()

    # --- Check all dependencies before doing anything ---
    ok = True

    # Platform
    if sys.platform != "win32":
        print("ERROR: This tool only runs on Windows.")
        print("  It needs nvml.dll, nvapi64.dll, and LibreHardwareMonitor for fan control.")
        return 1

    # Admin
    if not check_admin():
        print("ERROR: Administrator privileges required.")
        print("  Motherboard fan control needs SuperIO access, which requires admin.")
        print("  Fix: Right-click PowerShell > 'Run as Administrator', then retry.")
        ok = False

    # NVIDIA driver (nvml.dll)
    try:
        ctypes.CDLL("nvml.dll")
    except OSError:
        print("ERROR: nvml.dll not found.")
        print("  This ships with the NVIDIA driver. Install or update your NVIDIA GPU driver.")
        print("  Download: https://www.nvidia.com/drivers")
        ok = False

    # NVAPI (nvapi64.dll)
    try:
        ctypes.WinDLL("nvapi64.dll")
    except OSError:
        print("WARNING: nvapi64.dll not found.")
        print("  VRAM and hotspot temperatures will not be available.")
        print("  This ships with the NVIDIA driver. A driver reinstall may fix it.")

    # FanControl / LibreHardwareMonitorLib.dll
    lhm_dll = _find_lhm_dll()
    if not lhm_dll:
        print("ERROR: LibreHardwareMonitorLib.dll not found.")
        print("  This ships with FanControl, which is required for motherboard fan control.")
        print("  Install FanControl: https://getfancontrol.com")
        ok = False

    # PyTorch (only needed for --stress and --auto-tune)
    if args.stress or args.auto_tune:
        if not check_pytorch():
            print("ERROR: PyTorch with CUDA required for --stress and --auto-tune.")
            print("  Install: pip install torch --index-url https://download.pytorch.org/whl/cu124")
            ok = False

    # psutil (optional)
    if not _has_psutil:
        print("NOTE: psutil not installed. CPU % will not be shown.")
        print("  Optional: pip install psutil")

    if not ok:
        return 1

    if args.reset:
        reset_all(args.gpu)
        return 0

    # Open log file if requested
    global _log_file
    if args.log:
        try:
            _log_file = open(args.log, "a", encoding="utf-8")
            log(f"Logging to {args.log}")
        except Exception as e:
            print(f"ERROR: Cannot open log file {args.log}: {e}")
            return 1

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)
    if sys.platform == "win32":
        signal.signal(signal.SIGBREAK, _signal_handler)

    try:
        # All modes share: NVML init, fans to 100%, mobo fans
        if args.stress or args.auto_tune:
            # Stress/auto-tune: init NVML, fans, run test, cleanup
            run_manager_init(args)
            if args.auto_tune:
                run_auto_tune(args)
            else:
                run_stress_test(args)
        else:
            # Normal monitor mode
            run_manager(args)
    except Exception as e:
        log(f"Unexpected error: {e}")
        import traceback
        traceback.print_exc()
    finally:
        cleanup(args)
        if _log_file:
            _log_file.close()

    return 0


def run_manager_init(args):
    """Shared init for stress/auto-tune modes: NVML, NVAPI, fans."""
    global _lhm_proc, _original_power_limit, _mobo_fans_forced

    if not _nvml.init(args.gpu):
        log("ERROR: NVML init failed.")
        sys.exit(1)

    gpu_name = _nvml.get_gpu_name()
    stats = _nvml.get_all_stats()

    log("=" * 70)
    log(f"GPU THERMAL GUARD v{VERSION} ({BUILD_DATE})")
    log("=" * 70)

    if _init_nvapi_thermal():
        apply_nvapi_temps(stats)
        vram_t = stats.get("vram_temp_c")
        hot_t = stats.get("hotspot_c")
        parts = []
        if vram_t: parts.append(f"VRAM: {vram_t}C")
        if hot_t: parts.append(f"Hotspot: {hot_t}C")
        log(f"NVAPI:         OK ({', '.join(parts)})" if parts else "NVAPI:         OK")
    else:
        log(f"NVAPI:         Not available")

    log(f"NVML:          OK ({_nvml.num_fans} GPU fans)")
    log(f"GPU:           [{_nvml.gpu_index}] {gpu_name}")
    log(f"Current state: {stats['temp_c']}C | Fan {stats['fan_pct']}% | "
        f"{stats['power_w']:.0f}W | {stats['clock_mhz']}MHz")

    _original_power_limit = _nvml.get_power_limit()
    log(f"Original power limit: {_original_power_limit:.0f}W")

    if args.power_limit:
        if _nvml.set_power_limit(args.power_limit):
            log(f"Power limit set to {args.power_limit}W")

    log("")
    log("Setting motherboard fans to 100%...")
    _lhm_proc = set_mobo_fans(100)
    _mobo_fans_forced = True
    log("")


if __name__ == "__main__":
    sys.exit(main())
