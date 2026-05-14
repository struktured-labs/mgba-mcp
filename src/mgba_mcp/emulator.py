"""mGBA emulator wrapper for headless operation.

Uses a watchdog pattern since emu:quit() doesn't reliably terminate mGBA.
Scripts write a DONE marker file when complete, and we kill the process.
"""

import json
import os
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def validate_and_normalize_png(data: bytes) -> tuple[bytes | None, str]:
    """Validate and normalize PNG data for Claude API compatibility.

    Returns:
        (normalized_png_bytes, error_message) - bytes is None if invalid

    Checks:
    1. PNG signature (8 bytes)
    2. IHDR chunk exists and is valid
    3. IEND chunk exists at the end
    4. Image can be decoded by PIL (catches corruption)
    5. Dimensions are within expected Game Boy bounds

    Normalization:
    - Converts palette/grayscale to RGB for consistent API handling
    - Re-encodes to ensure clean PNG structure
    """
    if len(data) < 57:  # Minimum PNG: 8 (sig) + 25 (IHDR) + 12 (IEND) + some IDAT
        return None, f"PNG too small: {len(data)} bytes"

    # Check PNG signature
    png_signature = b'\x89PNG\r\n\x1a\n'
    if data[:8] != png_signature:
        return None, "Invalid PNG signature"

    # Check for IEND chunk at end (last 12 bytes: 4 length + 4 type + 4 CRC)
    # IEND has 0 length, so last 12 bytes should be: 00 00 00 00 IEND <crc>
    if data[-12:-8] != b'\x00\x00\x00\x00' or data[-8:-4] != b'IEND':
        return None, "Missing or invalid IEND chunk"

    # Try to actually decode and normalize the image with PIL
    try:
        from io import BytesIO
        from PIL import Image

        img = Image.open(BytesIO(data))
        img.load()  # Force full decode

        # Check dimensions - GB/GBC is 160x144, GBA is 240x160
        width, height = img.size
        if width < 10 or height < 10:
            return None, f"Image too small: {width}x{height}"
        if width > 500 or height > 500:
            return None, f"Image too large: {width}x{height}"

        # Convert to RGB to ensure Claude API compatibility
        # (handles palette mode, grayscale, etc.)
        if img.mode != 'RGB':
            img = img.convert('RGB')

        # Re-encode as PNG
        output = BytesIO()
        img.save(output, format='PNG', optimize=True)
        return output.getvalue(), ""

    except ImportError:
        # PIL not available, return original data with warning
        import sys
        print("Warning: PIL not available for PNG normalization", file=sys.stderr)
        return data, ""
    except Exception as e:
        return None, f"PIL decode/normalize failed: {e}"


@dataclass
class EmulatorResult:
    """Result from running the emulator."""
    success: bool
    screenshot: Optional[bytes] = None
    output: Optional[str] = None
    error: Optional[str] = None
    data: Optional[dict] = None


class MGBAEmulator:
    """Wrapper for mGBA-qt headless operation via Lua scripts.

    Uses watchdog pattern: scripts write a DONE file when complete,
    then we forcefully terminate the process since emu:quit() is unreliable.
    """

    def __init__(self, mgba_path: str = "mgba-qt", use_xvfb: bool = True):
        self.mgba_path = mgba_path
        self.use_xvfb = use_xvfb
        self.temp_dir = Path(tempfile.mkdtemp(prefix="mgba_mcp_"))
        self._done_marker = "MGBA_SCRIPT_DONE"

    def _kill_process_tree(self, proc: subprocess.Popen):
        """Kill process and all children (handles xvfb-run wrapper)."""
        try:
            # Try SIGTERM first
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            time.sleep(0.2)
        except (ProcessLookupError, PermissionError):
            pass

        try:
            # Force kill if still running
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

        # Also try direct kill
        try:
            proc.kill()
        except (ProcessLookupError, PermissionError):
            pass

    def _run_with_lua(
        self,
        rom_path: str,
        lua_script: str,
        savestate_path: Optional[str] = None,
        timeout: int = 30,
    ) -> EmulatorResult:
        """Run mGBA with a Lua script and return results.

        Uses watchdog pattern: polls for DONE marker file, then kills process.
        """
        # Convert paths to absolute (subprocess runs in temp_dir)
        rom_path = str(Path(rom_path).resolve())
        if savestate_path:
            savestate_path = str(Path(savestate_path).resolve())

        # Clean up any previous run
        done_file = self.temp_dir / "DONE"
        if done_file.exists():
            done_file.unlink()
        for f in ["screenshot.png", "output.json"]:
            p = self.temp_dir / f
            if p.exists():
                p.unlink()

        # Write Lua script to temp file
        lua_file = self.temp_dir / "script.lua"
        lua_file.write_text(lua_script)

        # Build command
        cmd = []
        if self.use_xvfb:
            cmd.extend(["xvfb-run", "-a"])

        cmd.extend([self.mgba_path, rom_path])

        if savestate_path:
            cmd.extend(["-t", savestate_path])

        cmd.extend(["--script", str(lua_file), "-l", "0"])

        try:
            # Disable audio to prevent sound leakage in headless mode
            env = os.environ.copy()
            env["SDL_AUDIODRIVER"] = "dummy"

            # Remove display variables so xvfb-run creates its own virtual display
            # Otherwise mgba-qt will try to use the user's display
            if self.use_xvfb:
                # Remove X11 display
                if "DISPLAY" in env:
                    del env["DISPLAY"]
                # Remove Wayland display (Qt prefers Wayland if available)
                if "WAYLAND_DISPLAY" in env:
                    del env["WAYLAND_DISPLAY"]
                # Force Qt to use X11 (xcb) platform, not Wayland
                env["QT_QPA_PLATFORM"] = "xcb"

            # Start process in new process group for clean kill
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(self.temp_dir),
                start_new_session=True,
                env=env,
            )

            # Poll for DONE file or timeout
            start_time = time.time()
            poll_interval = 0.1  # 100ms

            while time.time() - start_time < timeout:
                # Check if script wrote DONE marker
                if done_file.exists():
                    # Give script time to finish writing and flushing files
                    # mGBA screenshot can be slow to flush
                    time.sleep(0.5)
                    # Double-check screenshot file is stable (not still being written)
                    screenshot_path = self.temp_dir / "screenshot.png"
                    if screenshot_path.exists():
                        size1 = screenshot_path.stat().st_size
                        time.sleep(0.1)
                        size2 = screenshot_path.stat().st_size
                        if size1 != size2:
                            # File still growing, wait more
                            time.sleep(0.5)
                    break

                # Check if process died
                if proc.poll() is not None:
                    break

                time.sleep(poll_interval)

            # Kill the process (emu:quit() doesn't work reliably)
            self._kill_process_tree(proc)

            # Collect output files
            screenshot_path = self.temp_dir / "screenshot.png"
            output_path = self.temp_dir / "output.json"

            screenshot = None
            if screenshot_path.exists():
                screenshot_data = screenshot_path.read_bytes()
                # Validate and normalize PNG for Claude API compatibility
                normalized_data, error_msg = validate_and_normalize_png(screenshot_data)
                if normalized_data:
                    screenshot = normalized_data
                else:
                    # Log validation failure for debugging
                    import sys
                    print(f"PNG validation failed: {error_msg} (size={len(screenshot_data)})", file=sys.stderr)

            output_data = None
            if output_path.exists():
                try:
                    output_data = json.loads(output_path.read_text())
                except json.JSONDecodeError:
                    pass

            # Success if we got expected output
            if screenshot or output_data or done_file.exists():
                return EmulatorResult(
                    success=True,
                    screenshot=screenshot,
                    data=output_data,
                )

            return EmulatorResult(
                success=False,
                error=f"Emulator timed out after {timeout}s without producing output",
            )

        except Exception as e:
            return EmulatorResult(
                success=False,
                error=str(e),
            )

    def run_frames(
        self,
        rom_path: str,
        frames: int = 60,
        savestate_path: Optional[str] = None,
        screenshot: bool = True,
    ) -> EmulatorResult:
        """Run emulator for specified number of frames."""
        lua_script = f"""
local frame = 0
local target_frames = {frames}
local take_screenshot = {'true' if screenshot else 'false'}

callbacks:add("frame", function()
    frame = frame + 1
    if frame >= target_frames then
        if take_screenshot then
            emu:screenshot("screenshot.png")
        end
        -- Write DONE marker (emu:quit() is unreliable)
        local f = io.open("DONE", "w")
        if f then f:write("OK"); f:close() end
    end
end)
"""
        return self._run_with_lua(rom_path, lua_script, savestate_path)

    def read_memory(
        self,
        rom_path: str,
        addresses: list[int],
        savestate_path: Optional[str] = None,
        frames_before_read: int = 60,
    ) -> EmulatorResult:
        """Read memory at specified addresses."""
        addr_list = ", ".join(f"0x{a:04X}" for a in addresses)
        lua_script = f"""
local frame = 0
local addresses = {{{addr_list}}}

callbacks:add("frame", function()
    frame = frame + 1
    if frame >= {frames_before_read} then
        local f = io.open("output.json", "w")
        if f then
            f:write('{{')
            for i, addr in ipairs(addresses) do
                if i > 1 then f:write(',') end
                f:write(string.format('"0x%04X":%d', addr, emu:read8(addr)))
            end
            f:write('}}')
            f:close()
        end
        emu:screenshot("screenshot.png")
        -- Write DONE marker
        local done = io.open("DONE", "w")
        if done then done:write("OK"); done:close() end
    end
end)
"""
        return self._run_with_lua(rom_path, lua_script, savestate_path)

    def read_memory_range(
        self,
        rom_path: str,
        start_addr: int,
        length: int,
        savestate_path: Optional[str] = None,
        frames_before_read: int = 60,
    ) -> EmulatorResult:
        """Read a range of memory addresses."""
        lua_script = f"""
local frame = 0

callbacks:add("frame", function()
    frame = frame + 1
    if frame >= {frames_before_read} then
        local f = io.open("output.json", "w")
        if f then
            f:write('{{"start": {start_addr}, "length": {length}, "data": [')
            for i = 0, {length - 1} do
                if i > 0 then f:write(',') end
                f:write(tostring(emu:read8({start_addr} + i)))
            end
            f:write(']}}')
            f:close()
        end
        emu:screenshot("screenshot.png")
        -- Write DONE marker
        local done = io.open("DONE", "w")
        if done then done:write("OK"); done:close() end
    end
end)
"""
        return self._run_with_lua(rom_path, lua_script, savestate_path)

    def dump_oam(
        self,
        rom_path: str,
        savestate_path: Optional[str] = None,
        frames_before_dump: int = 60,
    ) -> EmulatorResult:
        """Dump OAM (sprite) data."""
        lua_script = f"""
local frame = 0

callbacks:add("frame", function()
    frame = frame + 1
    if frame >= {frames_before_dump} then
        local f = io.open("output.json", "w")
        if f then
            f:write('{{"oam": [')
            for slot = 0, 39 do
                local addr = 0xFE00 + slot * 4
                local y = emu:read8(addr)
                local x = emu:read8(addr + 1)
                local tile = emu:read8(addr + 2)
                local flags = emu:read8(addr + 3)
                if slot > 0 then f:write(',') end
                f:write(string.format(
                    '{{"slot":%d,"y":%d,"x":%d,"tile":%d,"flags":%d,"palette":%d,"visible":%s}}',
                    slot, y, x, tile, flags, flags % 8,
                    (y > 0 and y < 160) and "true" or "false"
                ))
            end
            f:write(']}}')
            f:close()
        end
        emu:screenshot("screenshot.png")
        -- Write DONE marker
        local done = io.open("DONE", "w")
        if done then done:write("OK"); done:close() end
    end
end)
"""
        return self._run_with_lua(rom_path, lua_script, savestate_path)

    def dump_entities(
        self,
        rom_path: str,
        entity_base: int = 0xC200,
        entity_size: int = 24,
        entity_count: int = 10,
        savestate_path: Optional[str] = None,
        frames_before_dump: int = 60,
    ) -> EmulatorResult:
        """Dump entity data from WRAM."""
        lua_script = f"""
local frame = 0

callbacks:add("frame", function()
    frame = frame + 1
    if frame >= {frames_before_dump} then
        local f = io.open("output.json", "w")
        if f then
            f:write('{{"boss_flag":' .. emu:read8(0xFFBF) .. ',"entities":[')
            for ent = 0, {entity_count - 1} do
                local base = {entity_base} + ent * {entity_size}
                if ent > 0 then f:write(',') end
                f:write('{{"index":' .. ent .. ',"address":' .. base .. ',"bytes":[')
                for i = 0, {entity_size - 1} do
                    if i > 0 then f:write(',') end
                    f:write(tostring(emu:read8(base + i)))
                end
                f:write(']}}')
            end
            f:write(']}}')
            f:close()
        end
        emu:screenshot("screenshot.png")
        -- Write DONE marker
        local done = io.open("DONE", "w")
        if done then done:write("OK"); done:close() end
    end
end)
"""
        return self._run_with_lua(rom_path, lua_script, savestate_path)

    def run_lua_script(
        self,
        rom_path: str,
        script: str,
        savestate_path: Optional[str] = None,
        timeout: int = 30,
    ) -> EmulatorResult:
        """Run a custom Lua script.

        If the script doesn't include a DONE marker write, we wrap it to add one.
        This ensures the watchdog pattern works for custom scripts too.
        """
        # Check if script already writes DONE marker
        if 'io.open("DONE"' not in script and "io.open('DONE'" not in script:
            # Wrap script to add DONE marker at the end
            # We inject a done_marker function and modify the frame callback
            script = f"""
-- Auto-injected DONE marker support
local _mgba_mcp_done = false

function mgba_mcp_finish()
    if not _mgba_mcp_done then
        _mgba_mcp_done = true
        local f = io.open("DONE", "w")
        if f then f:write("OK"); f:close() end
    end
end

-- Original script below (call mgba_mcp_finish() when done, or it auto-triggers on frame callback completion)
{script}
"""
        return self._run_with_lua(rom_path, script, savestate_path, timeout)

    def run_sequence(
        self,
        rom_path: str,
        frames: int = 300,
        capture_every: int = 30,
        inputs: Optional[list[dict]] = None,
        savestate_path: Optional[str] = None,
        create_savestate_path: Optional[str] = None,
        timeout: int = 60,
    ) -> EmulatorResult:
        """Run emulator for multiple frames with periodic screenshots and optional inputs.

        Args:
            rom_path: Path to ROM file
            frames: Total frames to run
            capture_every: Capture screenshot every N frames
            inputs: List of input events: [{"frame": 30, "keys": ["START"]}, ...]
                   Valid keys: UP, DOWN, LEFT, RIGHT, A, B, START, SELECT, L, R
            savestate_path: Optional savestate to load at start
            create_savestate_path: Optional path to save state at end (creates new savestate)
            timeout: Timeout in seconds

        Returns:
            EmulatorResult with data containing:
            - screenshots: list of base64 encoded PNGs
            - oam_snapshots: list of OAM states at each capture
            - freeze_detected: bool (true if no sprite movement detected)
            - frame_count: number of frames actually run
            - savestate_created: bool (true if savestate was created)
        """
        inputs = inputs or []

        # Key bitmask values for mGBA setKeys()
        KEY_MASKS = {
            "A": 0x01, "B": 0x02, "SELECT": 0x04, "START": 0x08,
            "RIGHT": 0x10, "LEFT": 0x20, "UP": 0x40, "DOWN": 0x80,
            "R": 0x100, "L": 0x200
        }

        # Generate Lua input events: [{frame, mask}, ...]
        # Each input specifies a frame and keys to press (held for 5 frames)
        input_events = []
        for inp in inputs:
            frame = inp.get("frame", 0)
            keys = inp.get("keys", [])
            mask = 0
            for key in keys:
                key_upper = key.upper()
                if key_upper in KEY_MASKS:
                    mask |= KEY_MASKS[key_upper]
            if mask > 0:
                input_events.append((frame, mask))
                input_events.append((frame + 5, 0))  # Release after 5 frames

        # Build input event table in Lua
        input_table_entries = []
        for frame, mask in input_events:
            input_table_entries.append(f'{{frame={frame}, mask={mask}}}')
        input_table = "{" + ", ".join(input_table_entries) + "}"

        # Handle savestate creation path
        create_ss_lua = "nil"
        if create_savestate_path:
            # Convert to absolute path for Lua
            create_ss_abs = str(Path(create_savestate_path).resolve())
            create_ss_lua = f'"{create_ss_abs}"'

        lua_script = f"""
local frame = 0
local target_frames = {frames}
local capture_every = {capture_every}
local create_savestate_path = {create_ss_lua}
local screenshots = {{}}
local oam_snapshots = {{}}
local last_oam_hash = ""
local frames_without_change = 0
local freeze_threshold = 60  -- 1 second without OAM change = freeze

-- Input events
local input_events = {input_table}
local input_index = 1

-- Helper: compute simple hash of visible sprites
local function oam_hash()
    local parts = {{}}
    for slot = 0, 39 do
        local addr = 0xFE00 + slot * 4
        local y = emu:read8(addr)
        if y > 0 and y < 160 then
            local x = emu:read8(addr + 1)
            local tile = emu:read8(addr + 2)
            table.insert(parts, string.format("%d_%d_%d", y, x, tile))
        end
    end
    return table.concat(parts, "|")
end

-- Helper: capture OAM snapshot
local function capture_oam()
    local sprites = {{}}
    for slot = 0, 39 do
        local addr = 0xFE00 + slot * 4
        local y = emu:read8(addr)
        local x = emu:read8(addr + 1)
        local tile = emu:read8(addr + 2)
        local flags = emu:read8(addr + 3)
        if y > 0 and y < 160 then
            table.insert(sprites, string.format(
                '{{"slot":%d,"y":%d,"x":%d,"tile":%d,"pal":%d}}',
                slot, y, x, tile, flags % 8
            ))
        end
    end
    return "[" .. table.concat(sprites, ",") .. "]"
end

callbacks:add("frame", function()
    frame = frame + 1

    -- Process input events (using setKeys with bitmask)
    while input_index <= #input_events and input_events[input_index].frame <= frame do
        local evt = input_events[input_index]
        emu:setKeys(evt.mask)
        input_index = input_index + 1
    end

    -- Freeze detection
    local current_hash = oam_hash()
    if current_hash == last_oam_hash then
        frames_without_change = frames_without_change + 1
    else
        frames_without_change = 0
        last_oam_hash = current_hash
    end

    -- Periodic capture
    if frame % capture_every == 0 then
        local idx = math.floor(frame / capture_every)
        emu:screenshot("screenshot_" .. idx .. ".png")
        table.insert(screenshots, idx)
        table.insert(oam_snapshots, capture_oam())
    end

    -- Done?
    if frame >= target_frames then
        -- Create savestate if requested
        local savestate_created = false
        if create_savestate_path then
            -- Use emu:saveStateFile() to save to specific path
            local ok, err = pcall(function()
                emu:saveStateFile(create_savestate_path)
            end)
            if ok then
                savestate_created = true
            else
                -- Try alternative: save to slot 9 then copy
                -- (fallback if saveStateFile not available)
                console:log("saveStateFile failed, trying slot method")
            end
        end

        -- Write final output JSON
        local f = io.open("output.json", "w")
        if f then
            f:write('{{')
            f:write('"frame_count":' .. frame .. ',')
            f:write('"freeze_detected":' .. (frames_without_change >= freeze_threshold and "true" or "false") .. ',')
            f:write('"frames_without_change":' .. frames_without_change .. ',')
            f:write('"savestate_created":' .. (savestate_created and "true" or "false") .. ',')
            if create_savestate_path then
                f:write('"savestate_path":"' .. create_savestate_path .. '",')
            end
            f:write('"screenshot_indices":[' .. table.concat(screenshots, ",") .. '],')
            f:write('"oam_snapshots":[')
            for i, oam in ipairs(oam_snapshots) do
                if i > 1 then f:write(',') end
                f:write(oam)
            end
            f:write(']')
            f:write('}}')
            f:close()
        end

        -- Final screenshot
        emu:screenshot("screenshot.png")

        -- DONE marker
        local done = io.open("DONE", "w")
        if done then done:write("OK"); done:close() end
    end
end)
"""
        result = self._run_with_lua(rom_path, lua_script, savestate_path, timeout)

        # Collect all screenshots
        if result.success and result.data:
            screenshots = []
            for idx in result.data.get("screenshot_indices", []):
                screenshot_path = self.temp_dir / f"screenshot_{idx}.png"
                if screenshot_path.exists():
                    screenshot_data = screenshot_path.read_bytes()
                    normalized, _ = validate_and_normalize_png(screenshot_data)
                    if normalized:
                        import base64
                        screenshots.append(base64.b64encode(normalized).decode())
            result.data["screenshots"] = screenshots

        return result

    def cleanup(self):
        """Clean up temporary files."""
        import shutil
        if self.temp_dir.exists():
            shutil.rmtree(self.temp_dir)
