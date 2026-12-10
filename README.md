# stm32-uart-prog

A mass-programming utility for STM32 MCU's over UART with a built-in **web UI**, designed to be reliable and noise-resistant when used on RS-485 physical layer. It targets workflows where many identical STM32 devices need to be programmed in sequence over one shared bus.

![stm32-uart-prog web UI showcase: overview tab](doc/showcase_overview.png)
![stm32-uart-prog web UI showcase: programming tab](doc/showcase_programming.png)

## Why this tool exists
Official tools like **STM32CubeProgrammer** support UART bootloader programming but are often brittle on noisy lines, need additional CLI scripting in automated setups (especially RS-485 with DE/RE toggle), frequently encounter disconnects, failures to detect the bootloader, and general instability when programming many devices.  
`stm32-uart-prog` aims to address this by:

- Erasing by sectors, writing/reading by pages (chunks) instead of erasing/writing/reading the whole memory occupied by further firmware. This helps to track any error earlier.
- Improving UART reliability, including retry logic and timeouts tuned for real-world RS-485 environments.
- Being more tolerant of bootloader activation timing glitches.
- Focusing on mass programming of identical targets rather than one-off interactively driven flashing.

## Features
- Upload hexfile's parsed content to STM32 devices over UART using the ROM bootloader.
- Check the selected HEX image against all configured targets, or dump a configurable flash range from each target to a downloadable Intel HEX file.
- **Web UI** (no external assets, works offline): control and monitor from any browser on the LAN, e.g. a Raspberry Pi next to the bus.
- **Any STM32 with a UART bootloader**: the flash layout and erase method are chosen from the bootloader product ID (53 IDs built in), plus a *Custom* profile for everything else.
- Designed for use with RS-485 line drivers and shared serial buses.
- Retries and timeouts optimized for noisy and electrically challenging environments.
- Auto recovery after detecting errors: a vanished port (usb-rs485 converter reconnect, usbip detach) is awaited and reopened, and a failed target is retried as a whole.
- Auto baudrate tune in such cases, when target baudrate calculation is incorrect.
- Live progress, per-target status, flash map, console with filters, summary report, confirmation dialogs.
- Written in Python (standard library HTTP server, no web framework) for cross-platform use (Linux, Windows, macOS).

## Web UI
| Area | What it gives |
|---|---|
| **Firmware** | Upload `.hex` (drag & drop). Identical contents are deduplicated by SHA-256; different files with the same name get a numeric suffix. Overview shows start/end/EIP, image size, flash usage, CRC range and STM32 hardware CRC32, flash map and erase-unit table. |
| **Device** | *Auto-detect from bootloader PID*, a specific device, or *Custom*. A selected device is checked against the PID the target reports. |
| **Targets** | IDs as ranges: `1-10 12 25`. Optional ID-address verification supports 8/16/32-bit values in either byte order and stops the run on mismatch. |
| **Serial link** | Port dropdown (re-read every time it is opened), baudrate, autotune threshold. |
| **Programming & Readback** | Pre-erase units (click rows in the table to toggle), application start address, command/erase/target attempts, mismatch limit, and an optional dump range in CRC-range syntax (`start-end`, `start-*`, `*-end`, `*`, or bare `end`). Blank or `*` dumps full detected flash; the end is exclusive and the range must fit the resolved flash layout. Check nonblank chunks from selected firmware (stop after 10 mismatches per target by default; 0 means unlimited, with no target retries). Dumps are Intel HEX and do not erase or write flash. |
| **Programming tab** | Overall progress, write speed, elapsed, ETA, per-target cards, live sector states, summary, downloadable JSON report. |
| **Console** | Level/source filter, search, auto-scroll, copy, save. |
| **Dialogs** | Start address differs from hex, baudrate not in the standard list, continue after a failed target. |
| **Help** | Workflow, statuses, a step-by-step *Custom device* guide, recovery behavior. |

Keys: `Ctrl+B` sidebar, `Ctrl+J` console, `Ctrl+Enter` start. Settings are remembered in the browser and can be exported/imported as JSON.

### Progress, speed and ETA
- Progress counts only chunks (256 B) that are really written and verified. Blank (all `0xFF`) chunks are skipped and not counted.
- **Write speed** is the pure transfer rate inside write commands (erase, verify, sync and retries excluded); `–` when nothing is being written.
- **ETA** uses verified-chunk programming pace and setup/reset durations measured during the run. It shows “Learning…” until those timings are available and excludes dialog waits.

## Supported devices
The ROM bootloader protocol is common (AN3155); geometry and erase differ per family. The device table (`devices.py`) covers, by bootloader product ID:

| Family | Layout |
|---|---|
| STM32F0, F1, F3 | 1-2 KB pages |
| STM32L0, L1 | 128/256 B pages, grouped into 1 KB erase units |
| STM32L4, G0, G4 | 2-4 KB pages |
| STM32F2, F4, F7 | sectors (single and dual bank) |

- The **erase command** is picked from the bootloader's own command list: legacy Erase `0x43` or Extended Erase `0x44`.
- The **flash size** register is read (when the family has one) to range-check the hex file.
- Not in the table (H7, L5, U5, WB, WL, C0, ...): use **Custom** (flash base + erase-unit sizes, e.g. `16K*4 64K 128K*7`); see the in-app *Help*. Parts whose erase numbering is not sequential (bank selected inside the erase code) are not supported by this scheme.
- All targets of one run must be the same chip.

## Reliability and recovery
- Every chunk is verified right after writing; if it fails `attempts` times, the sector is erased again and another attempt is made (`attempts erase`).
- A vanished serial port is awaited for up to 30 s, under the same name or as the same USB adapter under a new name, and reopened with the same settings. Ports the OS does not list (some virtual / usbip ports) are still tried. Abort cuts the wait short.
- A failed target is retried **Target attempts** times (default 3): progress is rolled back, the port reopened, the bootloader entered again and the target reprogrammed from the start.
- A failed target does not stop the run; you are asked whether to continue with the next one.

## STM32CubeProgrammer data flow
Data verified after all occupied sectors erased and written with firmware data
![STM32CubeProgrammer prog dia](doc/logic/STM32CubeProgrammer.png)
![STM32CubeProgrammer write dia](doc/logic/WriteMem_ReadMem.png)

## stm32-uart-prog data flow
Data verified after every page/chunk write, if verify fails `attempts` times - erase sector again and try another attempt
![stm32-uart-prog prog dia](doc/logic/stm32-uart-prog.png)
![stm32-uart-prog write/read dia](doc/logic/WriteChunk_ReadChunk.png)


## Application-Specific Control Logic (`context.py`)
This project intentionally separates generic STM32 UART programming logic from application/system-specific control logic. The latter is implemented in `context.py` and **must be modified by the user** to match their hardware topology and firmware behavior.

- `context.py` is **not optional** for multi-target setups.
- It is expected to be customized per project.
- There is no universal default implementation that fits all hardware designs.
- The tool calls `pre(sp, target_id)` before programming to mute the bus and enter the selected target's bootloader. After programming, `GO` starts the application and the tool calls `post(sp, target_id)` for optional cleanup. A bootloader probe follows; if any target still responds in the ROM bootloader, the run stops because the bootloader protocol cannot identify which target replied. `pre()` may be called repeatedly during retries, so it must be safe to repeat.

Failure to implement proper target silencing and bootloader entry logic will result in unreliable or undefined behavior.
#### 1. Silencing devices on the bus
When all devices are executing a user application, there is a chance that during the hexfile data flow, one of the devices on the bus recognizes the data template as a valid request and will be able to respond to it in accordance with the application protocol.   

Application firmware **must not respond to UART requests** after silent command is issued until it receives explicit permission.  
So while programming, all non-targets must remain completely silent. If any inactive target responds to UART traffic during flash operations, programming will fail.  

The exact method is system-dependent and must be implemented in `context.py:pre()`. Do not use `pre()` as a post-programming reset: it enters that target's bootloader, which would leave the previous target replying to the next target's bootloader traffic. If customized, `post()` must leave the target out of the ROM bootloader. The ROM bootloader does not report the device ID, so ensure no other target is already in bootloader mode before starting; use a hardware reset or bus isolation if necessary.

#### 2. Entering the STM32 ROM bootloader
Take into account that only one target should be put into bootloader and other devices must be silent.
`context.py:pre()` must mute inactive targets and force the selected target into the STM32 system (ROM) bootloader.  
This can be done using either:

- Software approach
    - Proper cleanup of clocks, peripherals, interrupts, and stack.
    - Jump to system memory bootloader from the running application.
    - If using any RTOS, then first set some flag in FLASH, perform target reset, check for the flag before scheduler start.  
    If flag is set, clear it and jump to bootloader.

- Hardware approach
    - Control of BOOT0 and RESET pins via GPIO or external logic.
    - Power cycling or forced reset into bootloader mode.

The programmer does not assume *how* bootloader entry is achieved - only that `context.py` provides a reliable implementation.

## Installation
- Clone the repository:
```sh
git clone https://github.com/FT9R/stm32-uart-prog.git
```
- Adapt `context.py` to specific application
- Install with dependencies (`intelhex`, `pyserial`)
```sh
cd stm32-uart-prog
pip install -e .
```

## Usage
Start the server and open the printed URL in a browser:
```sh
python -m stm32_uart_prog
# STM32 UART programmer UI: http://localhost:8080/?token=...
```
The URL contains an access token (stored in a cookie on first visit). There are no command-line arguments; the server is configured by environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `STM32_WEB_HOST` | `0.0.0.0` | Bind address. Use `127.0.0.1` to keep it local. |
| `STM32_WEB_PORT` | `8080` | TCP port. |
| `STM32_WEB_TOKEN` | random, printed at start | Access token. Set it empty to disable authentication. |
| `STM32_WEB_DATA` | `~/.stm32_uart_prog` | Directory for uploaded hex files. |

Anyone who can open the UI can program the connected hardware: keep the token, or bind to localhost and use an SSH tunnel.

Typical session: upload a `.hex` &rarr; check the **Overview** (CRC32, sectors) &rarr; select the serial port and target IDs (`1-10 12`) &rarr; **Start programming**, **Check firmware**, or **Dump flash range**. Readback actions process every configured target; dumps are separate downloadable HEX files. Leave the dump range blank or enter `*` for full detected flash, or provide a range such as `0x08000000-0x08010000` (exclusive end). Only one job runs at a time; the page can be closed and reopened while it runs, the event log is replayed.

## TODO
1. Verify the device table on more MCU families and extend it (H7, L5, U5, WB, WL, C0, dual-bank numbering).
2. Per-run mixed-device support.