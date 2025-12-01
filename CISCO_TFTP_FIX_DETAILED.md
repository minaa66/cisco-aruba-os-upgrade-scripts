# Cisco TFTP Upload - Deeper Fix Applied

## Issue Recap

After the initial fix attempt, the Cisco upgrade script **still failed** with the same 120-second timeout error:

```
2025-12-01 12:17:38,148 - ERROR - [ThreadPoolExecutor-0_0] - [10.0.20.70] TFTP upload error: 

read_channel_timing's absolute timer expired.
```

## Root Cause Analysis

The initial fix only changed the final `send_command` call to use `read_timeout=0`, but the problem was **earlier in the code**:

### The Problem
```python
# OLD CODE - STILL HAD THE ISSUE
output = connection.send_command_timing(command)  # ❌ This starts the 120s timer!

if "Destination filename" in output:
    output += connection.send_command_timing("\n")  # ❌ Timer still running

# ... more send_command_timing calls ...

output += connection.send_command("", expect_string=r'#', read_timeout=0)  # ⏰ Too late!
```

**The 120-second absolute timer starts when `send_command_timing()` is first called**, not at the final `send_command()`. Since the TFTP transfer begins immediately after the command is sent, the timer was already running and would expire during the long transfer.

## The Complete Fix

Replaced **all** `send_command_timing()` calls with `send_command()` using `read_timeout=0`:

```python
# NEW CODE - PROPERLY FIXED
output = connection.send_command(
    command,
    expect_string=r'(Destination filename|Address or name|Source filename|#)',
    read_timeout=0,  # ✅ No timer limit from the start
    strip_prompt=False,
    strip_command=False
)

# Handle prompts with read_timeout=0
if "Destination filename" in output:
    output += connection.send_command(
        "\n",
        expect_string=r'(Address or name|#)',
        read_timeout=0,  # ✅ Still no timer
        strip_prompt=False
    )

# ... all subsequent calls also use read_timeout=0 ...
```

## Key Changes

1. **Removed all `send_command_timing()` calls** - These have the hard-coded 120-second limit
2. **Used `send_command()` with `read_timeout=0` throughout** - Reads indefinitely until expected pattern
3. **Better prompt handling** - Uses regex patterns to detect multiple possible prompts
4. **Improved error detection** - Checks for "%" which indicates Cisco errors

## Why This Works

- **`send_command_timing()`**: Has a hard-coded 120-second absolute timer that cannot be overridden
- **`send_command()` with `read_timeout=0`**: Reads indefinitely until the expected pattern (prompt) appears
- By using `read_timeout=0` from the **very first command**, the timer never starts

## Testing

Try the upgrade again:

```bash
python cisco_upgrade.py --tftp-server 10.0.20.133 --log-level DEBUG
```

The TFTP transfer should now complete successfully regardless of file size or transfer duration.

## Comparison: Aruba vs Cisco

### Aruba Script
- Simpler TFTP command structure
- Single command with automatic confirmation
- One `send_command()` call with `read_timeout=0`

### Cisco Script  
- Interactive TFTP with multiple prompts
- Requires handling: destination filename, TFTP server, source filename
- **All** prompt responses now use `send_command()` with `read_timeout=0`

## Files Modified

- [`cisco_upgrade.py`](file:///c:/Users/Admin/Documents/DEVNET/ARUBA/cisco_upgrade.py#L190-L265) - Complete rewrite of `upload_via_tftp()` method
- [`TFTP_TIMEOUT_FIX.md`](file:///c:/Users/Admin/Documents/DEVNET/ARUBA/TFTP_TIMEOUT_FIX.md) - Updated documentation

## Next Steps

1. Run the upgrade script again
2. Monitor the logs for successful TFTP completion
3. If issues persist, enable DEBUG logging to see detailed output
