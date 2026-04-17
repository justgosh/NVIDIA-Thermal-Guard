Overview

Motherboard fan controllers react to case temperature, not GPU load. Under GPU-heavy workloads, the GPU can approach thermal limits before the case temperature rises enough to trigger higher fan speeds.

GPU Thermal Guard monitors GPU power and temperature directly via NVML and NVAPI. When defined thresholds are exceeded, it forces motherboard-controlled fans to 100% using LibreHardwareMonitor.

GPU fans are never modified
Only motherboard fans are controlled
Fan control is released cleanly on exit
Compatibility
Tested Hardware
GPU: ZOTAC Gaming GeForce RTX 3090 Trinity OC 24GB
NVIDIA driver with NVML and NVAPI available
Motherboard with LibreHardwareMonitor-compatible SuperIO (via FanControl)
Important Limitations
Motherboard fan control depends on LibreHardwareMonitor support
Not all boards expose controllable fans
NVAPI thermal sensors are undocumented
VRAM and hotspot mappings are model-dependent
Values may be incorrect on other GPUs
FanControl is temporarily stopped
Required for exclusive SuperIO access
Windows only
NVIDIA GPUs only

Behavior on other hardware is not guaranteed.

Modes
Mode	Command	Behavior
Monitor	python gpu_thermal_guard.py	Monitor GPU, force motherboard fans when needed
Logging	--log gpu.log	Monitor + write output to file
Stress	--stress	Run GPU load via PyTorch, report thermals
Auto-tune	--auto-tune	Determine stable power limit
Reset	--reset	Release fan control, restart FanControl
Fan Control Logic
Fans turn ON when any condition is met
Trigger	Threshold
Power draw	≥ 80W
GPU temp	≥ 70°C
Hotspot	≥ 85°C
VRAM	≥ 80°C
GPU fan speed	≥ 60%
Fans turn OFF only when all conditions are met
Condition	Requirement
Power draw	< 75W for 120 seconds
GPU temp	≤ 65°C
Hotspot	≤ 80°C
VRAM	≤ 75°C
GPU fan speed	< 60%

If temperatures remain above thresholds, fans stay forced regardless of power state.

Usage
# Default monitoring
python gpu_thermal_guard.py

# With power limit
python gpu_thermal_guard.py --power-limit 280

# With logging
python gpu_thermal_guard.py --log C:\logs\gpu.log

# Select GPU
python gpu_thermal_guard.py --gpu 1

# Stress test
python gpu_thermal_guard.py --stress --duration 600

# Auto-tune power limit
python gpu_thermal_guard.py --auto-tune

# Reset state
python gpu_thermal_guard.py --reset
Dependencies
Required
Windows
NVIDIA driver (nvml.dll, nvapi64.dll)
FanControl (provides LibreHardwareMonitorLib.dll)
Administrator privileges
Optional
psutil (CPU metrics)
PyTorch with CUDA (stress and auto-tune modes)
What the Tool Controls
Component	Behavior
GPU fans	Unchanged (BIOS controlled)
Motherboard fans	Forced via LibreHardwareMonitor
Power limit	Read/modified only if requested
How It Works
Reads GPU telemetry via NVML (no subprocess polling)
Reads VRAM and hotspot temps via NVAPI (undocumented call)
Forces motherboard fan control using LibreHardwareMonitor
Holds control via a persistent PowerShell process
Releases control and restores normal behavior on exit
Cleanup Behavior

On exit (normal or forced):

Optional cooldown period (fans held at 100%)
LibreHardwareMonitor process terminated
Motherboard regains BIOS fan control
FanControl restarted (if previously running)
Power limit restored (if modified)
NVAPI Sensor Note

VRAM and hotspot temperatures are obtained using an undocumented NVAPI function:

Sensor mapping is not standardized
Current mapping is validated only for:
ZOTAC Gaming GeForce RTX 3090 Trinity OC 24GB
Other GPUs may report incorrect values or none at all
Scope

This tool is designed for a specific class of systems:

NVIDIA GPUs with NVML/NVAPI access
Motherboards supported by LibreHardwareMonitor

It is not intended to be a universal fan control solution.
